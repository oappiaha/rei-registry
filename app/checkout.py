"""Checkout contracts and atomic, fail-closed sale processing under one payment mode."""

import base64
import hashlib
import hmac
import json
import re
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from fastapi import HTTPException
from sqlalchemy import select, text

from app.commerce import ReceiptUnusable, decode_receipt, payment_mode_mismatch
from app.models import CheckoutIntent, Colorway, Purchase, PurchaseEffect, ShopifyReceipt, Vessel
from app.sales import sales_open


class CheckoutReserved(HTTPException):
    """409 with safe recovery copy; form routes may render detail without masking it."""


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def buyer_hash(settings, email):
    return hmac.new(
        settings.app_secret.get_secret_value().encode(),
        ("checkout-buyer-v1:" + email.strip().lower()).encode(),
        hashlib.sha256,
    ).hexdigest()


def cart_url(settings, variant_id, *, properties=None):
    params = {}
    if properties is not None:
        params["properties"] = properties
    if settings.shopify_pickup_country:
        # Pickup-only stock can appear sold out in a visitor's saved foreign
        # delivery market. Start in the venue's country; billing stays editable.
        params["checkout[shipping_address][country]"] = settings.shopify_pickup_country
    url = f"https://{settings.shopify_shop_domain}/cart/{variant_id}:1"
    return url + ("?" + urlencode(params) if params else "")


def checkout_ready(settings, color, *, db=None, lock=False):
    """The one rule for offering checkout: the record CTA, the buy page and intent creation."""
    return bool(
        settings.shopify_checkout_enabled
        and color.shopify_variant_id
        and color.price_cents > 0
        and color.currency == "USD"
        and sales_open(settings, color, db=db, lock=lock)
    )


def create_intent(db, settings, person, chip_id):
    if settings.shopify_pooled_checkout:
        return pooled_checkout(db, settings, chip_id)
    # Production checkout is only configurable with live payment mode (app.config).
    if not settings.shopify_checkout_enabled:
        raise HTTPException(503, "Checkout is not enabled")
    unit = db.scalar(
        select(Vessel)
        .where(Vessel.chip_id == chip_id)
        .with_for_update(of=Vessel)
        .execution_options(populate_existing=True)
    )
    if unit is None:
        raise HTTPException(404, "This rei is unavailable")
    if not unit.sale_eligible:
        raise HTTPException(409, "This rei is unavailable for sale")
    if unit.state != "unclaimed":
        raise HTTPException(409, "This rei is no longer available")
    color = db.scalar(
        select(Colorway).where(Colorway.id == unit.colorway_id).with_for_update(of=Colorway)
    )
    if not checkout_ready(settings, color, db=db, lock=True):
        raise HTTPException(409, "This rei is not ready for checkout")
    # The unit row lock serializes all Registry issuance, including anonymous buyers.
    # Tokens are deliberately hash-only: never rotate or reconstruct an existing token.
    # Expiry releases issuance, NOT the provider cart/payment capability. Late paid
    # receipts retain their existing reconciliation path and may require staff refunds.
    now = datetime.now(UTC)
    reserved = db.scalar(
        select(CheckoutIntent)
        .where(
            CheckoutIntent.vessel_id == unit.id,
            CheckoutIntent.status == "open",
            CheckoutIntent.expires_at >= now,
        )
        .order_by(CheckoutIntent.expires_at.desc())
        .limit(1)
    )
    if reserved is not None:
        if person is not None and reserved.person_id == person.id:
            detail = (
                "You already have an open checkout for this rei. Return to your existing "
                "Shopify checkout, or start again after "
            )
        else:
            detail = "This rei is temporarily reserved by an open checkout. Try again after "
        raise CheckoutReserved(409, detail + reserved.expires_at.isoformat())
    # Bound durable issuance; denial rolls back without new records.
    active = (
        db.scalars(
            select(CheckoutIntent.id)
            .where(
                CheckoutIntent.vessel_id == unit.id,
                CheckoutIntent.person_id == (person.id if person else None),
                CheckoutIntent.created_at > now - timedelta(hours=1),
            )
            .limit(10)
        ).all()
        if person
        else []
    )
    if len(active) >= 10:
        raise HTTPException(429, "Please use your existing checkout or try later")
    raw = secrets.token_urlsafe(32)
    expires = now + timedelta(minutes=30)
    intent = CheckoutIntent(
        token_hash=digest(raw),
        person_id=person.id if person else None,
        buyer_hash=buyer_hash(settings, person.email) if person else None,
        vessel_id=unit.id,
        shop=settings.shopify_shop_domain,
        variant_id=color.shopify_variant_id,
        currency=color.currency,
        price_cents=color.price_cents,
        created_at=now,
        expires_at=expires,
    )
    db.add(intent)
    db.flush()
    props = (
        base64.urlsafe_b64encode(
            json.dumps({"_chip": chip_id, "_rei_intent": raw}, separators=(",", ":")).encode()
        )
        .decode()
        .rstrip("=")
    )
    url = cart_url(settings, intent.variant_id, properties=props)
    return {
        "checkout_url": url,
        "expires_at": expires.isoformat(),
        "test_only": settings.shopify_payment_mode == "test",
        "payment_mode": settings.shopify_payment_mode,
    }


