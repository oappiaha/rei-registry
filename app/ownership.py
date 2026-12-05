"""Purchase row lock serializes every reconciliation and claim."""

import secrets
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert

from app.checkout import digest
from app.models import (
    CheckoutIntent,
    ClaimProof,
    OnlineOrder,
    OnlineSlot,
    Ownership,
    Purchase,
    RateBucket,
    Reconciliation,
    Vessel,
)
from app.shopify_admin import AdminUnavailable, fetch_order, validate_order


def reconcile(db, settings, purchase):
    if purchase.slot_id is not None:
        from app.packing import reconcile_slot

        reason = reconcile_slot(db, settings, db.get(OnlineSlot, purchase.slot_id))
        purchase.reconciliation_required = reason != "eligible"
        db.add(Reconciliation(purchase_id=purchase.id, result=reason))
        return reason
    intent = db.get(CheckoutIntent, purchase.intent_id)
    unit = db.get(Vessel, purchase.vessel_id)
    try:
        if purchase.shop != settings.shopify_shop_domain:
            raise AdminUnavailable("shop_mismatch")
        from app.packing import stored_mode_mismatch

        reason = stored_mode_mismatch(
            db, settings, purchase.receipt_id, "live_order_requires_review"
        )
        if reason is None:
            order = fetch_order(settings, purchase.order_id)
            reason = validate_order(
                settings, order, intent, purchase.line_id, unit.chip_id, purchase.order_id
            )
    except AdminUnavailable as exc:
        reason = str(exc)
    purchase.reconciliation_required = reason != "eligible"
    db.add(Reconciliation(purchase_id=purchase.id, result=reason))
    return reason


def authorize_purchase(db, person, purchase_id):
    """Row-lock one purchase and prove it belongs to this proven person; 404 hides others."""
    purchase = db.scalar(select(Purchase).where(Purchase.id == purchase_id).with_for_update())
    buyer_id = (
        purchase.person_id
        if purchase and purchase.slot_id is not None
        else db.get(CheckoutIntent, purchase.intent_id).person_id
        if purchase
        else None
    )
    if not purchase or buyer_id != person.id:
        raise HTTPException(404, "Purchase unavailable")
    if person.email_proven_at is None:
        raise HTTPException(403, "Confirm your email using a fresh sign-in link first")
    return purchase


def claim_rate(db, person):
    """One persistent counter per person and hour for every claim step (single or bulk)."""
    window = int(datetime.now(UTC).timestamp()) // 3600
    statement = insert(RateBucket).values(
        key=digest("claim:" + str(person.id)), window=window, count=1
    )
    count = db.scalar(
        statement.on_conflict_do_update(
            index_elements=["key", "window"], set_={"count": RateBucket.count + 1}
        ).returning(RateBucket.count)
    )
    if count > 30:
        raise HTTPException(429, "Please try again later")


def claim_lock(db, person):
    """Single and bulk claims share the rate row but otherwise lock in different orders.

    Serialize a person's claim steps before either path takes purchase or rate-row locks;
    keep authorization, proof rotation and rate counting in their existing order.
    """
    key = int(digest("claim-lock:" + str(person.id))[:15], 16)
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def own_purchase(db, person, purchase_id, *, rate_checked=False):
    claim_lock(db, person)
    purchase = authorize_purchase(db, person, purchase_id)
    if not rate_checked:
        claim_rate(db, person)
    return purchase


def prepare_claim(db, person, purchase_id, *, rate_checked=False):
    purchase = own_purchase(db, person, purchase_id, rate_checked=rate_checked)
    if db.scalar(select(Ownership.id).where(Ownership.purchase_id == purchase.id)):
        raise HTTPException(409, "This rei has already been claimed")
    now = datetime.now(UTC)
    db.execute(
        update(ClaimProof)
        .where(ClaimProof.purchase_id == purchase.id, ClaimProof.used_at.is_(None))
        .values(used_at=now)
    )
    raw = secrets.token_urlsafe(32)
    db.add(
        ClaimProof(
            token_hash=digest(raw),
            purchase_id=purchase.id,
            person_id=person.id,
            expires_at=now + timedelta(minutes=15),
        )
    )
    return raw


