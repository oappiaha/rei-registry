import base64
import copy
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, update
from test_checkout import ingest, process
from test_identity import csrf
from test_ownership import order_snapshot

from app.identity import now
from app.mailer import cipher
from app.models import (
    CheckoutIntent,
    MailJob,
    OnlineOrder,
    OnlineSlot,
    Ownership,
    PackingAudit,
    PackingCheck,
    Person,
    Purchase,
    Vessel,
)
from app.packing import pack

pytest_plugins = ["test_checkout"]


def guest(client):
    client.cookies.clear()
    r = client.post(
        "/guest-checkout/abcdef2345",
        data={"email": "typed@example.com", "csrf": csrf(client, "/buy/abcdef2345")},
    )
    assert r.status_code == 200
    encoded = parse_qs(urlsplit(r.json()["checkout_url"]).query)["properties"][0]
    props = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    from test_commerce import payload

    order = payload()
    order["email"] = "guest@example.com"
    order["line_items"][0].update(
        price="125.00",
        total_discount="0.00",
        discount_allocations=[],
        properties=[{"name": k, "value": v} for k, v in props.items()],
    )
    return order


def online(client, quantity=2):
    order = guest(client)
    order["line_items"][0]["properties"] = []
    order["line_items"][0]["quantity"] = quantity
    second = copy.deepcopy(order["line_items"][0])
    second.update(id=702, variant_id=777, quantity=1)
    order["line_items"].append(second)
    return order


def snapshot(order):
    snap = order_snapshot(order)

    def bag(v):
        return {"shopMoney": {"amount": v, "currencyCode": "USD"}}

    nodes = []
    for line in order["line_items"]:
        node = copy.deepcopy(snap["lineItems"]["nodes"][0])
        node.update(
            id=f"gid://shopify/LineItem/{line['id']}",
            quantity=line["quantity"],
            currentQuantity=line["quantity"],
            variant={"id": f"gid://shopify/ProductVariant/{line['variant_id']}"},
            customAttributes=[{"key": p["name"], "value": p["value"]} for p in line["properties"]],
        )
        nodes.append(node)
    snap["lineItems"]["nodes"] = nodes
    total = f"{125 * sum(l['quantity'] for l in order['line_items'])}.00"
    snap["totalPriceSet"] = snap["currentTotalPriceSet"] = bag(total)
    snap["transactions"][0]["amountSet"] = bag(total)
    return snap