def pooled_checkout(db, settings, chip_id):
    """A card identifies a design; Shopify, not an edition reservation, owns stock.

    Do not attach legacy identity properties: the paid order creates ordinary
    quantity slots, and the buyer explicitly claims the physical card later.
    """
    if not settings.shopify_checkout_enabled:
        raise HTTPException(503, "Checkout is not enabled")
    unit = db.scalar(select(Vessel).where(Vessel.chip_id == chip_id))
    if unit is None:
        raise HTTPException(404, "This Rei is unavailable")
    if not unit.sale_eligible or not checkout_ready(settings, unit.colorway, db=db, lock=True):
        raise HTTPException(409, "This Rei is not ready for checkout")
    return {
        "checkout_url": cart_url(settings, unit.colorway.shopify_variant_id),
        "expires_at": None,
        "test_only": settings.shopify_payment_mode == "test",
        "payment_mode": settings.shopify_payment_mode,
        "inventory_mode": "shared",
    }


def cents(value):
    # No floats, negatives, exponent notation, nonfinite or fractional minor units.
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,10}(\.[0-9]{1,2})?", value):
        return None
    whole, _, fraction = value.partition(".")
    return int(whole) * 100 + int(fraction.ljust(2, "0"))


def process_receipt(db, settings, receipt, *, verified_paid_at=None):
    """Caller holds receipt row lock and transaction; all sale effects commit together."""

    def review(reason):
        receipt.status, receipt.reason = "review", reason
        return reason

    if receipt.status != "pending":
        return receipt.reason
    if not receipt.payload or receipt.expires_at <= datetime.now(UTC):
        receipt.payload = None
        receipt.status, receipt.reason = "expired", "retention_expired"
        return receipt.reason
    if not settings.shopify_checkout_enabled:
        return review("processing_not_enabled")
    try:
        # Decode/shape boundary only: an unusable payload is quarantined for review with its
        # ciphertext retained until retention expiry, and the next pending receipt proceeds.
        payload = decode_receipt(settings, receipt.payload)
    except ReceiptUnusable as unusable:
        return review(unusable.reason)
    if receipt.shop != settings.shopify_shop_domain or payload["id"] != receipt.order_id:
        return review("shop_or_order_mismatch")
    mismatch = payment_mode_mismatch(
        settings, payload["test"], "live_order_requires_reconciliation"
    )
    if mismatch:
        return review(mismatch)
    if payload["financial_status"] != "paid" or payload["cancelled"] or payload["has_refunds"]:
        return review("payment_requires_review")
    lines = payload["line_items"]
    if all(not line["properties"] for line in lines):
        from app.packing import ingest_online

        return ingest_online(db, settings, receipt, payload)
    if len(lines) != 1 or lines[0]["quantity"] != 1:
        return review("unsupported_line_quantity")
    line = lines[0]
    props = line["properties"]
    if len(props) != 2 or {p["name"] for p in props} != {"_chip", "_rei_intent"}:
        return review("missing_or_ambiguous_metadata")
    metadata = {p["name"]: p["value"] for p in props}
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", metadata["_rei_intent"]):
        return review("invalid_intent")
    # Stable per-order transaction lock also serializes conflicting orders referencing
    # different intents/units. Hash collisions only serialize unrelated orders.
    lock = int.from_bytes(
        hashlib.sha256(f"{receipt.shop}:{receipt.order_id}".encode()).digest()[:8],
        "big",
        signed=True,
    )
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock})
    # Canonicalize order of relevant properties before comparing business replays.
    line["properties"] = sorted(props, key=lambda p: p["name"])
    fingerprint = digest(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    from app.models import OnlineOrder

    if db.scalar(
        select(OnlineOrder.id).where(
            OnlineOrder.shop == receipt.shop, OnlineOrder.order_id == receipt.order_id
        )
    ):
        return review("order_content_conflict")
    existing = db.scalar(
        select(Purchase).where(Purchase.shop == receipt.shop, Purchase.order_id == receipt.order_id)
    )
    if existing:
        if existing.business_hash != fingerprint:
            return review("order_content_conflict")
        receipt.status, receipt.reason = "duplicate", "already_processed"
        return receipt.reason
    intent = db.scalar(
        select(CheckoutIntent)
        .where(CheckoutIntent.token_hash == digest(metadata["_rei_intent"]))
        .with_for_update()
    )
    if not intent:
        return review("invalid_intent")
    if intent.status != "open":
        return review("intent_already_consumed")
    if intent.shop != receipt.shop:
        return review("shop_mismatch")
    if not payload["email"] or (
        intent.buyer_hash is not None
        and not hmac.compare_digest(intent.buyer_hash, buyer_hash(settings, payload["email"]))
    ):
        return review("buyer_mismatch")
    if line["variant_id"] != intent.variant_id or payload["currency"] != intent.currency:
        return review("variant_or_currency_mismatch")
    discount = cents(line.get("total_discount"))
    allocations = line.get("allocated_discounts", [])
    amounts = [cents(a["amount"]) for a in allocations]
    if (
        cents(line.get("price")) != intent.price_cents
        or discount is None
        or any(amount is None for amount in amounts)
        or bool(allocations) != line["has_discount_allocations"]
    ):
        return review("price_or_discount_mismatch")
    allocated = sum(amounts)
    if not 0 <= discount <= allocated <= intent.price_cents:
        return review("price_or_discount_mismatch")
    for allocation in allocations:
        shop_money = allocation["shop_money"]
        if shop_money is None or (
            shop_money.get("currency_code") != intent.currency
            or cents(shop_money.get("amount")) != cents(allocation["amount"])
        ):
            return review("price_or_discount_mismatch")
    if allocations:
        # HMAC-authenticated receipt evidence alone cannot authorize a discounted sale.
        # Independently read the current provider order and its successful capture before
        # consuming the unit. Guest buyer binding remains deferred until all checks pass.
        from types import SimpleNamespace

        from app.shopify_admin import AdminUnavailable, fetch_order, validate_order

        verification_intent = SimpleNamespace(
            **{
                name: getattr(intent, name)
                for name in (
                    "currency",
                    "price_cents",
                    "variant_id",
                    "token_hash",
                    "created_at",
                    "expires_at",
                )
            },
            buyer_hash=buyer_hash(settings, payload["email"]),
        )
        try:
            reason = validate_order(
                settings,
                fetch_order(settings, receipt.order_id),
                verification_intent,
                line["id"],
                metadata["_chip"],
                receipt.order_id,
                expected_discount=allocated,
                expected_line_discount=discount,
            )
        except AdminUnavailable as exc:
            return review(str(exc))
        if reason != "eligible":
            return review(reason)
    eligibility_time = verified_paid_at or receipt.created_at
    if eligibility_time < intent.created_at or eligibility_time > intent.expires_at:
        return review("payment_time_requires_reconciliation")
    unit = db.scalar(select(Vessel).where(Vessel.id == intent.vessel_id).with_for_update(of=Vessel))
    if metadata["_chip"] != unit.chip_id:
        return review("unit_mismatch")
    if unit.state != "unclaimed":
        return review("unit_already_sold")
    from app.models import Person
    from app.packing import notify_access, paid_buyer, purchase_context
    from app.privacy import PersonErased

    color = db.get(Colorway, unit.colorway_id)
    context = purchase_context(receipt.order_id, unit, color)
    if intent.person_id is None:
        try:
            person = paid_buyer(
                db,
                settings,
                payload["email"],
                received_at=receipt.created_at,
                purpose="purchase",
                context=context,
            )
        except PersonErased:
            return review("buyer_erased")
        if person is None:
            return review("invalid_buyer_email")
        intent.person_id = person.id
        intent.buyer_hash = buyer_hash(settings, person.email)
    else:
        # Authenticated intent: the bound Person stays bound. The signed paid email already
        # matched intent.buyer_hash above, so the bound account is the validated recipient.
        person = db.get(Person, intent.person_id)
        if person is not None and person.erased_at is not None:
            return review("buyer_erased")
        if (
            person is None
            or intent.buyer_hash is None
            or not hmac.compare_digest(intent.buyer_hash, buyer_hash(settings, person.email))
        ):
            return review("buyer_mismatch")
        try:
            notify_access(db, settings, person, "purchase", context)
        except PersonErased:
            return review("buyer_erased")
    purchase = Purchase(
        shop=receipt.shop,
        order_id=receipt.order_id,
        line_id=line["id"],
        intent_id=intent.id,
        vessel_id=unit.id,
        receipt_id=receipt.id,
        business_hash=fingerprint,
    )
    db.add(purchase)
    db.flush()
    db.add(PurchaseEffect(purchase_id=purchase.id))
    from app.marketing import paid

    paid(db, settings, person, payload, receipt.shop)
    unit.state = "sold"
    intent.status = "consumed"
    receipt.status = "processed"
    receipt.reason = f"{settings.shopify_payment_mode}_sale_pending_reconciliation"
    return receipt.reason


def process_next(db, settings):
    receipt = db.scalar(
        select(ShopifyReceipt)
        .where(ShopifyReceipt.status == "pending")
        .order_by(ShopifyReceipt.created_at, ShopifyReceipt.id)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if receipt is None:
        return None
    reason = process_receipt(db, settings, receipt)
    return {"id": str(receipt.id), "status": receipt.status, "reason": reason}
