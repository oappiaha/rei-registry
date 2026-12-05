import pytest
from sqlalchemy import select
from test_identity import confirm, csrf, last_token, request_invite

from app.atlas import city_key, initialize_sharing, public_markers
from app.identity import now
from app.models import Person
from app.packing import paid_buyer

pytest_plugins = ["test_identity"]


@pytest.mark.parametrize(
    "value,expected",
    [
        ("Brooklyn", "brooklyn"),
        ("Brooklyn NY", "brooklyn"),
        ("Brooklyn, NY", "brooklyn"),
        ("BK", "brooklyn"),
        (" queens NY ", "queens"),
        ("NYC", "new-york"),
        ("New York City", "new-york"),
        ("Paris", "paris"),
        ("São Paulo", "sao-paulo"),
        ("", None),
        (None, None),
        ("NY", None),
        ("Jamaica", None),
        ("352 Troutman St, Brooklyn, NY 11237", None),
        ("Brooklyn Baby", None),
    ],
)
def test_exact_city_mapping(value, expected):
    assert city_key(value) == expected


def test_invitation_default_does_not_change_marketing_or_profile(identity):
    client, conn, settings, _, factory = identity
    assert request_invite(client, city="Brooklyn NY", room_emails="no").status_code == 200
    assert confirm(client, last_token(conn, settings)).status_code == 303
    with factory() as db:
        p = db.scalar(select(Person))
        assert p.atlas_visible and p.atlas_city == "brooklyn"
        assert p.city == "Brooklyn NY" and not p.room_emails
        assert len(public_markers(db)) == 2  # default does not fabricate ownership
    assert 'name="visible" value="yes" checked' in client.get("/you").text
    assert (
        client.post(
            "/you/atlas", data={"csrf": csrf(client, "/you"), "city": "brooklyn"}
        ).status_code
        == 200
    )
    client.cookies.clear()
    assert request_invite(client, city="Queens").status_code == 200
    assert confirm(client, last_token(conn, settings)).status_code == 303
    with factory() as db:
        p = db.scalar(select(Person))
        assert not p.atlas_visible and p.atlas_city == "brooklyn"


def test_signup_enabled_but_unlocated(identity):
    client, conn, settings, _, factory = identity
    assert (
        client.post(
            "/join",
            data={"csrf": csrf(client, "/join"), "name": "New buyer", "email": "new@example.com"},
        ).status_code
        == 200
    )
    assert confirm(client, last_token(conn, settings)).status_code == 303
    with factory() as db:
        p = db.scalar(select(Person))
        assert p.atlas_visible and p.atlas_city is None
        assert len(public_markers(db)) == 2
    page = client.get("/you").text
    assert 'name="visible" value="yes" checked' in page
    assert "choose a city" in page


def test_guest_paid_buyer_default_and_repeat_optout_preserved(identity):
    client, conn, settings, _, factory = identity
    with factory() as db, db.begin():
        p = paid_buyer(db, settings, "new@example.com", received_at=now())
        pid = p.id
        assert p.atlas_visible and p.atlas_city is None
        assert p.email_proven_at is None and not p.room_emails
        p.atlas_visible = False
    with factory() as db, db.begin():
        p = paid_buyer(db, settings, "new@example.com", received_at=now())
        assert p.id == pid and not p.atlas_visible
    assert confirm(client, last_token(conn, settings)).status_code == 303
    with factory() as db:
        assert not db.get(Person, pid).atlas_visible


def test_unknown_profile_city_not_published():
    p = Person(city="Somewhere", atlas_city=None)
    initialize_sharing(p)
    assert p.atlas_visible and p.atlas_city is None


def test_guest_can_complete_profile_without_changing_identity(identity):
    client, conn, settings, _, factory = identity
    with factory() as db, db.begin():
        p = paid_buyer(db, settings, "guest@example.com", received_at=now())
        pid = p.id
    assert confirm(client, last_token(conn, settings)).status_code == 303
    r = client.post(
        "/you/profile",
        data={"csrf": csrf(client, "/you"), "name": "Ama", "city": "queens", "visible": "yes"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    with factory() as db:
        p = db.get(Person, pid)
        assert p.name == "Ama" and p.city == "Queens" and p.atlas_city == "queens"
        assert p.atlas_visible and p.email == "guest@example.com" and not p.room_emails
    assert "Ama" in client.get("/you").text
    assert (
        client.post(
            "/you/profile", data={"csrf": csrf(client, "/you"), "name": "Ama", "city": "queens"}
        ).status_code
        == 200
    )
    with factory() as db:
        assert not db.get(Person, pid).atlas_visible


@pytest.mark.parametrize(
    "extra",
    [
        {"person_id": "elsewhere"},
        {"email": "another@example.com"},
        {"name": "X" * 101},
        {"name": "Bad\nName"},
    ],
)
def test_profile_cannot_rebind_account_or_accept_invalid_name(identity, extra):
    client, conn, settings, _, factory = identity
    request_invite(client)
    confirm(client, last_token(conn, settings))
    r = client.post(
        "/you/profile",
        data={"csrf": csrf(client, "/you"), "name": "Ama", "city": "queens", **extra},
    )
    assert r.status_code in (403, 422)
    with factory() as db:
        p = db.scalar(select(Person))
        assert p.name == "Amara" and p.city == "Brooklyn"
