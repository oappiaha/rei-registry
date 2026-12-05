"""Issuance policy only; paid receipt ingestion/recovery must never call this gate."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import object_session

from app.models import Event, EventColorway


def event_sales_window(settings, event):
    """A named event may sell before doors without changing RSVP/calendar dates.

    An explicit opening applies only to that active event, never to a later event.
    It can advance the opening. A separate finite closing override may extend a
    bounded event's sales without changing invitation/calendar dates. Neither
    override can reopen a closed event or apply to another active event.
    """
    opening = settings.shopify_sales_opens_at
    explicit = bool(
        opening is not None
        and event.slug == settings.active_event == settings.shopify_sales_event_slug
        and opening <= event.starts_at
    )
    closing = settings.shopify_sales_closes_at
    extended_end = (
        closing
        if explicit
        and event.ends_at is not None
        and closing is not None
        and closing > event.ends_at
        else event.ends_at
    )
    return (
        event.state == "open" or (explicit and event.state == "announced"),
        opening if explicit else event.starts_at,
        extended_end,
    )


def sales_open(settings, color, *, db=None, lock=False, at=None):
    """Production requires a bounded open active event containing this colorway.

    Detached catalog objects fail closed in production. Locking issuance shares the
    event row until commit, serializing against staff closing/changing that event.
    Development/test retain historical fixtures; explicit pause applies everywhere.
    """
    paused = settings.shopify_sales_paused
    if paused is True or (paused is None and settings.app_env == "production"):
        return False
    if settings.app_env != "production":
        return True
    db = db if db is not None else object_session(color)
    if db is None:
        return False
    query = (
        select(Event)
        .join(EventColorway, EventColorway.event_id == Event.id)
        .where(Event.slug == settings.active_event, EventColorway.colorway_id == color.id)
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update(read=True, of=Event)
    event = db.scalar(query)
    at = at or datetime.now(UTC)
    if event is None:
        return False
    permitted, starts_at, ends_at = event_sales_window(settings, event)
    return bool(permitted and ends_at is not None and starts_at <= at < ends_at)
