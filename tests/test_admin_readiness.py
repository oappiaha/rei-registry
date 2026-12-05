"""Admin closeout regressions against isolated real PostgreSQL; no provider calls."""

import csv
import io
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from test_admin import login
from test_identity import identity  # noqa: F401
from test_privacy import fingerprints

from app.identity import digest, now
from app.models import (
    RSVP,
    Colorway,
    Event,
    MagicLink,
    MarketingContact,
    MarketingJob,
    Person,
    PrivacyErasure,
    Pull,
    Style,
)
from app.privacy import erase, subject_hash

SHARED = "close-shared@example.com"
OTHER = "close-other@example.com"


def matrix(db):
    """Reusable synthetic setup for test-client and committed HTTP verification."""
    at = now()
    events = [
        Event(slug="close-admin-a", name="Closeout A", city="NYC", starts_at=at),
        Event(slug="close-admin-b", name="Closeout B", city="NYC", starts_at=at),
    ]
    style = Style(slug="close-admin-style", name="Closeout Bag")
    shared = Person(
        email=SHARED,
        name="Shared Synthetic",
        city="Shared City",
        source="test",
        email_proven_at=at,
        room_emails=True,
    )
    other = Person(
        email=OTHER,
        name="Other Synthetic",
        city="Other City",
        source="test",
        email_proven_at=at,
        room_emails=False,
    )
    db.add_all([*events, style, shared, other])
    db.flush()
    colors = [
        Colorway(
            style_id=style.id,
            slug="close-admin-" + name.lower(),
            name=name,
            hex="#123456",
            price_cents=10000,
            currency="USD",
            photo_path="/static/orange.png",
        )
        for name in ("Alpha", "Beta", "Gamma")
    ]
    db.add_all(colors)
    db.flush()
    for event in events:
        db.add(RSVP(event_id=event.id, person_id=shared.id, created_at=at - timedelta(minutes=5)))
    db.add(RSVP(event_id=events[0].id, person_id=other.id, created_at=at - timedelta(minutes=4)))
    for event, chosen in [(events[0], colors[:2]), (events[1], colors)]:
        db.add_all(Pull(event_id=event.id, person_id=shared.id, colorway_id=c.id) for c in chosen)
    db.add(Pull(event_id=events[0].id, person_id=other.id, colorway_id=colors[0].id))
    contact = MarketingContact(
        email=SHARED, person_id=shared.id, provider_state="SUBSCRIBED", observed_at=at
    )
    db.add(contact)
    db.flush()
    for i in range(9):
        db.add(
            MarketingJob(
                contact_id=contact.id,
                dedupe_key=f"close-job-{i}",
                operation="unsubscribe" if i == 8 else "profile",
                status="blocked" if i == 8 else "done",
                payload=None,
                created_at=at - timedelta(minutes=20 - i),
                expires_at=at + timedelta(days=1),
                next_attempt_at=at + timedelta(days=1),
            )
        )
    for event in events:
        db.add(pending(event.id, SHARED, "Ignored duplicate", at - timedelta(hours=1)))
    db.add(pending(events[0].id, "close-pending@example.com", "Pending Synthetic", at))
    old = pending(events[0].id, "close-expired@example.com", "Expired Synthetic", at)
    old.expires_at = at - timedelta(minutes=1)
    db.add(old)
    db.flush()
    return {
        "events": [e.slug for e in events],
        "event_ids": [e.id for e in events],
        "shared_id": shared.id,
        "names": [c.public_name for c in colors],
    }


def pending(event_id, email, name, created_at):
    return MagicLink(
        token_hash=digest(uuid4().hex),
        email=email,
        purpose="rsvp",
        event_id=event_id,
        pending_name=name,
        pending_city="Synthetic City",
        pending_consent=False,
        created_at=created_at,
        expires_at=now() + timedelta(days=1),
    )


def exported(client, **params):
    response = client.get("/admin/rsvps.csv", params=params)
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    return list(csv.DictReader(io.StringIO(response.text.lstrip("\ufeff"))))


def test_two_events_many_jobs_no_multiplication_and_filtered_saved_names(identity, monkeypatch):  # noqa: F811
    client, conn, _, _, factory = identity
    monkeypatch.setattr("app.admin.Session", factory)
    login(client, factory, "reibyrei@gmail.com")
    with factory() as db, db.begin():
        data = matrix(db)
    before = fingerprints(conn)
    for event, expected_pulls in zip(data["events"], [2, 3], strict=True):
        rows = exported(client, event=event, q="Shared Synthetic", status="confirmed")
        assert len(rows) == 1
        assert rows[0]["Email"] == SHARED and rows[0]["Pulls"] == str(expected_pulls)
        assert rows[0]["Last sync job"] == "unsubscribe: blocked"
        page = client.get(
            "/admin", params={"event": event, "q": "Shared Synthetic", "status": "confirmed"}
        )
        assert page.status_code == 200 and "1 matching guests" in page.text
        assert f"{expected_pulls} saved" in page.text
        assert page.context["saved_bags"][SHARED] == data["names"][:expected_pulls]
        assert len(page.context["rows"]) == 1
        assert "Ignored duplicate" not in page.text and OTHER not in page.text
        if expected_pulls == 2:
            assert data["names"][2] not in page.text
    # Per-event summary (unfiltered) and per-filter matching total have different labels.
    for status, q, expected in [
        ("all", "", 4),
        ("confirmed", "", 2),
        ("pending", "", 1),
        ("expired", "", 1),
        ("confirmed", "Other City", 1),
        ("pending", "Shared", 0),
    ]:
        params = {"event": data["events"][0], "status": status, "q": q}
        assert len(exported(client, **params)) == expected
        page = client.get("/admin", params=params)
        assert page.context["total"] == expected
        assert f"{expected} matching guests" in page.text
        assert page.context["counts"] == {"confirmed": 2, "pending": 1, "expired": 1}
    assert fingerprints(conn) == before


