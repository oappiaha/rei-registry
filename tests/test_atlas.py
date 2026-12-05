"""Ownership-backed Atlas permission and public minimization."""

import os
import re
import secrets
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.atlas import public_markers
from app.config import Settings
from app.identity import COOKIE, digest, now
from app.main import create_app
from app.models import (
    CheckoutIntent,
    LoginSession,
    Ownership,
    Person,
    Purchase,
    ShopifyReceipt,
    Vessel,
)
from app.privacy import erase
from scripts.seed import seed


def atlas_fixture(db):
    unit = seed(db)
    people, tokens = [], []
    for i in range(2):
        person = Person(
            email=f"atlas-{i}@example.com",
            name=f"Atlas Private {i}",
            city="",
            source="test",
            email_proven_at=now(),
        )
        db.add(person)
        db.flush()
        raw = secrets.token_urlsafe(32)
        db.add(
            LoginSession(
                token_hash=digest(raw), person_id=person.id, expires_at=now() + timedelta(days=1)
            )
        )
        people.append(person)
        tokens.append(raw)
    units = [unit]
    for i in range(2):
        other = Vessel(
            colorway_id=unit.colorway_id,
            chip_id=f"abcdef234{i + 6}",
            edition=8 + i,
            season="Sample season",
            birthplace="New York",
        )
        db.add(other)
        db.flush()
        units.append(other)
    for i, vessel in enumerate(units):
        intent = CheckoutIntent(
            token_hash=digest(str(vessel.id)),
            person_id=people[0 if i < 2 else 1].id,
            vessel_id=vessel.id,
            shop="fixture.myshopify.com",
            variant_id=1,
            currency="USD",
            price_cents=100,
            status="consumed",
            expires_at=now() + timedelta(days=1),
        )
        receipt = ShopifyReceipt(
            shop="fixture.myshopify.com",
            delivery_id=str(vessel.id),
            topic="orders/paid",
            api_version="2026-01",
            body_hash="a" * 64,
            order_id=i + 1,
            status="processed",
            reason="fixture",
            expires_at=now() + timedelta(days=1),
        )
        db.add_all([intent, receipt])
        db.flush()
        purchase = Purchase(
            shop=receipt.shop,
            order_id=i + 1,
            line_id=i + 1,
            intent_id=intent.id,
            vessel_id=vessel.id,
            receipt_id=receipt.id,
            business_hash="b" * 64,
            reconciliation_required=False,
        )
        db.add(purchase)
        db.flush()
        # Third unit is paid but unclaimed: never an Atlas record.
        vessel.state = "claimed" if i < 2 else "sold"
        if i < 2:
            db.add(Ownership(vessel_id=vessel.id, purchase_id=purchase.id, person_id=people[0].id))
    db.flush()
    return people, tokens


@pytest.fixture
def atlas(monkeypatch):
    settings = Settings(database_url=os.environ["TEST_DATABASE_URL"], app_env="test")
    app = create_app(settings)
    conn = app.state.engine.connect()
    tx = conn.begin()

    def factory(*args, **kwargs):
        return Session(bind=conn, join_transaction_mode="create_savepoint")

    monkeypatch.setattr("app.identity.Session", factory)
    monkeypatch.setattr("app.main.Session", factory)
    with factory() as db, db.begin():
        people, tokens = atlas_fixture(db)
        ids = [p.id for p in people]
    with TestClient(app) as client:
        client.cookies.set(COOKIE, tokens[0])
        yield client, factory, ids, tokens, settings
    tx.rollback()
    conn.close()
    app.state.engine.dispose()


def token(client):
    return re.search(r'name="csrf" value="([^"]+)"', client.get("/you").text)[1]


def save(client, **extra):
    return client.post(
        "/you/atlas",
        data={"csrf": token(client), "city": "new-york", "visible": "yes", **extra},
        follow_redirects=False,
    )


def test_default_optin_readback_optout(atlas):
    client, factory, ids, _, _ = atlas
    assert "2 Reis alive" in client.get("/atlas").text
    assert save(client).status_code == 303
    with factory() as db:
        person = db.get(Person, ids[0])
        assert person.atlas_city == "new-york" and person.atlas_visible
        assert person.city == "New York City" and not person.room_emails
        assert len(public_markers(db)) == 4
    page = client.get("/atlas")
    assert "4 Reis alive · 3 cities" in page.text
    assert page.headers["cache-control"] == "no-store"
    # Public request: session header necessarily identifies its own signed-in viewer.
    client.cookies.clear()
    page = client.get("/atlas").text
    assert page.count("data-atlas-marker data-lon") == 4
    for value in ("Atlas Private", "atlas-0@example.com", "abcdef2345", str(ids[0])):
        assert value not in page
    client.cookies.set(COOKIE, atlas[3][0])
    assert save(client, visible="no").status_code == 303
    assert "2 Reis alive" in client.get("/atlas").text


def test_auth_csrf_city_and_wrong_account(atlas):
    client, factory, ids, tokens, _ = atlas
    assert client.post("/you/atlas", data={"city": "new-york", "visible": "yes"}).status_code == 403
    assert save(client, city="X" * 101).status_code == 422
    assert save(client, city="").status_code == 422
    assert save(client, person_id=str(ids[1])).status_code == 403
    client.cookies.set(COOKIE, tokens[1])
    assert save(client).status_code == 303
    assert "2 Reis alive" in client.get("/atlas").text  # Other account owns nothing.
    with factory() as db:
        assert not db.get(Person, ids[0]).atlas_visible
    with factory() as db, db.begin():
        db.get(Person, ids[1]).email_proven_at = None
    assert save(client).status_code == 401
    client.cookies.clear()
    assert client.post("/you/atlas", data={}).status_code == 403


