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
from app.db import make_engine
from app.mailer import cipher as mail_cipher
from app.main import create_app
from app.marketing import capture, cipher, contact_for, enqueue, now, paid
from app.marketing_mock import mock_client
from app.marketing_worker import dispatch_one
from app.models import MailJob, MarketingConsent, MarketingContact, MarketingJob, Person
from scripts.seed import seed


@pytest.fixture
def marketing(monkeypatch, tmp_path):
    settings = Settings(
        database_url=os.environ["TEST_DATABASE_URL"],
        app_env="test",
        marketing_enabled=True,
        marketing_subscribe_enabled=False,
        marketing_list_id="synthetic-future-rooms",
    )
    engine = make_engine(settings)
    conn = engine.connect()
    transaction = conn.begin()

    def factory(*args, **kwargs):
        return Session(bind=conn, join_transaction_mode="create_savepoint")

    for name in ("app.identity.Session", "app.marketing_worker.Session"):
        monkeypatch.setattr(name, factory)
    with factory() as db, db.begin():
        seed(db)
    state = tmp_path / "mock.json"
    state.write_text(json.dumps({"default_lists": ["synthetic-future-rooms"]}))
    with TestClient(create_app(settings)) as client, mock_client(state) as provider:
        yield client, conn, settings, engine, factory, provider, state
    transaction.rollback()
    conn.close()
    engine.dispose()


def csrf(client, path):
    return re.search(r'name="csrf" value="([^"]+)"', client.get(path).text)[1]


def signup(m, path="/join", checked=False):
    client, conn, settings, *_ = m
    values = {
        "csrf": csrf(client, path),
        "email": "marketing@example.com",
        "name": "Marketing",
        "city": "Test",
    }
    if checked:
        values["room_emails"] = "yes"
    assert client.post(path, data=values).status_code == 200
    payload = conn.scalar(select(MailJob.payload).order_by(MailJob.created_at.desc()))
    url = json.loads(mail_cipher(settings).decrypt(payload.encode()))["text"].split("\n\n")[1]
    return parse_qs(urlsplit(url).fragment)["token"][0]


def prove(m, token):
    return m[0].post(
        "/session", data={"csrf": csrf(m[0], "/session"), "token": token}, follow_redirects=False
    )


def drain(m):
    for _ in range(110):
        if dispatch_one(m[3], m[2], m[5]) is None:
            break


@pytest.mark.parametrize("path", ["/join", "/invite"])
@pytest.mark.parametrize("checked", [False, True])
def test_capture_profile_no_account_or_subscription_until_proof(marketing, path, checked):
    m = marketing
    token = signup(m, path, checked)
    assert m[1].scalar(select(func.count(Person.id))) == 0
    assert m[1].scalar(select(MarketingContact.allowed)) is False
    assert m[1].scalar(select(MarketingConsent.choice)) == ("grant" if checked else "declined")
    encrypted = m[1].scalar(select(MarketingJob.payload))
    assert "marketing@example.com" not in encrypted
    drain(m)
    assert (
        json.loads(m[6].read_text())["profiles"]["marketing@example.com"]["consent"]
        == "NEVER_SUBSCRIBED"
    )
    assert prove(m, token).status_code == 303
    assert m[1].scalar(select(Person.email_proven_at)) is not None
    assert m[1].scalar(select(Person.room_emails)) is checked
    drain(m)
    calls = json.loads(m[6].read_text())["requests"]
    assert not any("bulk-create" in call["path"] for call in calls)
    if checked:
        assert (
            m[1].scalar(select(MarketingJob.status).where(MarketingJob.operation == "subscribe"))
            == "blocked"
        )


def test_old_checked_link_cannot_undo_withdrawal(marketing):
    m = marketing
    stale = signup(m, "/invite", True)
    fresh = signup(m, "/join", True)
    assert prove(m, fresh).status_code == 303
    assert m[0].post("/consent", data={"csrf": csrf(m[0], "/you")}).status_code == 200
    assert prove(m, stale).status_code == 303
    assert m[1].scalar(select(Person.room_emails)) is False
    assert m[1].scalar(select(MarketingContact.allowed)) is False
    assert m[1].scalar(select(func.count()).select_from(MarketingConsent)) == 3
    drain(m)
    calls = json.loads(m[6].read_text())["requests"]
    assert not any("bulk-create" in call["path"] for call in calls)
    assert len([c for c in calls if c["path"].endswith("bulk-delete-jobs")]) == 1


