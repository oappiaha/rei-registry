"""Strict, atomic, retry-safe local mint/adoption. Never changes Shopify stock."""

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select, text

from app.models import Colorway, Event, EventColorway, InventoryBatch, Style, Vessel
from app.sales import event_sales_window
from app.shopify_admin import VARIANT_QUERY, money, query

Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=80)]
Label = Annotated[str, StringConstraints(min_length=1, max_length=100)]
Positive = Annotated[int, Field(strict=True, gt=0, le=9223372036854775807)]


class UnitInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chip_id: Annotated[str, StringConstraints(pattern=r"^[a-z2-7]{10}$")]
    edition: Annotated[int, Field(strict=True, gt=0, le=2147483647)]
    season: Label
    birthplace: Label
    designer_notes: Annotated[str, StringConstraints(max_length=2000)] = ""


class CatalogInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    batch: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,100}$")]
    shop: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]*\.myshopify\.com$")]
    style_slug: Slug
    style_name: Label
    product_id: Positive
    colorway_slug: Slug
    colorway_name: Label
    variant_id: Positive
    price_cents: Annotated[int, Field(strict=True, gt=0, le=2147483647)]
    currency: Annotated[str, StringConstraints(pattern=r"^USD$")]
    designer_notes: Annotated[str, StringConstraints(max_length=2000)] = ""
    hex: Annotated[str, StringConstraints(pattern=r"^#[a-fA-F0-9]{6}$")]
    # Retired input retained for exact replay of historical manifests; never displayed.
    feeling: Annotated[str, StringConstraints(max_length=2000)] = ""
    photo_path: Annotated[
        str, StringConstraints(pattern=r"^/static/[a-zA-Z0-9_/-]+\.(png|webp|jpg)$", max_length=200)
    ]
    units: list[UnitInput] = Field(min_length=1, max_length=1000)


def commerce_readiness(db, settings):
    """Read-only, quantity-neutral readiness for the configured event catalog.

    A colorway needs at least one currently unclaimed physical unit and an immutable
    Shopify variant mapping.  This deliberately does not guess how many units the event
    should carry; the operator supplies the real inventory plan.
    """
    blockers = []
    paused = settings.shopify_sales_paused
    effective_pause = paused is True or (paused is None and settings.app_env == "production")
    sale = {
        "checkout_enabled": settings.shopify_checkout_enabled,
        "payment_mode": settings.shopify_payment_mode,
        "sales_paused": effective_pause,
    }
    if effective_pause:
        blockers.append({"code": "sales_paused"})
    if not settings.shopify_checkout_enabled:
        blockers.append({"code": "checkout_closed"})
    event = db.scalar(select(Event).where(Event.slug == settings.active_event))
    if event is None:
        blockers.append({"code": "active_event_missing"})
        return {
            "status": "blocked",
            "event": {"slug": settings.active_event, "state": None},
            "sale": sale,
            "catalog": {"colorways": 0, "physical_units": 0, "available_units": 0},
            "colorways": [],
            "blockers": blockers,
        }
    permitted, sale_start, sale_end = event_sales_window(settings, event)
    sale["opens_at"] = sale_start.isoformat()
    sale["ends_at"] = sale_end.isoformat() if sale_end else None
    if not permitted:
        blockers.append({"code": "event_sale_not_open", "state": event.state})
    if settings.app_env == "production":
        at = datetime.now(UTC)
        if sale_end is None:
            blockers.append({"code": "event_end_missing"})
        elif not sale_start <= at < sale_end:
            blockers.append({"code": "outside_sale_window"})
    colors = db.scalars(
        select(Colorway)
        .join(EventColorway, EventColorway.colorway_id == Colorway.id)
        .where(EventColorway.event_id == event.id)
        .order_by(Colorway.slug)
    ).all()
    if not colors:
        blockers.append({"code": "event_catalog_empty"})
    rows = []
    physical_total = available_total = 0
    for color in colors:
        physical = db.scalar(
            select(func.count()).select_from(Vessel).where(Vessel.colorway_id == color.id)
        )
        available = db.scalar(
            select(func.count())
            .select_from(Vessel)
            .where(
                Vessel.colorway_id == color.id,
                Vessel.state == "unclaimed",
                Vessel.sale_eligible.is_(True),
            )
        )
        physical_total += physical
        available_total += available
        row_blockers = []
        if not color.shopify_variant_id:
            row_blockers.append("missing_variant_mapping")
            blockers.append({"code": "missing_variant_mapping", "colorway": color.slug})
        if color.price_cents <= 0:
            row_blockers.append("invalid_price")
            blockers.append({"code": "invalid_price", "colorway": color.slug})
        if color.currency != "USD":
            row_blockers.append("unsupported_currency")
            blockers.append({"code": "unsupported_currency", "colorway": color.slug})
        if physical == 0:
            row_blockers.append("missing_physical_units")
            blockers.append({"code": "missing_physical_units", "colorway": color.slug})
        elif available == 0:
            row_blockers.append("no_available_units")
            blockers.append({"code": "no_available_units", "colorway": color.slug})
        rows.append(
            {
                "slug": color.slug,
                "variant_mapped": bool(color.shopify_variant_id),
                "physical_units": physical,
                "available_units": available,
                "blockers": row_blockers,
            }
        )
    return {
        "status": "ready" if not blockers else "blocked",
        "event": {"slug": event.slug, "state": event.state},
        "sale": sale,
        "catalog": {
            "colorways": len(colors),
            "physical_units": physical_total,
            "available_units": available_total,
        },
        "colorways": rows,
        "blockers": blockers,
    }


