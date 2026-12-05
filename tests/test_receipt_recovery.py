"""Damaged persisted receipt payloads: quarantined for review with ciphertext retained, no
business effect, no plaintext in worker output, and the next pending receipt still proceeds.
Database/programming failures keep propagating and rolling back."""

import base64
import json
import secrets
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from test_checkout import ingest
from test_commerce import payload as order_template
from test_identity import csrf
from test_worker import mail_rows, status_text, worker

from app.checkout import process_next
from app.commerce import receipt_cipher
from app.identity import now
from app.models import (
    CheckoutIntent,
    Colorway,
    MailJob,
    MarketingJob,
    OnlineOrder,
    Person,
    Purchase,
    PurchaseEffect,
    ShopifyReceipt,
    Vessel,
)
from app.worker import report

pytest_plugins = ["test_worker"]

MARKER = "LEAKMARKER-" + "z" * 12


def add_vessel(db, chip):
    color = db.scalar(select(Colorway).where(Colorway.slug == "sample-haru-orange"))
    edition = (db.scalar(select(func.max(Vessel.edition))) or 0) + 1
    db.add(
        Vessel(
            colorway_id=color.id, chip_id=chip, edition=edition, season="s", birthplace="New York"
        )
    )


def intent_for(client, chip, order_id):
    response = client.post(f"/checkout/{chip}", data={"csrf": csrf(client, "/login")})
    assert response.status_code == 200
    from urllib.parse import parse_qs, urlsplit

    encoded = parse_qs(urlsplit(response.json()["checkout_url"]).query)["properties"][0]
    props = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    order = order_template()
    order["id"] = order_id
    order["line_items"][0].update(
        id=order_id * 10 + 1, price="125.00", total_discount="0.00", discount_allocations=[]
    )
    order["line_items"][0]["properties"] = [{"name": k, "value": v} for k, v in props.items()]
    return order


def receipt_row(conn, order_id):
    return conn.execute(
        select(
            ShopifyReceipt.id, ShopifyReceipt.status, ShopifyReceipt.reason, ShopifyReceipt.payload
        )
        .where(ShopifyReceipt.order_id == order_id)
        .order_by(ShopifyReceipt.created_at)
    ).first()


def effects(conn):
    count = lambda model: conn.scalar(select(func.count()).select_from(model))
    return {
        "purchases": count(Purchase),
        "effects": count(PurchaseEffect),
        "online_orders": count(OnlineOrder),
        "mail": count(MailJob),
        "marketing": count(MarketingJob),
        "people": count(Person),
        "intents": sorted(conn.scalars(select(CheckoutIntent.status))),
        "vessels": sorted(conn.scalars(select(Vessel.state))),
    }


def rewrite_payload(e, order_id, ciphertext):
    with e["factory"]() as db, db.begin():
        db.execute(
            update(ShopifyReceipt)
            .where(ShopifyReceipt.order_id == order_id)
            .values(payload=ciphertext)
        )


def damaged(settings, decoded, mode):
    cipher = receipt_cipher(settings)

    def enc(obj):
        return cipher.encrypt(json.dumps(obj).encode()).decode()

    line = json.loads(json.dumps(decoded["line_items"][0]))
    if mode == "ciphertext":
        return "gAAAAA" + MARKER + secrets.token_urlsafe(40)
    if mode == "nonjson":
        return cipher.encrypt(f"{{not json {MARKER}".encode()).decode()
    if mode == "nonutf8":
        return cipher.encrypt(b"\xff\xfe\x00" + MARKER.encode()).decode()
    if mode == "deeply_nested":
        return cipher.encrypt(("[" * 200000).encode()).decode()
    if mode == "root_list":
        return enc([decoded, MARKER])
    if mode == "root_string":
        return enc(MARKER)
    if mode == "id_as_string":
        return enc({**decoded, "id": str(decoded["id"]), "note": MARKER})
    if mode == "test_as_string":
        return enc({**decoded, "test": "true", "note": MARKER})
    if mode == "missing_line_items":
        return enc({k: v for k, v in decoded.items() if k != "line_items"} | {"note": MARKER})
    if mode == "empty_line_items":
        return enc({**decoded, "line_items": [], "note": MARKER})
    if mode == "line_not_object":
        return enc({**decoded, "line_items": [MARKER]})
    if mode == "nested_property_value":
        line["properties"][0]["value"] = {"deep": [MARKER]}
        return enc({**decoded, "line_items": [line]})
    if mode == "property_not_object":
        line["properties"] = ["_chip", "_rei_intent", MARKER]
        return enc({**decoded, "line_items": [line]})
    if mode == "currency_shape":
        return enc({**decoded, "currency": "usd", "note": MARKER})
    if mode == "duplicate_key":
        text = json.dumps(decoded)[:-1] + f', "id": {decoded["id"]}, "note": "{MARKER}"}}'
        return cipher.encrypt(text.encode()).decode()
    if mode.startswith("missing_order_"):
        key = mode.removeprefix("missing_order_")
        return enc({k: v for k, v in decoded.items() if k != key})
    if mode.startswith("missing_line_"):
        key = mode.removeprefix("missing_line_")
        return enc({**decoded, "line_items": [{k: v for k, v in line.items() if k != key}]})
    if mode.startswith("online_missing_line_"):
        # Ordinary (no-metadata) order shape missing one line key: packing indexes it directly.
        key = mode.removeprefix("online_missing_line_")
        line["properties"] = []
        return enc({**decoded, "line_items": [{k: v for k, v in line.items() if k != key}]})
    raise AssertionError(mode)


