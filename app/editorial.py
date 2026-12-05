"""Small, owner-only publishing desk. No mail, checkout or event mutations."""

import hmac
import io
import json
import re
import secrets
import threading
import unicodedata
import warnings
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from app.admin_access import is_admin
from app.editorial_channels import channel_catalog, channel_input, channel_key, channel_view
from app.editorial_clips import clip_views, store_clips, validate_clips
from app.editorial_content import content_for, metadata, photos
from app.editorial_content import defaults as content_defaults
from app.editorial_media import media_view
from app.identity import CSRF_COOKIE, header_viewer, now, person_for
from app.models import EditorialChannel, EditorialClip, EditorialEntry, EditorialMedia, Person

IMAGE_LIMIT = 8 * 1024 * 1024
REQUEST_LIMIT = 20 * 1024 * 1024
FILE_RE = re.compile(r"[0-9a-f]{32}\.webp")
SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
IMAGE_WORK = threading.BoundedSemaphore(1)
UPLOAD_WORK = threading.BoundedSemaphore(1)
HEADERS = {
    "Cache-Control": "no-store, private",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' blob: data:; frame-src https://www.youtube-nocookie.com "
        "https://player.vimeo.com; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
}


def video_source(value):
    """Normalize recognized provider URLs only. Never fetch user supplied URLs."""
    if not value:
        return "", ""
    try:
        u = urlsplit(value)
        if u.scheme != "https" or u.username or u.password or u.port:
            raise ValueError
        host = u.hostname
        parts = u.path.strip("/").split("/")
        if host in {"www.youtube.com", "youtube.com", "youtu.be", "www.youtube-nocookie.com"}:
            if host == "youtu.be" and len(parts) == 1:
                key = parts[0]
            elif parts == ["watch"]:
                key = parse_qs(u.query).get("v", [""])[0]
            elif len(parts) == 2 and parts[0] in {"shorts", "embed", "live"}:
                key = parts[1]
            else:
                raise ValueError
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", key):
                raise ValueError
            return "youtube", f"https://www.youtube-nocookie.com/embed/{key}?rel=0"
        if host in {"vimeo.com", "www.vimeo.com", "player.vimeo.com"}:
            if parts[0] == "video":
                parts = parts[1:]
            if not 1 <= len(parts) <= 2 or not re.fullmatch(r"\d{1,12}", parts[0]):
                raise ValueError
            token = parts[1] if len(parts) == 2 else parse_qs(u.query).get("h", [""])[0]
            if token and not re.fullmatch(r"[A-Za-z0-9]{6,64}", token):
                raise ValueError
            return "vimeo", f"https://player.vimeo.com/video/{parts[0]}" + (
                f"?h={token}&dnt=1" if token else "?dnt=1"
            )
    except (ValueError, IndexError):
        pass
    raise ValueError("Use a full https:// YouTube or Vimeo video link.")


def image_url(filename):
    return "/media/editorial/" + filename if filename else ""


def check_upload_access(engine, request, base_url):
    """Reject untrusted uploads before the body is read or buffered."""
    with Session(engine) as db:
        person = person_for(db, request)
        if not is_admin(person):
            return 403 if person else 401
    if (
        request.headers.get("origin") not in (None, base_url)
        or request.headers.get("sec-fetch-site") == "cross-site"
    ):
        return 403
    return None


def entry_view(row):
    provider, embed = video_source(row.video_url)
    answers = clip_views(row)
    cover_media = media_view(row.media) or next(
        (c["media"] for c in answers if c["included"] and c["media"]["status"] == "ready"), {}
    )
    return {
        "id": str(row.id),
        "kind": row.kind,
        "slug": row.slug,
        "title": row.title,
        "summary": row.summary,
        "body": row.body,
        "season": row.season,
        "channel": row.channel,
        "channel_label": row.channel,
        "cover_url": image_url(row.cover_file) or cover_media.get("poster", ""),
        "media_id": str(row.media_id) if row.media_id else "",
        "media": media_view(row.media),
        **content_defaults(),
        **(row.details or {}),
        "clips": answers,
        "cover_alt": row.cover_alt or row.title,
        "gallery": [{**p, "url": p["src"]} for p in photos(row)],
        "video_url": row.video_url,
        "video_provider": provider,
        "embed_url": embed,
        "status": row.status,
        "sort_order": row.sort_order,
        "version": row.version,
        "published_at": row.published_at.isoformat() if row.published_at else "",
        "url": f"/{'journal' if row.kind == 'world' and (row.details or {}).get('journal_only') else row.kind}/{row.slug}",
    }


