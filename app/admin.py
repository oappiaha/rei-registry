"""Read-only owner dashboard. No mail payloads, tokens, or provider calls."""

import csv
import io
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import and_, case, func, literal, or_, select, union_all
from sqlalchemy.orm import Session, selectinload

from app.admin_access import is_admin
from app.identity import now, person_for
from app.models import (
    RSVP,
    Colorway,
    Event,
    MagicLink,
    MailJob,
    MarketingContact,
    MarketingJob,
    Person,
    PrivacyErasure,
    Pull,
)
from app.privacy import ERASED, subject_hash

HEADERS = {
    "Cache-Control": "no-store, private",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'self'; style-src 'self'; script-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
}


def guest_query(event_id, erasures=None):
    confirmed = (
        select(
            Person.email.label("email"),
            Person.name.label("name"),
            Person.city.label("city"),
            literal("confirmed").label("status"),
            RSVP.created_at.label("registered_at"),
            Person.room_emails.label("opt_in"),
        )
        .join(RSVP, RSVP.person_id == Person.id)
        .where(RSVP.event_id == event_id, Person.erased_at.is_(None))
    )
    # One most recent request per address, never count a confirmed guest twice.
    pending = (
        select(
            MagicLink.email.label("email"),
            MagicLink.pending_name.label("name"),
            MagicLink.pending_city.label("city"),
            MagicLink.expires_at,
            MagicLink.created_at.label("registered_at"),
            MagicLink.pending_consent.label("opt_in"),
        )
        .where(
            MagicLink.event_id == event_id,
            MagicLink.purpose == "rsvp",
            MagicLink.used_at.is_(None),
            ~or_(
                *(
                    and_(MagicLink.email == email, MagicLink.created_at <= cutoff)
                    for email, cutoff in (erasures or {}).items()
                )
            )
            if erasures
            else literal(True),
            ~MagicLink.email.in_(select(Person.email).join(RSVP).where(RSVP.event_id == event_id)),
            ~MagicLink.email.in_(select(Person.email).where(Person.erased_at.is_not(None))),
        )
        .distinct(MagicLink.email)
        .order_by(MagicLink.email, MagicLink.created_at.desc(), MagicLink.token_hash)
        .subquery()
    )
    requests = select(
        pending.c.email,
        pending.c.name,
        pending.c.city,
        case((pending.c.expires_at > now(), "pending"), else_="expired").label("status"),
        pending.c.registered_at,
        pending.c.opt_in,
    )
    guests = union_all(confirmed, requests).subquery()
    sync = (
        select(func.concat(MarketingJob.operation, ": ", MarketingJob.status))
        .where(MarketingJob.contact_id == MarketingContact.id)
        .order_by(MarketingJob.created_at.desc(), MarketingJob.id)
        .limit(1)
        .correlate(MarketingContact)
        .scalar_subquery()
    )
    pulls = (
        select(func.count())
        .select_from(Pull)
        .join(Person, Person.id == Pull.person_id)
        .where(
            Person.email == guests.c.email,
            Pull.event_id == event_id,
        )
        .correlate(guests)
        .scalar_subquery()
    )
    return (
        select(
            guests,
            MarketingContact.provider_state.label("provider_state"),
            MarketingContact.observed_at.label("observed_at"),
            sync.label("sync"),
            pulls.label("pulls"),
        )
        .outerjoin(MarketingContact, MarketingContact.email == guests.c.email)
        .subquery()
    )


def csv_cell(value):
    text = "" if value is None else str(value)
    # Spreadsheet applications interpret formulas even after leading whitespace.
    return (
        "'" + text
        if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n"))
        else text
    )