UNREADABLE = ("ciphertext", "nonjson", "nonutf8", "deeply_nested", "duplicate_key")
MALFORMED = (
    *(f"missing_order_{k}" for k in ("email", "cancelled", "has_refunds", "test", "currency")),
    *(f"missing_line_{k}" for k in ("variant_id", "properties", "price")),
    *(f"online_missing_line_{k}" for k in ("price", "total_discount", "has_discount_allocations")),
    "root_list",
    "root_string",
    "id_as_string",
    "test_as_string",
    "missing_line_items",
    "empty_line_items",
    "line_not_object",
    "nested_property_value",
    "property_not_object",
    "currency_shape",
)


def test_corrupted_oldest_receipt_no_longer_blocks_later_order(env):
    e = env
    client, conn = e["client"], e["conn"]
    with e["factory"]() as db, db.begin():
        add_vessel(db, "corrupt234")
        add_vessel(db, "healthy234")
    ingest(client, intent_for(client, "corrupt234", 7001))
    broken = "gAAAAA" + MARKER + secrets.token_urlsafe(40)
    rewrite_payload(e, 7001, broken)
    ingest(client, intent_for(client, "healthy234", 7002))
    before = effects(conn)
    cycle = worker(e, ["mail", "commerce"]).run_once()
    assert cycle["ok"] and cycle["lanes"]["commerce"]["error"] is None
    # Quarantine counts as a handled job; the healthy order behind it was sold in the same cycle.
    assert cycle["lanes"]["commerce"]["processed"] == 2
    first, second = receipt_row(conn, 7001), receipt_row(conn, 7002)
    assert (first.status, first.reason, first.payload) == ("review", "payload_unreadable", broken)
    assert (second.status, second.reason) == ("processed", "test_sale_pending_reconciliation")
    after = effects(conn)
    assert after["purchases"] == before["purchases"] + 1 == 1
    assert after["mail"] == before["mail"] + 1  # one purchase notice for the healthy sale only
    states = dict(conn.execute(select(Vessel.chip_id, Vessel.state)).all())
    assert states["corrupt234"] == "unclaimed" and states["healthy234"] == "sold"
    text = status_text(e) + json.dumps(report(e["engine"]))
    assert MARKER not in text and "gAAAAA" not in text and "InvalidToken" not in text
    # Nothing to retry: the quarantined row is terminal for the worker and stays untouched.
    again = worker(e, ["commerce"]).run_once()
    assert again["ok"] and again["lanes"]["commerce"]["processed"] == 0
    assert receipt_row(conn, 7001) == first and effects(conn) == after
    assert report(e["engine"])["attention"]["commerce"] == {"review": 1}


@pytest.mark.parametrize("mode", UNREADABLE + MALFORMED)
def test_damaged_payload_is_quarantined_without_effects(env, mode):
    e = env
    client, conn, settings = e["client"], e["conn"], e["settings"]
    order = intent_for(client, "abcdef2345", 7100)
    ingest(client, order)
    row = receipt_row(conn, 7100)
    decoded = json.loads(receipt_cipher(settings).decrypt(row.payload.encode()))
    ciphertext = damaged(settings, decoded, mode)
    rewrite_payload(e, 7100, ciphertext)
    before = effects(conn)
    with e["factory"]() as db, db.begin():
        result = process_next(db, settings)
    expected = "payload_unreadable" if mode in UNREADABLE else "payload_malformed"
    assert result == {"id": str(row.id), "status": "review", "reason": expected}
    assert receipt_row(conn, 7100).payload == ciphertext  # evidence retained, not purged
    assert effects(conn) == before
    assert before["intents"] == ["open"] and before["vessels"] == ["unclaimed"]
    # Repeat is stable and still free of plaintext.
    with e["factory"]() as db, db.begin():
        assert process_next(db, settings) is None
    assert receipt_row(conn, 7100).reason == expected and effects(conn) == before
    assert MARKER not in json.dumps(report(e["engine"]))