def confirm_claim(db, settings, person, purchase_id, raw, *, rate_checked=False):
    purchase = own_purchase(db, person, purchase_id, rate_checked=rate_checked)
    proof = db.get(ClaimProof, digest(raw))
    now = datetime.now(UTC)
    if (
        not proof
        or proof.purchase_id != purchase.id
        or proof.person_id != person.id
        or proof.used_at is not None
        or proof.expires_at <= now
    ):
        raise HTTPException(409, "This claim link is unavailable; start again from You")
    # Fresh provider read on explicit confirmation; a worker result cannot grant ownership.
    reason = reconcile(db, settings, purchase)
    if reason != "eligible":
        return None, reason  # Caller commits the audit and hold, not ownership.
    unit = db.scalar(
        select(Vessel).where(Vessel.id == purchase.vessel_id).with_for_update(of=Vessel)
    )
    if unit.state != "sold" or db.scalar(
        select(Ownership.id).where(Ownership.vessel_id == unit.id)
    ):
        return None, "unit_not_claimable"
    db.add(Ownership(vessel_id=unit.id, purchase_id=purchase.id, person_id=person.id))
    proof.used_at, unit.state = now, "claimed"
    return unit.chip_id, "claimed"


def own_order(db, person, order_id):
    """One online order of this proven person; the bulk step counts once against the rate."""
    claim_lock(db, person)
    order = db.get(OnlineOrder, order_id)
    if not order or order.person_id != person.id:
        raise HTTPException(404, "Order unavailable")
    if person.email_proven_at is None:
        raise HTTPException(403, "Confirm your email using a fresh sign-in link first")
    claim_rate(db, person)
    return order


def order_claimables(db, person, order):
    """Assigned, unclaimed purchases of one online order bound to this person, in slot order.

    Slots without a purchase (awaiting packing, hold, review) are never part of a bulk claim."""
    return db.scalars(
        select(Purchase)
        .join(OnlineSlot, Purchase.slot_id == OnlineSlot.id)
        .outerjoin(Ownership, Ownership.purchase_id == Purchase.id)
        .where(
            OnlineSlot.order_id == order.id,
            Purchase.person_id == person.id,
            Ownership.id.is_(None),
        )
        .order_by(OnlineSlot.line_id, OnlineSlot.slot_index)
    ).all()


def bulk_proof_hash(raw, purchase_id):
    """One secret per confirmation, one proof row per purchase; never usable on /claim/{id}."""
    return digest(f"{raw}:{purchase_id}")


def prepare_bulk_claim(db, person, order_id):
    """One one-use secret covering every currently claimable purchase of one order."""
    order = own_order(db, person, order_id)
    purchases = [
        authorize_purchase(db, person, purchase.id)
        for purchase in order_claimables(db, person, order)
    ]
    if not purchases:
        raise HTTPException(409, "Nothing in this order is ready to claim")
    now = datetime.now(UTC)
    raw = secrets.token_urlsafe(32)
    for purchase in purchases:
        db.execute(
            update(ClaimProof)
            .where(ClaimProof.purchase_id == purchase.id, ClaimProof.used_at.is_(None))
            .values(used_at=now)
        )
        db.add(
            ClaimProof(
                token_hash=bulk_proof_hash(raw, purchase.id),
                purchase_id=purchase.id,
                person_id=person.id,
                expires_at=now + timedelta(minutes=15),
            )
        )
    return raw, purchases


