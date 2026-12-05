"""Validated, ordered tape answers. Media lifecycle remains owned by editorial_media."""

import json
from uuid import UUID

from sqlalchemy import select

from app.editorial_media import media_view
from app.models import EditorialClip, EditorialMedia


def clip_views(row):
    return (
        [
            {
                "media_id": str(c.media_id),
                "label": c.label,
                "included": c.included,
                "media": media_view(c.media),
            }
            for c in row.clips
        ]
        if row
        else []
    )


def validate_clips(db, raw):
    """Lock all referenced media in a stable order; failed validation never mutates."""
    try:
        items = json.loads(raw)
        if not isinstance(items, list) or len(items) > 100:
            raise ValueError
        clean = []
        seen = set()
        for item in items:
            if not isinstance(item, dict):
                raise TypeError
            mid = UUID(item["media_id"])
            label = item.get("label", "")
            included = item.get("included", True)
            if (
                mid in seen
                or not isinstance(label, str)
                or len(label) > 80
                or any(ord(c) < 32 for c in label)
                or type(included) is not bool
            ):
                raise ValueError
            clean.append({"media_id": str(mid), "label": label.strip(), "included": included})
            seen.add(mid)
    except (ValueError, TypeError, KeyError, AttributeError):
        return [], {"clips": "Choose up to 100 different answers with short names."}
    assets = (
        {
            str(m.id): m
            for m in db.scalars(
                select(EditorialMedia)
                .where(EditorialMedia.id.in_(seen))
                .order_by(EditorialMedia.id)
                .with_for_update()
            )
        }
        if seen
        else {}
    )
    errors = {}
    for c in clean:
        asset = assets.get(c["media_id"])
        c["media"] = media_view(asset)
        if not asset or asset.status == "cancelled":
            errors["clips"] = "An answer is unavailable. Remove it or upload it again."
    return clean, errors


def store_clips(row, clips):
    existing = {str(c.media_id): c for c in row.clips}
    ordered = []
    for pos, item in enumerate(clips):
        c = existing.get(item["media_id"]) or EditorialClip(media_id=UUID(item["media_id"]))
        c.position, c.label, c.included = pos, item["label"], item["included"]
        ordered.append(c)
    row.clips = ordered
