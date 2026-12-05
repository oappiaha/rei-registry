"""Register physical NFC identities before commerce setup; never enables checkout.

Operator-only: register/export a frozen batch, or map it with a provider-verified
CatalogInput. Existing general-import adoption restrictions remain unchanged.
"""

import argparse
import csv
import hashlib
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.inventory import CatalogInput, Label, Slug, UnitInput, verify_variant
from app.models import Colorway, Event, EventColorway, InventoryBatch, Vessel


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: Slug
    name: Label
    style_slug: Slug
    style_name: Label
    price_cents: int = Field(gt=0)
    currency: str = Field(pattern="^USD$")
    units: list[UnitInput] = Field(min_length=1, max_length=1000)


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(pattern=r"^nfc-[a-z0-9-]{1,90}$")
    event: Slug
    entries: list[Entry] = Field(min_length=1, max_length=100)

    def fingerprint(self):
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


def inspect(db, batch, require_registered=False):
    """Must run under the shared inventory transaction lock for writes."""
    prior = db.get(InventoryBatch, batch.key)
    if require_registered and not prior:
        raise ValueError("Batch is not registered")
    if prior and prior.content_hash != batch.fingerprint():
        raise ValueError("Frozen batch changed")
    slugs = [e.slug for e in batch.entries]
    chips = [u.chip_id for e in batch.entries for u in e.units]
    if len(slugs) != len(set(slugs)) or len(chips) != len(set(chips)):
        raise ValueError("Duplicate identity")
    event = db.scalar(select(Event).where(Event.slug == batch.event))
    if not event:
        raise ValueError("Unknown event")
    colors = {
        c.slug: c
        for c in db.scalars(
            select(Colorway).join(EventColorway).where(EventColorway.event_id == event.id)
        )
    }
    for e in batch.entries:
        c = colors.get(e.slug)
        if not c or (c.name, c.style.slug, c.style.name, c.price_cents, c.currency) != (
            e.name,
            e.style_slug,
            e.style_name,
            e.price_cents,
            e.currency,
        ):
            raise ValueError("Catalog does not match approved batch")
        if sorted(u.edition for u in e.units) != list(range(1, len(e.units) + 1)):
            raise ValueError("Initial editions must be consecutive")
        existing = list(db.scalars(select(Vessel).where(Vessel.colorway_id == c.id)))
        if prior:
            expected = {u.chip_id: u.model_dump() for u in e.units}
            if len(existing) != len(expected):
                raise ValueError("Registered quantities differ")
            for unit in existing:
                if unit.chip_id not in expected or any(
                    getattr(unit, k) != v for k, v in expected[unit.chip_id].items()
                ):
                    raise ValueError("Registered identity differs")
        elif existing:
            raise ValueError("Catalog already has physical units")
    return prior, colors


def register(db, settings, batch):
    if settings.shopify_checkout_enabled:
        raise ValueError("Close checkout before registering this initial batch")
    db.execute(text("SELECT pg_advisory_xact_lock(72634902)"))
    prior, colors = inspect(db, batch)
    if prior:
        return "already_registered"
    for e in batch.entries:
        for unit in e.units:
            db.add(Vessel(colorway_id=colors[e.slug].id, **unit.model_dump()))
    db.flush()
    db.add(
        InventoryBatch(
            key=batch.key,
            content_hash=batch.fingerprint(),
            unit_count=sum(len(e.units) for e in batch.entries),
        )
    )
    db.flush()
    return "registered"