@pytest.mark.parametrize("route", ["/you/atlas", "/you/profile"])
@pytest.mark.parametrize(
    "city",
    ["Unmapped Village", "Mon Village Inconnu", "架空都市テスト", "Uncharted place, nowhere"],
)
def test_any_city_saves_without_stale_map_placement(atlas, route, city):
    client, factory, ids, _, _ = atlas
    assert save(client, city="brooklyn").status_code == 303
    with factory() as db:
        assert len(public_markers(db)) == 4
    response = client.post(
        route,
        data={"csrf": token(client), "city": "  " + city + "  ", "visible": "yes"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with factory() as db:
        person = db.get(Person, ids[0])
        assert person.city == city and person.atlas_city is None and person.atlas_visible
        assert not person.room_emails
        assert len(public_markers(db)) == 2  # No old Brooklyn marker or guessed location.
        assert len(db.scalars(select(Ownership)).all()) == 2
    page = client.get("/you").text
    assert f'value="{city}"' in page and 'list="city-suggestions"' in page
    assert "City saved. Not on the map yet." in page
    assert save(client, city=city, visible="no").status_code == 303
    with factory() as db:
        assert db.get(Person, ids[0]).city == city
        assert not db.get(Person, ids[0]).atlas_visible
    assert "City saved. Not on the map yet." not in client.get("/you").text
    assert save(client, city="BK").status_code == 303
    with factory() as db:
        assert db.get(Person, ids[0]).city == "Brooklyn"
        assert len(public_markers(db)) == 4


@pytest.mark.parametrize("city", ["x" * 101, "Bad\nCity", "Bad\x00City", "Bad\tCity", "   "])
def test_invalid_city_does_not_change_profile_or_map(atlas, city):
    client, factory, ids, _, _ = atlas
    assert save(client, city="paris").status_code == 303
    response = client.post(
        "/you/profile",
        data={"csrf": token(client), "city": city, "visible": "yes", "name": "Changed"},
    )
    assert response.status_code == 422
    with factory() as db:
        person = db.get(Person, ids[0])
        assert person.city == "Paris" and person.atlas_city == "paris"
        assert person.name != "Changed" and person.atlas_visible


def test_city_text_is_escaped_and_can_be_cleared_while_hidden(atlas):
    client, factory, ids, _, _ = atlas
    assert save(client, city='<script>alert("city")</script>').status_code == 303
    html = client.get("/you").text
    assert '<script>alert("city")</script>' not in html
    assert "&lt;script&gt;" in html
    assert save(client, city="", visible="no").status_code == 303
    with factory() as db:
        person = db.get(Person, ids[0])
        assert person.city == "" and person.atlas_city is None and not person.atlas_visible


def test_unknown_city_state_and_real_erasure(atlas):
    client, factory, ids, _, settings = atlas
    save(client)
    with factory() as db, db.begin():
        db.get(Person, ids[0]).atlas_city = "unmapped"
    assert "2 Reis alive" in client.get("/atlas").text
    save(client)
    with factory() as db, db.begin():
        vessel = db.scalar(select(Vessel).where(Vessel.chip_id == "abcdef2345"))
        vessel.state = "rehomed"
    assert "3 Reis alive" in client.get("/atlas").text
    with factory() as db, db.begin():
        result = erase(db, settings, "atlas-0@example.com", "atlas-test", "atlas-erase")
        assert result["status"] == "erased"
    assert "2 Reis alive" in client.get("/atlas").text
    assert client.get("/you", follow_redirects=False).status_code == 303


@pytest.mark.parametrize(
    "key,label",
    [
        ("brooklyn", "Brooklyn"),
        ("manhattan", "Manhattan"),
        ("queens", "Queens"),
        ("bronx", "The Bronx"),
        ("staten-island", "Staten Island"),
    ],
)
def test_borough_choice_and_placeholders(atlas, key, label):
    client, factory, ids, _, _ = atlas
    assert save(client, city=key).status_code == 303
    with factory() as db:
        markers = public_markers(db)
        assert [m["city"] for m in markers[:2]] == ["Los Angeles", "Paris"]
        assert [m["city"] for m in markers[2:]] == [label, label]
        assert db.get(Person, ids[0]).atlas_city == key
    assert "New York / Brooklyn" not in client.get("/you").text


def test_rehearsal_season_hidden_with_real_sibling_visible(atlas):
    client, factory, ids, _, _ = atlas
    assert save(client, city="brooklyn").status_code == 303
    with factory() as db, db.begin():
        unit = db.scalar(select(Vessel).where(Vessel.chip_id == "abcdef2345"))
        unit.season = "Rehearsal"
    page = client.get("/atlas").text
    assert page.count("data-atlas-marker data-lon") == 3
    with factory() as db:
        assert db.get(Person, ids[0]).atlas_visible
        assert len(public_markers(db)) == 3
        assert len(db.scalars(select(Ownership)).all()) == 2


def test_rehearsal_catalog_hidden_even_if_season_changes(atlas):
    client, factory, _, _, _ = atlas
    assert save(client).status_code == 303
    with factory() as db, db.begin():
        unit = db.scalar(select(Vessel).where(Vessel.chip_id == "abcdef2345"))
        unit.colorway.slug = "payment-rehearsal-20261112"
    page = client.get("/atlas").text
    assert page.count("data-atlas-marker data-lon") == 2
    assert 'data-name="Avocado"' in page and 'data-name="Clementine"' in page