def test_quarantined_receipt_follows_existing_retention_expiry(env):
    e = env
    client, conn, settings = e["client"], e["conn"], e["settings"]
    ingest(client, intent_for(client, "abcdef2345", 7200))
    rewrite_payload(e, 7200, "gAAAAA" + MARKER)
    with e["factory"]() as db, db.begin():
        db.execute(update(ShopifyReceipt).values(expires_at=now() - timedelta(seconds=1)))
    with e["factory"]() as db, db.begin():
        assert process_next(db, settings)["reason"] == "retention_expired"
    row = receipt_row(conn, 7200)
    assert row.status == "expired" and row.payload is None
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0


@pytest.mark.parametrize(
    "mutate,reason",
    [
        (lambda d: {**d, "test": False}, "live_order_requires_reconciliation"),
        (lambda d: {**d, "financial_status": "pending"}, "payment_requires_review"),
        (lambda d: {**d, "id": d["id"] + 1}, "shop_or_order_mismatch"),
        (
            lambda d: {
                **d,
                "line_items": [
                    {**d["line_items"][0], "properties": d["line_items"][0]["properties"][:1]}
                ],
            },
            "missing_or_ambiguous_metadata",
        ),
        # Explicit nulls are a valid stored shape and still reach the business checks.
        (lambda d: {**d, "email": None}, "buyer_mismatch"),
        (
            lambda d: {**d, "line_items": [{**d["line_items"][0], "price": None}]},
            "price_or_discount_mismatch",
        ),
    ],
)
def test_structurally_valid_payloads_keep_business_review_reasons(env, mutate, reason):
    e = env
    client, conn, settings = e["client"], e["conn"], e["settings"]
    ingest(client, intent_for(client, "abcdef2345", 7300))
    row = receipt_row(conn, 7300)
    cipher = receipt_cipher(settings)
    decoded = json.loads(cipher.decrypt(row.payload.encode()))
    rewrite_payload(e, 7300, cipher.encrypt(json.dumps(mutate(decoded)).encode()).decode())
    with e["factory"]() as db, db.begin():
        assert process_next(db, settings)["reason"] == reason
    assert receipt_row(conn, 7300).status == "review"
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    assert conn.scalar(select(Vessel.state)) == "unclaimed"


def test_duplicate_delivery_after_quarantine_and_sale_is_unchanged(env):
    e = env
    client, conn, settings = e["client"], e["conn"], e["settings"]
    order = intent_for(client, "abcdef2345", 7400)
    ingest(client, order)
    rewrite_payload(e, 7400, "gAAAAA" + MARKER)
    with e["factory"]() as db, db.begin():
        assert process_next(db, settings)["reason"] == "payload_unreadable"
    # A fresh, intact delivery of the same order is still a real sale; a third one a duplicate.
    ingest(client, order)
    ingest(client, order)
    with e["factory"]() as db, db.begin():
        assert process_next(db, settings)["status"] == "processed"
    with e["factory"]() as db, db.begin():
        assert process_next(db, settings)["status"] == "duplicate"
    statuses = sorted(conn.scalars(select(ShopifyReceipt.status)))
    assert statuses == ["duplicate", "processed", "review"]
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 1
    assert len(mail_rows(conn)) == 1


def test_database_and_programming_failures_still_propagate_and_roll_back(env, monkeypatch):
    e = env
    client, conn, settings = e["client"], e["conn"], e["settings"]
    ingest(client, intent_for(client, "abcdef2345", 7500))
    original = Session.execute

    def failing_execute(self, statement, *args, **kwargs):
        if "pg_advisory_xact_lock" in str(statement):
            raise OperationalError("SELECT 1", {}, Exception("postgresql://leaked:secret@db"))
        return original(self, statement, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Session, "execute", failing_execute)
        with pytest.raises(OperationalError), e["factory"]() as db, db.begin():
            process_next(db, settings)
    with monkeypatch.context() as patch:
        patch.setattr("app.checkout.digest", lambda value: (_ for _ in ()).throw(TypeError("bug")))
        with pytest.raises(TypeError), e["factory"]() as db, db.begin():
            process_next(db, settings)
    row = receipt_row(conn, 7500)
    assert (row.status, row.reason) == ("pending", "awaiting_intent_validation")
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    assert conn.scalar(select(Vessel.state)) == "unclaimed"
    with e["factory"]() as db, db.begin():
        assert process_next(db, settings)["status"] == "processed"
