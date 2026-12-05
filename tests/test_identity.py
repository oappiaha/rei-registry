import json
import os
import re
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.identity import COOKIE, digest, now
from app.mailer import DeliveryFailure, cipher, deliver, dispatch_one
from app.main import create_app
from app.models import RSVP, Consent, Event, LoginSession, MagicLink, MailJob, Person, RateBucket
from scripts.seed import seed


@pytest.fixture
def identity(monkeypatch, tmp_path):
    settings = Settings(
        database_url=os.environ["TEST_DATABASE_URL"],
        app_env="test",
        mail_backend="local",
        local_mail_dir=str(tmp_path),
    )
    app = create_app(settings)
    engine = app.state.engine
    conn = engine.connect()
    transaction = conn.begin()

    def factory(*args, **kwargs):
        return Session(bind=conn, join_transaction_mode="create_savepoint")

    monkeypatch.setattr("app.identity.Session", factory)
    monkeypatch.setattr("app.mailer.Session", factory)
    with factory() as db, db.begin():
        seed(db)
    with TestClient(app) as client:
        yield client, conn, settings, engine, factory
    transaction.rollback()
    conn.close()
    engine.dispose()


def csrf(client, path="/invite"):
    response = client.get(path)
    assert response.status_code == 200
    return re.search(r'name="csrf" value="([^"]+)"', response.text)[1]


def request_invite(client, **kwargs):
    values = {
        "csrf": csrf(client),
        "name": "Amara",
        "email": "Amara@example.com",
        "city": "Brooklyn",
        "room_emails": "yes",
    }
    values.update(kwargs)
    return client.post("/invite", data=values)


def last_token(conn, settings):
    payload = conn.execute(select(MailJob.payload).order_by(MailJob.created_at.desc())).scalar()
    contents = json.loads(cipher(settings).decrypt(payload.encode()))
    url = contents["text"].split("\n\n")[1]
    return parse_qs(urlsplit(url).fragment)["token"][0]


def confirm(client, token):
    return client.post(
        "/session", data={"csrf": csrf(client, "/session"), "token": token}, follow_redirects=False
    )


def test_invite_verify_session_logout_and_withdraw(identity):
    client, conn, settings, _, _ = identity
    response = request_invite(client)
    assert response.status_code == 200 and "check your inbox" in response.text
    assert conn.scalar(select(func.count(Person.id))) == 0
    assert conn.scalar(select(func.count(RSVP.id))) == 0
    token = last_token(conn, settings)
    assert client.get("/you", follow_redirects=False).status_code == 303
    assert client.get("/session").status_code == 200
    assert conn.scalar(select(MagicLink.used_at)) is None  # scanner-safe landing
    assert conn.scalar(select(func.count(LoginSession.token_hash))) == 0
    assert conn.scalar(select(func.count(RSVP.id))) == 0
    assert token not in conn.scalar(select(MailJob.payload))
    result = confirm(client, token)
    assert result.status_code == 303
    assert result.headers["location"] == "/garden/sample-night-01"
    assert "HttpOnly" in result.headers["set-cookie"]
    assert "SameSite=lax" in result.headers["set-cookie"]
    assert '<h1 class="t">hi, <span class="you-name">Amara</span>.</h1>' in client.get("/you").text
    assert conn.scalar(select(func.count(RSVP.id))) == 1
    assert conn.scalar(select(Person.room_emails)) is True
    assert conn.scalar(select(Consent.text_version)) == "future-rooms-v4-send-me"
    assert confirm(client, token).status_code == 400
    assert client.post("/consent", data={"csrf": csrf(client, "/you")}).status_code == 200
    assert conn.scalar(select(Person.room_emails)) is False
    assert conn.scalar(select(func.count(Consent.id))) == 2
    old_cookie = client.cookies.get(COOKIE)
    client.post("/logout", data={"csrf": csrf(client, "/you")})
    assert client.get("/you", follow_redirects=False).headers["location"] == "/login"
    client.cookies.set(COOKIE, old_cookie)
    assert client.get("/you", follow_redirects=False).headers["location"] == "/login"