def login_mail(client, conn, settings, index=-1):
    encrypted = conn.execute(select(MailJob.payload).order_by(MailJob.created_at)).all()[index][0]
    text = json.loads(cipher(settings).decrypt(encrypted.encode()))["text"]
    token = parse_qs(urlsplit(text.split("\n\n")[1]).fragment)["token"][0]
    assert client.get("/session#token=" + token).status_code == 200
    assert (
        client.post(
            "/session",
            data={"csrf": csrf(client, "/session"), "token": token},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post("/session", data={"csrf": csrf(client, "/session"), "token": token}).status_code
        == 400
    )


def test_guest_paid_email_identity_and_claim(checkout, monkeypatch):
    client, conn, settings, _ = checkout
    order = guest(client)
    assert conn.scalar(select(CheckoutIntent.person_id)) is None
    assert conn.scalar(select(CheckoutIntent.buyer_hash)) is None
    assert conn.scalar(select(func.count()).select_from(MailJob)) == 0
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    row = conn.execute(
        select(Person.email_proven_at, Person.verified_at, Person.room_emails).where(
            Person.email == "guest@example.com"
        )
    ).one()
    assert row == (None, None, False)
    assert conn.scalar(select(func.count()).select_from(MailJob)) == 1
    ingest(client, order)
    assert process(checkout)["status"] == "duplicate"
    assert conn.scalar(select(func.count()).select_from(MailJob)) == 1
    purchase = conn.scalar(select(Purchase.id))
    assert (
        client.post(
            f"/purchases/{purchase}/claim", data={"csrf": csrf(client, "/login")}
        ).status_code
        == 401
    )
    login_mail(client, conn, settings)
    snap = snapshot(order)
    monkeypatch.setattr("app.ownership.fetch_order", lambda *a: snap)
    r = client.post(
        f"/purchases/{purchase}/claim",
        data={"csrf": csrf(client, "/login")},
        follow_redirects=False,
    )
    token = parse_qs(urlsplit(r.headers["location"]).fragment)["token"][0]
    assert (
        client.post(
            f"/claim/{purchase}",
            data={"csrf": csrf(client, "/login"), "token": token},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 1


@pytest.mark.parametrize("kind", ["partial", "duplicate", "quantity", "expired", "invalid_email"])
def test_guest_bad_receipt_never_falls_back(checkout, kind):
    client, conn, _, factory = checkout
    order = guest(client)
    if kind == "partial":
        order["line_items"][0]["properties"].pop()
    elif kind == "duplicate":
        order["line_items"][0]["properties"].append(order["line_items"][0]["properties"][0])
    elif kind == "quantity":
        order["line_items"][0]["quantity"] = 2
    elif kind == "invalid_email":
        order["email"] = "not-email"
    else:
        with factory() as db, db.begin():
            db.execute(update(CheckoutIntent).values(expires_at=now() - timedelta(seconds=1)))
    ingest(client, order)
    process(checkout)
    assert conn.scalar(select(func.count()).select_from(OnlineOrder)) == 0
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    assert conn.scalar(select(func.count()).select_from(MailJob)) == 0


def test_online_slots_pack_retry_and_unassigned_you(checkout, monkeypatch):
    client, conn, settings, factory = checkout
    order = online(client)
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    assert conn.scalar(select(func.count()).select_from(OnlineSlot)) == 3
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    assert conn.scalar(select(Vessel.state)) == "unclaimed"
    login_mail(client, conn, settings)
    assert "waiting to be packed" in client.get("/you").text
    assert "1 awaiting catalog review" in client.get("/you").text
    snap = snapshot(order)
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: snap)
    slot_id = conn.scalar(
        select(OnlineSlot.id).where(OnlineSlot.line_id == 701, OnlineSlot.slot_index == 0)
    )
    with factory() as db, db.begin():
        assert (
            pack(db, settings, slot_id, "abcdef2345", "staff-local", "bag-1")["status"] == "packed"
        )
    assert conn.scalar(select(func.count()).select_from(MailJob)) == 2
    with factory() as db, db.begin():
        assert (
            pack(db, settings, slot_id, "abcdef2345", "staff-local", "retry")["status"]
            == "already_packed"
        )
    assert conn.scalar(select(func.count()).select_from(MailJob)) == 2
    assert conn.scalar(select(func.count()).select_from(PackingAudit)) == 1
    assert conn.scalar(select(func.count()).select_from(PackingCheck)) == 2
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 0
    from test_ownership import claim, proof

    purchase = conn.scalar(select(Purchase.id))
    token = proof(client, purchase)
    assert claim(client, purchase, token).status_code == 303
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 1
    # retry after claim remains idempotent
    with factory() as db, db.begin():
        assert (
            pack(db, settings, slot_id, "abcdef2345", "staff-local", "retry-after-claim")["status"]
            == "already_packed"
        )


@pytest.mark.parametrize(
    "kind",
    [
        "refund",
        "cancelled",
        "quantity",
        "buyer",
        "price",
        "truncated_lines",
        "truncated_transactions",
        "capture_null",
        "variant",
        "metadata",
        "edited",
        "unpaid",
    ],
)
def test_online_current_order_holds_are_durable(checkout, monkeypatch, kind):
    client, conn, settings, factory = checkout
    order = online(client)
    ingest(client, order)
    process(checkout)
    snap = snapshot(order)
    if kind == "refund":
        snap["refunds"] = [{"id": "refund"}]
    elif kind == "cancelled":
        snap["cancelledAt"] = now().isoformat()
    elif kind == "quantity":
        snap["lineItems"]["nodes"][0]["currentQuantity"] = 1
    elif kind == "buyer":
        snap["email"] = "wrong@example.com"
    elif kind == "price":
        snap["lineItems"]["nodes"][0]["originalUnitPriceSet"]["shopMoney"]["amount"] = "1.00"
    elif kind == "truncated_lines":
        snap["lineItems"]["pageInfo"]["hasNextPage"] = True
    elif kind == "truncated_transactions":
        snap["transactions"] *= 100
    elif kind == "capture_null":
        snap["transactions"][0]["processedAt"] = None
    elif kind == "variant":
        snap["lineItems"]["nodes"][0]["variant"]["id"] = "gid://shopify/ProductVariant/777"
    elif kind == "metadata":
        snap["lineItems"]["nodes"][0]["customAttributes"] = [
            {"key": "_chip", "value": "abcdef2345"}
        ]
    elif kind == "edited":
        snap["edited"] = True
    elif kind == "unpaid":
        snap["displayFinancialStatus"] = "AUTHORIZED"
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: snap)
    slot_id = conn.scalar(
        select(OnlineSlot.id).where(OnlineSlot.line_id == 701, OnlineSlot.slot_index == 0)
    )
    with factory() as db, db.begin():
        assert pack(db, settings, slot_id, "abcdef2345", "local-staff", kind)["status"] == "held"
    assert conn.scalar(select(OnlineSlot.status).where(OnlineSlot.id == slot_id)) == "hold"
    assert conn.scalar(select(PackingCheck.result)) != "eligible"
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    assert conn.scalar(select(func.count()).select_from(MailJob)) == 1


def test_mail_failure_rolls_back_guest_sale(checkout, monkeypatch):
    client, conn, _, _ = checkout
    order = guest(client)
    ingest(client, order)

    def fail(*a, **k):
        raise RuntimeError("synthetic mail rollback")

    monkeypatch.setattr("app.packing.queue_mail", fail)
    with pytest.raises(RuntimeError):
        process(checkout)
    assert conn.scalar(select(Vessel.state)) == "unclaimed"
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    assert conn.scalar(select(func.count()).select_from(MailJob)) == 0


def test_pack_failure_rolls_back_assignment_and_mail(checkout, monkeypatch):
    client, conn, settings, factory = checkout
    order = online(client)
    ingest(client, order)
    process(checkout)
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: snapshot(order))
    slot = conn.scalar(
        select(OnlineSlot.id).where(OnlineSlot.line_id == 701, OnlineSlot.slot_index == 0)
    )

    def fail(*a, **k):
        raise RuntimeError("synthetic mail rollback")

    monkeypatch.setattr("app.packing.queue_mail", fail)
    with pytest.raises(RuntimeError), factory() as db, db.begin():
        pack(db, settings, slot, "abcdef2345", "local-staff", "rollback")
    assert conn.scalar(select(Vessel.state)) == "unclaimed"
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    assert conn.scalar(select(func.count()).select_from(PackingAudit)) == 0
    assert conn.scalar(select(func.count()).select_from(MailJob)) == 1


