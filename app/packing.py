"""Ordinary intake never assigns chips; authorized assignment shares packing checks."""

import json
import secrets
from datetime import UTC, datetime, timedelta

from email_validator import EmailNotValidError, validate_email
from fastapi import HTTPException
from sqlalchemy import func, null, select, text

from app.atlas import initialize_sharing
from app.checkout import buyer_hash, cents, digest, payment_mode_mismatch
from app.commerce import ReceiptUnusable, decode_receipt
from app.mailer import queue_mail
from app.models import (
    Colorway,
    MagicLink,
    OnlineOrder,
    OnlineSlot,
    PackingAudit,
    PackingCheck,
    Person,
    Purchase,
    PurchaseEffect,
    ShopifyReceipt,
    Vessel,
)
from app.privacy import PersonErased, email_lock, erased_since
from app.shopify_admin import AdminUnavailable, fetch_order, money


def rei_context(unit, color):
    """Bound catalog facts for buyer mail: style, colorway and edition only."""
    return {"style": color.style.name, "colorway": color.name, "edition": unit.edition}


def purchase_context(order_id, unit=None, color=None):
    context = {"order_id": order_id}
    if unit is not None:
        context["rei"] = rei_context(unit, color)
    return context


def notify_access(db, settings, person, purpose, context=None):
    """One one-use session link plus one purpose-specific mail for an already bound Person.

    Must run inside the business transaction after every check and dedupe, so a rollback of
    the sale also rolls back the notification. Never creates, rebinds or verifies a Person.

    Takes the email lock, then the person row lock, the order erasure uses; raises
    PersonErased when an erasure finished first, so nothing is ever queued to a tombstone."""
    email = person.email
    email_lock(db, email)
    current = db.scalar(
        select(Person)
        .where(Person.id == person.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if current is None or current.erased_at is not None or current.email != email:
        raise PersonErased()
    raw = secrets.token_urlsafe(32)
    db.add(
        MagicLink(
            token_hash=digest(raw),
            email=email,
            purpose="session",
            created_at=func.clock_timestamp(),
            expires_at=datetime.now(UTC) + timedelta(days=7),
        )
    )
    queue_mail(db, settings, email, raw, purpose=purpose, context=context)


def paid_buyer(db, settings, email, *, received_at, purpose="login", context=None):
    """Bind (or create) the buyer of a signed paid receipt; None for an unusable address.

    Raises PersonErased when the address was erased after this receipt was received: an old
    receipt never recreates or contacts an erased buyer. Later orders bind as new buyers."""
    try:
        email = validate_email(email, check_deliverability=False).normalized.lower()
    except (EmailNotValidError, TypeError):
        return None
    # Same lock as /session confirmation, including account creation and purchase binding.
    email_lock(db, email)
    if erased_since(db, settings, email, received_at):
        raise PersonErased()
    person = db.scalar(select(Person).where(Person.email == email))
    if person is None:
        person = Person(
            email=email, name="your rei", city="", source="paid_order", verified_at=null()
        )
        initialize_sharing(person)
        db.add(person)
        db.flush()
    notify_access(db, settings, person, purpose, context)
    return person


def order_lock(db, shop, order_id):
    import hashlib

    key = int.from_bytes(
        hashlib.sha256(f"{shop}:{order_id}".encode()).digest()[:8], "big", signed=True
    )
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def receipt_discounts(payload):
    """Validate signed allocation money, returning totals per LINE, not per unit.

    Shopify's line discount excludes order-level discounts; allocations include both.
    None means inconsistent/incomplete evidence, including pre-allocation receipts.
    """
    discounts = {}
    for line in payload["line_items"]:
        price, discount = cents(line["price"]), cents(line["total_discount"])
        allocations = line.get("allocated_discounts", [])
        amounts = [cents(a["amount"]) for a in allocations]
        if (
            price is None
            or discount is None
            or any(amount is None for amount in amounts)
            or bool(allocations) != line["has_discount_allocations"]
        ):
            return None
        allocated = sum(amounts)
        if not 0 <= discount <= allocated <= price * line["quantity"]:
            return None
        for allocation, amount in zip(allocations, amounts, strict=True):
            shop_money = allocation["shop_money"]
            if shop_money is None or (
                shop_money.get("currency_code") != payload["currency"]
                or cents(shop_money.get("amount")) != amount
            ):
                return None
        discounts[line["id"]] = (allocated, discount)
    return discounts


def ingest_online(db, settings, receipt, payload):
    def review(reason):
        receipt.status, receipt.reason = "review", reason
        return reason

    order_lock(db, receipt.shop, receipt.order_id)
    fingerprint = digest(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    existing = db.scalar(
        select(OnlineOrder).where(
            OnlineOrder.shop == receipt.shop, OnlineOrder.order_id == receipt.order_id
        )
    )
    if existing:
        if existing.business_hash != fingerprint:
            return review("order_content_conflict")
        receipt.status, receipt.reason = "duplicate", "already_processed"
        return receipt.reason
    if db.scalar(
        select(Purchase.id).where(
            Purchase.shop == receipt.shop, Purchase.order_id == receipt.order_id
        )
    ):
        return review("order_content_conflict")
    lines = payload["line_items"]
    if len({line["id"] for line in lines}) != len(lines):
        return review("duplicate_line_id")
    if sum(line["quantity"] for line in lines) > 1000:
        return review("quantity_requires_review")
    if any(
        line["quantity"] < 1
        or not line["variant_id"]
        or cents(line["price"]) is None
        or cents(line["price"]) > 2147483647
        for line in lines
    ):
        return review("online_line_requires_review")
    discounts = receipt_discounts(payload)
    if discounts is None:
        return review("online_line_requires_review")
    # A signed paid receipt can create pending slots, but cannot assign a card or
    # grant ownership. Independent fresh Admin proof is mandatory at packing and
    # again at explicit claim confirmation. Keep intake independent of Admin so an
    # outage cannot repeatedly occupy the oldest receipt and starve newer orders.
    try:
        person = paid_buyer(
            db,
            settings,
            payload["email"],
            received_at=receipt.created_at,
            purpose="online",
            context={
                "order_id": receipt.order_id,
                "items": sum(line["quantity"] for line in lines),
            },
        )
    except PersonErased:
        return review("buyer_erased")
    if person is None:
        return review("invalid_buyer_email")
    order = OnlineOrder(
        shop=receipt.shop,
        order_id=receipt.order_id,
        receipt_id=receipt.id,
        person_id=person.id,
        buyer_hash=buyer_hash(settings, person.email),
        business_hash=fingerprint,
        currency=payload["currency"],
    )
    db.add(order)
    db.flush()
    for line in lines:
        color = db.scalar(select(Colorway).where(Colorway.shopify_variant_id == line["variant_id"]))
        status = "awaiting_packing"
        if color is None:
            status = "review_unmapped"
        elif color.currency != order.currency or color.price_cents != cents(line["price"]):
            status = "review_price"
        for index in range(line["quantity"]):
            db.add(
                OnlineSlot(
                    order_id=order.id,
                    line_id=line["id"],
                    slot_index=index,
                    quantity=line["quantity"],
                    variant_id=line["variant_id"],
                    price_cents=cents(line["price"]),
                    status=status,
                )
            )
    from app.marketing import paid

    paid(db, settings, person, payload, receipt.shop)
    receipt.status, receipt.reason = "processed", "online_paid_awaiting_packing"
    return receipt.reason


def validate_online(settings, snapshot, order, slots, *, expected_discounts=None):
    """Validate the entire immutable order; edits/refunds never renumber original slots.

    Order and paid-transaction `test` flags must match the one configured payment mode."""
    try:
        if snapshot is None or snapshot["id"] != f"gid://shopify/Order/{order.order_id}":
            return "order_missing"
        mismatch = payment_mode_mismatch(settings, snapshot["test"], "payment_requires_review")
        if mismatch:
            return mismatch
        if (
            snapshot["cancelledAt"] is not None
            or snapshot["refunds"]
            or snapshot["edited"]
            or snapshot["displayFinancialStatus"] != "PAID"
        ):
            return "payment_requires_review"
        if not snapshot["email"] or buyer_hash(settings, snapshot["email"]) != order.buyer_hash:
            return "buyer_mismatch"
        if snapshot["currencyCode"] != order.currency:
            return "currency_mismatch"
        lines = snapshot["lineItems"]
        expected = {slot.line_id: slot for slot in slots}
        if not expected or any(
            sorted(s.slot_index for s in slots if s.line_id == line_id)
            != list(range(slot.quantity))
            or any(
                (s.quantity, s.variant_id, s.price_cents)
                != (slot.quantity, slot.variant_id, slot.price_cents)
                for s in slots
                if s.line_id == line_id
            )
            for line_id, slot in expected.items()
        ):
            return "line_mismatch"
        if lines["pageInfo"]["hasNextPage"] or len(lines["nodes"]) != len(expected):
            return "line_count_mismatch"
        seen = set()
        total_allocated = 0
        for line in lines["nodes"]:
            line_id = int(line["id"].removeprefix("gid://shopify/LineItem/"))
            slot = expected.get(line_id)
            if not slot or line_id in seen or line["id"] != f"gid://shopify/LineItem/{line_id}":
                return "line_mismatch"
            seen.add(line_id)
            if (
                type(line["quantity"]) is not int
                or type(line["currentQuantity"]) is not int
                or line["quantity"] != slot.quantity
                or line["currentQuantity"] != slot.quantity
                or line["variant"]["id"] != f"gid://shopify/ProductVariant/{slot.variant_id}"
            ):
                return "line_mismatch"
            if any(p["key"] in {"_chip", "_rei_intent"} for p in line["customAttributes"]):
                return "metadata_mismatch"
            if money(line["originalUnitPriceSet"], order.currency) != slot.price_cents:
                return "price_mismatch"
            amounts = [
                money(a["allocatedAmountSet"], order.currency)
                for a in line.get("discountAllocations", [])
            ]
            if any(amount is None for amount in amounts):
                return "discount_mismatch"
            allocated = sum(amounts)
            discount = money(line["totalDiscountSet"], order.currency)
            if (
                discount is None
                or not 0 <= discount <= allocated <= slot.price_cents * slot.quantity
                or (
                    expected_discounts is not None
                    and expected_discounts.get(line_id) != (allocated, discount)
                )
            ):
                return "discount_mismatch"
            total_allocated += allocated
        total = money(snapshot["totalPriceSet"], order.currency)
        subtotal = sum(s.price_cents for s in slots) - total_allocated
        if (
            total is None
            or total < subtotal
            or money(snapshot["currentTotalPriceSet"], order.currency) != total
            or money(snapshot["totalDiscountsSet"], order.currency) != total_allocated
        ):
            return "total_mismatch"
        if total_allocated or any(
            key in snapshot
            for key in ("subtotalPriceSet", "totalTaxSet", "totalShippingPriceSet", "taxesIncluded")
        ):
            tax = money(snapshot["totalTaxSet"], order.currency)
            shipping = money(snapshot["totalShippingPriceSet"], order.currency)
            if (
                money(snapshot["subtotalPriceSet"], order.currency) != subtotal
                or tax is None
                or shipping is None
                or type(snapshot["taxesIncluded"]) is not bool
                or total != subtotal + shipping + (0 if snapshot["taxesIncluded"] else tax)
            ):
                return "total_mismatch"
        transactions = snapshot["transactions"]
        if len(transactions) >= 100:
            return "transactions_truncated"
        paid = [
            t for t in transactions if t["kind"] in {"SALE", "CAPTURE"} and t["status"] == "SUCCESS"
        ]
        if len(paid) != 1 or money(paid[0]["amountSet"], order.currency) != total:
            return "payment_transaction_mismatch"
        mismatch = payment_mode_mismatch(settings, paid[0]["test"], "payment_requires_review")
        if mismatch:
            return mismatch
        if any(t["kind"] in {"REFUND", "VOID"} and t["status"] != "FAILURE" for t in transactions):
            return "payment_requires_review"
        paid_at = datetime.fromisoformat(paid[0]["processedAt"])
        if paid_at.tzinfo is None or paid_at > datetime.now(UTC):
            return "payment_time_requires_review"
        return "eligible"
    except (KeyError, TypeError, ValueError, AttributeError):
        return "incomplete_order_data"


def stored_mode_mismatch(db, settings, receipt_id, test_mode_reason):
    """The signed paid snapshot must match the current mode too, while its payload is retained.

    So the webhook and the fresh Admin view are both held to the one mode at every check; after
    the retention purge only the Admin view remains to compare."""
    receipt = db.get(ShopifyReceipt, receipt_id)
    if receipt is None or not receipt.payload:
        return None
    try:
        payload = decode_receipt(settings, receipt.payload)
    except ReceiptUnusable as unusable:
        return unusable.reason
    return payment_mode_mismatch(settings, payload["test"], test_mode_reason)


def reconcile_slot(db, settings, slot):
    order = db.get(OnlineOrder, slot.order_id)
    if order.shop != settings.shopify_shop_domain:
        return "shop_mismatch"
    stored = stored_mode_mismatch(db, settings, order.receipt_id, "payment_requires_review")
    if stored:
        return stored
    slots = db.scalars(select(OnlineSlot).where(OnlineSlot.order_id == order.id)).all()
    receipt = db.get(ShopifyReceipt, order.receipt_id)
    discounts = None
    if receipt is not None and receipt.payload:
        try:
            discounts = receipt_discounts(decode_receipt(settings, receipt.payload))
        except ReceiptUnusable as unusable:
            return unusable.reason
        if discounts is None:
            return "discount_mismatch"
    try:
        return validate_online(
            settings,
            fetch_order(settings, order.order_id),
            order,
            slots,
            expected_discounts=discounts,
        )
    except AdminUnavailable as exc:
        return str(exc)


def assignment_context(order_id, units):
    """Mail context for one packing notification; a single unit keeps the original copy."""
    if len(units) == 1:
        return purchase_context(order_id, *units[0])
    return {"order_id": order_id, "reis": [rei_context(unit, color) for unit, color in units]}


def pack_batch(db, settings, assignments, operator, reference, *, notify=True):
    """Atomically pack several slots of ONE order and queue one grouped assignment mail.

    `assignments` are ordered (slot_id, chip_id) pairs. Any refused pair raises, so the
    caller's transaction rolls back every pair: either the whole batch is packed or nothing
    is. A current-order hold packs nothing, records one check per slot and returns held.
    Pairs that were already packed with the same unit are reported as already_packed and
    excluded from the notification; a batch with nothing new queues no mail at all.
    The authorized buyer-card path passes notify=False to avoid a redundant email."""
    # Caller authorizes staff DB access or the buyer-card flow, NOT the audit label.
    if not operator.strip() or len(operator) > 100 or not reference.strip() or len(reference) > 200:
        raise HTTPException(422, "Operator and audit reference required")
    pairs = [(slot_id, chip_id) for slot_id, chip_id in assignments]
    if not 1 <= len(pairs) <= 100:
        raise HTTPException(422, "Give between 1 and 100 slot/chip pairs")
    if len({slot for slot, _ in pairs}) != len(pairs) or len({chip for _, chip in pairs}) != len(
        pairs
    ):
        raise HTTPException(422, "Each slot and each unit may appear once per batch")
    first = db.get(OnlineSlot, pairs[0][0])
    if not first:
        raise HTTPException(404, "Slot unavailable")
    order = db.get(OnlineOrder, first.order_id)
    # One order per batch; batches of the same order are serialized before any row lock.
    order_lock(db, order.shop, order.order_id)
    slots = {
        slot.id: slot
        for slot in db.scalars(
            select(OnlineSlot)
            .where(OnlineSlot.id.in_([slot for slot, _ in pairs]))
            .order_by(OnlineSlot.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    if len(slots) != len(pairs):
        raise HTTPException(404, "Slot unavailable")
    if any(slot.order_id != order.id for slot in slots.values()):
        raise HTTPException(409, "A batch must belong to one order")
    if any(slot.status not in {"awaiting_packing", "packed", "hold"} for slot in slots.values()):
        raise HTTPException(409, "Slot requires review")
    reason = reconcile_slot(db, settings, first)
    for slot_id, _ in pairs:
        db.add(PackingCheck(slot_id=slot_id, operator=operator, reference=reference, result=reason))
    if reason != "eligible":
        for slot in slots.values():
            if slot.status != "packed":
                slot.status = "hold"
            existing = db.scalar(select(Purchase).where(Purchase.slot_id == slot.id))
            if existing:
                existing.reconciliation_required = True
        return {"status": "held", "reason": "Current order hold: " + reason}
    # Stable unit-lock order also serializes eligibility changes across orders/batches.
    units = {
        unit.chip_id: unit
        for unit in db.scalars(
            select(Vessel)
            .where(Vessel.chip_id.in_([chip for _, chip in pairs]))
            .order_by(Vessel.id)
            .with_for_update(of=Vessel)
            .execution_options(populate_existing=True)
        )
    }
    packed, already = [], []
    for slot_id, chip_id in pairs:
        slot = slots[slot_id]
        existing = db.scalar(select(Purchase).where(Purchase.slot_id == slot.id))
        unit = units.get(chip_id)
        if existing:
            if unit and existing.vessel_id == unit.id:
                already.append(str(existing.id))
                continue
            raise HTTPException(409, "Slot already packed with another unit")
        if not unit or not unit.sale_eligible or unit.state != "unclaimed":
            raise HTTPException(409, "Unit unavailable")
        color = db.get(Colorway, unit.colorway_id)
        if (
            color.shopify_variant_id != slot.variant_id
            or color.price_cents != slot.price_cents
            or color.currency != order.currency
        ):
            raise HTTPException(409, "Exact variant and price required")
        purchase = Purchase(
            shop=order.shop,
            order_id=order.order_id,
            line_id=slot.line_id,
            slot_id=slot.id,
            person_id=order.person_id,
            vessel_id=unit.id,
            receipt_id=order.receipt_id,
            business_hash=order.business_hash,
        )
        db.add(purchase)
        db.flush()
        db.add(PurchaseEffect(purchase_id=purchase.id))
        db.add(
            PackingAudit(slot_id=slot.id, vessel_id=unit.id, operator=operator, reference=reference)
        )
        slot.status, unit.state = "packed", "sold"
        packed.append((purchase, unit, color))
    if packed and notify:
        # Exactly one notification per batch, listing only the units packed by this batch.
        # The order's bound Person is the recipient; no account creation or rebinding here.
        try:
            notify_access(
                db,
                settings,
                db.get(Person, order.person_id),
                "packing",
                assignment_context(order.order_id, [(unit, color) for _, unit, color in packed]),
            )
        except PersonErased:
            # Erasure refuses unpacked orders, so this is a race or a restored order: pack nothing.
            raise HTTPException(409, "Buyer erased; order requires review") from None
    return {
        "status": "packed" if packed else "already_packed",
        "order_id": order.order_id,
        "packed": [str(purchase.id) for purchase, _, _ in packed],
        "already_packed": already,
        "notified": len(packed) if notify else 0,
    }


def pack(db, settings, slot_id, chip_id, operator, reference):
    """Single assignment; same checks, locks, audit and one-unit mail copy as before."""
    result = pack_batch(db, settings, [(slot_id, chip_id)], operator, reference)
    if result["status"] == "held":
        return result
    return {
        "status": result["status"],
        "purchase_id": (result["packed"] + result["already_packed"])[0],
    }