@pytest.mark.parametrize(
    "external", ["UNSUBSCRIBED", "SPAM_REPORT", "USER_SUPPRESSED", "HARD_BOUNCE"]
)
def test_external_unsubscribe_or_suppression_never_resubscribed(marketing, external):
    m = marketing
    token = signup(m, checked=True)
    assert prove(m, token).status_code == 303
    profile = {
        "id": "external",
        "consent": "UNSUBSCRIBED" if external == "UNSUBSCRIBED" else "SUBSCRIBED",
        "suppression": [] if external == "UNSUBSCRIBED" else [{"reason": external}],
    }
    m[6].write_text(json.dumps({"profiles": {"marketing@example.com": profile}}))
    m[2].marketing_subscribe_enabled = True
    drain(m)
    assert (
        m[1].scalar(select(MarketingJob.error_code).where(MarketingJob.operation == "subscribe"))
        == "provider_permission_block"
    )
    assert not any("bulk-create" in c["path"] for c in json.loads(m[6].read_text())["requests"])


def test_paid_event_order_dedupe_and_no_consent(marketing):
    m = marketing
    with m[4]() as db, db.begin():
        person = Person(email="paid@example.com", name="pending", city="", source="paid_order")
        db.add(person)
        db.flush()
        body = {
            "id": 1234,
            "currency": "USD",
            "line_items": [
                {"id": 1, "variant_id": 9001, "quantity": 3, "price": "20.00"},
                {"id": 2, "variant_id": 9002, "quantity": 2, "price": "25.00"},
            ],
        }
        paid(db, m[2], person, body, "rei-fixture.myshopify.com")
        paid(db, m[2], person, body, "rei-fixture.myshopify.com")
    assert m[1].scalar(select(func.count()).select_from(MarketingConsent)) == 0
    drain(m)
    state = json.loads(m[6].read_text())
    assert len(state["events"]) == 1
    event = next(iter(state["events"].values()))
    assert [x["quantity"] for x in event["properties"]["lines"]] == [3, 2]
    assert (
        m[1].scalar(select(MarketingJob.status).where(MarketingJob.operation == "purchase"))
        == "accepted"
    )
    drain(m)
    assert (
        len([x for x in json.loads(m[6].read_text())["requests"] if x["path"] == "/api/events"])
        == 1
    )


@pytest.mark.parametrize("fault", [429, 503, 400])
def test_retry_after_and_permanent_errors(marketing, fault):
    m = marketing
    signup(m)
    m[6].write_text(json.dumps({"faults": {"/api/profile-import": [fault]}}))
    result = dispatch_one(m[3], m[2], m[5])
    assert result["status"] == ("failed" if fault == 400 else "pending")
    attempts = m[1].scalar(select(MarketingJob.attempts))
    assert attempts == 1
    assert dispatch_one(m[3], m[2], m[5]) is None
    if fault != 400:
        deadline = m[1].scalar(select(MarketingJob.next_attempt_at))
        assert deadline > now() + timedelta(seconds=9)
        with m[4]() as db, db.begin():
            db.execute(update(MarketingJob).values(next_attempt_at=now() - timedelta(seconds=1)))
        drain(m)
        assert m[1].scalar(select(MarketingJob.status)) == "done"


def test_withdrawal_timeout_readback_no_repeat(marketing):
    m = marketing
    prove(m, signup(m, checked=True))
    drain(m)
    m[0].post("/consent", data={"csrf": csrf(m[0], "/you")})
    state = json.loads(m[6].read_text())
    state["faults"] = {"/api/profile-subscription-bulk-delete-jobs": ["timeout_after_accept"]}
    m[6].write_text(json.dumps(state))
    drain(m)
    assert (
        m[1].scalar(select(MarketingJob.status).where(MarketingJob.operation == "unsubscribe"))
        == "uncertain"
    )
    with m[4]() as db, db.begin():
        db.execute(
            update(MarketingJob)
            .where(MarketingJob.operation == "unsubscribe")
            .values(next_attempt_at=now())
        )
    drain(m)
    assert (
        m[1].scalar(select(MarketingJob.status).where(MarketingJob.operation == "unsubscribe"))
        == "done"
    )
    calls = json.loads(m[6].read_text())["requests"]
    assert len([c for c in calls if c["path"].endswith("bulk-delete-jobs")]) == 1