def test_typed_email_cannot_impersonate_or_overwrite(identity):
    client, conn, settings, _, factory = identity
    with factory() as db, db.begin():
        db.add(
            Person(
                email="amara@example.com",
                name="Original",
                city="Paris",
                room_emails=False,
                source="first-touch",
            )
        )
    assert request_invite(client).status_code == 200
    assert conn.scalar(select(Person.name)) == "Original"
    assert conn.scalar(select(Person.room_emails)) is False
    assert client.get("/you", follow_redirects=False).status_code == 303
    assert confirm(client, last_token(conn, settings)).status_code == 303
    assert conn.scalar(select(Person.name)) == "Original"
    assert conn.scalar(select(Person.city)) == "Paris"
    assert conn.scalar(select(Person.source)) == "first-touch"
    assert conn.scalar(select(Person.room_emails)) is True


def test_expired_invalid_and_revoked_sessions(identity):
    client, conn, settings, _, factory = identity
    request_invite(client)
    token = last_token(conn, settings)
    with factory() as db, db.begin():
        db.execute(update(MagicLink).values(expires_at=now() - timedelta(seconds=1)))
    assert confirm(client, token).status_code == 400
    assert confirm(client, "bad").status_code == 400
    assert conn.scalar(select(func.count(Person.id))) == 0
    request_invite(client)
    assert confirm(client, last_token(conn, settings)).status_code == 303
    with factory() as db, db.begin():
        db.execute(update(LoginSession).values(expires_at=now() - timedelta(seconds=1)))
    assert client.get("/you", follow_redirects=False).status_code == 303


def test_csrf_origin_size_and_input(identity):
    client, conn, _, _, _ = identity
    assert client.post("/invite", data={"email": "amara@example.com"}).status_code == 403
    assert (
        client.post(
            "/invite", data={"csrf": csrf(client)}, headers={"Origin": "https://wrong.example"}
        ).status_code
        == 403
    )
    assert client.post("/invite", content=b"x" * 9000).status_code == 413
    assert request_invite(client, email="not-an-email").status_code == 422
    assert client.post("/logout", data={}).status_code == 403
    assert conn.scalar(select(func.count(MailJob.id))) == 0


def test_login_is_nonenumerating_and_rate_limited(identity):
    client, conn, _, _, _ = identity
    for _ in range(3):
        response = client.post(
            "/login", data={"csrf": csrf(client, "/login"), "email": "absent@example.com"}
        )
        assert response.status_code == 200 and "check your inbox" in response.text
    assert (
        client.post(
            "/login", data={"csrf": csrf(client, "/login"), "email": "absent@example.com"}
        ).status_code
        == 429
    )
    assert conn.scalar(select(func.count(MailJob.id))) == 0
    assert conn.scalar(select(func.max(RateBucket.count))) == 4


def test_closed_event_and_consent_default(identity):
    client, conn, settings, _, factory = identity
    request_invite(client, room_emails="no")
    assert conn.scalar(select(MagicLink.pending_consent)) is False
    token = last_token(conn, settings)
    with factory() as db, db.begin():
        db.execute(update(Event).values(accepting_rsvps=False))
    assert confirm(client, token).status_code == 409
    assert conn.scalar(select(func.count(RSVP.id))) == 0


def test_worker_retry_dedup_and_payload_purge(identity):
    client, conn, settings, engine, factory = identity
    request_invite(client)
    ids = []

    def fail(settings, job_id, payload):
        ids.append(job_id)
        raise DeliveryFailure("http_503")

    assert dispatch_one(engine, settings, sender=fail)
    assert conn.scalar(select(MailJob.status)) == "pending"
    assert conn.scalar(select(MailJob.attempts)) == 1
    assert not dispatch_one(engine, settings, sender=fail)
    with factory() as db, db.begin():
        db.execute(update(MailJob).values(next_attempt_at=now() - timedelta(seconds=1)))

    def success(settings, job_id, payload):
        ids.append(job_id)
        return deliver(settings, job_id, payload)

    assert dispatch_one(engine, settings, sender=success)
    assert ids[0] == ids[1]
    assert conn.scalar(select(MailJob.payload)) is None
    assert conn.scalar(select(MailJob.status)) == "sent"
    assert not dispatch_one(engine, settings)
    from pathlib import Path

    assert len(list(Path(settings.local_mail_dir).glob("*.json"))) == 1