def test_unmapped_slot_cannot_pack_and_operator_required(checkout):
    client, conn, settings, factory = checkout
    order = online(client)
    ingest(client, order)
    process(checkout)
    slot = conn.scalar(select(OnlineSlot.id).where(OnlineSlot.line_id == 702))
    for operator in ["", "local-staff"]:
        with pytest.raises(HTTPException), factory() as db, db.begin():
            pack(db, settings, slot, "abcdef2345", operator, "bag")
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0


def test_guest_csrf_and_independent_browser_quota(checkout):
    client, conn, _, factory = checkout
    client.cookies.clear()
    assert client.post("/guest-checkout/abcdef2345").status_code == 403
    token = csrf(client, "/buy/abcdef2345")
    for origin in ["https://evil.invalid", "null"]:
        assert (
            client.post(
                "/guest-checkout/abcdef2345", data={"csrf": "invalid"}, headers={"Origin": origin}
            ).status_code
            == 403
        )
    for _ in range(10):
        assert client.post("/guest-checkout/abcdef2345", data={"csrf": token}).status_code == 200
        # Exercise browser quota independently of the new single-unit reservation.
        with factory() as db, db.begin():
            db.execute(update(CheckoutIntent).values(expires_at=now() - timedelta(seconds=1)))
    for _ in range(2):
        assert client.post("/guest-checkout/abcdef2345", data={"csrf": token}).status_code == 429
    client.cookies.clear()
    assert (
        client.post(
            "/guest-checkout/abcdef2345", data={"csrf": csrf(client, "/buy/abcdef2345")}
        ).status_code
        == 200
    )
    assert conn.scalar(select(func.count()).select_from(CheckoutIntent)) == 11


def test_receipt_preserves_existing_profile_and_verification(checkout):
    client, conn, _, factory = checkout
    with factory() as db, db.begin():
        db.execute(update(Person).values(email_proven_at=now(), name="Keep name", city="Keep city"))
    order = guest(client)
    order["email"] = "amara@example.com"
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    person = conn.execute(
        select(Person.name, Person.city, Person.email_proven_at, Person.room_emails)
    ).one()
    assert person.name == "Keep name" and person.city == "Keep city"
    assert person.email_proven_at is not None and person.room_emails is False


def test_online_extreme_price_retained_for_review(checkout):
    client, conn, _, _ = checkout
    order = online(client)
    order["line_items"][0]["price"] = "9999999999.99"
    ingest(client, order)
    assert process(checkout)["reason"] == "online_line_requires_review"
    assert conn.scalar(select(func.count()).select_from(OnlineOrder)) == 0
