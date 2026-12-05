"""Discount evidence must survive signed intake and independently match Admin capture."""

import copy

import pytest
from sqlalchemy import func, select
from test_checkout import ingest, intent, process
from test_ownership import order_snapshot

from app.models import Purchase, PurchaseEffect, Vessel
from app.ownership import reconcile
from app.shopify_admin import AdminUnavailable

pytest_plugins = ["test_checkout"]


def bag(amount, currency="USD"):
    return {"shopMoney": {"amount": amount, "currencyCode": currency}}


def discounted(order, *, line_discount="0.00"):
    line = order["line_items"][0]
    line["total_discount"] = line_discount
    line["discount_allocations"] = [
        {
            "amount": "12.50",
            "discount_application_index": 0,
            "amount_set": {"shop_money": {"amount": "12.50", "currency_code": "USD"}},
        }
    ]
    snap = order_snapshot(order)
    snap.update(
        totalPriceSet=bag("112.50"),
        currentTotalPriceSet=bag("112.50"),
        totalDiscountsSet=bag("12.50"),
        subtotalPriceSet=bag("112.50"),
        totalTaxSet=bag("0.00"),
        totalShippingPriceSet=bag("0.00"),
        taxesIncluded=False,
    )
    snap["lineItems"]["nodes"][0].update(
        totalDiscountSet=bag(line_discount),
        discountAllocations=[{"allocatedAmountSet": bag("12.50")}],
    )
    snap["transactions"][0]["amountSet"] = bag("112.50")
    return snap


@pytest.mark.parametrize("line_discount", ["0.00", "12.50"])
def test_discount_capture_reconciles_once(checkout, monkeypatch, line_discount):
    client, conn, settings, factory = checkout
    order = intent(client)
    snap = discounted(order, line_discount=line_discount)
    monkeypatch.setattr("app.shopify_admin.fetch_order", lambda *args: copy.deepcopy(snap))
    monkeypatch.setattr("app.ownership.fetch_order", lambda *args: copy.deepcopy(snap))
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    with factory() as db, db.begin():
        purchase = db.scalar(select(Purchase))
        assert reconcile(db, settings, purchase) == "eligible"
        assert purchase.reconciliation_required is False
    ingest(client, order)
    assert process(checkout)["status"] == "duplicate"
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 1
    assert conn.scalar(select(func.count()).select_from(PurchaseEffect)) == 1
    assert conn.scalar(select(Vessel.state)) == "sold"


@pytest.mark.parametrize(
    "change",
    [
        "base",
        "currency",
        "allocation",
        "line_discount",
        "order_discount",
        "subtotal",
        "total",
        "capture",
        "allocation_currency",
        "webhook_allocation",
        "webhook_currency",
        "missing_allocations",
        "unavailable",
        "payment_mode",
        "quantity",
        "chip",
        "intent",
        "negative",
        "over_base",
        "missing_money",
    ],
)
def test_discount_mismatch_never_consumes(checkout, monkeypatch, change):
    client, conn, _, _ = checkout
    order = intent(client)
    snap = discounted(order)
    line = snap["lineItems"]["nodes"][0]
    if change == "base":
        line["originalUnitPriceSet"] = bag("112.50")
    elif change == "currency":
        snap["currencyCode"] = "EUR"
    elif change == "allocation":
        line["discountAllocations"][0]["allocatedAmountSet"] = bag("10.00")
    elif change == "line_discount":
        line["totalDiscountSet"] = bag("12.50")
    elif change == "order_discount":
        snap["totalDiscountsSet"] = bag("10.00")
    elif change == "subtotal":
        snap["subtotalPriceSet"] = bag("113.50")
    elif change == "total":
        snap["totalPriceSet"] = snap["currentTotalPriceSet"] = bag("113.50")
        snap["transactions"][0]["amountSet"] = bag("113.50")
    elif change == "capture":
        snap["transactions"][0]["amountSet"] = bag("1.00")
    elif change == "allocation_currency":
        line["discountAllocations"][0]["allocatedAmountSet"] = bag("12.50", "EUR")
    elif change in {
        "webhook_allocation",
        "webhook_currency",
        "negative",
        "over_base",
        "missing_money",
    }:
        allocation = order["line_items"][0]["discount_allocations"][0]
        if change == "webhook_currency":
            allocation["amount_set"]["shop_money"]["currency_code"] = "EUR"
        elif change == "missing_money":
            del allocation["amount_set"]
        else:
            allocation["amount"] = {"negative": "-1.00", "over_base": "126.00"}.get(change, "10.00")
    elif change == "missing_allocations":
        del line["discountAllocations"]
    elif change == "payment_mode":
        snap["transactions"][0]["test"] = False
    elif change == "quantity":
        line["quantity"] = 2
    elif change in {"chip", "intent"}:
        line["customAttributes"][0 if change == "chip" else 1]["value"] = "forged"

    def fetch(*args):
        if change == "unavailable":
            raise AdminUnavailable("admin_unavailable")
        return snap

    monkeypatch.setattr("app.shopify_admin.fetch_order", fetch)
    ingest(client, order)
    assert process(checkout)["status"] == "review"
    assert conn.scalar(select(Vessel.state)) == "unclaimed"
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0


