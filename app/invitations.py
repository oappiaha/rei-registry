"""Read-only invitation and calendar artifacts for the signed-in RSVP holder."""

from datetime import UTC, datetime

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.events import render_night
from app.identity import header_viewer, person_for
from app.models import RSVP, Event

HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'",
}


def calendar_text(value):
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def fold_line(value):
    """RFC5545 folds at 75 octets without splitting a UTF-8 code point."""
    rows, line = [], ""
    for char in value:
        if len((line + char).encode("utf-8")) > 75:
            rows.append(line)
            line = " "
        line += char
    rows.append(line)
    return "\r\n".join(rows)


def calendar(event):
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//rei by Rei//Registry//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{event.id}@registry.reibyrei.com",
        "DTSTAMP:" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"),
        "DTSTART:" + event.starts_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ"),
        *(
            ["DTEND:" + event.ends_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")]
            if event.ends_at
            else []
        ),
        "SUMMARY:" + calendar_text(event.name),
        "LOCATION:" + calendar_text(event.public_location),
        "DESCRIPTION:Your invitation is in the rei registry. Open the garden for details.",
        "STATUS:CONFIRMED",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(fold_line(line) for line in lines) + "\r\n"


def router_for(engine, settings, templates):
    router = APIRouter()

    def show(request, slug, download=False):
        with Session(engine) as db:
            person = person_for(db, request)
            if not person:
                return RedirectResponse("/login", status_code=303, headers=HEADERS)
            event = db.scalar(
                select(Event).join(RSVP).where(Event.slug == slug, RSVP.person_id == person.id)
            )
            if not event:
                return templates.TemplateResponse(
                    request=request,
                    name="invitation-card.html",
                    status_code=404,
                    context={
                        "event": None,
                        "viewer": header_viewer(db, person, settings.active_event),
                    },
                    headers=HEADERS,
                )
            if download:
                return Response(
                    calendar(event),
                    media_type="text/calendar; charset=utf-8",
                    headers={
                        **HEADERS,
                        "Content-Disposition": 'attachment; filename="rei-night.ics"',
                    },
                )
            return templates.TemplateResponse(
                request=request,
                name="invitation-card.html",
                context={
                    "event": event,
                    "person": person,
                    "date": render_night(event),
                    "viewer": header_viewer(db, person, settings.active_event),
                },
                headers=HEADERS,
            )

    @router.get("/invitation/{slug}")
    def invitation(request: Request, slug: str):
        return show(request, slug)

    @router.get("/calendar/{slug}.ics")
    def download(request: Request, slug: str):
        return show(request, slug, True)

    return router
