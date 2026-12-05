"""Membership entry keeps email proof and optional subscription separate."""

# Reused pytest fixture is passed back in as a named test argument.
# ruff: noqa: F811

import pytest
from sqlalchemy import func, select
from test_identity import confirm, csrf, identity, last_token  # noqa:F401

from app.models import RSVP, Consent, MagicLink, MailJob, Person


@pytest.mark.parametrize("subscribed", [False, True])
def test_account_signup_keeps_email_proof_and_optional_consent(identity, subscribed):
    client, conn, settings, _, _ = identity
    before_mail = conn.scalar(select(func.count(MailJob.id)))
    page = client.get("/you")
    assert page.status_code == 200 and page.url.path == "/login"
    assert "Preview owner" not in page.text and "admin · guest list" not in page.text
    data = {
        "csrf": csrf(client, "/join"),
        "name": "Guest Welcome",
        "email": f"welcome-{int(subscribed)}@example.com",
    }
    if subscribed:
        data["room_emails"] = "yes"
    result = client.post("/join", data=data)
    assert result.status_code == 200 and "check your inbox" in result.text
    assert conn.scalar(select(func.count(Person.id))) == 0
    assert conn.scalar(select(func.count(RSVP.id))) == 0
    assert conn.scalar(select(func.count(MailJob.id))) == before_mail + 1
    token = last_token(conn, settings)
    assert client.get("/session").status_code == 200
    assert conn.scalar(select(MagicLink.used_at)) is None
    confirmed = confirm(client, token)
    assert confirmed.status_code == 303 and confirmed.headers["location"] == "/you"
    person = conn.execute(select(Person.name, Person.room_emails, Person.email_proven_at)).one()
    assert (
        person.name == "Guest Welcome"
        and person.room_emails == subscribed
        and person.email_proven_at
    )
    assert conn.scalar(select(func.count(RSVP.id))) == 0
    consent = conn.scalar(select(Consent.granted))
    if subscribed:
        assert consent is True
    assert client.get("/you").status_code == 200 and "Guest Welcome" in client.get("/you").text
    assert confirm(client, token).status_code == 400
    assert conn.scalar(select(func.count(MailJob.id))) == before_mail + 1
    assert conn.scalar(select(func.count(Person.id))) == 1


def test_invalid_csrf_and_input_do_not_issue_signup(identity):
    client, conn, _, _, _ = identity
    token = csrf(client, "/join")
    assert (
        client.post(
            "/join", data={"csrf": "bad", "name": "No", "email": "no@example.com"}
        ).status_code
        == 403
    )
    assert (
        client.post("/join", data={"csrf": token, "name": "  ", "email": "broken"}).status_code
        == 422
    )
    assert conn.scalar(select(func.count(MailJob.id))) == 0
    assert conn.scalar(select(func.count(Person.id))) == 0


def test_returning_signin_stays_separate_and_does_not_create_unknown_accounts(identity):
    client, conn, _, _, _ = identity
    page = client.get("/login?signin=1")
    assert page.status_code == 200 and 'action="/login"' in page.text
    result = client.post(
        "/login", data={"csrf": csrf(client, "/login?signin=1"), "email": "unknown@example.com"}
    )
    assert result.status_code == 200 and "check your inbox" in result.text
    assert conn.scalar(select(func.count(Person.id))) == 0
    assert conn.scalar(select(func.count(MailJob.id))) == 0
