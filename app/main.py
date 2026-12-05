import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import URLSafeTimedSerializer
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.admin import router_for as admin_router
from app.checkout import checkout_ready
from app.commerce import WEBHOOK_LIMIT, WEBHOOK_PATH
from app.commerce import router_for as commerce_router
from app.config import Settings
from app.db import make_engine
from app.edition_sizes import EDITION_SIZES
from app.editorial import REQUEST_LIMIT as CONTENT_REQUEST_LIMIT
from app.editorial import UPLOAD_WORK, check_upload_access
from app.editorial import router_for as editorial_router
from app.editorial_media import router_for as editorial_media_router
from app.events import render_date
from app.identity import CSRF_COOKIE, header_viewer, now, person_for, router_for
from app.models import (
    RSVP,
    CheckoutIntent,
    Colorway,
    Event,
    EventColorway,
    InventoryBatch,
    MailJob,
    Ownership,
    Person,
    PrivacyErasure,
    Pull,
    Purchase,
    PurchaseEffect,
    Reconciliation,
    ShopifyReceipt,
    Tap,
    Vessel,
)

ROOT = Path(__file__).parent
SCHEMA_REVISION = "0018"
# Destinations are registered before the chip catch-all; Atlas has an ownership-backed view.
DESTINATIONS = {"/atlas": "atlas"}


def room_for(db, color):
    """The night this colorway is in: open first, else the soonest announced night still ahead,
    else the most recent closed one. None when it has never been placed in a room."""
    nights = db.scalars(
        select(Event)
        .join(EventColorway)
        .where(EventColorway.colorway_id == color.id)
        .order_by(Event.starts_at)
    ).all()
    upcoming = [e for e in nights if e.state == "open"] + [
        e for e in nights if e.state == "announced" and e.starts_at > now()
    ]
    closed = [e for e in nights if e.state == "closed"]
    return (upcoming or closed[-1:] or [None])[0]


def record_context(db, color, person, unit=None):
    """Presentation only. Aggregates are counts; a person is only ever matched against themselves,
    so no owner, buyer, email or city of anyone else reaches the page."""
    room = room_for(db, color)
    context = {
        "room": room,
        "room_date": room and render_date(room),
        # Collection provenance survives the event and all inventory/ownership states.
        # Only AW26 is Season 1; future collections and rehearsals must not inherit it.
        "collection_label": "Season 1"
        if db.scalar(
            select(Vessel.id)
            .where(Vessel.colorway_id == color.id, Vessel.season == "AW26")
            .limit(1)
        )
        else None,
        # A zero or non-USD catalog price is not a price yet; never show it as one.
        "price": f"${color.price_cents // 100:,}"
        + (f".{color.price_cents % 100:02d}" if color.price_cents % 100 else "")
        if color.price_cents > 0 and color.currency == "USD"
        else "coming soon",
    }
    if person:
        # Like the Garden itself, the room's collection and its counts are for signed-in people.
        # No pull-count minimum is configured; the Garden shows the same exact counts.
        units = dict(
            db.execute(
                select(Vessel.state, func.count())
                .where(Vessel.colorway_id == color.id)
                .group_by(Vessel.state)
            ).all()
        )
        context["born"] = sum(units.values())
        context["edition_size"] = EDITION_SIZES.get(color.slug, context["born"])
        context["found"] = units.get("claimed", 0)
        if room:
            context["also"] = db.scalars(
                select(Colorway)
                .join(EventColorway)
                .where(EventColorway.event_id == room.id, Colorway.id != color.id)
                .order_by(Colorway.slug)
            ).all()
            # The "also in the room" strip shows the whole room in the Garden's order, this rei outlined.
            context["strip"] = db.scalars(
                select(Colorway)
                .join(EventColorway)
                .where(EventColorway.event_id == room.id)
                .order_by(Colorway.slug)
            ).all()
            context["pulls"] = db.scalar(
                select(func.count()).where(Pull.event_id == room.id, Pull.colorway_id == color.id)
            )
            context["member"] = bool(
                db.scalar(
                    select(RSVP.id).where(RSVP.person_id == person.id, RSVP.event_id == room.id)
                )
            )
            context["pulled"] = bool(
                db.get(Pull, {"person_id": person.id, "event_id": room.id, "colorway_id": color.id})
            )
        context["pulled_ever"] = bool(
            db.scalar(
                select(Pull.event_id)
                .where(Pull.person_id == person.id, Pull.colorway_id == color.id)
                .limit(1)
            )
        )
        context["mine"] = db.execute(
            select(Vessel.chip_id, Vessel.edition)
            .join(Ownership, Ownership.vessel_id == Vessel.id)
            .where(Ownership.person_id == person.id, Vessel.colorway_id == color.id)
            .order_by(Vessel.edition)
        ).all()
    if unit is not None:
        ownership = db.scalar(select(Ownership).where(Ownership.vessel_id == unit.id))
        context["owned"] = bool(person and ownership and ownership.person_id == person.id)
        context["claimed_at"] = context["owned"] and ownership.created_at
        context["buyer"] = bool(
            person
            and unit.state == "sold"
            and db.scalar(
                select(Purchase.id)
                .outerjoin(CheckoutIntent, Purchase.intent_id == CheckoutIntent.id)
                .where(
                    Purchase.vessel_id == unit.id,
                    (Purchase.person_id == person.id) | (CheckoutIntent.person_id == person.id),
                )
                .limit(1)
            )
        )
    return context