def confirm_bulk_claim(db, settings, person, order_id, raw):
    """All-or-nothing: every covered purchase gets its own fresh provider check; ownership is
    written only when all of them pass, otherwise none is claimed and the audit rows remain.

    Returns (chips, results, skipped): chips of the newly claimed units (empty on failure),
    one (purchase, reason) per covered purchase, and purchases of the order that were assigned
    after this confirmation was prepared (left for a later claim)."""
    order = own_order(db, person, order_id)
    now = datetime.now(UTC)
    covered, skipped = [], []
    for purchase in order_claimables(db, person, order):
        purchase = authorize_purchase(db, person, purchase.id)
        proof = db.get(ClaimProof, bulk_proof_hash(raw, purchase.id))
        if proof is None:
            skipped.append(purchase)
            continue
        if (
            proof.purchase_id != purchase.id
            or proof.person_id != person.id
            or proof.used_at is not None
            or proof.expires_at <= now
        ):
            raise HTTPException(409, "This claim link is unavailable; start again from You")
        covered.append((purchase, proof))
    if not covered:
        raise HTTPException(409, "This claim link is unavailable; start again from You")
    # Fresh provider read for each purchase on explicit confirmation, before any ownership.
    results = [(purchase, reconcile(db, settings, purchase)) for purchase, _ in covered]
    if any(reason != "eligible" for _, reason in results):
        return [], results, skipped  # Caller commits the audits and holds, not ownership.
    # Lock and verify every unit before writing any ownership, so a late failure leaves
    # nothing to commit: the session holds no Ownership rows and no state change yet.
    units = []
    for index, (purchase, _) in enumerate(covered):
        unit = db.scalar(
            select(Vessel)
            .where(Vessel.id == purchase.vessel_id)
            .with_for_update(of=Vessel)
            .execution_options(populate_existing=True)
        )
        if unit.state != "sold" or db.scalar(
            select(Ownership.id).where(Ownership.vessel_id == unit.id)
        ):
            results[index] = (purchase, "unit_not_claimable")
            return [], results, skipped
        units.append(unit)
    chips = []
    for (purchase, proof), unit in zip(covered, units, strict=True):
        db.add(Ownership(vessel_id=unit.id, purchase_id=purchase.id, person_id=person.id))
        proof.used_at, unit.state = now, "claimed"
        chips.append(unit.chip_id)
    return chips, results, skipped


def reconcile_late_receipt(db, settings, receipt):
    """Only re-open late-delivery holds after current provider payment proof."""
    import json

    from app.checkout import process_receipt
    from app.commerce import receipt_cipher
    from app.models import CommerceNote

    if receipt.status != "review" or receipt.reason != "payment_time_requires_reconciliation":
        return "not_a_late_receipt"
    if not receipt.payload or receipt.expires_at <= datetime.now(UTC):
        return "receipt_expired"
    payload = json.loads(receipt_cipher(settings).decrypt(receipt.payload.encode()))
    from app.privacy import erased_since, normalized_email

    buyer = normalized_email(payload.get("email") or "")
    if buyer and erased_since(db, settings, buyer, receipt.created_at):
        # Erased after this receipt arrived: no provider read, no reprocessing, staff review only.
        receipt.reason = "buyer_erased"
        return receipt.reason
    line = payload["line_items"][0]
    props = {p["name"]: p["value"] for p in line["properties"]}
    intent = db.scalar(
        select(CheckoutIntent).where(CheckoutIntent.token_hash == digest(props["_rei_intent"]))
    )
    if not intent or intent.shop != settings.shopify_shop_domain or receipt.shop != intent.shop:
        return "invalid_intent"
    unit = db.get(Vessel, intent.vessel_id)
    try:
        order = fetch_order(settings, receipt.order_id)
        reason = validate_order(settings, order, intent, line["id"], unit.chip_id, receipt.order_id)
    except AdminUnavailable as exc:
        reason = str(exc)
    if reason != "eligible":
        return reason
    transaction = next(
        t
        for t in order["transactions"]
        if t["kind"] in {"SALE", "CAPTURE"} and t["status"] == "SUCCESS"
    )
    receipt.status = "pending"
    result = process_receipt(
        db, settings, receipt, verified_paid_at=datetime.fromisoformat(transaction["processedAt"])
    )
    db.add(
        CommerceNote(
            receipt_id=receipt.id,
            operator="registry-reconciliation",
            reference="verified-current-order",
            action="late_payment_checked",
        )
    )
    return result
