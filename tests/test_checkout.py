import base64
import json
import secrets
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session
from test_commerce import headers, payload
from test_identity import csrf

from app.checkout import process_next
from app.commerce import WEBHOOK_PATH
from app.identity import COOKIE, digest, now
from app.models import (
    CheckoutIntent,
    Colorway,
    LoginSession,
    Person,
    Purchase,
    PurchaseEffect,
    ShopifyReceipt,
    Vessel,
)

pytest_plugins = ["test_commerce"]


@pytest.fixture
def checkout(commerce, monkeypatch):
    client, conn, settings = commerce
    settings.shopify_checkout_enabled = True

    def factory(*args, **kwargs):
        return Session(bind=conn, join_transaction_mode="create_savepoint")

    monkeypatch.setattr("app.identity.Session", factory)
    raw = secrets.token_urlsafe(32)
    with factory() as db, db.begin():
        db.execute(update(Colorway).values(shopify_variant_id=9001, price_cents=12500))
        person = Person(email="amara@example.com", name="Amara", city="Brooklyn", source="test")
        db.add(person)
        db.flush()
        db.add(
            LoginSession(
                token_hash=digest(raw), person_id=person.id, expires_at=now() + timedelta(days=1)
            )
        )
    client.cookies.set(COOKIE, raw)
    return client, conn, settings, factory


def intent(client):
    response = client.post("/checkout/abcdef2345", data={"csrf": csrf(client, "/login")})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    encoded = parse_qs(urlsplit(response.json()["checkout_url"]).query)["properties"][0]
    props = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    order = payload()
    order["line_items"][0].update(price="125.00", total_discount="0.00", discount_allocations=[])
    order["line_items"][0]["properties"] = [{"name": k, "value": v} for k, v in props.items()]
    return order


def ingest(client, order):
    raw = json.dumps(order).encode()
    assert client.post(WEBHOOK_PATH, content=raw, headers=headers(raw)).status_code == 200


def process(fixture):
    _, _, settings, factory = fixture
    with factory() as db, db.begin():
        return process_next(db, settings)


def test_sale_and_business_replay(checkout):
    client, conn, _, _ = checkout
    order = intent(client)
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    assert conn.scalar(select(Vessel.state)) == "sold"
    assert conn.scalar(select(CheckoutIntent.status)) == "consumed"
    assert conn.scalar(select(Purchase.reconciliation_required)) is True
    order["line_items"][0]["properties"].reverse()
    ingest(client, order)
    assert process(checkout)["status"] == "duplicate"
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 1
    assert conn.scalar(select(func.count()).select_from(PurchaseEffect)) == 1
    order["line_items"][0]["id"] += 1
    ingest(client, order)
    assert process(checkout)["reason"] == "order_content_conflict"


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("email", "other@example.com", "buyer_mismatch"),
        ("currency", "EUR", "variant_or_currency_mismatch"),
        ("test", False, "live_order_requires_reconciliation"),
        ("financial_status", "pending", "payment_requires_review"),
        ("cancelled_at", "2026-09-26T00:00:00Z", "payment_requires_review"),
        ("refunds", [{"id": 1}], "payment_requires_review"),
    ],
)
def test_order_rejections(checkout, field, value, reason):
    client, conn, _, _ = checkout
    order = intent(client)
    order[field] = value
    ingest(client, order)
    process(checkout)
    assert conn.scalar(select(ShopifyReceipt.reason)) == reason
    assert conn.scalar(select(Vessel.state)) == "unclaimed"
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("variant_id", 9002, "variant_or_currency_mismatch"),
        ("price", "124.99", "price_or_discount_mismatch"),
        ("price", None, "price_or_discount_mismatch"),
        ("price", "NaN", "price_or_discount_mismatch"),
        ("total_discount", "1.00", "price_or_discount_mismatch"),
        ("discount_allocations", [{"amount": "1.00"}], "price_or_discount_mismatch"),
        ("quantity", 2, "unsupported_line_quantity"),
        ("properties", [{"name": "_chip", "value": "abcdef2345"}], "missing_or_ambiguous_metadata"),
    ],
)
def test_line_rejections(checkout, field, value, reason):
    client, conn, _, _ = checkout
    order = intent(client)
    order["line_items"][0][field] = value
    ingest(client, order)
    process(checkout)
    assert conn.scalar(select(ShopifyReceipt.reason)) == reason
    assert conn.scalar(select(Vessel.state)) == "unclaimed"


def test_late_receipt_review_but_delayed_worker_allowed(checkout):
    client, _conn, _, factory = checkout
    order = intent(client)
    with factory() as db, db.begin():
        db.execute(update(CheckoutIntent).values(expires_at=now() - timedelta(seconds=1)))
    ingest(client, order)
    assert process(checkout)["reason"] == "payment_time_requires_reconciliation"
    with factory() as db, db.begin():
        # A distinct timely receipt, later processed after expiration.
        db.execute(
            update(ShopifyReceipt).values(created_at=now() - timedelta(minutes=1), status="pending")
        )
        db.execute(update(CheckoutIntent).values(created_at=now() - timedelta(minutes=10)))
    assert process(checkout)["status"] == "processed"


