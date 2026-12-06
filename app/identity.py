import hashlib
import hmac
import re
import secrets
import sqlite3
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlsplit
from uuid import UUID

from email_validator import EmailNotValidError, validate_email
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app import marketing
from app.admin_access import is_admin
from app.atlas import CITIES, city_key, city_location, city_suggestions, initialize_sharing
from app.claim_tokens import issue as issue_claim
from app.claim_tokens import resolve as resolve_claim
from app.events import local_start, render_date, render_night
from app.mailer import queue_mail
from app.models import (
    RSVP,
    Colorway,
    Consent,
    Event,
    EventColorway,
    LoginSession,
    MagicLink,
    OnlineOrder,
    Person,
    Pull,
    PullChange,
    RateBucket,
)
from app.phones import PHONE_COUNTRIES, normalized_phone
from app.privacy import email_lock, erased_since
from app.reminder_tokens import resolve as resolve_reminder
from app.vip_tokens import issue as issue_vip
from app.vip_tokens import resolve as resolve_vip

COOKIE = "rei_session_v1"
CSRF_COOKIE = "rei_csrf_v1"
INTRO_COOKIE = "rei_intro_entry_v1"
CONSENT_TEXT = "Send me future invitations"
CONSENT_VERSION = "future-rooms-v4-send-me"
# Pages that carry the registry tabs; identity.html derives the same set for the header.
SIGNED_IN_MODES = {
    "garden",
    "you",
    "claim",
    "claim_card",
    "claim_complete",
    "claim_all",
    "claim_all_failed",
    "garden_error",
}


def now():
    return datetime.now(UTC)


