from datetime import timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from test_identity import confirm, csrf, last_token, request_invite

from app.identity import COOKIE, digest, now
from app.models import (
    RSVP,
    Colorway,
    Event,
    EventColorway,
    LoginSession,
    Pull,
    PullChange,
    RateBucket,
)

pytest_plugins = ["test_identity"]

GARDEN = "/garden/sample-night-01"
PULL = GARDEN + "/pulls/sample-haru-orange"


def joined(fixture):
    client, conn, settings, _, _ = fixture
    request_invite(client)
    assert confirm(client, last_token(conn, settings)).status_code == 303
    return client, conn


def save(client, selected="yes", url=PULL, **extra):
    return client.post(
        url,
        data={"csrf": csrf(client, "/login"), "selected": selected, **extra},
        follow_redirects=False,
    )


def test_pull_retry_counts_and_private_saved_list(identity):
    client, conn = joined(identity)
    assert save(client).status_code == 303
    assert save(client).status_code == 303
    assert conn.scalar(select(func.count()).select_from(Pull)) == 1
    assert conn.scalar(select(func.count()).select_from(PullChange)) == 1
    page = client.get(GARDEN)
    # Per-card popularity count stays; the redundant header total is gone.
    assert (
        '1 pull<span class="yours"> · your pull</span>' in page.text
        and "pulled · remove" in page.text
    )
    assert 'id="pull-total"' not in page.text and "pulls saved" not in page.text
    assert page.headers["cache-control"] == "no-store"
    you = client.get("/you").text
    assert "Haru · orange" in you and 'class="row saved-pull"' in you
    assert '<h2 class="lbl" id="pulls-h">your pulls</h2>' in you
    # Different verified identity cannot see or remove the first person's pull.
    client.cookies.clear()
    request_invite(client, email="second@example.com", name="Second")
    confirm(client, last_token(conn, identity[2]))
    second = client.get("/you").text
    assert 'class="row saved-pull"' not in second and "explore the garden" in second
    assert save(client, "no").status_code == 303
    assert conn.scalar(select(func.count()).select_from(Pull)) == 1
    assert '<p class="label count">1 pull</p>' in client.get(GARDEN).text


def test_membership_catalog_and_event_scope(identity):
    client, conn = joined(identity)
    factory = identity[4]
    with factory() as db, db.begin():
        other = Event(
            slug="night-02", name="Night 02", city="Brooklyn", starts_at=now() + timedelta(days=30)
        )
        db.add(other)
        db.flush()
        color = db.scalar(select(Colorway))
        db.add(EventColorway(event_id=other.id, colorway_id=color.id))
    second = "/garden/night-02"
    url = second + "/pulls/sample-haru-orange"
    assert save(client, url=url).status_code == 403
    assert (
        client.post(
            second + "/rsvp", data={"csrf": csrf(client, second)}, follow_redirects=False
        ).status_code
        == 303
    )
    assert (
        client.post(
            second + "/rsvp", data={"csrf": csrf(client, second)}, follow_redirects=False
        ).status_code
        == 303
    )
    assert conn.scalar(select(func.count()).select_from(RSVP)) == 2
    assert save(client).status_code == 303
    assert "0 pulls" in client.get(second).text
    assert save(client, url=url).status_code == 303
    assert conn.scalar(select(func.count()).select_from(Pull)) == 2
    assert save(client, "no").status_code == 303
    assert "1 pull" in client.get(second).text
    assert save(client, url=GARDEN + "/pulls/missing").status_code == 404
    with factory() as db, db.begin():
        color = db.scalar(select(Colorway))
        db.add(
            Colorway(
                style_id=color.style_id,
                slug="not-in-room",
                name="elsewhere",
                feeling="elsewhere",
                hex="#111111",
                price_cents=1,
                photo_path=color.photo_path,
            )
        )
    assert save(client, url=GARDEN + "/pulls/not-in-room").status_code == 404


def test_lifecycle_close_preserves_and_allows_removal(identity):
    client, conn = joined(identity)
    factory = identity[4]
    with factory() as db, db.begin():
        db.execute(update(Event).values(state="open"))
    garden = client.get(GARDEN)
    assert garden.status_code == 200
    assert 'action="/garden/sample-night-01/pulls/sample-haru-orange"' in garden.text
    assert "night closed" not in garden.text
    assert save(client).status_code == 303
    with factory() as db, db.begin():
        db.execute(update(Event).values(state="closed"))
    assert "the room has emptied" in client.get(GARDEN).text
    assert "Haru · orange" in client.get("/you").text
    assert save(client).status_code == 409
    assert save(client, "no", return_to="you").headers["location"] == "/you"
    assert save(client, "no").status_code == 303
    assert conn.scalar(select(func.count()).select_from(Pull)) == 0
    assert conn.scalar(select(func.count()).select_from(PullChange)) == 2
    assert "Open The Garden" in client.get("/invite").text
    client.cookies.clear()
    assert "Invitations aren't open" in client.get("/invite").text


