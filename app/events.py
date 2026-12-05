"""Trusted local event operations. Local database access is the authorization boundary.

Operator and reference are audit labels. Every write is one transaction: full validation,
reference lock, exact-retry replay, Event row lock, mutation, then one audit row.
"""

import hashlib
import json
import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from sqlalchemy import delete, func, select, text

from app.models import RSVP, Colorway, Event, EventColorway, EventOperation, Pull

ACTIONS = ("create", "set_catalog", "set_rsvps", "set_state", "set_details")
TRANSITIONS = {("announced", "open"), ("open", "closed")}
SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
DEFAULT_TIMEZONE = "America/New_York"


class OperationRejected(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def now():
    return datetime.now(UTC)


def reject(reason):
    raise OperationRejected(reason)


def label(value, limit, field):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        reject("invalid_" + field)
    return value


def slug(value, field="slug", limit=100):
    if not isinstance(value, str) or len(value) > limit or not SLUG.fullmatch(value):
        reject("invalid_" + field)
    return value


def zone_for(name):
    if not isinstance(name, str) or name not in available_timezones():
        reject("unknown_timezone")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        reject("unknown_timezone")


def parse_starts_at(value, zone, field="starts_at"):
    """Timezone-aware ISO 8601 whose explicit offset is what the zone uses at that instant.

    Nonexistent (DST gap) wall times and wrong offsets are rejected; during a fold the
    supplied offset selects the instant."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        reject("invalid_" + field)
    if moment.tzinfo is None or moment.utcoffset() is None:
        reject("naive_" + field)
    try:
        # Years at the datetime limits parse but cannot be converted between zones.
        local, utc = moment.astimezone(zone), moment.astimezone(UTC)
    except (OverflowError, ValueError):
        reject("invalid_" + field)
    if local.utcoffset() != moment.utcoffset():
        reject("offset_mismatch")
    return utc


def zone_or_utc(name):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return UTC


def local_start(event):
    return event.starts_at.astimezone(zone_or_utc(event.timezone))


def render_date(event):
    return local_start(event).strftime("%b %d")


def render_night(event):
    local = local_start(event)
    if event.ends_at is not None:
        end = event.ends_at.astimezone(zone_or_utc(event.timezone))

        def clock(value):
            return value.strftime("%I:%M").lstrip("0").removesuffix(":00")

        left = clock(local)
        if local.date() != end.date() or local.strftime("%Z %p") != end.strftime("%Z %p"):
            left += local.strftime(" %p %Z")
        right = clock(end) + end.strftime(" %p %Z")
        if local.date() != end.date():
            right = end.strftime("%b %d · ") + right
        return local.strftime("%b %d · ") + left + "–" + right
    return local.strftime("%b %d · %I:%M %p ") + (local.strftime("%Z") or "UTC")


def public_location(event):
    details = [event.private_venue, event.private_location] if event.venue_announced else []
    details = [part for part in details if part]
    return " · ".join([*(details or ["venue to be announced"]), event.city])


def detail_params(params):
    result = {}
    for key, limit in (
        ("name", 150),
        ("city", 100),
        ("private_venue", 200),
        ("private_location", 300),
    ):
        if key in params:
            value = params[key]
            if key.startswith("private_") and value == "":
                result[key] = value
            else:
                result[key] = label(value, limit, key)
    for key in ("starts_at", "ends_at"):
        if key in params:
            if key == "ends_at" and params[key] is None:
                result[key] = None
            else:
                zone = zone_for(params.get("timezone"))
                parse_starts_at(params[key], zone, key)
                result[key] = params[key]
    if "timezone" in params:
        zone_for(params["timezone"])
        result["timezone"] = params["timezone"]
    if "venue_announced" in params:
        if not isinstance(params["venue_announced"], bool):
            reject("invalid_venue_announced")
        result["venue_announced"] = params["venue_announced"]
    return result


def set_details(db, event, params):
    values = {k: v for k, v in params.items() if k != "slug"}
    for key in ("starts_at", "ends_at"):
        if values.get(key) is not None:
            values[key] = parse_starts_at(values[key], zone_for(values["timezone"]), key)
    start = values.get("starts_at", event.starts_at)
    end = values.get("ends_at", event.ends_at)
    if end is not None and end <= start:
        reject("ends_not_after_start")
    changed = any(getattr(event, k) != v for k, v in values.items())
    for key, value in values.items():
        setattr(event, key, value)
    return "applied" if changed else "noop"


def advisory_key(scope, value):
    digest = hashlib.sha256(f"{scope}:{value}".encode()).digest()[:8]
    return int.from_bytes(digest, "big", signed=True)


def lock(db, scope, value):
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": advisory_key(scope, value)})


def catalog_slugs(db, event):
    return list(
        db.scalars(
            select(Colorway.slug)
            .join(EventColorway, EventColorway.colorway_id == Colorway.id)
            .where(EventColorway.event_id == event.id)
            .order_by(Colorway.slug)
        )
    )


def snapshot(db, event):
    return {
        "slug": event.slug,
        "name": event.name,
        "city": event.city,
        "starts_at": event.starts_at.astimezone(UTC).isoformat(),
        "ends_at": event.ends_at.astimezone(UTC).isoformat() if event.ends_at else None,
        "private_venue": event.private_venue,
        "private_location": event.private_location,
        "venue_announced": event.venue_announced,
        "local": render_night(event),
        "timezone": event.timezone,
        "state": event.state,
        "accepting_rsvps": event.accepting_rsvps,
        "catalog": catalog_slugs(db, event),
    }


def normalize(action, params):
    """Format validation only; no clock or database state so an exact retry stays exact."""
    if action == "create":
        zone = zone_for(params.get("timezone"))
        parse_starts_at(params.get("starts_at"), zone)
        return {
            "slug": slug(params.get("slug")),
            "name": label(params.get("name"), 150, "name"),
            "city": label(params.get("city"), 100, "city"),
            "starts_at": params["starts_at"],
            "timezone": params["timezone"],
            **detail_params(params),
        }
    normalized = {"slug": slug(params.get("slug"))}
    if action == "set_details":
        normalized.update(detail_params(params))
        if len(normalized) == 1:
            reject("empty_details")
    elif action == "set_catalog":
        colorways = params.get("colorways")
        if not isinstance(colorways, list) or len(colorways) > 500:
            reject("invalid_colorways")
        colorways = [slug(item, "colorway", 120) for item in colorways]
        if len(set(colorways)) != len(colorways):
            reject("duplicate_colorway")
        normalized["colorways"] = colorways
    elif action == "set_rsvps":
        if not isinstance(params.get("enabled"), bool):
            reject("invalid_enabled")
        normalized["enabled"] = params["enabled"]
    elif action == "set_state":
        if params.get("state") not in {"open", "closed"}:
            reject("invalid_state")
        normalized["state"] = params["state"]
    else:
        reject("unknown_action")
    return normalized


def fingerprint_for(action, operator, params):
    document = {"action": action, "operator": operator, "params": params}
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def operate(db, action, reference, operator, params):
    operator = label(operator, 100, "operator")
    reference = label(reference, 200, "reference")
    params = normalize(action, params)
    fingerprint = fingerprint_for(action, operator, params)
    lock(db, "event-operation", reference)
    prior = db.scalar(select(EventOperation).where(EventOperation.reference == reference))
    if prior is not None:
        if prior.fingerprint != fingerprint:
            reject("reference_conflict")
        return {
            "status": "replayed",
            "action": prior.action,
            "result": prior.result,
            "reference": reference,
            "event": json.loads(prior.after),
        }
    if action == "create":
        lock(db, "event-slug", params["slug"])
        if db.scalar(select(Event.id).where(Event.slug == params["slug"])) is not None:
            reject("slug_exists")
        starts_at = parse_starts_at(params["starts_at"], zone_for(params["timezone"]))
        if starts_at <= now():
            reject("starts_in_past")
        event = Event(
            slug=params["slug"],
            name=params["name"],
            city=params["city"],
            starts_at=starts_at,
            timezone=params["timezone"],
            state="announced",
            accepting_rsvps=False,
        )
        # Explicit defaults are needed before the first INSERT.
        event.private_venue = ""
        event.private_location = ""
        event.venue_announced = False
        set_details(db, event, detail_params(params))
        db.add(event)
        db.flush()
        before, result = None, "applied"
    else:
        # Same Event row lock the RSVP and pull routes take; they never wait on our advisory keys.
        event = db.scalar(select(Event).where(Event.slug == params["slug"]).with_for_update())
        if event is None:
            reject("unknown_event")
        before = snapshot(db, event)
        result = APPLY[action](db, event, params)
        db.flush()
    after = snapshot(db, event)
    db.add(
        EventOperation(
            reference=reference,
            event_id=event.id,
            action=action,
            operator=operator,
            fingerprint=fingerprint,
            before=json.dumps(before, sort_keys=True),
            after=json.dumps(after, sort_keys=True),
            result=result,
        )
    )
    db.flush()
    return {"status": result, "action": action, "reference": reference, "event": after}


def set_catalog(db, event, params):
    if event.state == "closed":
        reject("event_closed")
    wanted = params["colorways"]
    if not wanted:
        if event.state == "open":
            reject("open_requires_catalog")
        if event.accepting_rsvps:
            reject("intake_requires_catalog")
    colors = {
        color.slug: color for color in db.scalars(select(Colorway).where(Colorway.slug.in_(wanted)))
    }
    if len(colors) != len(wanted):
        reject("unknown_colorway")
    if sorted(wanted) == catalog_slugs(db, event):
        return "noop"
    # Mappings only; saved pulls, journal, purchases and ownership are never touched.
    db.execute(delete(EventColorway).where(EventColorway.event_id == event.id))
    for item in wanted:
        db.add(EventColorway(event_id=event.id, colorway_id=colors[item].id))
    return "applied"


def set_rsvps(db, event, params):
    if event.state == "closed":
        reject("event_closed")
    if event.accepting_rsvps == params["enabled"]:
        return "noop"
    if params["enabled"]:
        if event.state != "announced":
            reject("requires_announced")
        if event.starts_at <= now():
            reject("starts_in_past")
        if not catalog_slugs(db, event):
            reject("intake_requires_catalog")
    event.accepting_rsvps = params["enabled"]
    return "applied"


def set_state(db, event, params):
    target = params["state"]
    if event.state == target:
        return "noop"
    if (event.state, target) not in TRANSITIONS:
        reject("invalid_transition")
    if target == "open" and not catalog_slugs(db, event):
        reject("open_requires_catalog")
    event.state = target
    event.accepting_rsvps = False
    return "applied"


APPLY = {
    "set_details": set_details,
    "set_catalog": set_catalog,
    "set_rsvps": set_rsvps,
    "set_state": set_state,
}


def counts(db, event):
    rsvps = db.scalar(select(func.count()).select_from(RSVP).where(RSVP.event_id == event.id))
    pulls = db.scalar(select(func.count()).select_from(Pull).where(Pull.event_id == event.id))
    return {"rsvps": rsvps, "pulls": pulls}


def list_events(db):
    """Aggregate counts only; never names, emails or identifiers of people."""
    return [
        {**snapshot(db, event), "counts": counts(db, event)}
        for event in db.scalars(select(Event).order_by(Event.starts_at.desc(), Event.slug))
    ]


def show_event(db, slug_value):
    event = db.scalar(select(Event).where(Event.slug == slug(slug_value)))
    if event is None:
        reject("unknown_event")
    operations = db.scalars(
        select(EventOperation)
        .where(EventOperation.event_id == event.id)
        .order_by(EventOperation.created_at.desc(), EventOperation.reference)
        .limit(50)
    ).all()
    return {
        **snapshot(db, event),
        "counts": counts(db, event),
        "operations": [
            {
                "reference": op.reference,
                "action": op.action,
                "operator": op.operator,
                "result": op.result,
                "created_at": op.created_at.astimezone(UTC).isoformat(),
            }
            for op in operations
        ],
    }
