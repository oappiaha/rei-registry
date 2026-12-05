"""Owner-dashboard adversarial cases against real isolated PostgreSQL."""

import csv
import io
from datetime import timedelta

import pytest
from sqlalchemy import delete, insert, select
from test_admin import login
from test_identity import identity  # noqa: F401

from app.admin import csv_cell
from app.identity import now
from app.models import Event, MagicLink


def rows(client, **params):
    response = client.get("/admin/rsvps.csv", params=params)
    assert response.status_code == 200
    return list(csv.DictReader(io.StringIO(response.text.lstrip("\ufeff"))))


def pending(event_id, email, token, **extra):
    return dict(
        event_id=event_id,
        email=email,
        token_hash=token.zfill(64),
        purpose="rsvp",
        pending_name=email,
        pending_city="NYC",
        created_at=now(),
        expires_at=now() + timedelta(days=1),
        **extra,
    )


def test_event_isolation_latest_tie_consumed_and_null_consent(identity, monkeypatch):  # noqa: F811
    client, _, _, _, factory = identity
    monkeypatch.setattr("app.admin.Session", factory)
    login(client, factory, "reibyrei@gmail.com")
    with factory() as db, db.begin():
        first = db.scalar(select(Event))
        first_slug, first_id = first.slug, first.id
        other = Event(slug="other-night", name="Other", city="NYC", starts_at=now())
        db.add(other)
        db.flush()
        same_time = now()
        a = pending(first_id, "tie@example.com", "1")
        b = pending(first_id, "tie@example.com", "2")
        a.update(created_at=same_time, pending_name="Tie winner", pending_consent=None)
        b.update(created_at=same_time, pending_name="Tie loser")
        old = pending(first_id, "latest@example.com", "3")
        old.update(created_at=same_time - timedelta(days=2))
        latest = pending(first_id, "latest@example.com", "4")
        latest.update(created_at=same_time, expires_at=same_time - timedelta(seconds=1))
        used = pending(first_id, "used@example.com", "5", used_at=same_time)
        wrong = pending(first_id, "login@example.com", "6")
        wrong["purpose"] = "session"
        for item in [a, b, old, latest, used, wrong, pending(other.id, "other@example.com", "7")]:
            db.add(MagicLink(**item))
    data = rows(client, event=first_slug)
    assert len(data) == 2
    tie = next(r for r in data if r["Email"] == "tie@example.com")
    assert tie["Name"] == "Tie winner"
    assert tie["Future invitations"] == "unknown (unconfirmed choice)"
    assert next(r for r in data if r["Email"] == "latest@example.com")["RSVP status"] == "expired"
    assert [r["Email"] for r in rows(client, event="other-night")] == ["other@example.com"]
    assert "other@example.com" not in client.get("/admin", params={"event": first_slug}).text


@pytest.mark.parametrize(
    "value", ["=1+1", "+SUM(A1)", "-1+2", "@SUM(A1)", "  =1", "\tplain", "\rplain", "\nplain"]
)
def test_csv_formula_prefixes(value):
    assert csv_cell(value) == "'" + value


@pytest.mark.parametrize("value", ["Rei", 'Amara, "Rei"', "Élodie 🌱", "", None])
def test_csv_literal_values(value):
    assert csv_cell(value) == ("" if value is None else value)


def test_wildcards_unicode_invalid_filters_and_invalid_sessions(identity, monkeypatch):  # noqa: F811
    client, _, _, _, factory = identity
    monkeypatch.setattr("app.admin.Session", factory)
    login(client, factory, "reibyrei@gmail.com")
    with factory() as db, db.begin():
        eid = db.scalar(select(Event.id))
        a = pending(eid, "literal@example.com", "8")
        a.update(pending_name="Élodie 100%_special", pending_city='Paris, "France"')
        db.add(MagicLink(**a))
        db.add(MagicLink(**pending(eid, "ordinary@example.com", "9")))
    for q in ["%", "_", "Élodie", "100%_"]:
        assert [r["Email"] for r in rows(client, q=q)] == ["literal@example.com"]
    assert rows(client, q="' OR 1=1 --") == []
    assert rows(client, q="\\") == []
    literal = rows(client, q="Élodie")[0]
    assert literal["City"] == 'Paris, "France"'
    for params in [
        {"q": "x" * 101},
        {"page": "-1"},
        {"page": "100001"},
        {"page": "1.5"},
        {"status": "CONFIRMED"},
    ]:
        for path in ["/admin", "/admin/rsvps.csv"]:
            assert client.get(path, params=params).status_code == 400
    assert client.get("/admin?page=99999").status_code == 200
    from app.identity import COOKIE

    client.cookies.clear()
    for cookie in ["garbage", "x" * 43, "x" * 1000]:
        client.cookies.set(COOKIE, cookie)
        for path in ["/admin", "/admin/rsvps.csv"]:
            response = client.get(path)
            assert response.status_code == 401
            assert "literal@example.com" not in response.text


def test_export_limit_and_filtered_escape_hatch(identity, monkeypatch):  # noqa: F811
    client, _, _, _, factory = identity
    monkeypatch.setattr("app.admin.Session", factory)
    login(client, factory, "reibyrei@gmail.com")
    with factory() as db, db.begin():
        eid = db.scalar(select(Event.id))
        data = [pending(eid, f"load{i}@example.com", f"{i + 100:064x}") for i in range(10001)]
        db.execute(insert(MagicLink), data)
    response = client.get("/admin/rsvps.csv")
    assert response.status_code == 413
    assert "load0@example.com" not in response.text
    assert len(rows(client, q="load10000@example.com")) == 1
    assert client.get("/admin").status_code == 200

    with factory() as db, db.begin():
        db.execute(delete(MagicLink).where(MagicLink.email == "load10000@example.com"))
    assert len(rows(client)) == 10000
