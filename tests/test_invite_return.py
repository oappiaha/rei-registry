from datetime import timedelta

from sqlalchemy import func, insert, select, update
from test_identity import confirm, last_token, request_invite

from app.identity import now
from app.models import RSVP, Consent, Event, LoginSession, MailJob, Person

pytest_plugins = ["test_identity"]


def accepted(identity):
    client, conn, settings, *_ = identity
    request_invite(client)
    assert confirm(client, last_token(conn, settings)).status_code == 303
    return client, conn


def snapshot(conn):
    return tuple(conn.scalar(select(func.count()).select_from(m)) for m in (RSVP, Consent, MailJob))


def test_confirmed_invite_is_event_specific_and_read_only(identity):
    client, conn = accepted(identity)
    before = snapshot(conn)
    page = client.get("/invite?event=sample-night-01")
    assert page.status_code == 200
    assert "Open The Garden" in page.text
    assert 'href="/garden/sample-night-01"' in page.text
    assert 'name="email"' not in page.text
    assert page.headers["cache-control"] == "no-store"
    assert snapshot(conn) == before
    assert client.get("/").url.path == "/garden/sample-night-01"


def test_confirmed_guest_can_open_invite_after_intake_closes(identity):
    client, conn = accepted(identity)
    conn.execute(update(Event).values(accepting_rsvps=False))
    assert "Open The Garden" in client.get("/invite").text
    client.cookies.clear()
    assert "Open The Garden" not in client.get("/invite").text
    assert 'name="email"' not in client.get("/invite").text


def test_another_event_membership_does_not_accept_this_invite(identity):
    client, conn = accepted(identity)
    conn.execute(
        insert(Event).values(
            slug="another-night",
            name="Another Night",
            city="Test",
            starts_at=now() + timedelta(days=30),
        )
    )
    before = snapshot(conn)
    response = client.get("/invite?event=another-night")
    assert 'name="email"' in response.text
    assert "Open The Garden" not in response.text
    assert snapshot(conn) == before


def test_expired_session_sees_signup_and_root_gate(identity):
    client, conn = accepted(identity)
    conn.execute(update(LoginSession).values(expires_at=now() - timedelta(seconds=1)))
    assert 'name="email"' in client.get("/invite").text
    assert client.get("/").url.path == "/invite"


def test_missing_event_does_not_fall_back_to_confirmed_event(identity):
    client, _conn = accepted(identity)
    assert "Open The Garden" not in client.get("/invite?event=missing").text


def test_revoked_session_cannot_use_returning_invitation(identity):
    client, conn = accepted(identity)
    conn.execute(update(LoginSession).values(revoked_at=now()))
    assert 'name="email"' in client.get("/invite").text
    assert client.get("/").url.path == "/invite"


def test_erased_guest_cannot_use_returning_invitation(identity):
    client, conn = accepted(identity)
    conn.execute(update(Person).values(erased_at=now()))
    assert 'name="email"' in client.get("/invite").text


def test_unconfirmed_email_link_does_not_unlock_invitation(identity):
    client, conn, *_ = identity
    request_invite(client)
    assert 'name="email"' in client.get("/invite").text
    assert conn.scalar(select(func.count(RSVP.id))) == 0
    assert client.get("/").url.path == "/invite"


def test_returning_invitation_does_not_bypass_csrf(identity):
    client, conn = accepted(identity)
    before = snapshot(conn)
    assert client.post("/garden/sample-night-01/rsvp", data={}).status_code == 403
    assert snapshot(conn) == before
