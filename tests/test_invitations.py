from datetime import UTC, datetime
from html import unescape

from sqlalchemy import delete, select
from test_identity import confirm, last_token, request_invite

from app.invitations import calendar
from app.models import RSVP, Event

pytest_plugins = ["test_identity"]


def test_invitation_calendar_require_current_persons_rsvp(identity, monkeypatch):
    client, conn, settings, _, sessions = identity
    monkeypatch.setattr("app.invitations.Session", sessions)
    for path in ("/invitation/sample-night-01", "/calendar/sample-night-01.ics"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/login"
    request_invite(client, name="Lina", email="lina@example.com", city="Queens")
    assert confirm(client, last_token(conn, settings)).status_code == 303
    response = client.get("/invitation/sample-night-01")
    assert (
        response.status_code == 200
        and "Lina" in response.text
        and "you're in." not in unescape(response.text)
        and response.text.count('src="/static/rei-logo.webp"') == 1
    )
    response = client.get("/calendar/sample-night-01.ics")
    assert response.status_code == 200
    assert "text/calendar" in response.headers["content-type"]
    assert response.headers["cache-control"] == "no-store"
    assert "attachment;" in response.headers["content-disposition"]
    assert "lina@example.com" not in response.text and "Lina" not in response.text
    with sessions() as db, db.begin():
        event = db.scalar(select(Event).where(Event.slug == "sample-night-01"))
        assert (
            "DTSTART:" + event.starts_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ") in response.text
        )
        db.execute(delete(RSVP))
    for path in ("/invitation/sample-night-01", "/calendar/sample-night-01.ics"):
        response = client.get(path)
        assert response.status_code == 404 and "Lina" not in response.text.split("<main")[1]


def test_calendar_escapes_folds_and_does_not_cancel_finished_nights():
    event = Event(
        id="unique",
        name="☀" * 100 + ";night,01\r\nBEGIN:VEVENT",
        city="New York",
        private_venue="",
        private_location="",
        venue_announced=False,
        starts_at=datetime(2026, 11, 2, 0, 30, tzinfo=UTC),
        state="closed",
    )
    data = calendar(event)
    assert all(len(line.encode()) <= 75 for line in data.split("\r\n"))
    unfolded = data.replace("\r\n ", "")
    assert unfolded.count("\r\nBEGIN:VEVENT\r\n") == 1
    assert "\\;night\\,01\\nBEGIN:VEVENT" in unfolded
    assert "DTSTART:20261102T003000Z" in data
    assert "STATUS:CANCELLED" not in data
