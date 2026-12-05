"""Presentation of a night whose catalog has not been loaded yet: coming soon, never concealment."""

from datetime import timedelta

from sqlalchemy import func, select, update
from test_garden import GARDEN, joined
from test_identity import csrf

from app.identity import now
from app.models import RSVP, Event, Pull

pytest_plugins = ["test_identity"]

EMPTY = "/garden/night-empty"


def empty_night(identity, **values):
    with identity[4]() as db, db.begin():
        db.add(
            Event(
                slug="night-empty",
                name="Night Empty",
                city="Brooklyn",
                starts_at=now() + timedelta(days=30),
                **values,
            )
        )


def test_populated_garden_never_says_coming_soon(identity):
    client, _ = joined(identity)
    page = client.get(GARDEN).text
    assert "coming soon" not in page and 'class="coming-soon"' not in page
    assert 'class="pull' in page and "mark what pulls you" not in page
    assert "0 pulls" in page


def test_empty_night_is_coming_soon_and_rsvp_still_works(identity):
    client, conn = joined(identity)
    empty_night(identity)
    page = client.get(EMPTY).text
    assert 'class="coming-soon"' in page and "coming soon" in page
    assert 'class="pull' not in page and 'class="rei-card' not in page
    assert "mark what pulls you" not in page and "any star" not in page
    assert "save pulls when the Rei's arrive." in page
    response = client.post(
        EMPTY + "/rsvp", data={"csrf": csrf(client, EMPTY)}, follow_redirects=False
    )
    assert response.status_code == 303
    event_id = conn.scalar(select(Event.id).where(Event.slug == "night-empty"))
    assert conn.scalar(select(func.count()).select_from(RSVP).where(RSVP.event_id == event_id)) == 1
    member = client.get(EMPTY).text
    # Joined: no confirmation banner or save instructions, only the quiet invitation links.
    assert "you're in" not in member and "you can save pulls" not in member
    assert "the Rei's are on their way to the room." in member
    assert (
        'href="/invitation/night-empty"' in member and 'href="/calendar/night-empty.ics"' in member
    )
    assert "0 pulls" not in member and "tap a star" not in member
    # The panel is presentation only: a rei outside this room is still refused.
    pull = client.post(
        EMPTY + "/pulls/sample-haru-orange",
        data={"csrf": csrf(client, "/login"), "selected": "yes"},
        follow_redirects=False,
    )
    assert pull.status_code == 404
    assert conn.scalar(select(func.count()).select_from(Pull).where(Pull.event_id == event_id)) == 0


def test_closed_empty_night_does_not_promise_reis(identity):
    client, _ = joined(identity)
    empty_night(identity)
    with identity[4]() as db, db.begin():
        db.execute(update(Event).where(Event.slug == "night-empty").values(state="closed"))
    page = client.get(EMPTY).text
    assert "coming soon" not in page and "no Rei's were set out for this night." in page


def test_signed_out_empty_night_stays_gated(identity):
    client = identity[0]
    empty_night(identity)
    response = client.get(EMPTY, follow_redirects=False)
    assert (
        response.status_code == 303 and response.headers["location"] == "/invite?event=night-empty"
    )
    assert "coming soon" not in response.text
