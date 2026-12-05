"""Trusted operator sale policy. Never edits identity, lifecycle, intents or purchases."""

import hashlib
import json
import re
from urllib.parse import urlsplit

from sqlalchemy import select, text

from app.models import SaleEligibilityAudit, Vessel


class EligibilityError(ValueError):
    pass


def manifest_rows(manifest):
    if not isinstance(manifest, dict) or set(manifest) != {"applied", "reason", "units"}:
        raise EligibilityError("Expected applied, reason and units")
    if manifest["applied"] is not False:
        raise EligibilityError("Use the original unapplied manifest")
    reason = manifest["reason"]
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        raise EligibilityError("A reason of 1–500 characters is required")
    rows = manifest["units"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 1000:
        raise EligibilityError("Expected 1–1000 units")
    chips = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {
            "write_order",
            "handle",
            "unit_number",
            "chip_id",
            "url",
        }:
            raise EligibilityError("Invalid unit identity fields")
        chip = row["chip_id"]
        if not isinstance(chip, str) or not re.fullmatch(r"[a-z2-7]{10}", chip) or chip in chips:
            raise EligibilityError("Invalid or duplicate chip")
        chips.add(chip)
        if not isinstance(row["handle"], str) or not re.fullmatch(
            r"[a-z0-9-]{1,80}", row["handle"]
        ):
            raise EligibilityError("Invalid handle")
        if not isinstance(row["unit_number"], str) or not re.fullmatch(
            r"[1-9][0-9]*", row["unit_number"]
        ):
            raise EligibilityError("Invalid unit number")
        if not isinstance(row["url"], str):
            raise EligibilityError("Invalid chip URL")
        url = urlsplit(row["url"])
        if (
            url.scheme != "https"
            or not url.netloc
            or url.path != "/" + chip
            or url.query
            or url.fragment
            or url.username
        ):
            raise EligibilityError("Chip URL does not match identity")
    return rows


def change_eligibility(db, manifest, *, action, operator, reference, apply=False):
    rows = manifest_rows(manifest)
    if action not in {"exclude", "restore"}:
        raise EligibilityError("Invalid action")
    if not operator.strip() or len(operator) > 100 or not reference.strip() or len(reference) > 200:
        raise EligibilityError("Operator and unique reference required")
    fingerprint = hashlib.sha256(
        json.dumps(
            {"manifest": manifest, "action": action, "operator": operator},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    # Serialize reference reuse, then units in the same order as packing.
    key = int.from_bytes(
        hashlib.sha256(("sale-policy:" + reference).encode()).digest()[:8], "big", signed=True
    )
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
    previous = db.scalar(
        select(SaleEligibilityAudit).where(SaleEligibilityAudit.reference == reference)
    )
    if previous:
        if previous.fingerprint != fingerprint:
            raise EligibilityError("Reference already used for a different operation")
        return {
            "status": "replayed",
            "reference": reference,
            "fingerprint": fingerprint,
            "changes": json.loads(previous.changes),
        }
    units = db.scalars(
        select(Vessel)
        .where(Vessel.chip_id.in_([r["chip_id"] for r in rows]))
        .order_by(Vessel.id)
        .with_for_update(of=Vessel)
        .execution_options(populate_existing=True)
    ).all()
    by_chip = {u.chip_id: u for u in units}
    changes = []
    for row in rows:
        unit = by_chip.get(row["chip_id"])
        if (
            unit is None
            or unit.edition != int(row["unit_number"])
            or unit.colorway.style.slug != row["handle"]
        ):
            raise EligibilityError("Identity mismatch for chip " + row["chip_id"])
        # A restoration only reverses the stated exclusion, never another operator's reason.
        if (
            action == "restore"
            and not unit.sale_eligible
            and unit.sale_exclusion_reason != manifest["reason"]
        ):
            raise EligibilityError("Restoration reason mismatch")
        changes.append(
            {
                "id": str(unit.id),
                "chip_id": unit.chip_id,
                "colorway_id": str(unit.colorway_id),
                "edition": unit.edition,
                "state": unit.state,
                "before": {"eligible": unit.sale_eligible, "reason": unit.sale_exclusion_reason},
                "after": {
                    "eligible": action == "restore",
                    "reason": None if action == "restore" else manifest["reason"],
                },
            }
        )
    if apply:
        for unit in units:
            unit.sale_eligible = action == "restore"
            unit.sale_exclusion_reason = None if unit.sale_eligible else manifest["reason"]
        db.add(
            SaleEligibilityAudit(
                reference=reference,
                operator=operator,
                fingerprint=fingerprint,
                changes=json.dumps(changes, sort_keys=True),
            )
        )
        db.flush()
    return {
        "status": "applied" if apply else "dryrun",
        "reference": reference,
        "fingerprint": fingerprint,
        "changes": changes,
    }