def router_for(engine, settings, templates):
    router = APIRouter()

    @router.get("/admin")
    @router.get("/admin/rsvps.csv")
    def dashboard(request: Request):
        export = request.url.path.endswith(".csv")
        with Session(engine) as db:
            person = person_for(db, request)
            if not is_admin(person):
                # No account enumeration, no guest information before authorization.
                return HTMLResponse(
                    '<!doctype html><title>Private admin · rei by Rei</title><meta name="viewport" content="width=device-width,initial-scale=1">'
                    '<link rel="stylesheet" href="/static/admin.css"><main><h1>Private admin</h1>'
                    '<p>Sign in with an authorized, verified email.</p><p><a href="/login">Sign in</a></p>'
                    '<p>First time? <a href="/join">Create your account</a>, confirm your email, then open admin from You.</p></main>',
                    status_code=403 if person else 401,
                    headers=HEADERS,
                )
            events = db.scalars(select(Event).order_by(Event.starts_at.desc())).all()
            slug = request.query_params.get("event", settings.active_event)
            event = next((e for e in events if e.slug == slug), None)
            if event is None and "event" not in request.query_params and events:
                event = events[0]
            if event is None:
                return HTMLResponse("<h1>Event not found</h1>", status_code=404, headers=HEADERS)
            q = request.query_params.get("q", "").strip()
            status = request.query_params.get("status", "all")
            try:
                page = int(request.query_params.get("page", "1"))
                if (
                    not 1 <= page <= 100000
                    or len(q) > 100
                    or status not in {"all", "confirmed", "pending", "expired"}
                ):
                    raise ValueError
            except ValueError:
                return HTMLResponse("<h1>Invalid filter</h1>", status_code=400, headers=HEADERS)
            # Batch the existing privacy HMAC fence; no per-guest queries or raw hashes in output.
            addresses = db.scalars(
                select(MagicLink.email)
                .where(
                    MagicLink.event_id == event.id,
                    MagicLink.purpose == "rsvp",
                    MagicLink.used_at.is_(None),
                )
                .distinct()
            ).all()
            hashed = {subject_hash(settings, email): email for email in addresses}
            erasures = {}
            if hashed:
                for row in db.execute(
                    select(PrivacyErasure.subject_hash, func.max(PrivacyErasure.completed_at))
                    .where(PrivacyErasure.subject_hash.in_(hashed), PrivacyErasure.mode.in_(ERASED))
                    .group_by(PrivacyErasure.subject_hash)
                ):
                    erasures[hashed[row[0]]] = row[1]
            guests = guest_query(event.id, erasures)
            counts = dict(
                db.execute(select(guests.c.status, func.count()).group_by(guests.c.status)).all()
            )
            query = select(guests)
            if q:
                query = query.where(
                    or_(
                        *(
                            getattr(guests.c, field).icontains(q, autoescape=True)
                            for field in ("email", "name", "city")
                        )
                    )
                )
            if status != "all":
                query = query.where(guests.c.status == status)
            total = db.scalar(select(func.count()).select_from(query.subquery()))
            query = query.order_by(guests.c.registered_at.desc(), guests.c.email)
            if export:
                if total > 10000:
                    return HTMLResponse(
                        "Narrow the filters to export at most 10,000 guests.",
                        status_code=413,
                        headers=HEADERS,
                    )
                output = io.StringIO(newline="")
                writer = csv.writer(output)
                writer.writerow(
                    [
                        "Name",
                        "Email",
                        "City",
                        "RSVP status",
                        "Registered at (UTC)",
                        "Future invitations",
                        "Pulls",
                        "Klaviyo last observed",
                        "Last sync job",
                        "Observed at (UTC)",
                    ]
                )
                for row in db.execute(query).mappings():
                    choice = (
                        "unknown" if row["opt_in"] is None else "yes" if row["opt_in"] else "no"
                    ) + (" (unconfirmed choice)" if row["status"] != "confirmed" else "")
                    writer.writerow(
                        [
                            csv_cell(v)
                            for v in (
                                row["name"],
                                row["email"],
                                row["city"],
                                row["status"],
                                row["registered_at"].isoformat(),
                                choice,
                                row["pulls"],
                                row["provider_state"] or "not observed",
                                row["sync"] or "none",
                                row["observed_at"].isoformat() if row["observed_at"] else "",
                            )
                        ]
                    )
                return Response(
                    "\ufeff" + output.getvalue(),
                    media_type="text/csv; charset=utf-8",
                    headers={
                        **HEADERS,
                        "Content-Disposition": 'attachment; filename="rei-rsvps.csv"',
                    },
                )
            rows = db.execute(query.limit(50).offset((page - 1) * 50)).mappings().all()
            saved_bags = {}
            if rows:
                for email, color in db.execute(
                    select(Person.email, Colorway)
                    .select_from(Pull)
                    .join(Person, Person.id == Pull.person_id)
                    .join(Colorway, Colorway.id == Pull.colorway_id)
                    .where(
                        Pull.event_id == event.id,
                        Person.email.in_([r["email"] for r in rows]),
                        Person.erased_at.is_(None),
                    )
                    .order_by(Colorway.name)
                ).unique():
                    saved_bags.setdefault(email, []).append(color.public_name)
            pull_counts = (
                db.execute(
                    select(Colorway, func.count(Pull.person_id))
                    .options(selectinload(Colorway.style))
                    .join(Pull)
                    .join(Person, Person.id == Pull.person_id)
                    .where(Pull.event_id == event.id, Person.erased_at.is_(None))
                    .group_by(Colorway.id)
                    .order_by(func.count(Pull.person_id).desc(), Colorway.name)
                )
                .unique()
                .all()
            )
            mail = dict(
                db.execute(select(MailJob.status, func.count()).group_by(MailJob.status)).all()
            )
            filters = {"event": event.slug, "q": q, "status": status}
            return templates.TemplateResponse(
                request=request,
                name="admin.html",
                context={
                    "person": person,
                    "event": event,
                    "events": events,
                    "rows": rows,
                    "counts": counts,
                    "q": q,
                    "status": status,
                    "total": total,
                    "page": page,
                    "pull_counts": pull_counts,
                    "saved_bags": saved_bags,
                    "mail": mail,
                    "export_url": "/admin/rsvps.csv?" + urlencode(filters),
                    "previous": "/admin?" + urlencode({**filters, "page": page - 1})
                    if page > 1
                    else None,
                    "next": "/admin?" + urlencode({**filters, "page": page + 1})
                    if page * 50 < total
                    else None,
                },
                headers=HEADERS,
            )

    return router
