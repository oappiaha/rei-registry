"""Optional city is part of successful ownership, never an extra claim gate."""

import sqlite3
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import func, select, update
from test_identity import csrf
from test_pooled_routes import paid_pool
from test_ui_records import sign_in_other

from app.atlas import public_markers
from app.models import MailJob, OnlineSlot, Ownership, Person, Purchase
from app.pool_claims import assign_paid_card

pytest_plugins = ["test_checkout"]
CHIP = "abcdef2345"
CARD = "/claim-card/" + CHIP


def confirmation(checkout, monkeypatch, route):
    client, _conn, settings, factory = checkout
    snapshot = paid_pool(checkout, monkeypatch)
    with factory() as db, db.begin():
        person = db.scalar(select(Person))
        person.city, person.atlas_city = "Brooklyn", "brooklyn"
        person.atlas_visible = False
        if route != "card":
            purchase = assign_paid_card(db, settings, person, CHIP)
            purchase_id = purchase.id
            order_id = db.get(OnlineSlot, purchase.slot_id).order_id
    if route == "card":
        path, token = CARD, None
    else:
        start = (
            f"/purchases/{purchase_id}/claim" if route == "single" else f"/orders/{order_id}/claim"
        )
        response = client.post(start, data={"csrf": csrf(client, "/you")}, follow_redirects=False)
        assert response.status_code == 303
        location = urlsplit(response.headers["location"])
        path, token = location.path, parse_qs(location.fragment)["token"][0]
    html = client.get(path).text
    assert "City (optional)" in html and "data-city-input" in html
    assert "Any city is welcome." in html and "/static/city-search.js" in html
    data = {"csrf": csrf(client, path)}
    if token:
        data["token"] = token
    return path, data, snapshot


def profile(conn):
    return conn.execute(select(Person.city, Person.atlas_city, Person.atlas_visible)).one()


@pytest.mark.parametrize("route", ["card", "single", "bulk"])
@pytest.mark.parametrize(
    "city,expected",
    [
        ("  未知の街 Étoile  ", ("未知の街 Étoile", None)),
        ("Kumasi, Ghana", ("Kumasi, Ashanti, Ghana", "gn:2298890")),
        ("Springfield", ("Springfield", None)),
        ("", ("Brooklyn", "brooklyn")),
        ("  ", ("Brooklyn", "brooklyn")),
        (None, ("Brooklyn", "brooklyn")),
        ("x" * 101, ("Brooklyn", "brooklyn")),
        ("Bad\nCity", ("Brooklyn", "brooklyn")),
    ],
)
def test_city_commits_with_claim_preserving_optout(checkout, monkeypatch, route, city, expected):
    client, conn, _, _ = checkout
    path, data, _ = confirmation(checkout, monkeypatch, route)
    before_mail = conn.scalar(select(func.count()).select_from(MailJob))
    if city is not None:
        data["city"] = city
    response = client.post(path, data=data, follow_redirects=False)
    assert response.status_code == 303, response.text
    assert profile(conn) == (*expected, False)
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 1
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 1
    assert conn.scalar(select(func.count()).select_from(MailJob)) == before_mail
    assert 'name="city"' in client.get(CARD + "/complete").text
    # Replaying a confirmation cannot silently become a profile edit.
    data["city"] = "Paris"
    replay = client.post(path, data=data, follow_redirects=False)
    assert replay.status_code in (303, 409)
    assert profile(conn) == (*expected, False)


@pytest.mark.parametrize("route", ["card", "single", "bulk"])
@pytest.mark.parametrize("failure", ["refund", "csrf", "wrong_buyer", "unverified"])
def test_failed_claim_never_changes_city(checkout, monkeypatch, route, failure):
    client, conn, _, factory = checkout
    path, data, snapshot = confirmation(checkout, monkeypatch, route)
    owner_id = conn.scalar(select(Person.id))
    data["city"] = "Paris"
    if failure == "refund":
        snapshot["refunds"] = [{"id": "synthetic-refund"}]
    elif failure == "csrf":
        data["csrf"] = "wrong"
    elif failure == "wrong_buyer":
        sign_in_other(factory, client)
    else:
        with factory() as db, db.begin():
            db.execute(update(Person).values(email_proven_at=None))
    response = client.post(path, data=data, follow_redirects=False)
    assert response.status_code in (403, 404, 409), response.text
    assert conn.execute(
        select(Person.city, Person.atlas_city, Person.atlas_visible).where(Person.id == owner_id)
    ).one() == ("Brooklyn", "brooklyn", False)
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 0
    if failure != "csrf":
        assert 'name="city"' not in client.get(path).text or failure == "refund"


@pytest.mark.parametrize("route", ["card", "single", "bulk"])
@pytest.mark.parametrize("failure", ["resolve", "location", "unknown_key"])
def test_mapping_failure_saves_unplaced_text_and_claim(checkout, monkeypatch, route, failure):
    client, conn, _, _ = checkout
    path, data, _ = confirmation(checkout, monkeypatch, route)

    def broken(*args):
        raise sqlite3.OperationalError("synthetic index unavailable")

    if failure == "unknown_key":
        monkeypatch.setattr("app.identity.city_key", lambda value: "gn:999999999999")
    else:
        monkeypatch.setattr(
            "app.identity.city_key" if failure == "resolve" else "app.identity.city_location",
            broken,
        )
    response = client.post(path, data={**data, "city": "Kumasi, Ghana"}, follow_redirects=False)
    assert response.status_code == 303, response.text
    assert profile(conn) == ("Kumasi, Ghana", None, False)
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 1


def test_resolved_claim_city_places_only_visible_owned_record(checkout, monkeypatch):
    client, conn, _, factory = checkout
    path, data, _ = confirmation(checkout, monkeypatch, "card")
    with factory() as db, db.begin():
        db.execute(update(Person).values(atlas_visible=True))
        assert not any(m["city"].startswith("Kumasi") for m in public_markers(db))
    assert (
        client.post(
            path, data={**data, "city": "Kumasi, Ghana"}, follow_redirects=False
        ).status_code
        == 303
    )
    with factory() as db:
        markers = [m for m in public_markers(db) if m["city"].startswith("Kumasi")]
    assert len(markers) == 1
    assert markers[0]["lon"] == pytest.approx(-1.62443)
    assert markers[0]["lat"] == pytest.approx(6.68848)
    assert profile(conn) == ("Kumasi, Ashanti, Ghana", "gn:2298890", True)


def test_city_only_appears_on_eligible_authenticated_card(checkout, monkeypatch):
    client, _, settings, factory = checkout
    settings.shopify_pooled_checkout = True
    assert 'name="city"' not in client.get(CARD).text
    confirmation(checkout, monkeypatch, "card")
    assert 'name="city"' not in client.get("/claim-card").text
    client.cookies.clear()
    assert 'name="city"' not in client.get(CARD).text
    sign_in_other(factory, client)
    assert 'name="city"' not in client.get(CARD).text
