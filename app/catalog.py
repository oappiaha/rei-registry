"""Strict metadata-only catalog editing. Transaction ownership stays with callers."""

import hashlib
import json
import re
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models import Colorway, Style

STATIC = Path(__file__).resolve().parent / "static"
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")]
Name = Annotated[str, StringConstraints(min_length=1, max_length=100)]


class CatalogError(ValueError):
    pass


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ColorDraft(StrictInput):
    id: str | None
    colorway_slug: Annotated[Slug, Field(max_length=120)]
    colorway_name: Name
    photo_path: Annotated[str, Field(max_length=200)]
    hex: Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]
    designer_notes: Annotated[str, Field(max_length=2000)]
    price_cents: Annotated[int, Field(gt=0, le=2147483647)]
    currency: Literal["USD"]

    @field_validator("photo_path")
    @classmethod
    def local_photo(cls, value):
        if not re.fullmatch(r"/static/[a-zA-Z0-9_/-]+\.(png|jpg|webp)", value):
            raise ValueError("photo must be a local static image")
        relative = value[len("/static/") :]
        if any(part in ("", ".", "..") for part in relative.split("/")):
            raise ValueError("invalid photo path")
        path = (STATIC / relative).resolve()
        if not path.is_relative_to(STATIC.resolve()) or not path.is_file():
            raise ValueError("photo must exist inside static")
        return value


class StyleDraft(StrictInput):
    id: str | None
    product_handle: Annotated[Slug, Field(max_length=80)]
    style_name: Name
    colorways: Annotated[list[ColorDraft], Field(max_length=1000)]


class CatalogDraft(StrictInput):
    kind: Literal["rei-registry-catalog"]
    schema_version: Literal[1] = Field(alias="schema")
    revision: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    styles: Annotated[list[StyleDraft], Field(max_length=1000)]


def load_draft(raw: str) -> CatalogDraft:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise CatalogError("duplicate JSON key")
            result[key] = value
        return result

    if len(raw.encode()) > 1048576:
        raise CatalogError("draft exceeds 1 MiB")
    data = json.loads(raw, object_pairs_hook=unique)
    if isinstance(data, dict) and data.get("kind") == "rei-bulk-review":
        raise CatalogError("rei-bulk-review is not an editable registry catalog")
    if not isinstance(data, dict) or type(data.get("schema")) is not int:
        raise CatalogError("schema must be integer 1")
    return CatalogDraft.model_validate(data)


def _rows(db):
    db.execute(text("SELECT pg_advisory_xact_lock(72634902)"))
    styles = list(
        db.scalars(
            select(Style)
            .order_by(Style.slug)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    colors = list(
        db.scalars(
            select(Colorway)
            .order_by(Colorway.slug)
            .with_for_update(of=Colorway)
            .execution_options(populate_existing=True)
        )
    )
    return styles, colors


def _document(styles, colors):
    entries = []
    mappings = []
    for style in styles:
        children = []
        mappings.append([str(style.id), style.shopify_product_id])
        for color in colors:
            if color.style_id != style.id:
                continue
            children.append(
                {
                    "id": str(color.id),
                    "colorway_slug": color.slug,
                    "colorway_name": color.name,
                    "photo_path": color.photo_path,
                    "hex": color.hex,
                    "designer_notes": color.designer_notes,
                    "price_cents": color.price_cents,
                    "currency": color.currency,
                }
            )
            mappings.append([str(color.id), color.shopify_variant_id])
        entries.append(
            {
                "id": str(style.id),
                "product_handle": style.slug,
                "style_name": style.name,
                "colorways": children,
            }
        )
    digest = hashlib.sha256(
        json.dumps([entries, mappings], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {"kind": "rei-registry-catalog", "schema": 1, "revision": digest, "styles": entries}


def export_catalog(db: Session) -> dict:
    return _document(*_rows(db))


def edit_catalog(db: Session, draft: CatalogDraft, *, apply: bool = False) -> dict:
    """Validate whole batch before writing; caller must commit/rollback its transaction."""
    # Revalidate even constructed/mutated model instances, including current asset existence.
    draft = load_draft(draft.model_dump_json(by_alias=True))
    styles, colors = _rows(db)
    if draft.revision != _document(styles, colors)["revision"]:
        raise CatalogError("stale catalog revision; export again and reconcile")
    by_style = {s.slug: s for s in styles}
    by_color = {c.slug: c for c in colors}
    seen_styles, seen_colors = set(), set()
    operations = []
    counts = {
        "created_styles": 0,
        "created_colorways": 0,
        "updated_styles": 0,
        "updated_colorways": 0,
    }

    def identity(identifier, existing):
        if existing is None:
            if identifier is not None:
                raise CatalogError("unknown immutable identifier")
        elif identifier != str(existing.id):
            raise CatalogError("identifier mismatch; export existing records before editing")
        if identifier is not None:
            UUID(identifier)

    for item in draft.styles:
        if item.product_handle in seen_styles:
            raise CatalogError("duplicate product handle")
        seen_styles.add(item.product_handle)
        style = by_style.get(item.product_handle)
        identity(item.id, style)
        if not item.style_name.strip():
            raise CatalogError("blank style name")
        if style is None:
            style = Style(slug=item.product_handle, name=item.style_name)
            counts["created_styles"] += 1
        elif style.name != item.style_name:
            counts["updated_styles"] += 1
        operations.append((style, {"name": item.style_name}))
        names = {c.name: c.slug for c in colors if c.style_id == style.id}
        for child in item.colorways:
            if child.colorway_slug in seen_colors:
                raise CatalogError("duplicate colorway slug")
            seen_colors.add(child.colorway_slug)
            color = by_color.get(child.colorway_slug)
            identity(child.id, color)
            if color is not None and color.style_id != style.id:
                raise CatalogError("colorway parent is immutable")
            if not child.colorway_name.strip():
                raise CatalogError("blank colorway name")
            if child.colorway_name in names and names[child.colorway_name] != child.colorway_slug:
                raise CatalogError("duplicate colorway name within style")
            names[child.colorway_name] = child.colorway_slug
            values = {
                "name": child.colorway_name,
                "photo_path": child.photo_path,
                "hex": child.hex,
                "designer_notes": child.designer_notes,
                "price_cents": child.price_cents,
                "currency": child.currency,
            }
            if color is None:
                color = Colorway(slug=child.colorway_slug, style=style)
                counts["created_colorways"] += 1
            else:
                if color.shopify_variant_id is not None and color.price_cents != child.price_cents:
                    raise CatalogError("mapped price change requires verified mapping workflow")
                if any(getattr(color, k) != v for k, v in values.items()):
                    counts["updated_colorways"] += 1
            operations.append((color, values))
    if apply:
        for row, values in operations:
            for key, value in values.items():
                setattr(row, key, value)
            db.add(row)
        db.flush()
    return {"status": "applied" if apply else "dry_run", **counts}