def test_uncertain_withdrawal_still_subscribed_reads_only(marketing):
    m = marketing
    prove(m, signup(m, checked=True))
    drain(m)
    m[0].post("/consent", data={"csrf": csrf(m[0], "/you")})
    with m[4]() as db, db.begin():
        db.execute(
            update(MarketingJob)
            .where(MarketingJob.operation == "unsubscribe")
            .values(status="uncertain")
        )
    drain(m)
    assert (
        m[1].scalar(select(MarketingJob.status).where(MarketingJob.operation == "unsubscribe"))
        == "uncertain"
    )
    assert not any(
        c["path"].endswith("bulk-delete-jobs") for c in json.loads(m[6].read_text())["requests"]
    )


def test_expiry_exhaustion_and_crashed_lease(marketing):
    m = marketing
    signup(m)
    with m[4]() as db, db.begin():
        job = db.scalar(select(MarketingJob))
        job.status, job.lease_until = "processing", now() - timedelta(seconds=1)
    drain(m)
    assert m[1].scalar(select(MarketingJob.status)) == "done"
    with m[4]() as db, db.begin():
        contact = contact_for(db, "marketing@example.com")
        enqueue(db, m[2], contact, "profile", "exhausted", {})
        enqueue(db, m[2], contact, "profile", "expired", {})
        db.execute(
            update(MarketingJob).where(MarketingJob.dedupe_key == "exhausted").values(attempts=8)
        )
        db.execute(
            update(MarketingJob)
            .where(MarketingJob.dedupe_key == "expired")
            .values(expires_at=now() - timedelta(seconds=1))
        )
    drain(m)
    assert (
        m[1].scalar(select(MarketingJob.status).where(MarketingJob.dedupe_key == "exhausted"))
        == "failed"
    )
    assert (
        m[1].scalar(select(MarketingJob.status).where(MarketingJob.dedupe_key == "expired"))
        == "expired"
    )
    assert (
        m[1].scalar(
            select(func.count()).select_from(MarketingJob).where(MarketingJob.payload.is_not(None))
        )
        == 0
    )


def test_transaction_rollback_has_no_outbox(marketing):
    m = marketing
    with m[4]() as db:
        capture(db, m[2], "rollback@example.com", "join", "a" * 64, True)
        db.rollback()
    assert m[1].scalar(select(func.count()).select_from(MarketingContact)) == 0


def test_local_disable_and_live_configuration_gate(marketing):
    m = marketing
    from app.klaviyo import live_client

    with pytest.raises(ValueError):
        live_client(m[2])
    with pytest.raises(ValueError):
        Settings(database_url=os.environ["TEST_DATABASE_URL"], marketing_backend="klaviyo")
    m[2].marketing_enabled = False
    with m[4]() as db, db.begin():
        capture(db, m[2], "disabled@example.com", "join", "b" * 64, True)
    assert m[1].scalar(select(func.count()).select_from(MarketingContact)) == 0
    assert dispatch_one(m[3], m[2], m[5]) is None


def test_oversize_payload_and_outbox_capacity(marketing):
    m = marketing
    with m[4]() as db, db.begin():
        contact = contact_for(db, "capacity@example.com")
        with pytest.raises(ValueError, match="payload_limit"):
            enqueue(db, m[2], contact, "profile", "large", {"x": "x" * 50000})
        for index in range(101):
            enqueue(db, m[2], contact, "purchase", "capacity:" + str(index), {})
    assert (
        m[1].scalar(
            select(func.count()).select_from(MarketingJob).where(MarketingJob.payload.is_not(None))
        )
        == 99
    )
    assert (
        m[1].scalar(
            select(MarketingJob.error_code).where(MarketingJob.dedupe_key == "capacity:100")
        )
        == "outbox_capacity"
    )


def test_transport_timeout_event_stable_retry(marketing):
    m = marketing
    with m[4]() as db, db.begin():
        contact = contact_for(db, "timeout@example.com")
        enqueue(
            db,
            m[2],
            contact,
            "purchase",
            "unique-event",
            {"data": {"type": "event", "attributes": {"unique_id": "unique-event"}}},
        )
    m[6].write_text(json.dumps({"faults": {"/api/events": ["timeout_after_accept"]}}))
    drain(m)
    with m[4]() as db, db.begin():
        db.execute(update(MarketingJob).values(next_attempt_at=now()))
    drain(m)
    assert len(json.loads(m[6].read_text())["events"]) == 1


def test_unknown_status_fails_closed(marketing):
    m = marketing
    prove(m, signup(m, checked=True))
    drain(m)
    with m[4]() as db, db.begin():
        db.execute(
            update(MarketingJob)
            .where(MarketingJob.operation == "subscribe")
            .values(
                status="pending",
                payload=cipher(m[2]).encrypt(b"{}").decode(),
                next_attempt_at=now(),
            )
        )
    provider = httpx.Client(
        base_url="https://a.klaviyo.com",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"data": [{"id": "broken"}]})
        ),
    )
    result = dispatch_one(m[3], m[2], provider)
    assert result["status"] == "pending" and result["error"] == "status_unknown"
    provider.close()


