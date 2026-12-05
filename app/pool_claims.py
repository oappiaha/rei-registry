"""Attach a buyer's paid slot to the physical card they explicitly presented.

This creates a Purchase, never Ownership. The caller continues the existing
prepare/confirm claim flow, including its fresh provider check on confirmation.
"""

from fastapi import HTTPException
from sqlalchemy import select

from app.models import CheckoutIntent, Colorway, OnlineOrder, OnlineSlot, Person, Purchase, Vessel
from app.ownership import claim_lock, claim_rate
from app.packing import order_lock, pack_batch


def card_claim_available(db, settings, person, unit):
    """Read-only presentation. The final POST repeats all authoritative checks."""
    if (
        not settings.shopify_pooled_checkout
        or not person
        or not person.email_proven_at
        or person.erased_at
        or not unit
        or not unit.sale_eligible
        or unit.state not in {"unclaimed", "sold"}
    ):
        return False
    existing = db.scalar(select(Purchase).where(Purchase.vessel_id == unit.id))
    if existing:
        intent = db.get(CheckoutIntent, existing.intent_id) if existing.intent_id else None
        return (
            existing.person_id if existing.slot_id else intent and intent.person_id
        ) == person.id
    if unit.state != "unclaimed":
        return False
    color = unit.colorway
    return bool(
        db.scalar(
            select(OnlineSlot.id)
            .join(OnlineOrder, OnlineOrder.id == OnlineSlot.order_id)
            .outerjoin(Purchase, Purchase.slot_id == OnlineSlot.id)
            .where(
                OnlineOrder.person_id == person.id,
                OnlineOrder.shop == settings.shopify_shop_domain,
                OnlineOrder.currency == color.currency,
                OnlineSlot.variant_id == color.shopify_variant_id,
                OnlineSlot.price_cents == color.price_cents,
                OnlineSlot.status == "awaiting_packing",
                Purchase.id.is_(None),
            )
            .limit(1)
        )
    )


def assign_paid_card(db, settings, person, chip_id, *, rate_checked=False) -> Purchase:
    """Caller owns the transaction. Refused packing cannot leave a partial assignment.

    Lock order: person claim advisory lock -> rate -> order advisory lock -> slot
    -> unit (the latter three are shared with staff packing). Do not lock the unit
    before pack_batch: claims take purchase locks before units. Erasure already
    refuses outstanding slots/unclaimed purchases, and the Person is read fresh.
    """
    if not getattr(settings, "shopify_pooled_checkout", False):
        raise HTTPException(404, "Card assignment unavailable")
    if person is None:
        raise HTTPException(404, "Buyer unavailable")
    claim_lock(db, person)
    person = db.scalar(
        select(Person).where(Person.id == person.id).execution_options(populate_existing=True)
    )
    if person is None or person.erased_at is not None:
        raise HTTPException(404, "Buyer unavailable")
    if person.email_proven_at is None:
        raise HTTPException(409, "Confirm your email using a fresh sign-in link first")
    if not rate_checked:
        claim_rate(db, person)
    unit = db.scalar(select(Vessel).where(Vessel.chip_id == chip_id))
    if unit is None:
        raise HTTPException(404, "Card unavailable")
    existing = db.scalar(select(Purchase).where(Purchase.vessel_id == unit.id))
    if existing is not None:
        owner = (
            existing.person_id
            if existing.slot_id is not None
            else db.get(CheckoutIntent, existing.intent_id).person_id
        )
        if owner == person.id:
            return existing  # Includes already claimed own purchases, and legacy purchases.
        raise HTTPException(409, "Card unavailable")
    if not unit.sale_eligible or unit.state != "unclaimed":
        raise HTTPException(409, "Card unavailable")
    color = db.get(Colorway, unit.colorway_id)
    matching = (
        select(OnlineSlot)
        .join(OnlineOrder, OnlineOrder.id == OnlineSlot.order_id)
        .outerjoin(Purchase, Purchase.slot_id == OnlineSlot.id)
        .where(
            OnlineOrder.person_id == person.id,
            OnlineOrder.shop == settings.shopify_shop_domain,
            OnlineOrder.currency == color.currency,
            OnlineSlot.variant_id == color.shopify_variant_id,
            OnlineSlot.price_cents == color.price_cents,
            OnlineSlot.status.in_(["awaiting_packing", "hold"]),
            Purchase.id.is_(None),
        )
    )
    candidates = db.execute(
        matching.with_only_columns(OnlineOrder.shop, OnlineOrder.order_id, OnlineOrder.id)
        .distinct()
        .order_by(OnlineOrder.order_id, OnlineOrder.id)
    ).all()
    held_order = False
    for shop, provider_id, order_id in candidates:
        # Staff packing may have consumed the initially observed slot while we waited.
        # Re-select an unused slot only AFTER the order lock, before any slot/unit lock.
        order_lock(db, shop, provider_id)
        slot = db.scalar(
            matching.where(OnlineSlot.order_id == order_id)
            .order_by(OnlineSlot.line_id, OnlineSlot.slot_index)
            .limit(1)
            .execution_options(populate_existing=True)
        )
        if slot is None:
            continue
        with db.begin_nested() as attempt:
            result = pack_batch(
                db,
                settings,
                [(slot.id, chip_id)],
                "buyer-card",
                f"person:{person.id}",
                notify=False,
            )
            if result["status"] == "held":
                # A refunded/edited old order must not hide a newer paid matching slot.
                # No hold/check mutations survive even if the caller commits a refusal.
                transient = result["reason"].startswith("Current order hold: admin_")
                attempt.rollback()
                if transient:
                    raise HTTPException(503, "Payment verification unavailable; please retry")
                held_order = True
                continue
            return db.scalar(select(Purchase).where(Purchase.slot_id == slot.id))
    if held_order:
        raise HTTPException(409, "Payment requires review before assigning this card")
    raise HTTPException(409, "No matching paid item is available for this card")