def bind_verified(db, settings, batch, mapping):
    """CLI verifies Shopify first; bind only the complete frozen colorway identity set."""
    if settings.shopify_checkout_enabled or mapping.shop != settings.shopify_shop_domain:
        raise ValueError("Shop mismatch or checkout open")
    db.execute(text("SELECT pg_advisory_xact_lock(72634902)"))
    _, colors = inspect(db, batch, require_registered=True)
    e = next((e for e in batch.entries if e.slug == mapping.colorway_slug), None)
    if not e:
        raise ValueError("Mapping outside frozen batch")
    c = colors[e.slug]
    expected = {u.chip_id: u.model_dump() for u in e.units}
    if (
        len(mapping.units) != len(expected)
        or {u.chip_id: u.model_dump() for u in mapping.units} != expected
    ):
        raise ValueError("Mapping changes physical identities")
    comparisons = {
        "name": mapping.colorway_name,
        "hex": mapping.hex,
        "price_cents": mapping.price_cents,
        "currency": mapping.currency,
        "photo_path": mapping.photo_path,
        "designer_notes": mapping.designer_notes,
    }
    if any(getattr(c, k) != v for k, v in comparisons.items()) or (c.style.slug, c.style.name) != (
        mapping.style_slug,
        mapping.style_name,
    ):
        raise ValueError("Mapping changes catalog")
    # A shared style cannot silently acquire a product mapping for unreviewed colorways.
    siblings = list(db.scalars(select(Colorway).where(Colorway.style_id == c.style_id)))
    if len(siblings) != 1:
        raise ValueError("Shared style needs separate reconciliation")
    if c.shopify_variant_id not in (None, mapping.variant_id) or c.style.shopify_product_id not in (
        None,
        mapping.product_id,
    ):
        raise ValueError("Immutable Shopify mapping differs")
    if any(
        u.state != "unclaimed" for u in db.scalars(select(Vessel).where(Vessel.colorway_id == c.id))
    ):
        raise ValueError("Trading units need separate reconciliation")
    c.shopify_variant_id = mapping.variant_id
    c.style.shopify_product_id = mapping.product_id
    db.flush()


def export(db, settings, batch, output):
    _, colors = inspect(db, batch, require_registered=True)
    output.mkdir(parents=True, exist_ok=True)
    rows = []
    for e in batch.entries:
        c = colors[e.slug]
        for u in sorted(e.units, key=lambda u: u.edition):
            rows.append(
                [
                    len(rows) + 1,
                    c.public_name,
                    e.slug,
                    u.edition,
                    len(e.units),
                    u.chip_id,
                    settings.chip_url(u.chip_id),
                    u.season,
                    u.birthplace,
                    "",
                    "",
                ]
            )
    # Headerless, URL-only: each CSV cell is one NFC URL record, not metadata.
    with (output / "AW26-NFC-write.csv").open("w", newline="") as f:
        csv.writer(f).writerows([[r[6]] for r in rows])
    with (output / "AW26-NFC-checklist.csv").open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "write_order",
                "bag",
                "handle",
                "unit_number",
                "quantity",
                "chip_id",
                "url",
                "season",
                "birthplace",
                "written",
                "scan_verified",
            ]
        )
        writer.writerows(rows)
    return len(rows)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["register", "export", "map"])
    p.add_argument("manifest", type=Path)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--output", type=Path)
    p.add_argument("--mapping", type=Path)
    p.add_argument(
        "--allow-draft-mapping",
        action="store_true",
        help="Verify draft products for mapping only; requires checkout disabled",
    )
    a = p.parse_args()
    if a.allow_draft_mapping and a.action != "map":
        p.error("--allow-draft-mapping is only valid for map")
    batch = Batch.model_validate_json(a.manifest.read_text())
    settings = Settings()
    mapping = None
    if a.action == "map":
        if not a.mapping:
            p.error("--mapping required")
        mapping = CatalogInput.model_validate_json(a.mapping.read_text())
        verify_variant(settings, mapping, allow_draft=a.allow_draft_mapping)
    engine = make_engine(settings)
    try:
        with Session(engine) as db:
            if a.action == "export":
                if not a.output:
                    p.error("--output required")
                result = {"exported": export(db, settings, batch, a.output)}
            else:
                result = (
                    {"status": register(db, settings, batch)}
                    if a.action == "register"
                    else {
                        "mapped": (
                            bind_verified(db, settings, batch, mapping) or mapping.colorway_slug
                        )
                    }
                )
                if a.apply:
                    db.commit()
                else:
                    db.rollback()
                result["applied"] = a.apply
            print(json.dumps(result))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
