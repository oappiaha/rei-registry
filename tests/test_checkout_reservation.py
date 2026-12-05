from datetime import timedelta

import pytest
from sqlalchemy import func, select, update
from test_checkout import ingest, intent, process
from test_identity import csrf

from app.checkout import process_receipt
from app.identity import COOKIE, now
from app.models import CheckoutIntent, Purchase, ShopifyReceipt

pytest_plugins = ["test_checkout"]


def count(conn):
    return conn.scalar(select(func.count()).select_from(CheckoutIntent))


def test_same_buyer_keeps_hash_and_expiry_without_new_token(checkout):
    client, conn, _, _ = checkout
    intent(client)
    before = conn.execute(select(CheckoutIntent.token_hash, CheckoutIntent.expires_at)).one()
    response = client.post("/checkout/abcdef2345", data={"csrf": csrf(client, "/login")})
    assert response.status_code == 409
    assert "Return to your existing Shopify checkout" in response.json()["detail"]
    assert before.expires_at.isoformat() in response.json()["detail"]
    assert (
        conn.execute(select(CheckoutIntent.token_hash, CheckoutIntent.expires_at)).one() == before
    )
    assert count(conn) == 1


@pytest.mark.parametrize("first_guest", [False, True])
def test_guest_and_authenticated_reservations_cannot_be_bypassed(checkout, first_guest):
    client, conn, _, _ = checkout
    token = csrf(client, "/login")
    first = "guest-checkout" if first_guest else "checkout"
    assert client.post(f"/{first}/abcdef2345", data={"csrf": token}).status_code == 200
    for route in ("checkout", "guest-checkout", "buy"):
        response = client.post(f"/{route}/abcdef2345", data={"csrf": token})
        assert response.status_code == 409
    client.cookies.delete(COOKIE)
    assert client.post("/guest-checkout/abcdef2345", data={"csrf": token}).status_code == 409
    assert count(conn) == 1


def test_expired_abandoned_intent_allows_fresh_issuance(checkout):
    client, conn, _, factory = checkout
    intent(client)
    with factory() as db, db.begin():
        db.execute(update(CheckoutIntent).values(expires_at=now() - timedelta(seconds=1)))
    intent(client)
    assert count(conn) == 2
    assert (
        conn.scalar(
            select(func.count())
            .select_from(CheckoutIntent)
            .where(CheckoutIntent.expires_at > now())
        )
        == 1
    )


def test_late_receipt_review_and_verified_old_payment_can_win_after_reissue(checkout):
    client, conn, settings, factory = checkout
    old_order = intent(client)
    created = conn.scalar(select(CheckoutIntent.created_at))
    with factory() as db, db.begin():
        db.execute(update(CheckoutIntent).values(expires_at=now() - timedelta(microseconds=1)))
    new_order = intent(client)
    new_order["id"] += 1
    ingest(client, old_order)
    assert process(checkout)["reason"] == "payment_time_requires_reconciliation"
    # Simulate ONLY the trusted caller's already-verified timestamp argument. No Admin
    # provider proof claimed here. Old on-time payment still wins if unit remains unsold.
    with factory() as db, db.begin():
        receipt = db.scalar(select(ShopifyReceipt).with_for_update())
        receipt.status = "pending"
        process_receipt(db, settings, receipt, verified_paid_at=created)
        assert receipt.status == "processed"
    ingest(client, new_order)
    assert process(checkout)["reason"] == "unit_already_sold"
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 1
