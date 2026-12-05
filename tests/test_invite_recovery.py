from datetime import timedelta

import pytest
from sqlalchemy import select, update
from test_identity import confirm, csrf, last_token, request_invite

from app.identity import now
from app.models import Consent, Event, MagicLink, Person

pytest_plugins = ["test_identity"]


def test_retry_preserves_nondefault_event(identity):
    client, _, _, _, factory = identity
    with factory() as db, db.begin():
        db.add(
            Event(
                slug="other-night",
                name="Other night",
                city="Queens",
                starts_at=now() + timedelta(days=10),
            )
        )
    response = request_invite(client, event="other-night")
    assert 'href="/invite?event=other-night"' in response.text
    assert 'value="other-night"' in client.get("/invite?event=other-night").text


def test_recovery_offers_invite_and_signup(identity):
    client, _, _, _, factory = identity
    request_invite(client)
    _, conn, settings, _, _ = identity
    token = last_token(conn, settings)
    with factory() as db, db.begin():
        db.execute(update(MagicLink).values(expires_at=now() - timedelta(seconds=1)))
    for response in [client.get("/session"), confirm(client, "bad"), confirm(client, token)]:
        assert 'href="/invite"' in response.text
        assert 'href="/join"' in response.text
        assert 'href="/login"' in response.text
    assert conn.scalar(select(Person.id)) is None


@pytest.mark.parametrize("checked", [True, False])
def test_join_proves_optional_consent(identity, checked):
    client, conn, settings, _, _ = identity
    values = {"csrf": csrf(client, "/join"), "name": "Join", "email": "join@example.com"}
    if checked:
        values["room_emails"] = "yes"
    assert client.post("/join", data=values).status_code == 200
    assert conn.scalar(select(Person.id)) is None
    assert conn.scalar(select(MagicLink.pending_consent)) is checked
    assert confirm(client, last_token(conn, settings)).status_code == 303
    assert conn.scalar(select(Person.room_emails)) is checked
    assert conn.scalar(select(Consent.source)) == "verified_signup"
    assert conn.scalar(select(Consent.granted)) is checked


def test_unchecked_repeat_preserves_consent_settings_withdraws(identity):
    client, conn, settings, _, _ = identity
    request_invite(client)
    confirm(client, last_token(conn, settings))
    client.cookies.clear()  # Repeat request from a signed-out browser.
    request_invite(client, room_emails="no")
    response = confirm(client, last_token(conn, settings))
    assert response.headers["location"] == "/garden/sample-night-01"
    assert conn.scalar(select(Person.room_emails)) is True
    assert client.get(response.headers["location"]).status_code == 200
    client.post("/consent", data={"csrf": csrf(client, "/you")})
    assert conn.scalar(select(Person.room_emails)) is False


@pytest.mark.parametrize("path", ["/invite", "/join"])
def test_pending_checked_link_cannot_override_newer_account_withdrawal(identity, path):
    client, conn, settings, _, _ = identity
    request_invite(client)
    confirm(client, last_token(conn, settings))
    original_cookies = dict(client.cookies)
    client.cookies.clear()  # Confirmed invite page now offers Garden, not a signup form.
    values = {
        "csrf": csrf(client, path),
        "name": "Amara",
        "email": "amara@example.com",
        "city": "Brooklyn",
        "room_emails": "yes",
    }
    assert client.post(path, data=values).status_code == 200
    stale = last_token(conn, settings)
    client.cookies.clear()
    client.cookies.update(original_cookies)
    client.post("/consent", data={"csrf": csrf(client, "/you")})
    assert conn.scalar(select(Person.room_emails)) is False
    client.post("/logout", data={"csrf": csrf(client, "/you")})
    result = confirm(client, stale)
    assert result.status_code == 303
    assert result.headers["location"] == (
        "/garden/sample-night-01" if path == "/invite" else "/you"
    )
    assert client.get("/you").status_code == 200
    assert conn.scalar(select(Person.room_emails)) is False
    # A newly issued checked link after withdrawal can still grant.
    client.cookies.clear()
    values["csrf"] = csrf(client, path)
    assert client.post(path, data=values).status_code == 200
    assert confirm(client, last_token(conn, settings)).status_code == 303
    assert conn.scalar(select(Person.room_emails)) is True
