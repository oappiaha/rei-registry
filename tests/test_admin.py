import csv
import io
import secrets
from datetime import timedelta

import pytest
from sqlalchemy import select
from test_identity import identity  # noqa: F401

from app.identity import COOKIE, digest, now
from app.models import RSVP, Event, LoginSession, MagicLink, Person


def login(client, factory, email, *, proven=True, revoked=False, erased=False):
    raw = secrets.token_urlsafe(32)
    with factory() as db, db.begin():
        person = Person(
            email=email,
            name="Owner",
            city="NYC",
            source="test",
            email_proven_at=now() if proven else None,
            erased_at=now() if erased else None,
        )
        db.add(person)
        db.flush()
        db.add(
            LoginSession(
                token_hash=digest(raw),
                person_id=person.id,
                expires_at=now() + timedelta(hours=1),
                revoked_at=now() if revoked else None,
            )
        )
    client.cookies.set(COOKIE, raw)
    return raw


@pytest.mark.parametrize(
    "email,proven,revoked,erased,expected",
    [
        ("reibyrei@gmail.com", True, False, False, 200),
        ("ooappiahagyeman@gmail.com", True, False, False, 200),
        ("nanakyeibaffour@gmail.com", True, False, False, 200),
        ("nanakyeibaffour@gmail.com", False, False, False, 403),
        ("nanakyeibaffour+admin@gmail.com", True, False, False, 403),
        ("reibyrei+admin@gmail.com", True, False, False, 403),
        ("ordinary@example.com", True, False, False, 403),
        ("reibyrei@gmail.com", False, False, False, 403),
        ("reibyrei@gmail.com", True, True, False, 401),
        ("reibyrei@gmail.com", True, False, True, 401),
    ],
)
def test_admin_access(identity, monkeypatch, email, proven, revoked, erased, expected):  # noqa: F811
    client, _, _, _, factory = identity
    monkeypatch.setattr("app.admin.Session", factory)
    for path in ["/admin", "/admin/rsvps.csv"]:
        r = client.get(path)
        assert r.status_code == 401 and "no-store" in r.headers["cache-control"]
    login(client, factory, email, proven=proven, revoked=revoked, erased=erased)
    for path in ["/admin", "/admin/rsvps.csv"]:
        r = client.get(path)
        assert r.status_code == expected
        assert "no-store" in r.headers["cache-control"]
        assert r.headers["x-robots-tag"] == "noindex, nofollow"
    if expected == 200:
        assert "admin · guest list" in client.get("/you").text


def test_guests_dedup_filters_csv(identity, monkeypatch):  # noqa: F811
    client, _, _, _, factory = identity
    monkeypatch.setattr("app.admin.Session", factory)
    login(client, factory, "reibyrei@gmail.com")
    with factory() as db, db.begin():
        event = db.scalar(select(Event))
        guest = Person(
            email="guest@example.com",
            name='=HYPERLINK("x")',
            city="<script>x</script>",
            source="test",
            email_proven_at=now(),
            room_emails=False,
        )
        db.add(guest)
        db.flush()
        db.add(RSVP(person_id=guest.id, event_id=event.id))
        for email, name, expired in [
            ("guest@example.com", "duplicate", False),
            ("pending@example.com", "Old name", False),
            ("pending@example.com", "Latest name", False),
            ("expired@example.com", "Expired", True),
        ]:
            db.add(
                MagicLink(
                    token_hash=digest(secrets.token_urlsafe(32)),
                    email=email,
                    purpose="rsvp",
                    event_id=event.id,
                    pending_name=name,
                    pending_city="NYC",
                    pending_consent=True,
                    created_at=now(),
                    expires_at=now() + timedelta(days=-1 if expired else 1),
                )
            )
    response = client.get("/admin")
    assert response.status_code == 200
    assert "&lt;script&gt;" in response.text and "<script>x" not in response.text
    rows = list(csv.DictReader(io.StringIO(client.get("/admin/rsvps.csv").text.lstrip("\ufeff"))))
    assert len(rows) == 3
    assert {r["RSVP status"] for r in rows} == {"confirmed", "pending", "expired"}
    assert next(r for r in rows if r["Email"] == "pending@example.com")["Name"] == "Latest name"
    assert next(r for r in rows if r["Email"] == "guest@example.com")["Name"].startswith("'=")
    for status in ["confirmed", "pending", "expired"]:
        data = list(
            csv.DictReader(
                io.StringIO(
                    client.get("/admin/rsvps.csv", params={"status": status}).text.lstrip("\ufeff")
                )
            )
        )
        assert len(data) == 1 and data[0]["RSVP status"] == status
    assert "No guests match" in client.get("/admin?q=nomatch").text
    assert "Latest name" in client.get("/admin?q=pending@example.com").text
    for query in ["page=0", "page=abc", "status=bogus"]:
        assert client.get("/admin?" + query).status_code == 400
    assert client.get("/admin?event=unknown").status_code == 404
    assert client.post("/admin").status_code == 405


def test_erased_restored_pending_hidden_but_new_request_allowed(identity, monkeypatch):  # noqa: F811
    from test_privacy import EMAIL, member, run_erase

    client, _conn, settings, _, factory = identity
    monkeypatch.setattr("app.admin.Session", factory)
    member(identity)
    old = now() - timedelta(days=1)
    run_erase(factory, settings)
    login(client, factory, "reibyrei@gmail.com")
    with factory() as db, db.begin():
        event = db.scalar(select(Event))
        db.add(
            MagicLink(
                token_hash=digest(secrets.token_urlsafe(32)),
                email=EMAIL,
                purpose="rsvp",
                event_id=event.id,
                pending_name="Erased guest",
                pending_city="Old city",
                created_at=old,
                expires_at=now() + timedelta(days=2),
            )
        )
    assert EMAIL not in client.get("/admin/rsvps.csv").text
    assert "Erased guest" not in client.get("/admin").text
    with factory() as db, db.begin():
        db.add(
            MagicLink(
                token_hash=digest(secrets.token_urlsafe(32)),
                email=EMAIL,
                purpose="rsvp",
                event_id=db.scalar(select(Event.id)),
                pending_name="Fresh request",
                pending_city="New city",
                created_at=now() + timedelta(seconds=1),
                expires_at=now() + timedelta(days=2),
            )
        )
    text = client.get("/admin/rsvps.csv").text
    assert EMAIL in text and "Fresh request" in text and "Erased guest" not in text


def test_expired_session_and_read_only(identity, monkeypatch):  # noqa: F811
    from sqlalchemy import update
    from test_privacy import fingerprints

    client, conn, _, _, factory = identity
    monkeypatch.setattr("app.admin.Session", factory)
    raw = login(client, factory, "reibyrei@gmail.com")
    before = fingerprints(conn)
    assert client.get("/admin").status_code == 200
    assert client.get("/admin/rsvps.csv").status_code == 200
    assert fingerprints(conn) == before
    with factory() as db, db.begin():
        db.execute(
            update(LoginSession)
            .where(LoginSession.token_hash == digest(raw))
            .values(expires_at=now() - timedelta(seconds=1))
        )
    assert client.get("/admin").status_code == 401
    assert client.get("/admin/rsvps.csv").status_code == 401