def blank_entry(kind="world"):
    return {
        **content_defaults(),
        "media_id": "",
        "media": None,
        "clips": [],
        "id": "",
        "kind": kind,
        "slug": "",
        "title": "",
        "summary": "",
        "body": "",
        "season": "Season 1",
        "channel": "",
        "channel_label": "",
        "cover_url": "",
        "cover_alt": "",
        "gallery": [],
        "video_url": "",
        "video_provider": "",
        "embed_url": "",
        "status": "draft",
        "sort_order": 0,
        "version": 0,
        "published_at": "",
        "url": "",
    }


def checked_image(upload):
    """Decode and re-encode, dropping metadata and any non-image payload."""
    if not IMAGE_WORK.acquire(blocking=False):
        raise ValueError("Another photo is being processed. Please try saving again in a moment.")
    try:
        return decode_image(upload)
    finally:
        IMAGE_WORK.release()


def decode_image(upload):
    raw = upload.file.read(IMAGE_LIMIT + 1)
    if len(raw) > IMAGE_LIMIT:
        raise ValueError("Each photo must be 8 MB or smaller.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as source:
                if source.format not in {"JPEG", "PNG", "WEBP"}:
                    raise ValueError("Use JPEG, PNG or WebP photos.")
                if source.width * source.height > 25_000_000 or min(source.size) < 1:
                    raise ValueError("Photo dimensions must be under 25 megapixels.")
                source.draft("RGB", (2560, 2560))
                source.thumbnail((2560, 2560))
                image = ImageOps.exif_transpose(source)
                image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
                output = io.BytesIO()
                image.save(output, format="WEBP", quality=88, method=4)
                return output.getvalue()
    except (
        UnidentifiedImageError,
        OSError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as exc:
        raise ValueError("This photo could not be read. Choose a JPEG, PNG or WebP image.") from exc


def router_for(engine, settings, templates):
    router = APIRouter()
    signer = URLSafeTimedSerializer(
        settings.app_secret.get_secret_value(), salt="editorial-csrf-v1"
    )
    media = Path(settings.content_media_dir).resolve()

    def authorize(db, request, *, lock=False):
        person = person_for(db, request)
        if person and lock:
            person = db.scalar(
                select(Person)
                .where(Person.id == person.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        if not is_admin(person):
            raise HTTPException(403 if person else 401, "Sign in with an authorized admin email.")
        return person

    def render(request, template, *, private=False, status=200, **context):
        nonce = request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(32)
        headers = dict(HEADERS)
        if private:
            headers["X-Robots-Tag"] = "noindex, nofollow"
            # Native forms keep an Origin; nothing is referred to external sites.
            headers["Referrer-Policy"] = "same-origin"
            # WebKit's native select controls inject style attributes internally.
            # Scripts and style elements remain restricted to same-origin files.
            headers["Content-Security-Policy"] += "; style-src-attr 'unsafe-inline'"
        if private and template == "admin_edit.html":
            with Session(engine) as choices:
                rows = choices.execute(
                    select(EditorialEntry.slug, EditorialEntry.title)
                    .outerjoin(EditorialMedia, EditorialEntry.media_id == EditorialMedia.id)
                    .where(
                        EditorialEntry.kind == "tv",
                        EditorialEntry.status == "published",
                        or_(
                            EditorialMedia.status == "ready",
                            select(EditorialClip.id)
                            .join(EditorialMedia, EditorialClip.media_id == EditorialMedia.id)
                            .where(
                                EditorialClip.entry_id == EditorialEntry.id,
                                EditorialClip.included.is_(True),
                                EditorialMedia.status == "ready",
                            )
                            .correlate(EditorialEntry)
                            .exists(),
                        ),
                    )
                    .order_by(EditorialEntry.title)
                ).all()
                context["film_options"] = [{"slug": r.slug, "title": r.title} for r in rows]
        with Session(engine) as choices:
            catalog = channel_catalog(choices)
        labels = {c["key"]: c["label"] for c in catalog}
        for item in context.get("entries", []) + ([context["entry"]] if "entry" in context else []):
            item["channel_label"] = labels.get(item.get("channel"), "")
        response = templates.TemplateResponse(
            request=request,
            name="editorial/" + template,
            status_code=status,
            context={
                "csrf": signer.dumps(nonce),
                "channels": catalog,
                "message": "",
                "error": "",
                "errors": {},
                "preview": False,
                "is_admin": private,
                "viewer": None,
                "serverNow": context.get("content", {}).get("serverNow"),
                "epochMs": context.get("content", {}).get("epochMs"),
                "revision": context.get("content", {}).get("revision", ""),
                **context,
            },
            headers=headers,
        )
        if private:
            response.set_cookie(
                CSRF_COOKIE,
                nonce,
                max_age=3600,
                httponly=True,
                secure=settings.app_env == "production",
                samesite="lax",
            )
        return response

    def public_index(request, kind, *, journal=False):
        channel = request.query_params.get("channel", "") if kind == "tv" else ""
        with Session(engine) as db:
            if channel:
                selected = next(
                    (
                        c
                        for c in channel_catalog(db)
                        if channel == c["key"]
                        or channel.isdecimal()
                        and int(channel) == c["number"]
                    ),
                    None,
                )
                if selected is None:
                    raise HTTPException(404, "Channel not found")
                channel = selected["key"]
            person = person_for(db, request)
            query = select(EditorialEntry).where(
                EditorialEntry.kind == kind, EditorialEntry.status == "published"
            )
            if channel:
                query = query.where(EditorialEntry.channel == channel)
            rows = db.scalars(
                query.order_by(
                    EditorialEntry.sort_order, EditorialEntry.published_at.desc(), EditorialEntry.id
                )
            ).all()
            return render(
                request,
                "tv.html" if kind == "tv" else "world.html",
                content=content_for(db, journal=journal),
                journal=journal,
                section=kind,
                heading="Rei TV" if kind == "tv" else "The World",
                entries=[entry_view(r) for r in rows],
                active_channel=channel,
                is_admin=is_admin(person),
                viewer=person and header_viewer(db, person, settings.active_event),
                canonical_url=settings.base_url + ("/journal" if journal else "/" + kind),
            )

    def public_detail(request, kind, slug, *, preview_id=None, journal=False):
        with Session(engine) as db:
            person = person_for(db, request)
            if preview_id:
                authorize(db, request)
                row = db.get(EditorialEntry, preview_id)
            else:
                row = db.scalar(
                    select(EditorialEntry).where(
                        EditorialEntry.kind == kind,
                        EditorialEntry.slug == slug,
                        EditorialEntry.status == "published",
                    )
                )
            if row is None:
                raise HTTPException(404, "Not published")
            journal = journal or bool((row.details or {}).get("journal_only"))
            if (
                not preview_id
                and kind == "world"
                and journal
                and request.url.path.startswith("/world/")
            ):
                return RedirectResponse("/journal/" + row.slug, status_code=308)
            if row.media_id or row.clips or preview_id:
                if not preview_id and row.kind == "tv":
                    return RedirectResponse("/tv?film=" + row.slug, status_code=302)
                if preview_id:
                    content = content_for(db, preview=row, journal=journal)
                    content["initialFilm"] = row.slug if row.kind == "tv" else ""
                    return render(
                        request,
                        "tv.html" if row.kind == "tv" else "world.html",
                        private=True,
                        content=content,
                        preview=True,
                        journal=journal,
                        section=row.kind,
                        viewer=person and header_viewer(db, person, settings.active_event),
                        is_admin=True,
                        canonical_url="",
                        edit_url=f"/admin/content/{row.id}/edit",
                    )
            data = entry_view(row)
            data["cover_og_url"] = (
                settings.base_url + data["cover_url"] if data["cover_url"] else ""
            )
            return render(
                request,
                "detail.html",
                private=bool(preview_id),
                section=row.kind,
                heading="Rei TV" if row.kind == "tv" else "The World",
                entry=data,
                journal=journal,
                preview=bool(preview_id),
                is_admin=is_admin(person),
                viewer=person and header_viewer(db, person, settings.active_event),
                canonical_url=settings.base_url + data["url"],
            )

    @router.get("/api/editorial/content")
    def content_api():
        from fastapi.responses import JSONResponse

        with Session(engine) as db:
            return JSONResponse(content_for(db), headers={"Cache-Control": "no-store"})

    @router.get("/world")
    def world(request: Request):
        return public_index(request, "world")

    @router.get("/tv")
    def tv(request: Request):
        return public_index(request, "tv")

    @router.get("/journal")
    def journal(request: Request):
        # The journal is the story archive, using the same publishing controls
        # as The World. It does not expose drafts or duplicate stored entries.
        return public_index(request, "world", journal=True)

    @router.get("/journal/{slug}")
    def journal_detail(request: Request, slug: str):
        return public_detail(request, "world", slug, journal=True)

    @router.get("/world/{slug}")
    def story(request: Request, slug: str):
        return public_detail(request, "world", slug)

    @router.get("/tv/{slug}")
    def watch(request: Request, slug: str):
        return public_detail(request, "tv", slug)

    @router.get("/rei-tv")
    def old_tv():
        return RedirectResponse("/tv", status_code=308)

    @router.get("/rei-tv/{slug}")
    def old_watch(slug: str):
        if not SLUG_RE.fullmatch(slug):
            raise HTTPException(404)
        return RedirectResponse("/tv/" + slug, status_code=308)

    @router.get("/media/editorial/{filename}")
    def photo(request: Request, filename: str):
        if not FILE_RE.fullmatch(filename):
            raise HTTPException(404)
        with Session(engine) as db:
            query = select(EditorialEntry.id).where(
                or_(
                    EditorialEntry.cover_file == filename,
                    EditorialEntry.gallery_files.contains([filename]),
                )
            )
            if not is_admin(person_for(db, request)):
                query = query.where(EditorialEntry.status == "published")
            if db.scalar(query.limit(1)) is None:
                raise HTTPException(404)
        target = media / filename
        if not target.is_file() or target.is_symlink():
            raise HTTPException(404)
        return FileResponse(
            target,
            media_type="image/webp",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @router.get("/admin/content")
    def desk(request: Request):
        with Session(engine) as db:
            authorize(db, request)
            rows = db.scalars(
                select(EditorialEntry).order_by(EditorialEntry.updated_at.desc())
            ).all()
            return render(
                request, "admin_list.html", private=True, entries=[entry_view(r) for r in rows]
            )

    @router.get("/admin/content/channels")
    def channel_desk(request: Request):
        with Session(engine) as db:
            authorize(db, request)
            catalog = channel_catalog(db)
            from sqlalchemy import func

            counts = dict(
                db.execute(
                    select(EditorialEntry.channel, func.count())
                    .where(EditorialEntry.kind == "tv")
                    .group_by(EditorialEntry.channel)
                ).all()
            )
            return render(
                request,
                "admin_channels.html",
                private=True,
                channels=[{**c, "film_count": counts.get(c["key"], 0)} for c in catalog],
            )

    @router.get("/admin/content/channels/options")
    def channel_options(request: Request):
        with Session(engine) as db:
            authorize(db, request)
            return JSONResponse({"channels": channel_catalog(db)}, headers=HEADERS)

    def channel_form(request, row=None, *, values=None, errors=None, status=200):
        view = (
            channel_view(row)
            if row
            else {
                "key": "",
                "label": "",
                "number": None,
                "tagline": "",
                "color": "#9a9c9a",
                "version": 0,
            }
        )
        view.update(values or {})
        return render(
            request,
            "admin_channel_edit.html",
            private=True,
            status=status,
            channel=view,
            is_new=row is None,
            errors=errors or {},
            error="Check the fields below." if errors else "",
            message="Saved." if request.query_params.get("saved") else "",
            form_action="/admin/content/channels/" + (row.key if row else "new"),
        )

    @router.get("/admin/content/channels/new")
    def channel_new(request: Request):
        with Session(engine) as db:
            authorize(db, request)
        return channel_form(request)

    @router.get("/admin/content/channels/{key}/edit")
    def channel_edit(request: Request, key: str):
        with Session(engine) as db:
            authorize(db, request)
            row = db.get(EditorialChannel, key)
            if row is None:
                raise HTTPException(404, "Channel not found")
            return channel_form(request, row)

    def save_channel(request, data, key):
        with Session(engine) as db:
            try:
                with db.begin():
                    person = authorize(db, request, lock=True)
                    # Serialize number allocation and names across different admins.
                    db.execute(text("SELECT pg_advisory_xact_lock(4242112418)"))
                    row = db.get(EditorialChannel, key) if key else None
                    if key and row is None:
                        raise HTTPException(404, "Channel not found")
                    values, errors = channel_input(data)
                    conflict = values["version"] != (row.version if row else 0)
                    if conflict:
                        errors["version"] = "This channel changed. Reload before editing."
                    name_key = values["label"].casefold()
                    duplicate = db.scalar(
                        select(EditorialChannel).where(EditorialChannel.name_key == name_key)
                    )
                    if duplicate and duplicate is not row:
                        errors["label"] = "That channel already exists. Choose another name."
                    catalog = channel_catalog(db)
                    number = max((c["number"] for c in catalog), default=0) + 1
                    if not row and number > 99:
                        errors["label"] = (
                            "All 99 channel numbers are in use. Edit an existing channel."
                        )
                    if errors:
                        return channel_form(
                            request,
                            row,
                            values=values,
                            errors=errors,
                            status=409 if conflict or duplicate and duplicate is not row else 422,
                        )
                    if not row:
                        slug = channel_key(values["label"], number)
                        if slug in {"new", "options"}:
                            slug += f"-{number}"
                        if db.get(EditorialChannel, slug):
                            slug = slug[:36].rstrip("-") + f"-{number}"
                        # A coincidentally suffixed existing name still cannot steal a link.
                        base_slug = slug
                        suffix = 1
                        while db.get(EditorialChannel, slug):
                            slug = base_slug[:32].rstrip("-") + f"-{number}-{suffix}"
                            suffix += 1
                        row = EditorialChannel(key=slug, number=number, version=0)
                        db.add(row)
                    for field in ("label", "tagline", "color"):
                        setattr(row, field, values[field])
                    row.name_key = name_key
                    row.version += 1
                    row.updated_by = person.email
                    row.updated_at = now()
                    target = row.key
                    db.flush()
                return RedirectResponse(f"/admin/content/channels/{target}/edit?saved=1", 303)
            except IntegrityError:
                raise HTTPException(409, "That channel changed. Reload and try again.") from None

    async def channel_submit(request, key=None):
        def auth():
            with Session(engine) as db:
                authorize(db, request)

        await run_in_threadpool(auth)
        if (
            request.headers.get("origin") not in (None, settings.base_url)
            or request.headers.get("sec-fetch-site") == "cross-site"
        ):
            raise HTTPException(403, "Reopen channels and try again.")
        if (
            request.headers.get("content-type", "").split(";")[0]
            != "application/x-www-form-urlencoded"
        ):
            raise HTTPException(415, "Submit the channel form.")
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 8192:
                raise HTTPException(413, "Channel form is too large.")
        try:
            pairs = parse_qsl(raw.decode("utf-8"), max_num_fields=8, keep_blank_values=True)
            data = dict(pairs)
            if len(pairs) != len(data):
                raise ValueError
            value = signer.loads(data.get("csrf", ""), max_age=3600)
            if not isinstance(value, str) or not hmac.compare_digest(
                value, request.cookies.get(CSRF_COOKIE, "")
            ):
                raise BadSignature("mismatch")
        except (BadSignature, ValueError, TypeError):
            raise HTTPException(403, "Reopen channels and try again.") from None
        return await run_in_threadpool(save_channel, request, data, key)

    @router.post("/admin/content/channels/new")
    async def channel_create(request: Request):
        return await channel_submit(request)

    @router.post("/admin/content/channels/{key}")
    async def channel_update(request: Request, key: str):
        return await channel_submit(request, key)

    @router.get("/admin/content/new")
    def new(request: Request):
        with Session(engine) as db:
            authorize(db, request)
        kind = request.query_params.get("kind", "world")
        if kind not in {"world", "tv"}:
            raise HTTPException(400)
        return render(
            request,
            "admin_edit.html",
            private=True,
            entry=blank_entry(kind),
            is_new=True,
            form_action="/admin/content/new",
        )

    @router.get("/admin/content/{entry_id}/edit")
    def edit(request: Request, entry_id: UUID):
        with Session(engine) as db:
            authorize(db, request)
            row = db.get(EditorialEntry, entry_id)
            if row is None:
                raise HTTPException(404)
            return render(
                request,
                "admin_edit.html",
                private=True,
                entry=entry_view(row),
                is_new=False,
                form_action=f"/admin/content/{entry_id}",
                message="Saved." if request.query_params.get("saved") else "",
            )

    @router.get("/admin/content/tv-preview")
    def tv_preview(request: Request):
        with Session(engine) as db:
            person = authorize(db, request)
            content = content_for(db, drafts=True, series=request.query_params.get("series"))
            content["initialFilm"] = request.query_params.get("film", "")
            return render(
                request,
                "tv.html",
                private=True,
                content=content,
                preview=True,
                section="tv",
                is_admin=True,
                viewer=header_viewer(db, person, settings.active_event),
                canonical_url="",
                edit_url="/admin/content",
            )

    @router.get("/admin/content/{entry_id}/preview")
    def preview(request: Request, entry_id: UUID):
        return public_detail(request, "world", "", preview_id=entry_id)

    def save(request, data, entry_id):
        created_files = []
        success = False
        with Session(engine) as db:
            try:
                with db.begin():
                    person = authorize(db, request, lock=True)
                    row = (
                        db.scalar(
                            select(EditorialEntry)
                            .where(EditorialEntry.id == entry_id)
                            .with_for_update()
                        )
                        if entry_id
                        else None
                    )
                    if entry_id and row is None:
                        raise HTTPException(404)
                    view = entry_view(row) if row else blank_entry()
                    # Preserve submitted text on invalid input; files must be selected again.
                    limits = {
                        "title": 160,
                        "summary": 320,
                        "body": 50000,
                        "season": 60,
                        "channel": 40,
                        "video_url": 500,
                        "cover_alt": 250,
                        "kind": 10,
                        "slug": 120,
                        "sort_order": 8,
                    }
                    channel_keys = {c["key"] for c in channel_catalog(db)}
                    details, errors = metadata(
                        data, row.details if row else None, channel_keys=channel_keys
                    )
                    view.update(details)
                    submitted_clips = str(data.get("clips", json.dumps(clip_views(row))) or "[]")
                    clips, clip_errors = validate_clips(db, submitted_clips)
                    errors.update(clip_errors)
                    view["clips"] = clips
                    media_raw = str(
                        data.get("media_id", str(row.media_id) if row and row.media_id else "")
                    ).strip()
                    asset = None
                    if media_raw:
                        try:
                            asset = db.scalar(
                                select(EditorialMedia)
                                .where(EditorialMedia.id == UUID(media_raw))
                                .with_for_update()
                            )
                        except ValueError:
                            pass
                        if asset is None or asset.status == "cancelled":
                            errors["media_id"] = "Choose an uploaded video."
                    view["media_id"] = media_raw
                    view["media"] = media_view(asset)
                    for field, limit in limits.items():
                        value = (
                            str(data.get(field, view.get(field, "")))
                            .replace("\r\n", "\n")
                            .replace("\r", "\n")
                            .strip()
                        )
                        view[field] = value
                        if len(value) > limit or any(
                            ord(ch) < 32 and ch not in "\n\t\r" for ch in value
                        ):
                            errors[field] = (
                                f"Keep {field.replace('_', ' ')} within {limit} characters."
                            )
                    action = str(data.get("action", "save"))
                    if action not in {"save", "publish", "unpublish"}:
                        errors["action"] = "Choose Save, Publish or Unpublish."
                    if view["kind"] not in {"world", "tv"}:
                        errors["kind"] = "Choose The World or Rei TV."
                    if not view["title"]:
                        errors["title"] = "Add a title."
                    if row and (row.kind != view["kind"] or row.slug != view["slug"]):
                        errors["slug"] = "A saved post's section and link cannot be changed."
                    if not view["slug"]:
                        ascii_title = (
                            unicodedata.normalize("NFKD", view["title"])
                            .encode("ascii", "ignore")
                            .decode()
                        )
                        view["slug"] = (
                            re.sub(r"[^a-z0-9]+", "-", ascii_title.lower())
                            .strip("-")[:120]
                            .rstrip("-")
                        )
                    if not SLUG_RE.fullmatch(view["slug"]):
                        errors["slug"] = (
                            "Use lowercase letters, numbers and single hyphens for the link."
                        )
                    try:
                        order = int(view["sort_order"])
                        if not -10000 <= order <= 10000:
                            raise ValueError
                        view["sort_order"] = order
                    except ValueError:
                        errors["sort_order"] = "Order must be a number from -10000 to 10000."
                    if view["channel"] and view["channel"] not in channel_keys:
                        errors["channel"] = "Choose one of the listed channels."
                    try:
                        video_source(view["video_url"])
                    except ValueError as exc:
                        errors["video_url"] = str(exc)
                    try:
                        version = int(str(data.get("version", "-1")))
                    except ValueError:
                        version = -1
                    conflict = version != (row.version if row else 0)
                    if conflict:
                        errors["version"] = (
                            "This post changed in another tab. Reload before editing so you don't overwrite those changes."
                        )
                    view["version"] = version
                    status = (
                        "published"
                        if action == "publish"
                        else "draft"
                        if action == "unpublish"
                        else view["status"]
                    )
                    uploads = []
                    cover = data.get("cover")
                    gallery = [
                        u
                        for u in data.getlist("gallery")
                        if isinstance(u, UploadFile) and u.filename
                    ]
                    replace = data.get("replace_gallery") == "yes"
                    files = [] if replace or not row else list(row.gallery_files)
                    if len(gallery) + len(files) > 8:
                        errors["gallery"] = (
                            "Keep the gallery to eight photos. Use Replace gallery to start over."
                        )
                    if not errors:
                        for key, up in [("cover", cover)] + [("gallery", g) for g in gallery]:
                            if not isinstance(up, UploadFile) or not up.filename:
                                continue
                            try:
                                uploads.append((key, uuid4().hex + ".webp", checked_image(up)))
                            except ValueError as exc:
                                errors[key] = str(exc)
                                break
                    cover_file = next(
                        (f for k, f, _ in uploads if k == "cover"), row.cover_file if row else ""
                    )
                    if view["kind"] == "world" and media_raw:
                        errors["media_id"] = "Videos belong in Rei TV."
                    if clips and (view["kind"] != "tv" or media_raw or view["video_url"]):
                        errors["clips"] = "Use answer clips or a single film in Rei TV, not both."
                    included_clips = [c for c in clips if c["included"]]
                    ready_clips = [
                        c for c in included_clips if c["media"] and c["media"]["status"] == "ready"
                    ]
                    if details["world_role"] == "season" and len(files) + len(gallery) > 3:
                        errors["gallery"] = (
                            "Choose up to three campaign photos for the current season."
                        )
                    if status == "published":
                        if (
                            not cover_file
                            and not (asset and asset.status == "ready")
                            and not ready_clips
                        ):
                            errors["cover"] = "Add a cover photo before publishing."
                        if view["kind"] == "tv":
                            if asset and asset.status != "ready":
                                errors["media_id"] = (
                                    "Wait for the video to finish preparing before publishing."
                                )
                            if clips and (
                                not included_clips or len(ready_clips) != len(included_clips)
                            ):
                                errors["clips"] = (
                                    "Include at least one answer and wait for every included video to finish preparing."
                                )
                            if not asset and not view["video_url"] and not clips:
                                errors["media_id"] = "Upload a video before publishing."
                            if not view["channel"]:
                                errors["channel"] = "Choose a channel before publishing."
                        elif not view["body"] and not files and not gallery:
                            errors["body"] = (
                                "Add some writing or a photo gallery before publishing."
                            )
                    if errors:
                        return render(
                            request,
                            "admin_edit.html",
                            private=True,
                            status=409 if conflict else 422,
                            entry=view,
                            is_new=row is None,
                            form_action=f"/admin/content/{entry_id}"
                            if row
                            else "/admin/content/new",
                            errors=errors,
                            error=" ".join(errors.values())
                            + (
                                " Please reselect any uploaded photos."
                                if gallery or isinstance(cover, UploadFile) and cover.filename
                                else ""
                            ),
                        )
                    if (
                        status == "published"
                        and view["kind"] == "world"
                        and details["world_role"] == "season"
                    ):
                        db.execute(text("SELECT pg_advisory_xact_lock(4242112417)"))
                        other = db.scalar(
                            select(EditorialEntry.id).where(
                                EditorialEntry.kind == "world",
                                EditorialEntry.status == "published",
                                EditorialEntry.details["world_role"].astext == "season",
                                EditorialEntry.id != entry_id if entry_id else True,
                            )
                        )
                        if other:
                            return render(
                                request,
                                "admin_edit.html",
                                private=True,
                                status=409,
                                entry=view,
                                is_new=row is None,
                                form_action=f"/admin/content/{entry_id}"
                                if row
                                else "/admin/content/new",
                                error="Unpublish the current season before publishing a new one.",
                            )
                    duplicate = db.scalar(
                        select(EditorialEntry.id).where(
                            EditorialEntry.kind == view["kind"], EditorialEntry.slug == view["slug"]
                        )
                    )
                    if duplicate and (not row or duplicate != row.id):
                        return render(
                            request,
                            "admin_edit.html",
                            private=True,
                            status=409,
                            entry=view,
                            is_new=row is None,
                            form_action="/admin/content/new",
                            error="That link already exists. Choose another slug.",
                        )
                    media.mkdir(parents=True, exist_ok=True, mode=0o750)
                    for _, name, raw in uploads:
                        target = media / name
                        # UUID names + exclusive creation; failed DB commits clean up their own files.
                        with target.open("xb") as handle:
                            handle.write(raw)
                        target.chmod(0o640)
                        created_files.append(target)
                    if row is None:
                        row = EditorialEntry(id=uuid4(), version=0, gallery_files=[])
                        db.add(row)
                    for field in limits:
                        setattr(row, field, view[field])
                    row.details = details
                    row.media_id = asset.id if asset else None
                    store_clips(row, clips)
                    row.cover_alt = row.cover_alt or row.title
                    row.cover_file = cover_file
                    row.gallery_files = files + [f for k, f, _ in uploads if k == "gallery"]
                    row.status = status
                    row.version += 1
                    row.updated_by = person.email
                    row.updated_at = now()
                    if status == "published" and row.published_at is None:
                        row.published_at = now()
                    target_id = row.id
                    db.flush()
                success = True
                return RedirectResponse(f"/admin/content/{target_id}/edit?saved=1", status_code=303)
            except IntegrityError:
                raise HTTPException(
                    409, "That link was just used. Reload and choose another slug."
                ) from None
            finally:
                if not success:
                    for path in created_files:
                        path.unlink(missing_ok=True)

    async def submit(request, entry_id=None):
        # Authenticate before parsing/processing uploaded images; verify again under lock on save.
        def auth():
            with Session(engine) as db:
                authorize(db, request)

        await run_in_threadpool(auth)
        origin = request.headers.get("origin")
        if (
            origin not in (None, settings.base_url)
            or request.headers.get("sec-fetch-site") == "cross-site"
        ):
            raise HTTPException(403, "Reopen the editor and try again.")
        async with request.form(max_files=9, max_fields=60, max_part_size=60000) as data:
            try:
                value = signer.loads(str(data.get("csrf", "")), max_age=3600)
                if not isinstance(value, str) or not hmac.compare_digest(
                    value, request.cookies.get(CSRF_COOKIE, "")
                ):
                    raise BadSignature("mismatch")
            except (BadSignature, TypeError):
                raise HTTPException(403, "Reopen the editor and try again.") from None
            return await run_in_threadpool(save, request, data, entry_id)

    @router.post("/admin/content/new")
    async def create(request: Request):
        return await submit(request)

    @router.post("/admin/content/{entry_id}")
    async def update(request: Request, entry_id: UUID):
        return await submit(request, entry_id)

    return router