def create_app(settings: Settings | None = None):
    settings = settings or Settings()
    engine = make_engine(settings)

    @asynccontextmanager
    async def lifespan(app):
        yield
        engine.dispose()

    app = FastAPI(
        title="rei registry",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.engine = engine
    templates = Jinja2Templates(directory=ROOT / "templates")
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

    app.include_router(admin_router(engine, settings, templates))
    app.include_router(editorial_media_router(engine, settings))
    app.include_router(editorial_router(engine, settings, templates))
    app.include_router(router_for(engine, settings, templates))
    app.include_router(commerce_router(engine, settings))

    @app.middleware("http")
    async def private_headers_and_body_limit(request, call_next):
        # Tiny channel forms use the normal 8 KiB limit. They can save while a
        # video chunk is uploading in another tab; only media/post saves need
        # the expensive-upload semaphore.
        content_upload = (
            request.method == "POST"
            and request.url.path.startswith("/admin/content/")
            and not request.url.path.startswith("/admin/content/channels/")
        )
        acquired = False
        try:
            if content_upload:
                denied = await run_in_threadpool(
                    check_upload_access, engine, request, settings.base_url
                )
                if denied:
                    return JSONResponse(
                        {"detail": "Reopen the editor using an authorized admin account."},
                        status_code=denied,
                        headers={"Cache-Control": "no-store"},
                    )
                acquired = UPLOAD_WORK.acquire(blocking=False)
                if not acquired:
                    return JSONResponse(
                        {"detail": "Another post is saving. Go back and try again in a moment."},
                        status_code=503,
                        headers={"Cache-Control": "no-store", "Retry-After": "3"},
                    )
            if request.method == "POST":
                limit = (
                    CONTENT_REQUEST_LIMIT
                    if content_upload
                    else WEBHOOK_LIMIT
                    if request.url.path == WEBHOOK_PATH
                    else 8192
                )
                body = bytearray()
                async for chunk in request.stream():
                    if len(body) + len(chunk) > limit:
                        return JSONResponse(
                            {"detail": "Request too large"},
                            status_code=413,
                            headers={"Cache-Control": "no-store"},
                        )
                    body.extend(chunk)
                request._body = bytes(body)
                del body
            response = await call_next(request)
        finally:
            if acquired:
                UPLOAD_WORK.release()
        if request.url.path.startswith(
            (
                "/admin",
                "/garden",
                "/guest-checkout",
                "/checkout",
                "/buy",
                "/claim",
                "/purchases",
                "/orders",
            )
        ) or request.url.path in {
            "/invite",
            "/join",
            "/login",
            "/session",
            "/you",
            "/consent",
            "/logout",
        }:
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = (
                "same-origin" if request.url.path.startswith("/admin/content") else "no-referrer"
            )
        return response

    signer = URLSafeTimedSerializer(settings.app_secret.get_secret_value(), salt="csrf-v1")

    def page(request, name="record.html", **context):
        # The pull toggle posts to the Garden's own route, which checks the same signed CSRF pair.
        nonce = (context.get("member") or context.get("can_claim_card")) and (
            request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(32)
        )
        response = templates.TemplateResponse(
            request=request,
            name=name,
            context={
                "environment": settings.app_env,
                "pooled_checkout": settings.shopify_pooled_checkout,
                "csrf": nonce and signer.dumps(nonce),
                **context,
            },
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )
        if nonce:
            response.set_cookie(
                CSRF_COOKIE,
                nonce,
                max_age=3600,
                httponly=True,
                secure=settings.app_env == "production",
                samesite="lax",
                path="/",
            )
        return response

    def viewer_for(db, request):
        person = person_for(db, request)
        return person, person and header_viewer(db, person, settings.active_event)

    @app.exception_handler(SQLAlchemyError)
    async def unavailable(request, exc):
        return JSONResponse(
            {"detail": "The registry is resting. Please try again shortly."},
            status_code=503,
            headers={"Retry-After": "5", "Cache-Control": "no-store"},
        )

    @app.get("/healthz")
    def health():
        return {"status": "ok", "service": "rei-registry", "version": "0.1.0"}

    @app.get("/readyz")
    def ready():
        with engine.connect() as connection:
            revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
            connection.execute(select(Vessel).limit(1))
            connection.execute(select(Tap.id).limit(1))
            connection.execute(select(Person.id).limit(1))
            connection.execute(select(MailJob.id).limit(1))
            connection.execute(select(Pull.event_id).limit(1))
            connection.execute(select(ShopifyReceipt.id).limit(1))
            connection.execute(select(CheckoutIntent.id).limit(1))
            connection.execute(select(Purchase.id).limit(1))
            connection.execute(select(PurchaseEffect.purchase_id).limit(1))
            connection.execute(select(Ownership.id).limit(1))
            connection.execute(select(Reconciliation.id).limit(1))
            connection.execute(select(InventoryBatch.key).limit(1))
            connection.execute(select(PrivacyErasure.id).limit(1))
            if revision != SCHEMA_REVISION:
                return JSONResponse({"status": "not_ready"}, status_code=503)
        return {
            "status": "ready",
            "schema": revision,
            "payment_mode": settings.shopify_payment_mode,
        }

    @app.get("/")
    def home(request: Request):
        # The Garden owns invitation/session checks for the active event.
        return RedirectResponse("/garden", status_code=303)

    def placeholder_for(destination):
        def placeholder(request: Request):
            with Session(engine) as session:
                _, viewer = viewer_for(session, request)
                from app.atlas import public_markers

                markers = public_markers(session) if destination == "atlas" else []
                return page(
                    request,
                    "destination.html",
                    mode=destination,
                    viewer=viewer,
                    markers=markers,
                    city_count=len({m["city"] for m in markers}),
                )

        return placeholder

    for path, destination in DESTINATIONS.items():
        app.add_api_route(path, placeholder_for(destination), methods=["GET"], name=destination)

    @app.get("/v/{slug}")
    def colorway(request: Request, slug: str):
        with Session(engine) as session:
            person, viewer = viewer_for(session, request)
            color = session.scalar(select(Colorway).where(Colorway.slug == slug))
            if color is None:
                return page(request, mode="unknown", viewer=viewer)
            return page(
                request,
                mode="colorway",
                color=color,
                viewer=viewer,
                **record_context(session, color, person),
            )

    @app.get("/r/{chip_id}")
    def compatibility(chip_id: str):
        if not re.fullmatch(r"[a-z2-7]{10}", chip_id):
            return RedirectResponse("/", status_code=307)
        return RedirectResponse(settings.chip_url(chip_id), status_code=308)

    @app.get("/{chip_id}")
    def record(request: Request, chip_id: str):
        if not re.fullmatch(r"[a-z2-7]{10}", chip_id):
            return page(request, mode="unknown")
        with Session(engine) as session, session.begin():
            person, viewer = viewer_for(session, request)
            unit = session.scalar(select(Vessel).where(Vessel.chip_id == chip_id))
            if unit is None:
                return page(request, mode="unknown", viewer=viewer)
            session.add(Tap(vessel_id=unit.id))
            session.flush()
            context = record_context(session, unit.colorway, person, unit)
            from app.pool_claims import card_claim_available

            context["can_claim_card"] = card_claim_available(session, settings, person, unit)
            # A signed-in member's pull toggle lives on the colorway record, not the tap.
            context.pop("member", None)
            return page(
                request,
                mode="unit",
                unit=unit,
                color=unit.colorway,
                canonical=settings.chip_url(chip_id),
                checkout_enabled=settings.shopify_checkout_enabled,
                checkout_ready=unit.sale_eligible and checkout_ready(settings, unit.colorway),
                viewer=viewer,
                **context,
            )

    return app


app = create_app()
