"""Persistent channel catalog. Numbers and keys never change when names do."""

import re
import unicodedata

from sqlalchemy import select

from app.models import EditorialChannel


def channel_view(row):
    return {
        key: getattr(row, key) for key in ("key", "number", "label", "tagline", "color", "version")
    }


def channel_catalog(db):
    return [
        channel_view(row)
        for row in db.scalars(select(EditorialChannel).order_by(EditorialChannel.number))
    ]


def channel_input(data):
    values = {}
    errors = {}
    for key, limit in (("label", 60), ("tagline", 160)):
        raw = unicodedata.normalize("NFC", str(data.get(key, "")))
        values[key] = " ".join(raw.split())
        if len(values[key]) > limit or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
            errors[key] = f"Use up to {limit} characters on one line."
    if not values["label"]:
        errors["label"] = "Add a channel name."
    values["color"] = str(data.get("color", "")).strip().lower() or "#9a9c9a"
    if not re.fullmatch(r"#[0-9a-f]{6}", values["color"]):
        errors["color"] = "Choose a tape color."
    try:
        values["version"] = int(str(data.get("version", "-1")))
    except ValueError:
        values["version"] = -1
    return values, errors


def channel_key(label, number):
    ascii_label = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode()
    return (
        re.sub(r"[^a-z0-9]+", "-", ascii_label.lower()).strip("-")[:40].rstrip("-")
        or f"channel-{number}"
    )