@pytest.mark.parametrize("latest_mode", ["deleted", "anonymized"])
@pytest.mark.parametrize("offset_us,visible", [(-1, False), (0, False), (1, True)])
def test_latest_successful_erasure_cutoff_inclusive(
    identity,  # noqa: F811
    monkeypatch,
    latest_mode,
    offset_us,
    visible,
):
    client, conn, settings, _, factory = identity
    monkeypatch.setattr("app.admin.Session", factory)
    login(client, factory, "reibyrei@gmail.com")
    email = "close-cutoff@example.com"
    cutoff = now() - timedelta(hours=1)
    with factory() as db, db.begin():
        event_id = db.scalar(select(Event.id))
        for mode, completed, ref in [
            ("deleted", cutoff - timedelta(hours=2), "older"),
            (latest_mode, cutoff, "latest"),
            ("refused", None, "refused"),
        ]:
            db.add(
                PrivacyErasure(
                    subject_hash=subject_hash(settings, email),
                    mode=mode,
                    completed_at=completed,
                    created_at=cutoff + timedelta(minutes=1),
                    refusal_reason="marketing_in_flight" if mode == "refused" else None,
                    operator="test",
                    reference="close-" + ref,
                    counts="{}",
                )
            )
        # Survives old cutoff, must still be barred by latest successful erasure.
        db.add(pending(event_id, email, "Restored stale name", cutoff - timedelta(minutes=1)))
        db.add(
            pending(event_id, email, "Boundary request", cutoff + timedelta(microseconds=offset_us))
        )
    before = fingerprints(conn)
    rows = exported(client, q=email)
    assert len(rows) == int(visible)
    page = client.get("/admin", params={"q": email})
    assert page.context["total"] == int(visible)
    # q echoes the search value; assert actual guest fields/rows rather than q itself.
    assert "Restored stale name" not in page.text
    assert ("Boundary request" in page.text) is visible
    if visible:
        assert rows[0]["Name"] == "Boundary request"
    assert fingerprints(conn) == before


def test_fresh_html_csv_after_real_erasure_and_replayed_links(identity, monkeypatch):  # noqa: F811
    client, conn, settings, _, factory = identity
    monkeypatch.setattr("app.admin.Session", factory)
    login(client, factory, "reibyrei@gmail.com")
    with factory() as db, db.begin():
        data = matrix(db)
    assert any(r["Email"] == SHARED for r in exported(client, event=data["events"][0]))
    with factory() as db, db.begin():
        result = erase(db, settings, SHARED, "synthetic-operator", "close-real-erasure")
        assert result["mode"] == "deleted"
    with factory() as db:
        cutoff = db.scalar(
            select(PrivacyErasure.completed_at).where(
                PrivacyErasure.reference == "close-real-erasure"
            )
        )
        assert (
            db.scalar(
                select(func.count()).select_from(RSVP).where(RSVP.person_id == data["shared_id"])
            )
            == 0
        )
        assert (
            db.scalar(
                select(func.count()).select_from(Pull).where(Pull.person_id == data["shared_id"])
            )
            == 0
        )
    with factory() as db, db.begin():
        for event_id in data["event_ids"]:
            db.add(pending(event_id, SHARED, "Restored erased guest", cutoff))
    before = fingerprints(conn)
    for event in data["events"]:
        for path in ["/admin", "/admin/rsvps.csv"]:
            response = client.get(path, params={"event": event})
            assert response.status_code == 200
            assert "no-store" in response.headers["cache-control"]
            assert SHARED not in response.text
            assert "Restored erased guest" not in response.text
        assert all(row["Email"] != SHARED for row in exported(client, event=event))
    assert fingerprints(conn) == before
    assert any(row["Email"] == OTHER for row in exported(client, event=data["events"][0]))
    with factory() as db, db.begin():
        db.add(
            pending(
                data["event_ids"][0],
                SHARED,
                "Genuinely new request",
                cutoff + timedelta(microseconds=1),
            )
        )
    assert exported(client, event=data["events"][0], q=SHARED)[0]["Name"] == "Genuinely new request"
    assert "Genuinely new request" in client.get("/admin", params={"event": data["events"][0]}).text
