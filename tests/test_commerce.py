import base64
import hmac
import json
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.commerce import WEBHOOK_LIMIT, WEBHOOK_PATH, receipt_cipher
from app.config import Settings
from app.main import create_app
from app.models import ShopifyReceipt, Vessel
from scripts.seed import seed

SECRET = "synthetic-local-signing-secret-only"
SHOP = "rei-fixture.myshopify.com"


def payload():
    return {
        "id": 10412,
        "email": "Amara@example.com",
        "financial_status": "paid",
        "currency": "USD",
        "cancelled_at": None,
        "test": True,
        "refunds": [],
        "shipping_address": {"address1": "must not persist"},
        "note": "ignored" * 2000,
        "line_items": [
            {
                "id": 701,
                "variant_id": 9001,
                "quantity": 1,
                "properties": [
                    {"name": "_chip", "value": "abcdef2345"},
                    {"name": "_rei_intent", "value": "synthetic-unverified-intent"},
                    {"name": "personalization", "value": "must not persist"},
                ],
            }
        ],
    }


def headers(raw, delivery=None, **overrides):
    return {
        "content-type": "application/json",
        "x-shopify-hmac-sha256": base64.b64encode(
            hmac.digest(SECRET.encode(), raw, "sha256")
        ).decode(),
        "x-shopify-shop-domain": SHOP,
        "x-shopify-topic": "orders/paid",
        "x-shopify-api-version": "2026-07",
        "x-shopify-webhook-id": delivery or str(uuid4()),
        **overrides,
    }


@pytest.fixture
def commerce(monkeypatch):
    settings = Settings(
        database_url=os.environ["TEST_DATABASE_URL"],
        app_env="test",
        shopify_shop_domain=SHOP,
        shopify_webhook_secret=SECRET,
    )
    app = create_app(settings)
    conn = app.state.engine.connect()
    tx = conn.begin()

    def factory(*args, **kwargs):
        return Session(bind=conn, join_transaction_mode="create_savepoint")

    monkeypatch.setattr("app.commerce.Session", factory)
    with factory() as db, db.begin():
        seed(db)
    with TestClient(app) as client:
        yield client, conn, settings
    tx.rollback()
    conn.close()
    app.state.engine.dispose()


def test_receipt_is_encrypted_minimized_and_idempotent(commerce):
    client, conn, settings = commerce
    raw = json.dumps(payload()).encode()
    assert len(raw) > 8192
    hdr = headers(raw)
    for _ in range(2):
        r = client.post(WEBHOOK_PATH, content=raw, headers=hdr)
        assert r.status_code == 200 and r.json() == {"status": "received"}
    assert conn.scalar(select(func.count()).select_from(ShopifyReceipt)) == 1
    stored = conn.execute(select(ShopifyReceipt.payload, ShopifyReceipt.status)).one()
    assert "Amara" not in stored.payload and stored.status == "pending"
    decoded = receipt_cipher(settings).decrypt(stored.payload.encode()).decode()
    assert "must not persist" not in decoded and "ignored" not in decoded
    assert json.loads(decoded)["email"] == "amara@example.com"
    assert conn.scalar(select(Vessel.state)) == "unclaimed"
    changed = json.dumps({**payload(), "id": 10413}).encode()
    r = client.post(
        WEBHOOK_PATH, content=changed, headers=headers(changed, hdr["x-shopify-webhook-id"])
    )
    assert r.status_code == 409
    # New delivery for same order remains visible, not business-deduplicated yet.
    assert client.post(WEBHOOK_PATH, content=raw, headers=headers(raw)).status_code == 200
    assert conn.scalar(select(func.count()).select_from(ShopifyReceipt)) == 2


@pytest.mark.parametrize(
    "change,code",
    [
        ({"x-shopify-hmac-sha256": "bad"}, 401),
        ({"x-shopify-shop-domain": "other.myshopify.com"}, 400),
        ({"x-shopify-topic": "orders/create"}, 400),
        ({"x-shopify-api-version": "2025-01"}, 400),
        ({"x-shopify-webhook-id": "bad"}, 400),
        ({"x-shopify-event-id": "bad"}, 400),
        ({"content-type": "text/plain"}, 415),
    ],
)
def test_bad_headers_have_no_effect(commerce, change, code):
    client, conn, _ = commerce
    raw = json.dumps(payload()).encode()
    assert (
        client.post(WEBHOOK_PATH, content=raw, headers=headers(raw, **change)).status_code == code
    )
    assert conn.scalar(select(func.count()).select_from(ShopifyReceipt)) == 0


@pytest.mark.parametrize("raw", [b"{", b"[]", b"null", b'{"id":1,"id":2}', b"\xff"])
def test_invalid_json_is_rejected(commerce, raw):
    client, conn, _ = commerce
    assert client.post(WEBHOOK_PATH, content=raw, headers=headers(raw)).status_code == 400
    assert conn.scalar(select(func.count()).select_from(ShopifyReceipt)) == 0


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"financial_status": "pending"}, "payment_requires_review"),
        ({"financial_status": "refunded"}, "payment_requires_review"),
        ({"cancelled_at": "2026-09-26T00:00:00Z"}, "payment_requires_review"),
        ({"refunds": [{"id": 9}]}, "payment_requires_review"),
        ({"email": None}, "missing_buyer_email"),
    ],
)
def test_unsafe_payment_is_retained_for_review(commerce, change, reason):
    client, conn, _ = commerce
    raw = json.dumps({**payload(), **change}).encode()
    assert client.post(WEBHOOK_PATH, content=raw, headers=headers(raw)).status_code == 200
    row = conn.execute(select(ShopifyReceipt.status, ShopifyReceipt.reason)).one()
    assert row == ("review", reason)
    assert conn.scalar(select(Vessel.state)) == "unclaimed"


def test_limits_and_exact_byte_signature(commerce):
    client, conn, _ = commerce
    raw = json.dumps(payload()).encode()
    assert client.post(WEBHOOK_PATH, content=raw + b" ", headers=headers(raw)).status_code == 401
    large = b"x" * (WEBHOOK_LIMIT + 1)
    assert client.post(WEBHOOK_PATH, content=large, headers=headers(large)).status_code == 413
    assert client.post("/invite", content=b"x" * 8193).status_code == 413
    assert conn.scalar(select(func.count()).select_from(ShopifyReceipt)) == 0


def test_configuration_is_explicit():
    with pytest.raises(ValueError):
        Settings(shopify_shop_domain=SHOP, shopify_webhook_secret=None)
    with pytest.raises(ValueError):
        Settings(shopify_shop_domain="https://other.invalid", shopify_webhook_secret=SECRET)
    app = create_app(Settings(shopify_shop_domain=None, shopify_webhook_secret=None))
    with TestClient(app) as client:
        assert client.post(WEBHOOK_PATH, content=b"{}").status_code == 503


@pytest.mark.parametrize("quantity", [1, 2])
def test_ordinary_order_lines_await_consumer_validation(commerce, quantity):
    client, conn, _ = commerce
    order = payload()
    order["line_items"] = [{"id": 701, "variant_id": 9001, "quantity": quantity}]
    raw = json.dumps(order).encode()
    assert client.post(WEBHOOK_PATH, content=raw, headers=headers(raw)).status_code == 200
    assert conn.execute(select(ShopifyReceipt.status, ShopifyReceipt.reason)).one() == (
        "pending",
        "awaiting_online_validation",
    )
    assert conn.scalar(select(Vessel.state)) == "unclaimed"