@pytest.mark.parametrize("tax_included", [True, False])
def test_discount_tax_shipping(checkout, monkeypatch, tax_included):
    client, _, _, _ = checkout
    order = intent(client)
    snap = discounted(order)
    snap.update(
        totalTaxSet=bag("10.00"), totalShippingPriceSet=bag("5.00"), taxesIncluded=tax_included
    )
    total = bag("117.50" if tax_included else "127.50")
    snap["totalPriceSet"] = snap["currentTotalPriceSet"] = total
    snap["transactions"][0]["amountSet"] = total
    monkeypatch.setattr("app.shopify_admin.fetch_order", lambda *args: snap)
    ingest(client, order)
    assert process(checkout)["status"] == "processed"


def test_live_discount_capture_and_claim(checkout, monkeypatch):
    from sqlalchemy import update
    from test_ownership import claim, proof

    from app.identity import now
    from app.models import Person

    client, conn, settings, factory = checkout
    settings.shopify_payment_mode = "live"
    order = intent(client)
    order["test"] = False
    snap = discounted(order)
    snap["test"] = snap["transactions"][0]["test"] = False
    monkeypatch.setattr("app.shopify_admin.fetch_order", lambda *args: copy.deepcopy(snap))
    monkeypatch.setattr("app.ownership.fetch_order", lambda *args: copy.deepcopy(snap))
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    with factory() as db, db.begin():
        db.execute(update(Person).values(email_proven_at=now()))
    purchase = conn.scalar(select(Purchase.id))
    token = proof(client, purchase)
    assert claim(client, purchase, token).status_code == 303
    assert claim(client, purchase, token).status_code == 409
    assert conn.scalar(select(Vessel.state)) == "claimed"


def test_legacy_discount_receipt_requires_new_evidence(checkout):
    import json

    from app.commerce import receipt_cipher
    from app.models import ShopifyReceipt

    client, conn, settings, factory = checkout
    order = intent(client)
    discounted(order)
    ingest(client, order)
    with factory() as db, db.begin():
        receipt = db.scalar(select(ShopifyReceipt))
        cipher = receipt_cipher(settings)
        stored = json.loads(cipher.decrypt(receipt.payload.encode()))
        del stored["line_items"][0]["allocated_discounts"]
        receipt.payload = cipher.encrypt(json.dumps(stored).encode()).decode()
    assert process(checkout)["reason"] == "price_or_discount_mismatch"
    assert conn.scalar(select(Vessel.state)) == "unclaimed"


def test_allocation_minimization_keeps_only_money():
    from test_commerce import payload

    from app.commerce import PaidOrder, minimized

    order = payload()
    discounted(order)
    allocation = order["line_items"][0]["discount_allocations"][0]
    allocation["code"] = "private-code"
    allocation["amount_set"]["shop_money"]["note"] = "private-note"
    stored = minimized(PaidOrder.model_validate(order))["line_items"][0]["allocated_discounts"]
    assert stored == [
        {"amount": "12.50", "shop_money": {"amount": "12.50", "currency_code": "USD"}}
    ]