@pytest.mark.parametrize("checked", [False, True])
def test_pending_withdrawal_survives_later_unproven_capture(marketing, checked):
    m = marketing
    prove(m, signup(m, checked=True))
    drain(m)
    m[0].post("/consent", data={"csrf": csrf(m[0], "/you")})
    signup(m, "/invite", checked)
    drain(m)
    calls = json.loads(m[6].read_text())["requests"]
    assert len([c for c in calls if c["path"].endswith("bulk-delete-jobs")]) == 1
    assert m[1].scalar(select(MarketingContact.allowed)) is False


def test_established_permission_preserved_until_new_proof(marketing):
    m = marketing
    prove(m, signup(m, checked=True))
    drain(m)
    token = signup(m, "/invite", True)
    assert m[1].scalar(select(MarketingContact.allowed)) is True
    assert m[1].scalar(select(Person.room_emails)) is True
    m[0].post("/consent", data={"csrf": csrf(m[0], "/you")})
    prove(m, token)
    assert m[1].scalar(select(MarketingContact.allowed)) is False
    assert m[1].scalar(select(Person.room_emails)) is False


def test_withdrawal_reserved_capacity(marketing):
    m = marketing
    prove(m, signup(m, checked=True))
    drain(m)
    with m[4]() as db, db.begin():
        contact = contact_for(db, "marketing@example.com")
        for i in range(105):
            enqueue(db, m[2], contact, "purchase", f"reserved:{i}", {})
    m[0].post("/consent", data={"csrf": csrf(m[0], "/you")})
    assert (
        m[1].scalar(select(MarketingJob.status).where(MarketingJob.operation == "unsubscribe"))
        == "pending"
    )
    assert (
        m[1].scalar(
            select(func.count()).select_from(MarketingJob).where(MarketingJob.payload.is_not(None))
        )
        == 100
    )


@pytest.mark.parametrize("member", ["missing_destination", "nonmember", "unknown"])
def test_withdrawal_destination_membership_gate(marketing, member):
    m = marketing
    prove(m, signup(m, checked=True))
    drain(m)
    m[0].post("/consent", data={"csrf": csrf(m[0], "/you")})
    state = json.loads(m[6].read_text())
    if member == "missing_destination":
        m[2].marketing_list_id = None
    elif member == "nonmember":
        state["profiles"]["marketing@example.com"]["lists"] = []
    else:
        state["profiles"]["marketing@example.com"]["lists_next"] = "unread-page"
    m[6].write_text(json.dumps(state))
    drain(m)
    assert (
        m[1].scalar(select(MarketingJob.status).where(MarketingJob.operation == "unsubscribe"))
        == "blocked"
    )
    assert not any(
        c["path"].endswith("bulk-delete-jobs") for c in json.loads(m[6].read_text())["requests"]
    )
    assert m[1].scalar(select(MarketingContact.allowed)) is False


def test_unreadable_ciphertext_terminal_purge(marketing):
    m = marketing
    signup(m)
    with m[4]() as db, db.begin():
        db.execute(update(MarketingJob).values(payload="corrupt-synthetic-ciphertext"))
    drain(m)
    assert m[1].scalar(select(MarketingJob.error_code)) == "payload_unreadable"
    assert m[1].scalar(select(MarketingJob.payload)) is None


def test_live_transport_contract_official_paths_no_network(marketing, monkeypatch):
    from app.klaviyo import live_client

    m = marketing
    settings = m[2].model_copy(
        update={
            "marketing_backend": "klaviyo",
            "marketing_api_key": __import__("pydantic").SecretStr("synthetic-mock-key-only"),
        }
    )
    original_client = httpx.Client
    requests = []

    def handler(request):
        assert request.headers["revision"] == "2026-07-15"
        assert request.headers["Authorization"] == "Klaviyo-API-Key synthetic-mock-key-only"
        requests.append(request.url.path)
        return httpx.Response(200, json={"data": {"id": "synthetic-provider"}})

    monkeypatch.setattr(
        "app.klaviyo.DeadlineClient",
        lambda **kwargs: original_client(**kwargs, transport=httpx.MockTransport(handler)),
    )
    with live_client(settings) as client:
        assert (
            client.post(
                "/api/profile-import",
                json={
                    "data": {"type": "profile", "attributes": {"email": "synthetic@example.com"}}
                },
            ).status_code
            == 200
        )
    assert requests == ["/api/profile-import"]