def verify_variant(settings, item, *, allow_draft=False):
    if allow_draft and settings.shopify_checkout_enabled:
        raise ValueError("Draft mapping requires checkout disabled")
    data = query(settings, VARIANT_QUERY, {"id": f"gid://shopify/ProductVariant/{item.variant_id}"})
    variant = data["productVariant"]
    if (
        data["shop"]["currencyCode"] != item.currency
        or not variant
        or variant["id"] != f"gid://shopify/ProductVariant/{item.variant_id}"
        or variant["product"]["id"] != f"gid://shopify/Product/{item.product_id}"
        or variant["product"]["status"] not in (("ACTIVE", "UNLISTED", "DRAFT") if allow_draft else ("ACTIVE", "UNLISTED"))
        or money(
            {"shopMoney": {"amount": variant["price"], "currencyCode": item.currency}},
            item.currency,
        )
        != item.price_cents
    ):
        raise ValueError("Shopify variant, product, status or price differs from manifest")


def import_batch(db, settings, item):
    if item.shop != settings.shopify_shop_domain:
        raise ValueError("Manifest shop does not match configured shop")
    if len({u.chip_id for u in item.units}) != len(item.units) or len(
        {u.edition for u in item.units}
    ) != len(item.units):
        raise ValueError("Duplicate chip or edition in batch")
    # One catalog lock serializes overlapping batches and different batch keys.
    db.execute(text("SELECT pg_advisory_xact_lock(72634902)"))
    # Omit empty new fields so historical manifests retain their exact replay hash.
    content = item.model_dump()
    if not content["designer_notes"]:
        content.pop("designer_notes")
    for unit in content["units"]:
        if not unit["designer_notes"]:
            unit.pop("designer_notes")
    fingerprint = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
    prior = db.get(InventoryBatch, item.batch)
    if prior:
        if prior.content_hash != fingerprint:
            raise ValueError("Batch key was already used with different content")
        return {"batch": item.batch, "status": "already_applied", "units": prior.unit_count}
    style = db.scalar(select(Style).where(Style.slug == item.style_slug))
    if style:
        if style.name != item.style_name or style.shopify_product_id not in (None, item.product_id):
            raise ValueError("Existing style mapping differs")
        if style.shopify_product_id is None:
            if db.scalar(
                select(Vessel.id).join(Colorway).where(Colorway.style_id == style.id).limit(1)
            ):
                raise ValueError(
                    "Unmapped style already has physical units; reconcile before mapping"
                )
            style.shopify_product_id = item.product_id
    else:
        style = Style(
            slug=item.style_slug, name=item.style_name, shopify_product_id=item.product_id
        )
        db.add(style)
        db.flush()
    values = {
        "style_id": style.id,
        "slug": item.colorway_slug,
        "name": item.colorway_name,
        "hex": item.hex,
        "designer_notes": item.designer_notes,
        "price_cents": item.price_cents,
        "currency": item.currency,
        "photo_path": item.photo_path,
        "shopify_variant_id": item.variant_id,
    }
    color = db.scalar(select(Colorway).where(Colorway.slug == item.colorway_slug))
    if color:
        if "designer_notes" not in item.model_fields_set:
            values.pop("designer_notes")
        if color.shopify_variant_id is None:
            if db.scalar(select(Vessel.id).where(Vessel.colorway_id == color.id).limit(1)):
                raise ValueError(
                    "Unmapped colorway already has physical units; reconcile before mapping"
                )
            # The CLI verifies the real variant before this transaction. Only an empty,
            # otherwise exact prelaunch catalog entry may adopt its initial mapping.
            color.shopify_variant_id = item.variant_id
        if any(getattr(color, k) != v for k, v in values.items()):
            raise ValueError("Existing colorway differs; import cannot overwrite it")
    else:
        color = Colorway(**values, feeling=item.feeling)
        db.add(color)
        db.flush()
    for row in item.units:
        unit = db.scalar(select(Vessel).where(Vessel.chip_id == row.chip_id))
        values = {**row.model_dump(), "colorway_id": color.id}
        if unit:
            if "designer_notes" not in row.model_fields_set:
                values.pop("designer_notes")
            if any(getattr(unit, k) != v for k, v in values.items()):
                raise ValueError("Existing chip mapping differs")
            # Preserve sold/claimed state and birth timestamp on adoption.
        else:
            db.add(Vessel(**values))
            db.flush()
    db.add(InventoryBatch(key=item.batch, content_hash=fingerprint, unit_count=len(item.units)))
    return {"batch": item.batch, "status": "applied", "units": len(item.units)}
