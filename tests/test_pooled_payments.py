"""Signed ordinary orders need independently checked allocation and capture evidence."""

import copy
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from test_checkout import ingest, process
from test_commerce import payload
from test_connected import snapshot

from app.checkout import buyer_hash
from app.models import MailJob, OnlineOrder, OnlineSlot, Purchase, ShopifyReceipt, Vessel
from app.packing import reconcile_slot, validate_online
from app.shopify_admin import AdminUnavailable

pytest_plugins = ["test_checkout"]


def bag(amount, currency="USD"):
    return {"shopMoney": {"amount": amount, "currencyCode": currency}}


def paid_order(
    *, quantity=2, discount="25.00", line_discount="0.00", order_id=10412, email="amara@example.com"
):
    order = payload()
    order.update(id=order_id, email=email)
    order["line_items"][0].update(
        properties=[],
        quantity=quantity,
        price="125.00",
        total_discount=line_discount,
        discount_allocations=[
            {
                "amount": discount,
                "discount_application_index": 0,
                "amount_set": {"shop_money": {"amount": discount, "currency_code": "USD"}},
            }
        ]
        if discount != "0.00"
        else [],
    )
    return order


def paid_snapshot(order):
    from app.checkout import cents

    snap = snapshot(order)
    total_discount = 0
    subtotal = 0
    for node, line in zip(snap["lineItems"]["nodes"], order["line_items"], strict=True):
        allocations = line["discount_allocations"]
        total_discount += sum(cents(a["amount"]) for a in allocations)
        subtotal += cents(line["price"]) * line["quantity"]
        node.update(
            originalUnitPriceSet=bag(line["price"]),
            totalDiscountSet=bag(line["total_discount"]),
            discountAllocations=[{"allocatedAmountSet": bag(a["amount"])} for a in allocations],
        )
    net = f"{(subtotal - total_discount) / 100:.2f}"
    snap.update(
        totalPriceSet=bag(net),
        currentTotalPriceSet=bag(net),
        subtotalPriceSet=bag(net),
        totalDiscountsSet=bag(f"{total_discount / 100:.2f}"),
        totalTaxSet=bag("0.00"),
        totalShippingPriceSet=bag("0.00"),
        taxesIncluded=False,
    )
    snap["transactions"][0]["amountSet"] = bag(net)
    return snap


def counts(conn):
    return {
        model.__tablename__: conn.scalar(select(func.count()).select_from(model))
        for model in [OnlineOrder, OnlineSlot, Purchase, MailJob]
    }


@pytest.mark.parametrize(
    "quantity,discount,line_discount",
    [
        (1, "12.50", "0.00"),
        (2, "25.00", "25.00"),
        (3, "150.00", "0.00"),
        (2, "250.00", "250.00"),
        (2, "0.00", "0.00"),
    ],
)
def test_discounted_quantity_intake_and_replay(
    checkout, monkeypatch, quantity, discount, line_discount
):
    client, conn, settings, factory = checkout
    order = paid_order(quantity=quantity, discount=discount, line_discount=line_discount)
    snap = paid_snapshot(order)
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: copy.deepcopy(snap))
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    assert counts(conn) == {
        "online_orders": 1,
        "online_slots": quantity,
        "purchases": 0,
        "mail_jobs": 1,
    }
    with factory() as db, db.begin():
        assert reconcile_slot(db, settings, db.scalar(select(OnlineSlot))) == "eligible"
    ingest(client, order)
    assert process(checkout)["status"] == "duplicate"
    assert counts(conn)["mail_jobs"] == 1
    assert conn.scalar(select(Vessel.state)) == "unclaimed"