def test_checkout_auth_mapping_and_proof(checkout):
    client, conn, _, factory = checkout
    assert client.post("/checkout/abcdef2345", data={"csrf": "bad"}).status_code == 403
    token = csrf(client, "/login")
    assert (
        client.post(
            "/checkout/abcdef2345", data={"csrf": token}, headers={"origin": "https://evil.invalid"}
        ).status_code
        == 403
    )
    with factory() as db, db.begin():
        db.execute(update(Colorway).values(shopify_variant_id=None))
    assert client.post("/checkout/abcdef2345", data={"csrf": token}).status_code == 409
    client.cookies.delete(COOKIE)
    assert client.post("/checkout/abcdef2345", data={"csrf": token}).status_code == 401
    assert conn.scalar(select(func.count()).select_from(CheckoutIntent)) == 0


def test_two_intents_and_consumed_intent_conflict(checkout):
    client, conn, _, factory = checkout
    first = intent(client)
    # Historical competing intents remain processable after the issuance guard ships.
    import copy

    second = copy.deepcopy(first)
    raw = secrets.token_urlsafe(32)
    second["line_items"][0]["properties"][1]["value"] = raw
    with factory() as db, db.begin():
        existing = db.scalar(select(CheckoutIntent))
        db.add(
            CheckoutIntent(
                **{
                    name: getattr(existing, name)
                    for name in (
                        "person_id",
                        "buyer_hash",
                        "vessel_id",
                        "shop",
                        "variant_id",
                        "currency",
                        "price_cents",
                        "created_at",
                        "expires_at",
                    )
                },
                token_hash=digest(raw),
            )
        )
    second["id"] += 1
    ingest(client, first)
    ingest(client, second)
    assert process(checkout)["status"] == "processed"
    assert process(checkout)["reason"] == "unit_already_sold"
    first["id"] += 2
    ingest(client, first)
    assert process(checkout)["reason"] == "intent_already_consumed"
    assert conn.scalar(select(func.count()).select_from(PurchaseEffect)) == 1


@pytest.mark.parametrize("state", ["sold", "claimed", "rehomed"])
def test_preserve_unit_states(checkout, state):
    client, conn, _, factory = checkout
    order = intent(client)
    with factory() as db, db.begin():
        db.execute(update(Vessel).values(state=state))
    ingest(client, order)
    assert process(checkout)["reason"] == "unit_already_sold"
    assert conn.scalar(select(Vessel.state)) == state


@pytest.mark.parametrize("kind", ["token", "chip", "duplicate"])
def test_metadata_cannot_reassign_unit(checkout, kind):
    client, conn, _, _ = checkout
    order = intent(client)
    props = order["line_items"][0]["properties"]
    if kind == "token":
        props[1]["value"] = secrets.token_urlsafe(32)
    elif kind == "chip":
        props[0]["value"] = "zzzzzzzzzz"
    else:
        props.append(props[0])
    ingest(client, order)
    process(checkout)
    assert conn.scalar(select(ShopifyReceipt.status)) == "review"
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    assert conn.scalar(select(Vessel.state)) == "unclaimed"


def test_sale_effect_failure_rolls_back_everything(checkout, monkeypatch):
    client, conn, settings, factory = checkout
    order = intent(client)
    ingest(client, order)
    original = Session.add

    def fail_effect(self, instance, **kwargs):
        if isinstance(instance, PurchaseEffect):
            raise RuntimeError("synthetic crash before commit")  # noqa: TRY004
        return original(self, instance, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Session, "add", fail_effect)
        with pytest.raises(RuntimeError), factory() as db, db.begin():
            process_next(db, settings)
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    assert conn.scalar(select(Vessel.state)) == "unclaimed"
    assert conn.scalar(select(CheckoutIntent.status)) == "open"
    assert conn.scalar(select(ShopifyReceipt.status)) == "pending"
    assert process(checkout)["status"] == "processed"


def test_issuance_limit_and_disabled_gate(checkout):
    client, conn, settings, _ = checkout
    settings.shopify_checkout_enabled = False
    assert (
        client.post("/checkout/abcdef2345", data={"csrf": csrf(client, "/login")}).status_code
        == 503
    )
    settings.shopify_checkout_enabled = True
    intent(client)
    assert (
        client.post("/checkout/abcdef2345", data={"csrf": csrf(client, "/login")}).status_code
        == 409
    )
    assert conn.scalar(select(func.count()).select_from(CheckoutIntent)) == 1