@pytest.mark.parametrize("member", ["member", "missing", "nonmember", "unknown"])
def test_global_subscription_not_destination_list_permission(marketing, member):
    m = marketing
    prove(m, signup(m, checked=True))
    profile = {
        "id": "global-only",
        "consent": "SUBSCRIBED",
        "lists": ["synthetic-future-rooms"] if member == "member" else [],
    }
    if member == "unknown":
        profile["lists_next"] = "unknown-page"
    m[6].write_text(json.dumps({"profiles": {"marketing@example.com": profile}}))
    if member == "missing":
        m[2].marketing_list_id = None
    drain(m)
    status = m[1].scalar(select(MarketingJob.status).where(MarketingJob.operation == "subscribe"))
    assert status == ("done" if member == "member" else "blocked")
    assert not any("bulk-create" in c["path"] for c in json.loads(m[6].read_text())["requests"])


@pytest.mark.parametrize("checked", [False, True])
def test_invitation_mail_identifies_only_requested_marketing_choice(marketing, checked):
    m = marketing
    signup(m, path="/invite", checked=checked)
    payload = m[1].scalar(select(MailJob.payload).order_by(MailJob.created_at.desc()))
    mail = json.loads(mail_cipher(m[2]).decrypt(payload.encode()))
    for body in (mail["text"], mail["html"]):
        assert ("confirming verifies that choice" in body) is checked
    assert mail["subject"] == "Confirm Your Invitation · rei by Rei"


@pytest.mark.parametrize("path", ["/join", "/invite"])
def test_verified_enrichment_unchecked_never_subscribes(marketing, path):
    from app.models import RSVP, Event

    m = marketing
    m[2].marketing_subscribe_enabled = True
    token = signup(m, path, checked=False)
    drain(m)
    before = json.loads(m[6].read_text())["profiles"]["marketing@example.com"]["properties"]
    assert before == {"rei_source": "join" if path == "/join" else "invitation"}
    assert prove(m, token).status_code == 303
    drain(m)
    state = json.loads(m[6].read_text())
    props = state["profiles"]["marketing@example.com"]["properties"]
    expected = {"rei_source": "verified_email", "name": "Marketing"}
    if path == "/invite":
        row = m[1].execute(select(Event.slug, RSVP.created_at).join(RSVP)).one()
        expected.update(city="Test", rei_event=row.slug, rei_rsvp_at=row.created_at.isoformat())
    assert props == expected
    assert not any("bulk-create" in r["path"] for r in state["requests"])
    assert m[1].scalar(select(MarketingContact.allowed)) is False
    assert m[1].scalar(select(Person.room_emails)) is False


def test_enrichment_login_uses_canonical_person_and_latest_rsvp(marketing):
    from app.models import RSVP, Event

    m = marketing
    m[2].marketing_subscribe_enabled = True
    assert prove(m, signup(m, "/invite", False)).status_code == 303
    with m[4]() as db, db.begin():
        person = db.scalar(select(Person))
        event = Event(
            slug="later-night", name="Later", city="Elsewhere", starts_at=now() + timedelta(days=30)
        )
        db.add(event)
        db.flush()
        db.add(
            RSVP(person_id=person.id, event_id=event.id, created_at=now() + timedelta(seconds=1))
        )
    # A login with a forged checkbox cannot create a grant or replace the name/city.
    assert (
        m[0]
        .post(
            "/login",
            data={
                "csrf": csrf(m[0], "/login"),
                "email": "marketing@example.com",
                "room_emails": "yes",
                "name": "Forged",
                "city": "Forged",
            },
        )
        .status_code
        == 200
    )
    payload = m[1].scalar(select(MailJob.payload).order_by(MailJob.created_at.desc()))
    url = json.loads(mail_cipher(m[2]).decrypt(payload.encode()))["text"].split("\n\n")[1]
    assert prove(m, parse_qs(urlsplit(url).fragment)["token"][0]).status_code == 303
    drain(m)
    state = json.loads(m[6].read_text())
    props = state["profiles"]["marketing@example.com"]["properties"]
    assert props["name"] == "Marketing" and props["city"] == "Test"
    assert props["rei_event"] == "later-night"
    assert not any("bulk-create" in r["path"] for r in state["requests"])
    assert m[1].scalar(select(MarketingContact.allowed)) is False