@pytest.mark.parametrize(
    "change",
    [
        "allocation",
        "allocation_currency",
        "line_discount",
        "order_discount",
        "subtotal",
        "total",
        "capture",
        "price",
        "currency",
        "quantity",
        "current_quantity",
        "variant",
        "metadata",
        "buyer",
        "refund",
        "edited",
        "cancelled",
        "unpaid",
        "order_mode",
        "capture_mode",
        "missing_mode",
        "missing_allocations",
        "negative",
        "over_base",
        "webhook_allocation",
        "webhook_currency",
        "missing_money",
        "truncated_lines",
        "truncated_transactions",
        "duplicate_line",
        "void",
        "future_payment",
        "missing_accounting",
    ],
)
def test_bad_signed_or_current_discount_never_assigns(checkout, monkeypatch, change):
    client, conn, settings, factory = checkout
    order = paid_order()
    snap = paid_snapshot(order)
    line = snap["lineItems"]["nodes"][0]
    if change == "allocation":
        line["discountAllocations"][0]["allocatedAmountSet"] = bag("20.00")
    elif change == "allocation_currency":
        line["discountAllocations"][0]["allocatedAmountSet"] = bag("25.00", "EUR")
    elif change == "line_discount":
        line["totalDiscountSet"] = bag("25.00")
    elif change == "order_discount":
        snap["totalDiscountsSet"] = bag("20.00")
    elif change == "subtotal":
        snap["subtotalPriceSet"] = bag("226.00")
    elif change == "total":
        snap["totalPriceSet"] = snap["currentTotalPriceSet"] = bag("226.00")
        snap["transactions"][0]["amountSet"] = bag("226.00")
    elif change == "capture":
        snap["transactions"][0]["amountSet"] = bag("1.00")
    elif change == "price":
        line["originalUnitPriceSet"] = bag("124.00")
    elif change == "currency":
        snap["currencyCode"] = "EUR"
    elif change in {"quantity", "current_quantity"}:
        line["quantity" if change == "quantity" else "currentQuantity"] = 1
    elif change == "variant":
        line["variant"]["id"] = "gid://shopify/ProductVariant/777"
    elif change == "metadata":
        line["customAttributes"] = [{"key": "_chip", "value": "abcdef2345"}]
    elif change == "buyer":
        snap["email"] = "someone@example.com"
    elif change == "refund":
        snap["refunds"] = [{"id": "refund"}]
    elif change == "edited":
        snap["edited"] = True
    elif change == "cancelled":
        snap["cancelledAt"] = "2026-01-01T00:00:00Z"
    elif change == "unpaid":
        snap["displayFinancialStatus"] = "AUTHORIZED"
    elif change == "order_mode":
        snap["test"] = False
    elif change == "capture_mode":
        snap["transactions"][0]["test"] = False
    elif change == "missing_mode":
        del snap["test"]
    elif change == "missing_allocations":
        del line["discountAllocations"]
    elif change in {
        "negative",
        "over_base",
        "webhook_allocation",
        "webhook_currency",
        "missing_money",
    }:
        allocation = order["line_items"][0]["discount_allocations"][0]
        if change == "webhook_currency":
            allocation["amount_set"]["shop_money"]["currency_code"] = "EUR"
        elif change == "missing_money":
            del allocation["amount_set"]
        else:
            allocation["amount"] = {"negative": "-1.00", "over_base": "251.00"}.get(change, "20.00")
    elif change == "truncated_lines":
        snap["lineItems"]["pageInfo"]["hasNextPage"] = True
    elif change == "truncated_transactions":
        snap["transactions"] *= 100
    elif change == "duplicate_line":
        order["line_items"].append(copy.deepcopy(order["line_items"][0]))
    elif change == "void":
        snap["transactions"].append({"kind": "VOID", "status": "PENDING"})
    elif change == "future_payment":
        snap["transactions"][0]["processedAt"] = "2099-01-01T00:00:00Z"
    elif change == "missing_accounting":
        del snap["totalTaxSet"]
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: snap)
    ingest(client, order)
    result = process(checkout)
    if change in {
        "negative",
        "over_base",
        "webhook_allocation",
        "webhook_currency",
        "missing_money",
        "duplicate_line",
    }:
        assert result["status"] == "review"
        assert not any(counts(conn).values())
    else:
        assert result["status"] == "processed"
        assert counts(conn) == {
            "online_orders": 1,
            "online_slots": 2,
            "purchases": 0,
            "mail_jobs": 1,
        }
        with factory() as db, db.begin():
            assert reconcile_slot(db, settings, db.scalar(select(OnlineSlot))) != "eligible"
        from fastapi import HTTPException

        from app.identity import now
        from app.models import PackingCheck, Person
        from app.pool_claims import assign_paid_card

        object.__setattr__(settings, "shopify_pooled_checkout", True)
        with factory() as db, db.begin():
            person = db.get(Person, db.scalar(select(OnlineOrder.person_id)))
            person.email_proven_at = now()
            with pytest.raises(HTTPException) as error:
                assign_paid_card(db, settings, person, "abcdef2345")
            assert error.value.status_code == 409
            assert db.scalar(select(func.count()).select_from(PackingCheck)) == 0
        assert counts(conn)["purchases"] == 0 and counts(conn)["mail_jobs"] == 1
    assert conn.scalar(select(Vessel.state)) == "unclaimed"