def digest(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def person_for(db, request):
    raw = request.cookies.get(COOKIE, "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", raw):
        return None
    row = db.get(LoginSession, digest(raw))
    if row is None or row.revoked_at or row.expires_at <= now():
        return None
    person = db.get(Person, row.person_id)
    return None if person is None or person.erased_at else person


def live_person(db, person):
    """Row-lock the signed-in person before a write; an erasure that won the race wins.

    Erasure takes the same row lock, so a write either commits before it (and is erased with
    it) or sees the tombstone/deleted row here and binds nothing to it."""
    current = db.scalar(
        select(Person.id)
        .where(Person.id == person.id, Person.erased_at.is_(None))
        .with_for_update()
    )
    if current is None:
        raise HTTPException(401, "Please sign in")


def save_claim_city(db, person, data):
    """Optional enrichment of a successful claim, in its ownership transaction.

    Blank/invalid input leaves the profile alone. Geography is only a suggestion:
    an unavailable index or unknown city must never prevent a paid claim.
    """
    city = str(data.get("city", "")).strip()
    if not city or len(city) > 100 or not city.isprintable():
        return
    try:
        key = city_key(city)
        location = city_location(key)
    except (sqlite3.Error, OSError):
        key, location = None, None
    live_person(db, person)
    person.city = location[0] if location else city
    # Never retain an old location for a new, unplaced city or change an opt-out.
    person.atlas_city = key if location else None


def header_viewer(db, person, active_slug):
    """Presentation only: who is signed in and the night the header points at.

    That is their soonest joined night that is open, or announced and still ahead; failing that,
    the configured active night under the same rule (its Garden offers i'm in). A stale announced
    night that was never closed, a closed night, or any other event is never shown."""
    upcoming = (Event.state == "open") | ((Event.state == "announced") & (Event.starts_at > now()))
    night = db.scalar(
        select(Event)
        .join(RSVP)
        .where(RSVP.person_id == person.id, upcoming)
        .order_by(Event.starts_at)
        .limit(1)
    ) or db.scalar(select(Event).where(Event.slug == active_slug, upcoming))
    return {
        "name": person.name,
        "city": person.city,
        "night": night
        and {
            "slug": night.slug,
            "name": night.name,
            "date": render_date(night),
            "tonight": night.state == "open",
        },
    }


def open_for_rsvp(event):
    return event.state == "announced" and event.accepting_rsvps and event.starts_at > now()


def garden_entry(event):
    """Signed-out Garden requests go to this night's invitation, or sign-in once it is closed.

    The slug comes from the validated Event row, never from the client."""
    target = "/invite?event=" + quote(event.slug, safe="") if open_for_rsvp(event) else "/login"
    response = RedirectResponse(target, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    return response


SLOT_WORDS = {
    "awaiting_packing": "waiting to be packed",
    "packed": "assigned",
    "review_unmapped": "awaiting catalog review",
    "review_price": "awaiting price review",
    "hold": "awaiting order review",
}


def order_counts(summary):
    """Every unit of an online order counted once, in a stable order for the You summary."""
    parts = []
    if summary["yours"]:
        parts.append(f"{summary['yours']} yours")
    if summary["ready"]:
        parts.append(f"{summary['ready']} ready to claim")
    words = {}
    for status, count in summary["status"].items():
        word = SLOT_WORDS.get(status, "awaiting order review")
        words[word] = words.get(word, 0) + count
    parts.extend(f"{count} {word}" for word, count in words.items())
    return parts


def router_for(engine, settings, templates):
    router = APIRouter()
    signer = URLSafeTimedSerializer(settings.app_secret.get_secret_value(), salt="csrf-v1")
    secure = settings.app_env == "production"

    def cookie(response, name, value, seconds):
        response.set_cookie(
            name, value, max_age=seconds, httponly=True, secure=secure, samesite="lax", path="/"
        )

    def page(request, mode, status=200, *, db=None, **context):
        context.setdefault("vip_entry", request.url.path == "/invite/vip")
        checkout_origin = (
            # Shopify may pass cart permalinks through Shop Pay before returning
            # to the store's checkout, even without a signed-in Shop customer.
            " https://" + settings.shopify_shop_domain + " https://shop.app"
            if mode == "buy" and settings.shopify_shop_domain
            else ""
        )
        if mode == "buy" and settings.shopify_checkout_origin:
            checkout_origin += " " + settings.shopify_checkout_origin
        nonce = request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(32)
        if mode in SIGNED_IN_MODES:
            # Rendering inside a route must not wait for a second pooled connection.
            # Standalone pages (for example claim landing) still own their session.
            with Session(engine) if db is None else nullcontext(db) as viewer_db:
                person = person_for(viewer_db, request)
                context["admin_access"] = is_admin(person)
                context["viewer"] = person and header_viewer(
                    viewer_db, person, settings.active_event
                )
        response = templates.TemplateResponse(
            request=request,
            name="identity.html",
            status_code=status,
            context={
                "mode": mode,
                "ui_now": now(),
                "csrf": signer.dumps(nonce),
                "consent_text": CONSENT_TEXT,
                "local": settings.mail_backend == "local",
                "phone_countries": PHONE_COUNTRIES,
                "pooled_checkout": settings.shopify_pooled_checkout,
                **context,
            },
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": f"default-src 'self'; script-src 'self'; style-src 'self'; form-action 'self'{checkout_origin}; frame-ancestors 'none'; base-uri 'none'",
            },
        )
        cookie(response, CSRF_COOKIE, nonce, 3600)
        return response

    async def form(request):
        data = await request.form(max_fields=12, max_files=0, max_part_size=4096)
        if request.headers.get("origin") not in (None, "null", settings.base_url):
            raise HTTPException(403, "Please reopen the form")
        try:
            value = signer.loads(str(data.get("csrf", "")), max_age=3600)
            if not hmac.compare_digest(value, request.cookies.get(CSRF_COOKIE, "")):
                raise BadSignature("mismatch")
        except (BadSignature, TypeError):
            raise HTTPException(403, "Please reopen the form") from None
        return data

    def limits(db, request, email):
        # Persistent atomic counters. Raw IP/email/browser nonce never enter this table.
        # Shared venue networks need room; recipient and browser budgets stay narrow.
        window = int(now().timestamp()) // 3600
        results = []
        for value, limit in (
            ("ip:" + (request.client.host if request.client else "unknown"), 1200),
            ("browser:" + request.cookies.get(CSRF_COOKIE, ""), 10),
            ("email:" + email, 3),
        ):
            key = hmac.new(
                settings.app_secret.get_secret_value().encode(), value.encode(), hashlib.sha256
            ).hexdigest()
            statement = insert(RateBucket).values(key=key, window=window, count=1)
            count = db.scalar(
                statement.on_conflict_do_update(
                    index_elements=["key", "window"], set_={"count": RateBucket.count + 1}
                ).returning(RateBucket.count)
            )
            results.append(count <= limit)
        return all(results)

    def guest_limits(db, request):
        window = int(now().timestamp()) // 3600
        counts = []
        for value, limit in (
            ("guest-browser:" + request.cookies.get(CSRF_COOKIE, ""), 10),
            ("guest-ip:" + (request.client.host if request.client else "unknown"), 1200),
        ):
            key = hmac.new(
                settings.app_secret.get_secret_value().encode(), value.encode(), hashlib.sha256
            ).hexdigest()
            statement = insert(RateBucket).values(key=key, window=window, count=1)
            count = db.scalar(
                statement.on_conflict_do_update(
                    index_elements=["key", "window"], set_={"count": RateBucket.count + 1}
                ).returning(RateBucket.count)
            )
            counts.append(count <= limit)
        return all(counts)

    def normalized_email(value):
        try:
            return validate_email(str(value).strip(), check_deliverability=False).normalized.lower()
        except EmailNotValidError:
            return None

    @router.post("/checkout/{chip_id}")
    async def checkout(request: Request, chip_id: str):
        from app.checkout import create_intent

        await form(request)
        with Session(engine) as db, db.begin():
            person = person_for(db, request)
            if not person:
                raise HTTPException(401, "Please sign in")
            live_person(db, person)
            result = create_intent(db, settings, person, chip_id)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.post("/guest-checkout/{chip_id}")
    async def guest_checkout(request: Request, chip_id: str):
        from app.checkout import create_intent

        await form(request)
        with Session(engine) as db, db.begin():
            if not guest_limits(db, request):
                return JSONResponse(
                    {"detail": "Please use your existing checkout or try later"}, status_code=429
                )
            result = create_intent(db, settings, None, chip_id)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.get("/invite/vip")
    @router.get("/invite")
    def invitation(request: Request):
        with Session(engine) as db:
            event = db.scalar(
                select(Event).where(
                    Event.slug == request.query_params.get("event", settings.active_event)
                )
            )
            if not event:
                return page(request, "closed")
            person = person_for(db, request)
            confirmed = bool(
                person
                and db.scalar(
                    select(RSVP.id).where(RSVP.person_id == person.id, RSVP.event_id == event.id)
                )
            )
            # Closing new invitations must not hide an existing guest's invitation.
            # A session alone is not an RSVP, and membership is scoped to this event.
            if not confirmed and not open_for_rsvp(event):
                return page(request, "closed")
            return page(
                request,
                "invite",
                event=event,
                confirmed=confirmed,
                date=render_night(event),
                invitation_date=local_start(event).strftime("%A, %B %d").replace(" 0", " "),
            )

    @router.post("/invite/vip")
    @router.post("/invite")
    async def rsvp(request: Request):
        data = await form(request)
        return await run_in_threadpool(rsvp_form, request, data)

    def rsvp_form(request: Request, data):
        email = normalized_email(data.get("email", ""))
        name, city = str(data.get("name", "")).strip(), str(data.get("city", "")).strip()
        if not email or not 1 <= len(name) <= 100 or not 1 <= len(city) <= 100:
            return page(
                request, "error", status=422, message="Enter your name, city, and a valid email."
            )
        with Session(engine) as db, db.begin():
            allowed = limits(db, request, email)
            if not allowed:
                return page(
                    request,
                    "error",
                    status=429,
                    message="A few too many tries. Come back in an hour.",
                )
            event = db.scalar(
                select(Event)
                .where(Event.slug == str(data.get("event", settings.active_event)))
                .with_for_update()
            )
            if (
                not event
                or not event.accepting_rsvps
                or event.state != "announced"
                or event.starts_at <= now()
            ):
                return page(request, "closed", status=409)
            # Issued under the email lock and stamped by the database clock after it, so a
            # link either exists before an erasure (and is deleted by it) or is newer than it.
            email_lock(db, email)
            raw = secrets.token_urlsafe(32)
            db.add(
                MagicLink(
                    token_hash=digest(raw),
                    email=email,
                    purpose="rsvp",
                    created_at=func.clock_timestamp(),
                    event_id=event.id,
                    pending_name=name,
                    pending_city=city,
                    pending_consent=data.get("room_emails") == "yes",
                    expires_at=now() + timedelta(days=7),
                )
            )
            marketing.capture(
                db,
                settings,
                email,
                "invitation",
                digest(raw),
                data.get("room_emails") == "yes",
                CONSENT_VERSION,
            )
            queue_mail(
                db,
                settings,
                email,
                issue_vip(settings, MagicLink(token_hash=digest(raw), event_id=event.id))
                if request.url.path == "/invite/vip"
                else raw,
                purpose="invitation",
                confirm_room_emails=data.get("room_emails") == "yes",
            )
            retry_url = request.url.path + "?event=" + quote(event.slug, safe="")
        return page(request, "check", retry_url=retry_url)

    @router.get("/join")
    def join(request: Request):
        return page(request, "join")

    @router.post("/join")
    async def join_request(request: Request):
        data = await form(request)
        return await run_in_threadpool(join_form, request, data)

    def join_form(request: Request, data):
        email = normalized_email(data.get("email", ""))
        name = str(data.get("name", "")).strip()
        if not email or not 1 <= len(name) <= 100:
            return page(request, "error", status=422, message="Enter your name and email.")
        try:
            phone = normalized_phone(data.get("phone", ""), data.get("phone_country"))
        except ValueError:
            return page(
                request,
                "join",
                status=422,
                signup_values={
                    "name": name,
                    "email": str(data.get("email", "")),
                    "phone": str(data.get("phone", ""))[:40],
                    "phone_country": str(data.get("phone_country", "US"))[:2].upper(),
                    "room_emails": data.get("room_emails") == "yes",
                },
                phone_error="Enter a valid phone number.",
            )
        with Session(engine) as db, db.begin():
            if not limits(db, request, email):
                return page(request, "error", status=429, message="Please try again later.")
            email_lock(db, email)
            raw = secrets.token_urlsafe(32)
            db.add(
                MagicLink(
                    token_hash=digest(raw),
                    email=email,
                    purpose="session",
                    created_at=func.clock_timestamp(),
                    pending_name=name,
                    pending_phone=phone,
                    pending_consent=data.get("room_emails") == "yes",
                    expires_at=now() + timedelta(days=7),
                )
            )
            marketing.capture(
                db,
                settings,
                email,
                "join",
                digest(raw),
                data.get("room_emails") == "yes",
                CONSENT_VERSION,
            )
            queue_mail(
                db,
                settings,
                email,
                raw,
                purpose="signup",
                confirm_room_emails=data.get("room_emails") == "yes",
            )
        return page(request, "check")

    @router.get("/login")
    def login(request: Request):
        with Session(engine) as db:
            return page(
                request, "login", claim_card=login_card(db, request.query_params.get("card"))
            )

    def login_card(db, value):
        from app.models import Vessel

        if not value or not settings.shopify_pooled_checkout:
            return None
        if not re.fullmatch(r"[a-z2-7]{10}", str(value)):
            raise HTTPException(422, "Use the link on your Rei card")
        unit = db.scalar(select(Vessel).where(Vessel.chip_id == value))
        if not unit or not unit.sale_eligible:
            raise HTTPException(404, "Card unavailable")
        return value

    @router.post("/login")
    async def send_link(request: Request):
        data = await form(request)
        return await run_in_threadpool(send_link_form, request, data)

    def send_link_form(request: Request, data):
        email = normalized_email(data.get("email", ""))
        if not email:
            return page(request, "error", status=422, message="Enter a valid email.")
        with Session(engine) as db, db.begin():
            claim_card = login_card(db, data.get("card"))
            if not limits(db, request, email):
                return page(
                    request,
                    "error",
                    status=429,
                    message="A few too many tries. Come back in an hour.",
                )
            email_lock(db, email)
            person = db.scalar(select(Person).where(Person.email == email))
            if person and not person.erased_at:
                raw = secrets.token_urlsafe(32)
                db.add(
                    MagicLink(
                        token_hash=digest(raw),
                        email=email,
                        purpose="session",
                        created_at=func.clock_timestamp(),
                        expires_at=now() + timedelta(days=7),
                    )
                )
                token = issue_claim(settings, digest(raw), claim_card) if claim_card else raw
                queue_mail(db, settings, email, token)
        return page(request, "check", claim_card=claim_card)

    @router.get("/session")
    def landing(request: Request):
        return page(request, "session")

    @router.post("/session")
    async def confirm(request: Request):
        data = await form(request)
        # Parse/validate on the request loop; keep the entire synchronous transaction
        # on one worker so lock waits cannot stall unrelated HTTP requests.
        return await run_in_threadpool(confirm_form, request, data)

    def confirm_form(request: Request, data):
        raw = str(data.get("token", ""))
        alias = (
            resolve_vip(settings, raw)
            if raw.startswith("v1.")
            else resolve_reminder(settings, raw)
            if raw.startswith("r1.")
            else resolve_claim(settings, raw)
            if raw.startswith("c1.")
            else None
        )
        if not alias and not re.fullmatch(r"[A-Za-z0-9_-]{43}", raw):
            return page(
                request, "error", status=400, message="This link is unavailable. Request a new one."
            )
        token_hash = alias["h"] if alias else digest(raw)
        session_raw = secrets.token_urlsafe(32)
        landing = "/you"
        first_invitation = False

        def unavailable():
            return page(
                request, "error", status=400, message="This link is unavailable. Request a new one."
            )

        with Session(engine) as db, db.begin():
            link = db.scalar(select(MagicLink).where(MagicLink.token_hash == token_hash))
            if not link or link.used_at or link.expires_at <= now():
                return unavailable()
            if alias:
                if raw.startswith("c1."):
                    if link.purpose != "session" or link.pending_name:
                        return unavailable()
                    landing = "/claim-card/" + alias["c"]
                elif link.purpose != "rsvp" or str(link.event_id) != alias["e"]:
                    return unavailable()
            # RSVP issuance locks event before email. Use the same order here so
            # closure and confirmation serialize without an event/email lock inversion.
            event = None
            if link.purpose == "rsvp":
                event = db.scalar(select(Event).where(Event.id == link.event_id).with_for_update())
            # Serialize all verifications for an email so simultaneous distinct links
            # cannot create duplicate people or race consent/profile decisions. The email lock
            # comes before the link row lock, the same order erasure uses, then the link is
            # re-read: an erasure that finished first has deleted it.
            email_lock(db, link.email)
            link = db.scalar(
                select(MagicLink)
                .where(MagicLink.token_hash == token_hash)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if not link or link.used_at or link.expires_at <= now():
                return unavailable()
            if erased_since(db, settings, link.email, link.created_at):
                # A link issued before an erasure (e.g. restored from a backup) never revives it.
                return unavailable()
            person = db.scalar(select(Person).where(Person.email == link.email))
            if person is not None and person.erased_at is not None:
                return unavailable()
            if link.purpose == "rsvp":
                if (
                    not event
                    or not event.accepting_rsvps
                    or event.state != "announced"
                    or event.starts_at <= now()
                ):
                    return page(request, "closed", status=409)
                landing = "/garden/" + quote(event.slug, safe="")
                if person is None:
                    person = Person(
                        email=link.email,
                        name=link.pending_name,
                        city=link.pending_city,
                        source="invitation",
                    )
                    initialize_sharing(person)
                    db.add(person)
                    db.flush()
                first_invitation = not bool(
                    db.scalar(
                        select(RSVP.id).where(
                            RSVP.person_id == person.id, RSVP.event_id == event.id
                        )
                    )
                )
                db.execute(
                    insert(RSVP)
                    .values(person_id=person.id, event_id=event.id)
                    .on_conflict_do_nothing(index_elements=["person_id", "event_id"])
                )
            if person is None and link.purpose == "session" and link.pending_name:
                person = Person(
                    email=link.email,
                    name=link.pending_name,
                    phone=link.pending_phone,
                    city="",
                    source="signup",
                )
                initialize_sharing(person)
                db.add(person)
                db.flush()
            if person is None:
                return page(
                    request,
                    "error",
                    status=400,
                    message="This link is unavailable. Request a new one.",
                )
            signup = link.purpose == "session" and bool(link.pending_name)
            # Invitation/signup checkboxes grant after proof; only settings withdraws.
            if not settings.marketing_enabled and link.pending_consent:
                # The email lock also serializes account withdrawal. A pending grant
                # must not undo an explicit withdrawal made after this link was issued.
                withdrawn = db.scalar(
                    select(Consent.id)
                    .where(
                        Consent.person_id == person.id,
                        Consent.purpose == "future_room_emails",
                        Consent.source == "account",
                        Consent.granted.is_(False),
                        Consent.created_at > link.created_at,
                    )
                    .limit(1)
                )
                if withdrawn is None:
                    person.room_emails = True
            link.pending_name = None
            person.verified_at = person.verified_at or now()
            person.email_proven_at = now()
            marketing.prove(db, settings, person, link.token_hash)
            if link.purpose == "rsvp" or signup:
                db.add(
                    Consent(
                        person_id=person.id,
                        granted=person.room_emails,
                        text_version=CONSENT_VERSION,
                        source="verified_signup" if signup else "verified_invitation",
                    )
                )

            link.used_at = now()
            link.pending_name = link.pending_city = link.pending_phone = None
            link.pending_consent = None
            old = request.cookies.get(COOKIE)
            if old:
                db.execute(
                    update(LoginSession)
                    .where(LoginSession.token_hash == digest(old))
                    .values(revoked_at=now())
                )
            db.add(
                LoginSession(
                    token_hash=digest(session_raw),
                    person_id=person.id,
                    expires_at=now() + timedelta(days=90),
                )
            )
        response = RedirectResponse(landing, status_code=303)
        cookie(response, COOKIE, session_raw, 90 * 86400)
        if first_invitation:
            cookie(
                response,
                INTRO_COOKIE,
                signer.dumps(
                    {
                        "session": digest(session_raw),
                        "garden": landing,
                        "vip": bool(alias and raw.startswith("v1.")),
                    }
                ),
                300,
            )
        else:
            response.delete_cookie(INTRO_COOKIE, path="/")
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.get("/you")
    def account(request: Request):
        with Session(engine) as db:
            person = person_for(db, request)
            if not person:
                return RedirectResponse("/login", status_code=303)
            events = db.scalars(select(Event).join(RSVP).where(RSVP.person_id == person.id)).all()
            saved = db.execute(
                select(Pull, Event, Colorway)
                .join(Event, Pull.event_id == Event.id)
                .join(Colorway, Pull.colorway_id == Colorway.id)
                .where(Pull.person_id == person.id)
                .order_by(Event.starts_at.desc(), Colorway.slug)
            ).all()
            from app.models import (
                CheckoutIntent,
                OnlineOrder,
                OnlineSlot,
                Ownership,
                Purchase,
                Vessel,
            )

            purchases = db.execute(
                select(Purchase, Vessel, Ownership)
                .outerjoin(CheckoutIntent, Purchase.intent_id == CheckoutIntent.id)
                .join(Vessel, Purchase.vessel_id == Vessel.id)
                .outerjoin(Ownership, Ownership.purchase_id == Purchase.id)
                .where((CheckoutIntent.person_id == person.id) | (Purchase.person_id == person.id))
                .order_by(Purchase.created_at.desc())
            ).all()
            slots = db.execute(
                select(OnlineSlot, OnlineOrder, Purchase.id, Ownership.id)
                .join(OnlineOrder, OnlineSlot.order_id == OnlineOrder.id)
                .outerjoin(Purchase, Purchase.slot_id == OnlineSlot.id)
                .outerjoin(Ownership, Ownership.purchase_id == Purchase.id)
                .where(OnlineOrder.person_id == person.id)
                .order_by(OnlineOrder.created_at.desc(), OnlineSlot.line_id, OnlineSlot.slot_index)
            ).all()
            # One summary per online order: every unit stays its own record and claim.
            orders = {}
            for slot, online, purchase_id, ownership_id in slots:
                summary = orders.setdefault(
                    online.id,
                    {
                        "order": online,
                        "items": 0,
                        "ready": 0,
                        "yours": 0,
                        "status": {},
                        "ready_rows": [],
                        "pending_visible": 0,
                    },
                )
                summary["items"] += 1
                if ownership_id:
                    summary["yours"] += 1
                elif purchase_id:
                    summary["ready"] += 1
                else:
                    summary["status"][slot.status] = summary["status"].get(slot.status, 0) + 1
            # Presentation only: ready units sit under their own order's Claim all; units bought
            # one at a time keep their own card. Ownership and claim rules are unchanged.
            by_order = {(s["order"].shop, s["order"].order_id): s for s in orders.values()}
            singles, owned = [], []
            for row in purchases:
                purchase, _, ownership = row
                if ownership:
                    owned.append(row)
                elif purchase.slot_id and (purchase.shop, purchase.order_id) in by_order:
                    by_order[(purchase.shop, purchase.order_id)]["ready_rows"].append(row)
                else:
                    singles.append(row)
            for summary in orders.values():
                summary["counts"] = order_counts(summary)
                if settings.shopify_pooled_checkout:
                    summary["counts"] = [
                        s.replace("waiting to be packed", "ready for a card")
                        for s in summary["counts"]
                    ]
            pending_designs = {}
            if settings.shopify_pooled_checkout:
                # Derive counts from the same slot snapshot as the order summaries.
                # A newly arriving order appears on the next refresh, never half a page.
                colors = {
                    color.shopify_variant_id: color
                    for color in db.scalars(
                        select(Colorway)
                        .where(
                            Colorway.shopify_variant_id.in_({row[0].variant_id for row in slots})
                        )
                        .order_by(Colorway.slug)
                    ).all()
                }
                for slot, online, purchase_id, _ in slots:
                    color = colors.get(slot.variant_id)
                    if (
                        purchase_id
                        or not color
                        or slot.status != "awaiting_packing"
                        or online.shop != settings.shopify_shop_domain
                        or online.currency != color.currency
                        or slot.price_cents != color.price_cents
                    ):
                        continue
                    item = pending_designs.setdefault(color.id, {"color": color, "quantity": 0})
                    item["quantity"] += 1
                    orders[online.id]["pending_visible"] += 1
            waiting = {}
            for _, event, _ in saved:
                waiting[event.id] = waiting.get(event.id, 0) + 1
            return page(
                request,
                "you",
                db=db,
                person=person,
                events=events,
                nights={event.id: render_night(event) for event in events},
                waiting=waiting,
                saved=saved,
                purchases=purchases,
                singles=singles,
                owned=owned,
                orders=list(orders.values()),
                pending_designs=list(pending_designs.values()),
                atlas_cities=CITIES,
                atlas_location=city_location(person.atlas_city),
            )

    @router.get("/buy/{chip_id}")
    def buy(request: Request, chip_id: str):
        from app.checkout import checkout_ready
        from app.models import Vessel

        with Session(engine) as db:
            unit = db.scalar(select(Vessel).where(Vessel.chip_id == chip_id))
            if (
                not unit
                or (not settings.shopify_pooled_checkout and unit.state != "unclaimed")
                or not settings.shopify_checkout_enabled
            ):
                raise HTTPException(409, "This rei is not available for checkout")
            if not unit.sale_eligible or not checkout_ready(settings, unit.colorway):
                # An old buy link to a rei the catalog has not priced or mapped yet: say so, no form.
                return page(
                    request,
                    "error",
                    status=409,
                    heading="coming soon.",
                    message="this Rei isn't ready to bring home yet.",
                    back=("/" + unit.chip_id, "back to this Rei"),
                )
            return page(request, "buy", unit=unit)

    @router.post("/buy/{chip_id}")
    async def buy_confirm(request: Request, chip_id: str):
        from app.checkout import CheckoutReserved, create_intent

        await form(request)
        with Session(engine) as db, db.begin():
            if not guest_limits(db, request):
                return page(
                    request,
                    "error",
                    status=429,
                    message="Please use your existing checkout or try later",
                )
            try:
                result = create_intent(db, settings, None, chip_id)
            except CheckoutReserved as reserved:
                return page(
                    request,
                    "error",
                    status=409,
                    message=reserved.detail,
                    back=("/" + chip_id, "back to this Rei"),
                )
            except HTTPException as refused:
                # One generic refusal for a missing, sold, claimed or unready rei; nothing is created.
                if refused.status_code in (404, 409):
                    raise HTTPException(409, "This rei is not available for checkout") from None
                raise
        return RedirectResponse(result["checkout_url"], status_code=303)

    @router.get("/claim-card")
    @router.get("/claim-card/{chip_id}")
    def card_claim_landing(request: Request, chip_id: str | None = None):
        from app.models import Ownership, Vessel
        from app.pool_claims import card_claim_available

        if not settings.shopify_pooled_checkout:
            raise HTTPException(404, "Page unavailable")
        with Session(engine) as db:
            person = person_for(db, request)
            unit = db.scalar(select(Vessel).where(Vessel.chip_id == chip_id)) if chip_id else None
            if chip_id and (not unit or not unit.sale_eligible):
                raise HTTPException(404, "Card unavailable")
            if (
                unit
                and person
                and db.scalar(
                    select(Ownership.id).where(
                        Ownership.vessel_id == unit.id, Ownership.person_id == person.id
                    )
                )
            ):
                return RedirectResponse("/" + unit.chip_id, status_code=303)
            return page(
                request,
                "claim_card",
                db=db,
                person=person,
                unit=unit,
                claim_available=card_claim_available(db, settings, person, unit),
                atlas_cities=CITIES,
            )

    def owned_card(db, person, chip_id):
        from app.models import Ownership, Vessel

        if not person or not person.email_proven_at:
            raise HTTPException(401, "Please sign in")
        unit = db.scalar(
            select(Vessel)
            .join(Ownership, Ownership.vessel_id == Vessel.id)
            .where(Vessel.chip_id == chip_id, Ownership.person_id == person.id)
        )
        if not unit:
            raise HTTPException(404, "Rei unavailable")
        return unit

    @router.get("/claim-card/{chip_id}/complete")
    def card_claim_complete(request: Request, chip_id: str):
        with Session(engine) as db:
            person = person_for(db, request)
            unit = owned_card(db, person, chip_id)
            return page(
                request,
                "claim_complete",
                db=db,
                person=person,
                unit=unit,
                atlas_cities=CITIES,
                atlas_location=city_location(person.atlas_city),
                profile_saved=request.query_params.get("saved") == "1",
            )

    @router.post("/claim-card")
    @router.post("/claim-card/{chip_id}")
    async def card_claim_start(request: Request, chip_id: str | None = None):
        data = await form(request)
        return await run_in_threadpool(card_claim_start_form, request, chip_id, data)

    def card_claim_start_form(request, chip_id, data):
        from app.models import Ownership
        from app.ownership import confirm_claim, prepare_claim
        from app.pool_claims import assign_paid_card

        if not settings.shopify_pooled_checkout:
            raise HTTPException(404, "Page unavailable")
        manual = chip_id is None
        if manual:
            value = str(data.get("card", "")).strip()
            parsed = urlsplit(value)
            if parsed.scheme or parsed.netloc:
                if (
                    parsed.scheme != "https"
                    or parsed.netloc != urlsplit(settings.chip_url_base).netloc
                    or parsed.query
                    or parsed.fragment
                ):
                    raise HTTPException(422, "Use the link on your Rei card")
                value = parsed.path.strip("/")
            chip_id = value
        if not re.fullmatch(r"[a-z2-7]{10}", chip_id):
            raise HTTPException(422, "Use the link on your Rei card")
        if manual:
            # Pasting a card selects it; ownership needs the visible final confirmation.
            with Session(engine) as db:
                login_card(db, chip_id)
            return RedirectResponse("/claim-card/" + chip_id, status_code=303)
        from app.models import Purchase, Vessel
        from app.ownership import claim_lock, claim_rate

        def refused(status):
            return page(
                request,
                "error",
                status=status,
                heading="let's check your order.",
                message="No card was claimed. If you just paid, give it a moment and try again. Sign in with your checkout email and use the card on your bag.",
                back=("/claim-card/" + chip_id, "try again"),
            )

        with Session(engine) as db, db.begin():
            person = person_for(db, request)
            if not person:
                raise HTTPException(401, "Sign in with your checkout email first")
            # One durable attempt per final POST, even when commerce is rolled back.
            # The lock order matches every other claim path.
            claim_lock(db, person)
            claim_rate(db, person)
            try:
                with db.begin_nested() as attempt:
                    was_assigned = db.scalar(
                        select(Purchase.id)
                        .join(Vessel, Vessel.id == Purchase.vessel_id)
                        .where(Vessel.chip_id == chip_id)
                    )
                    purchase = assign_paid_card(db, settings, person, chip_id, rate_checked=True)
                    owned = db.scalar(
                        select(Ownership.id).where(
                            Ownership.purchase_id == purchase.id, Ownership.person_id == person.id
                        )
                    )
                    if owned:
                        return RedirectResponse("/" + chip_id, status_code=303)
                    raw = prepare_claim(db, person, purchase.id, rate_checked=True)
                    claimed, reason = confirm_claim(
                        db, settings, person, purchase.id, raw, rate_checked=True
                    )
                    if not claimed:
                        # Existing purchases keep their reconciliation audit/hold. A new
                        # assignment rolls back completely; its attempt count survives.
                        if not was_assigned:
                            attempt.rollback()
                        return refused(503 if "admin_" in reason else 409)
                    save_claim_city(db, person, data)
            except HTTPException as exc:
                if exc.status_code not in (404, 409, 503):
                    raise
                return refused(exc.status_code)
        return RedirectResponse(f"/claim-card/{chip_id}/complete", status_code=303)

    @router.post("/purchases/{purchase_id}/claim")
    async def claim_start(request: Request, purchase_id: UUID):
        data = await form(request)
        return await run_in_threadpool(claim_start_form, request, purchase_id, data)

    def claim_start_form(request: Request, purchase_id: UUID, data):
        from app.ownership import prepare_claim

        # Keep session creation, authorization and the complete transaction in one worker.
        with Session(engine) as db, db.begin():
            person = person_for(db, request)
            if not person:
                raise HTTPException(401, "Please sign in")
            raw = prepare_claim(db, person, purchase_id)
        return RedirectResponse(f"/claim/{purchase_id}#token={raw}", status_code=303)

    @router.get("/claim/{purchase_id}")
    def claim_landing(request: Request, purchase_id: UUID):
        from app.models import CheckoutIntent, Ownership, Purchase

        with Session(engine) as db:
            person = person_for(db, request)
            available = False
            if person and person.email_proven_at:
                purchase = db.get(Purchase, purchase_id)
                buyer_id = (
                    purchase.person_id
                    if purchase and purchase.slot_id is not None
                    else db.get(CheckoutIntent, purchase.intent_id).person_id
                    if purchase
                    else None
                )
                available = buyer_id == person.id and not db.scalar(
                    select(Ownership.id).where(Ownership.purchase_id == purchase_id)
                )
            return page(
                request,
                "claim",
                db=db,
                person=person,
                purchase_id=purchase_id,
                claim_available=available,
                atlas_cities=CITIES,
            )

    @router.post("/claim/{purchase_id}")
    async def claim_confirm(request: Request, purchase_id: UUID):
        data = await form(request)
        return await run_in_threadpool(claim_confirm_form, request, purchase_id, data)

    def claim_confirm_form(request: Request, purchase_id: UUID, data):
        from app.ownership import confirm_claim

        # Keep session creation, authorization and the complete transaction in one worker.
        with Session(engine) as db, db.begin():
            person = person_for(db, request)
            if not person:
                raise HTTPException(401, "Please sign in")
            chip, _reason = confirm_claim(
                db, settings, person, purchase_id, str(data.get("token", ""))
            )
            if chip:
                save_claim_city(db, person, data)
        if chip is None:
            return page(
                request,
                "error",
                status=409,
                message="This purchase needs another check. Your Rei has not been claimed. Please return to You or contact us.",
            )
        return RedirectResponse("/" + chip, status_code=303)

    def order_summary(db, person, order_id):
        """Units of one online order for the bulk pages: assigned ones with their claim state."""
        from app.models import OnlineOrder, OnlineSlot, Ownership, Purchase, Vessel

        order = db.get(OnlineOrder, order_id)
        if not order or order.person_id != person.id:
            raise HTTPException(404, "Order unavailable")
        rows = db.execute(
            select(OnlineSlot, Purchase, Vessel, Ownership)
            .outerjoin(Purchase, Purchase.slot_id == OnlineSlot.id)
            .outerjoin(Vessel, Purchase.vessel_id == Vessel.id)
            .outerjoin(Ownership, Ownership.purchase_id == Purchase.id)
            .where(OnlineSlot.order_id == order.id)
            .order_by(OnlineSlot.line_id, OnlineSlot.slot_index)
        ).all()
        return order, rows

    @router.post("/orders/{order_id}/claim")
    async def claim_all_start(request: Request, order_id: UUID):
        data = await form(request)
        return await run_in_threadpool(claim_all_start_form, request, order_id, data)

    def claim_all_start_form(request: Request, order_id: UUID, data):
        from app.ownership import prepare_bulk_claim

        # Keep session creation, authorization and the complete transaction in one worker.
        with Session(engine) as db, db.begin():
            person = person_for(db, request)
            if not person:
                raise HTTPException(401, "Please sign in")
            raw, _ = prepare_bulk_claim(db, person, order_id)
        return RedirectResponse(f"/claim-all/{order_id}#token={raw}", status_code=303)

    @router.get("/claim-all/{order_id}")
    def claim_all_landing(request: Request, order_id: UUID):
        with Session(engine) as db:
            person = person_for(db, request)
            if not person:
                return RedirectResponse("/login", status_code=303)
            order, rows = order_summary(db, person, order_id)
            ready = [
                (unit, purchase) for _, purchase, unit, owned in rows if purchase and not owned
            ]
            if not ready:
                return page(
                    request,
                    "error",
                    status=409,
                    message="Nothing in this order is ready to claim. Return to You.",
                )
            return page(
                request,
                "claim_all",
                db=db,
                order=order,
                ready=ready,
                waiting=sum(1 for _, purchase, _, _ in rows if not purchase),
                person=person,
                atlas_cities=CITIES,
            )

    @router.post("/claim-all/{order_id}")
    async def claim_all_confirm(request: Request, order_id: UUID):
        data = await form(request)
        return await run_in_threadpool(claim_all_confirm_form, request, order_id, data)

    def claim_all_confirm_form(request: Request, order_id: UUID, data):
        from app.models import Vessel
        from app.ownership import confirm_bulk_claim

        # Keep session creation, authorization and the complete transaction in one worker.
        with Session(engine) as db, db.begin():
            person = person_for(db, request)
            if not person:
                raise HTTPException(401, "Please sign in")
            chips, results, skipped = confirm_bulk_claim(
                db, settings, person, order_id, str(data.get("token", ""))
            )
            if chips:
                save_claim_city(db, person, data)
                return RedirectResponse("/you", status_code=303)
            order = db.get(OnlineOrder, order_id)
            items = [
                (db.get(Vessel, purchase.vessel_id), reason == "eligible")
                for purchase, reason in results
            ]
            # Rendered inside the transaction: the audit rows and holds commit, ownership does not.
            return page(
                request,
                "claim_all_failed",
                db=db,
                status=409,
                order=order,
                items=items,
                skipped=len(skipped),
            )

    @router.get("/garden")
    def garden_home(request: Request):
        with Session(engine) as db:
            event = db.scalar(select(Event).where(Event.slug == settings.active_event))
            if event and not person_for(db, request):
                return garden_entry(event)
        return RedirectResponse("/garden/" + settings.active_event, status_code=303)

    @router.get("/garden/{slug}")
    def garden(request: Request, slug: str):
        with Session(engine) as db:
            event = db.scalar(select(Event).where(Event.slug == slug))
            if not event:
                return page(request, "garden_missing", status=404)
            person = person_for(db, request)
            if not person:
                return garden_entry(event)
            member = bool(
                db.scalar(
                    select(RSVP.id).where(RSVP.person_id == person.id, RSVP.event_id == event.id)
                )
            )
            colors = db.scalars(
                select(Colorway)
                .join(EventColorway)
                .where(EventColorway.event_id == event.id)
                .order_by(Colorway.slug)
            ).all()
            selected = set(
                db.scalars(
                    select(Pull.colorway_id).where(
                        Pull.person_id == person.id, Pull.event_id == event.id
                    )
                )
            )
            counts = dict(
                db.execute(
                    select(Pull.colorway_id, func.count())
                    .where(Pull.event_id == event.id)
                    .group_by(Pull.colorway_id)
                ).all()
            )
            show_intro = False
            entry = {}
            try:
                entry = signer.loads(request.cookies.get(INTRO_COOKIE, ""), max_age=300)
                show_intro = (
                    member
                    and isinstance(entry, dict)
                    and entry.get("session") == digest(request.cookies.get(COOKIE, ""))
                    and entry.get("garden") == "/garden/" + quote(slug, safe="")
                )
            except BadSignature:
                pass
            response = page(
                request,
                "garden",
                show_intro=show_intro,
                vip_intro=bool(show_intro and entry.get("vip")),
                db=db,
                event=event,
                person=person,
                member=member,
                colors=colors,
                selected=selected,
                counts=counts,
                can_rsvp=open_for_rsvp(event),
                date=render_night(event),
            )
            # This permission belongs to the first confirmed landing only.
            response.delete_cookie(INTRO_COOKIE, path="/")
            return response

    @router.post("/garden/{slug}/rsvp")
    async def member_rsvp(request: Request, slug: str):
        await form(request)
        with Session(engine) as db, db.begin():
            person = person_for(db, request)
            if not person:
                raise HTTPException(401, "Please sign in")
            live_person(db, person)
            event = db.scalar(select(Event).where(Event.slug == slug).with_for_update())
            if not event:
                raise HTTPException(404, "This night is unavailable")
            # Replaying an already accepted RSVP remains a success after doors close.
            existing = db.scalar(
                select(RSVP.id).where(RSVP.person_id == person.id, RSVP.event_id == event.id)
            )
            if not existing:
                if (
                    event.state != "announced"
                    or not event.accepting_rsvps
                    or event.starts_at <= now()
                ):
                    raise HTTPException(409, "Invitations are closed for this night")
                db.execute(
                    insert(RSVP)
                    .values(person_id=person.id, event_id=event.id)
                    .on_conflict_do_nothing(index_elements=["person_id", "event_id"])
                )
        return RedirectResponse("/garden/" + slug, status_code=303)

    @router.post("/garden/{slug}/pulls/{color_slug}")
    async def set_pull(request: Request, slug: str, color_slug: str):
        data = await form(request)
        if data.get("selected") not in ("yes", "no"):
            raise HTTPException(422, "Choose whether to save this pull")
        desired = data["selected"] == "yes"
        with Session(engine) as db, db.begin():
            person = person_for(db, request)
            if not person:
                raise HTTPException(401, "Please sign in")
            # Serialize writes for a member so retries and opposing requests cannot
            # duplicate change intents. The event lock also orders operator closure.
            live_person(db, person)
            event = db.scalar(select(Event).where(Event.slug == slug).with_for_update())
            color = db.scalar(select(Colorway).where(Colorway.slug == color_slug))
            if not event or not color:
                raise HTTPException(404, "This rei or night is unavailable")
            key = digest("pull:" + request.cookies[COOKIE])
            window = int(now().timestamp()) // 3600
            count = db.scalar(
                insert(RateBucket)
                .values(key=key, window=window, count=1)
                .on_conflict_do_update(
                    index_elements=["key", "window"], set_={"count": RateBucket.count + 1}
                )
                .returning(RateBucket.count)
            )
            if count > 60:
                return page(
                    request,
                    "garden_error",
                    db=db,
                    status=429,
                    message="A few too many changes. Come back in an hour.",
                    event=event,
                )
            keys = {"person_id": person.id, "event_id": event.id, "colorway_id": color.id}
            current = db.get(Pull, keys)
            if desired:
                if event.state == "closed":
                    raise HTTPException(409, "This night is closed; your saved pulls remain in you")
                if not db.get(EventColorway, (event.id, color.id)):
                    raise HTTPException(404, "This rei is not in this room")
                if not db.scalar(
                    select(RSVP.id).where(RSVP.person_id == person.id, RSVP.event_id == event.id)
                ):
                    raise HTTPException(403, "Join this night before saving a pull")
            if bool(current) != desired:
                if desired:
                    db.add(Pull(**keys))
                else:
                    db.execute(delete(Pull).filter_by(**keys))
                db.add(PullChange(**keys, selected=desired))
        target = "/you" if data.get("return_to") == "you" else "/garden/" + slug
        return RedirectResponse(target, status_code=303)

    @router.post("/you/atlas")
    @router.post("/you/profile")
    async def atlas_preference(request: Request):
        data = await form(request)
        profile_edit = request.url.path == "/you/profile"
        name = str(data.get("name", "")).strip()
        if profile_edit and (len(name) > 100 or (name and not name.isprintable())):
            raise HTTPException(422, "Use a name of up to 100 characters")
        with Session(engine) as db, db.begin():
            person = person_for(db, request)
            if not person or not person.email_proven_at:
                raise HTTPException(401, "Please confirm your email")
            # No client-selected account: identity comes only from the verified session.
            allowed = {"csrf", "city", "visible"} | (
                {"name", "return_card"} if profile_edit else set()
            )
            if set(data) - allowed:
                raise HTTPException(403, "This preference belongs to your account")
            return_card = str(data.get("return_card", ""))
            if return_card:
                owned_card(db, person, return_card)
            city = str(data.get("city", "")).strip()
            visible = data.get("visible") == "yes"
            if len(city) > 100 or (city and not city.isprintable()):
                raise HTTPException(422, "Use a city or borough of up to 100 characters")
            if visible and not city:
                raise HTTPException(422, "Enter a city or borough before showing your Rei's")
            live_person(db, person)
            # Accept any profile city; only known centres can place a public marker.
            # Clearing an old key prevents a move from leaving the bag in its old city.
            person.atlas_city = city_key(city)
            location = city_location(person.atlas_city)
            person.city = location[0] if location else city
            person.atlas_visible = visible
            if profile_edit and name:
                person.name = name
        destination = f"/claim-card/{return_card}/complete?saved=1" if return_card else "/you"
        return RedirectResponse(destination, status_code=303)

    @router.get("/cities")
    def lookup_city(q: str = ""):
        # Public geography only, no session/profile data or external API calls.
        if len(q) > 100 or (q and not q.isprintable()):
            raise HTTPException(422, "Use a city of up to 100 characters")
        return JSONResponse(
            {"cities": city_suggestions(q.strip())},
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @router.post("/consent")
    async def consent(request: Request):
        data = await form(request)
        with Session(engine) as db, db.begin():
            person = person_for(db, request)
            if not person:
                raise HTTPException(401, "Please sign in")
            # Marketing takes the email lock; take it first so the lock order matches erasure.
            email_lock(db, person.email)
            live_person(db, person)
            if settings.marketing_enabled:
                marketing.change_consent(
                    db, settings, person, data.get("room_emails") == "yes", CONSENT_VERSION
                )
            else:
                person.room_emails = data.get("room_emails") == "yes"
            db.add(
                Consent(
                    person_id=person.id,
                    granted=person.room_emails,
                    text_version=CONSENT_VERSION,
                    source="account",
                    created_at=func.clock_timestamp(),
                )
            )
        return RedirectResponse("/you", status_code=303)

    @router.post("/logout")
    async def logout(request: Request):
        await form(request)
        with Session(engine) as db, db.begin():
            raw = request.cookies.get(COOKIE)
            if raw:
                db.execute(
                    update(LoginSession)
                    .where(LoginSession.token_hash == digest(raw))
                    .values(revoked_at=now())
                )
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(COOKIE, path="/", secure=secure, httponly=True, samesite="lax")
        return response

    from app.invitations import router_for as invitation_router

    router.include_router(invitation_router(engine, settings, templates))
    return router