def test_provider_contract_without_sending(identity):
    _, _, settings, _, _ = identity
    settings = settings.model_copy(update={"mail_backend": "resend"})
    from pydantic import SecretStr

    settings.resend_api_key = SecretStr("test-only-not-a-key")

    def handler(request):
        assert request.url == "https://api.resend.com/emails"
        assert request.headers["Idempotency-Key"] == "rei-mail/sample-id"
        assert json.loads(request.content)["to"] == ["test@example.com"]
        return httpx.Response(200, json={"id": "provider-test-id"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert (
        deliver(settings, "sample-id", {"to": ["test@example.com"]}, client) == "provider-test-id"
    )


def test_worker_abandons_old_jobs(identity):
    client, conn, settings, engine, factory = identity
    request_invite(client)
    with factory() as db, db.begin():
        db.execute(update(MailJob).values(created_at=now() - timedelta(hours=24)))

    def no_send(*args):
        pytest.fail("Expired job must not be sent")

    assert dispatch_one(engine, settings, sender=no_send)
    assert conn.scalar(select(MailJob.status)) == "failed"
    assert conn.scalar(select(MailJob.payload)) is None


def test_distinct_links_do_not_duplicate_rsvp(identity):
    client, conn, settings, _, _ = identity
    request_invite(client)
    first = last_token(conn, settings)
    request_invite(client)
    second = last_token(conn, settings)
    assert first != second
    assert confirm(client, first).status_code == 303
    previous = client.cookies.get(COOKIE)
    assert confirm(client, second).status_code == 303
    assert conn.scalar(select(func.count(Person.id))) == 1
    assert conn.scalar(select(func.count(RSVP.id))) == 1
    assert conn.scalar(
        select(LoginSession.revoked_at).where(LoginSession.token_hash == digest(previous))
    )


def test_no_referrer_browser_origin_still_requires_csrf(identity):
    client, conn, _, _, _ = identity
    assert client.post("/invite", headers={"Origin": "null"}, data={}).status_code == 403
    response = client.post(
        "/invite",
        headers={"Origin": "null"},
        data={
            "csrf": csrf(client),
            "email": "browser@example.com",
            "name": "Browser",
            "city": "Brooklyn",
        },
    )
    assert response.status_code == 200
    assert conn.scalar(select(func.count(MailJob.id))) == 1


def test_standalone_signup_proves_email_without_rsvp_or_marketing(identity):
    client, conn, settings, _, _ = identity
    response = client.post(
        "/join",
        data={"csrf": csrf(client, "/join"), "name": "New buyer", "email": "buyer@example.com"},
    )
    assert response.status_code == 200
    assert conn.scalar(select(func.count()).select_from(Person)) == 0
    confirmed = confirm(client, last_token(conn, settings))
    assert confirmed.status_code == 303 and confirmed.headers["location"] == "/you"
    person = conn.execute(select(Person.email_proven_at, Person.room_emails)).one()
    assert person.email_proven_at is not None and person.room_emails is False
    assert conn.scalar(select(func.count()).select_from(RSVP)) == 0


def test_returning_login_link_lands_in_account(identity):
    client, conn, settings, _, _ = identity
    request_invite(client)
    landing = confirm(client, last_token(conn, settings)).headers["location"]
    assert landing == "/garden/sample-night-01"
    client.cookies.clear()
    client.post("/login", data={"csrf": csrf(client, "/login"), "email": "amara@example.com"})
    confirmed = confirm(client, last_token(conn, settings))
    assert confirmed.status_code == 303 and confirmed.headers["location"] == "/you"
    assert conn.scalar(select(func.count(RSVP.id))) == 1
    assert conn.scalar(select(func.count(Consent.id))) == 1