def test_auth_csrf_validation_and_persistent_rate_limit(identity):
    client = identity[0]
    assert save(client).status_code == 401
    client, conn = joined(identity)
    assert client.post(PULL, data={"selected": "yes"}).status_code == 403
    assert save(client, "toggle").status_code == 422
    assert (
        client.post(
            PULL,
            data={"csrf": csrf(client, "/login"), "selected": "yes"},
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )
    key = digest("pull:" + client.cookies[COOKIE])
    with identity[4]() as db, db.begin():
        db.add(RateBucket(key=key, window=int(now().timestamp()) // 3600, count=59))
    assert save(client).status_code == 303
    assert save(client, "no").status_code == 429
    assert conn.scalar(select(RateBucket.count).where(RateBucket.key == key)) == 61
    assert conn.scalar(select(func.count()).select_from(Pull)) == 1
    assert client.get("/garden/missing").status_code == 404


def test_database_event_state_constraint(identity):
    with pytest.raises(IntegrityError), identity[4]() as db, db.begin():
        db.execute(update(Event).values(state="invalid"))


def test_separate_invitation_preserves_selected_night(identity):
    client, conn, settings, _, factory = identity
    with factory() as db, db.begin():
        db.add(
            Event(
                slug="later-night",
                name="A later night",
                city="Brooklyn",
                starts_at=now() + timedelta(days=60),
            )
        )
    page = client.get("/garden/later-night", follow_redirects=False)
    assert page.status_code == 303
    assert page.headers["location"] == "/invite?event=later-night"
    invite = client.get("/invite?event=later-night")
    assert 'name="event" value="later-night"' in invite.text
    request_invite(client, event="later-night")
    confirmed = confirm(client, last_token(conn, settings))
    assert confirmed.status_code == 303
    assert confirmed.headers["location"] == "/garden/later-night"
    assert "A later night" in client.get("/garden/later-night").text
    with factory() as db:
        event = db.scalar(select(Event).join(RSVP))
        assert event.slug == "later-night"
    assert "A later night" in client.get("/you").text


CATALOG_SIGNALS = ("rei-card", "pulls", "pull", "/static/", "Haru", "sample-haru-orange")


def entry(client, path=GARDEN):
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["cache-control"] == "no-store"
    assert not any(signal in response.text for signal in CATALOG_SIGNALS)
    return response.headers["location"]


def test_signed_out_garden_redirects_without_catalog(identity):
    client, conn, settings, _, factory = identity
    assert entry(client, "/garden") == "/invite?event=sample-night-01"
    assert entry(client) == "/invite?event=sample-night-01"
    assert client.get("/garden/missing", follow_redirects=False).status_code == 404
    with factory() as db, db.begin():
        db.add(
            Event(
                slug="odd night 01",
                name="Odd",
                city="Brooklyn",
                starts_at=now() + timedelta(days=9),
            )
        )
    assert entry(client, "/garden/odd%20night%2001") == "/invite?event=odd%20night%2001"
    with factory() as db, db.begin():
        db.execute(update(Event).values(accepting_rsvps=False))
    assert entry(client, "/garden") == "/login"
    assert entry(client) == "/login"
    with factory() as db, db.begin():
        db.execute(update(Event).values(accepting_rsvps=True))
    # A verified account that has not joined can browse; the member gate for saving stands.
    client.post(
        "/join", data={"csrf": csrf(client, "/join"), "name": "Browser", "email": "b@example.com"}
    )
    assert confirm(client, last_token(conn, settings)).headers["location"] == "/you"
    page = client.get(GARDEN)
    assert page.status_code == 200 and "pulls" in page.text
    assert "join this night to save" in page.text and "open your invitation" not in page.text
    assert save(client).status_code == 403
    assert client.get("/garden", follow_redirects=False).headers["location"] == GARDEN


def test_forged_expired_and_revoked_sessions_cannot_enter_garden(identity):
    client, conn, _, _, factory = identity
    client.cookies.set(COOKIE, "A" * 43)
    assert entry(client) == "/invite?event=sample-night-01"
    client.cookies.clear()
    client, conn = joined(identity)
    assert client.get(GARDEN).status_code == 200
    with factory() as db, db.begin():
        db.execute(update(LoginSession).values(expires_at=now() - timedelta(seconds=1)))
    assert entry(client) == "/invite?event=sample-night-01"
    with factory() as db, db.begin():
        db.execute(update(LoginSession).values(expires_at=now() + timedelta(days=1)))
    assert client.get(GARDEN).status_code == 200
    kept = client.cookies.get(COOKIE)
    client.post("/logout", data={"csrf": csrf(client, "/you")})
    client.cookies.set(COOKIE, kept)
    assert conn.scalar(select(LoginSession.revoked_at)) is not None
    assert entry(client) == "/invite?event=sample-night-01"
    assert entry(client, "/garden") == "/invite?event=sample-night-01"