def test_admin_outage_cannot_starve_paid_intake(checkout, monkeypatch):
    client, conn, settings, factory = checkout
    order = paid_order()
    calls = []

    def unavailable(*args):
        calls.append(1)
        raise AdminUnavailable("admin_unavailable")

    monkeypatch.setattr("app.packing.fetch_order", unavailable)
    ingest(client, order)
    ingest(client, paid_order(order_id=10413, quantity=1, discount="0.00"))
    assert process(checkout)["status"] == "processed"
    assert process(checkout)["status"] == "processed"
    assert process(checkout) is None
    assert calls == []
    assert counts(conn) == {"online_orders": 2, "online_slots": 3, "purchases": 0, "mail_jobs": 2}
    with factory() as db, db.begin():
        slot = db.scalar(select(OnlineSlot).join(OnlineOrder).where(OnlineOrder.order_id == 10412))
        assert reconcile_slot(db, settings, slot) == "admin_unavailable"
        assert slot.status == "awaiting_packing"
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: paid_snapshot(order))
    with factory() as db, db.begin():
        slot = db.scalar(select(OnlineSlot).join(OnlineOrder).where(OnlineOrder.order_id == 10412))
        assert reconcile_slot(db, settings, slot) == "eligible"
    assert counts(conn)["mail_jobs"] == 2


@pytest.mark.parametrize("tax_included", [True, False])
def test_multiple_lines_allocations_and_tax(checkout, monkeypatch, tax_included):
    client, conn, settings, factory = checkout
    order = paid_order()
    other = copy.deepcopy(order["line_items"][0])
    other.update(id=702, quantity=1)
    order["line_items"].append(other)
    snap = paid_snapshot(order)
    snap.update(
        totalTaxSet=bag("10.00"), totalShippingPriceSet=bag("5.00"), taxesIncluded=tax_included
    )
    total = bag("330.00" if tax_included else "340.00")
    snap["totalPriceSet"] = snap["currentTotalPriceSet"] = total
    snap["transactions"][0]["amountSet"] = total
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: snap)
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    assert counts(conn)["online_slots"] == 3
    with factory() as db, db.begin():
        assert reconcile_slot(db, settings, db.scalar(select(OnlineSlot))) == "eligible"


def test_slot_integrity_and_retention_do_not_skip_admin(checkout, monkeypatch):
    client, _, settings, factory = checkout
    order = paid_order()
    snap = paid_snapshot(order)
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: snap)
    ingest(client, order)
    process(checkout)
    with factory() as db, db.begin():
        online = db.scalar(select(OnlineOrder))
        slots = db.scalars(select(OnlineSlot)).all()
        assert validate_online(settings, snap, online, slots[:1]) == "line_mismatch"
        db.get(ShopifyReceipt, online.receipt_id).payload = None
        assert reconcile_slot(db, settings, slots[0]) == "eligible"
        snap["refunds"] = [{"id": "later"}]
        assert reconcile_slot(db, settings, slots[0]) == "payment_requires_review"


def test_fresh_admin_cannot_change_signed_discount(checkout, monkeypatch):
    client, _, settings, factory = checkout
    order = paid_order()
    snap = paid_snapshot(order)
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: snap)
    ingest(client, order)
    process(checkout)
    snap.update(
        totalPriceSet=bag("200.00"),
        currentTotalPriceSet=bag("200.00"),
        subtotalPriceSet=bag("200.00"),
        totalDiscountsSet=bag("50.00"),
    )
    snap["transactions"][0]["amountSet"] = bag("200.00")
    snap["lineItems"]["nodes"][0]["discountAllocations"][0]["allocatedAmountSet"] = bag("50.00")
    with factory() as db, db.begin():
        assert reconcile_slot(db, settings, db.scalar(select(OnlineSlot))) == "discount_mismatch"


def test_live_quantity_discount_validation(checkout):
    _, _, settings, _ = checkout
    settings.shopify_payment_mode = "live"
    order = paid_order()
    snap = paid_snapshot(order)
    snap["test"] = snap["transactions"][0]["test"] = False
    online = SimpleNamespace(
        order_id=order["id"], currency="USD", buyer_hash=buyer_hash(settings, order["email"])
    )
    slots = [
        SimpleNamespace(line_id=701, quantity=2, slot_index=i, price_cents=12500, variant_id=9001)
        for i in range(2)
    ]
    assert validate_online(settings, snap, online, slots) == "eligible"
