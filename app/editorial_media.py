"""Resumable owner-only uploads; CPU-heavy work runs in a separate CLI worker."""

import fcntl
import hashlib
import hmac
import io
import json
import math
import os
import re
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer
from PIL import Image
from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.admin_access import is_admin
from app.identity import CSRF_COOKIE, now, person_for
from app.models import EditorialClip, EditorialEntry, EditorialMedia, Person

CHUNK = 8 * 1024 * 1024
MAX_FILE = 1024 * 1024 * 1024
MAX_RESERVED = 10 * MAX_FILE
FREE_RESERVE = 512 * 1024 * 1024
PRIVATE = {"Cache-Control": "no-store, private", "X-Content-Type-Options": "nosniff"}


def referenced(media_id, *, public=False):
    single = select(EditorialEntry.id).where(EditorialEntry.media_id == media_id)
    clips = (
        select(EditorialClip.id)
        .join(EditorialEntry, EditorialClip.entry_id == EditorialEntry.id)
        .where(EditorialClip.media_id == media_id)
    )
    if public:
        single = single.where(EditorialEntry.status == "published")
        clips = clips.where(EditorialEntry.status == "published", EditorialClip.included.is_(True))
    return or_(single.exists(), clips.exists())


def directory(settings, media_id):
    return Path(settings.content_media_dir).resolve() / "videos" / UUID(str(media_id)).hex


def media_view(row):
    if row is None:
        return None
    ready = row.status == "ready"
    prefix = f"/media/editorial-video/{row.id}"
    return {
        "id": str(row.id),
        "filename": row.filename,
        "size": row.size,
        "bytesReceived": row.received,
        "chunkSize": CHUNK,
        "status": row.status,
        "duration": row.duration,
        "src": prefix + "/film.mp4" if ready else "",
        "poster": prefix + "/poster.webp" if ready else "",
        "error": row.error,
    }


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


def csrf(request, settings):
    if (
        request.headers.get("origin") not in (None, settings.base_url)
        or request.headers.get("sec-fetch-site") == "cross-site"
    ):
        raise HTTPException(403, "Reopen the editor and try again.")
    signer = URLSafeTimedSerializer(
        settings.app_secret.get_secret_value(), salt="editorial-csrf-v1"
    )
    try:
        value = signer.loads(request.headers.get("x-csrf-token", ""), max_age=3600)
        if not isinstance(value, str) or not hmac.compare_digest(
            value, request.cookies.get(CSRF_COOKIE, "")
        ):
            raise BadSignature("mismatch")
    except (BadSignature, TypeError):
        raise HTTPException(403, "Reopen the editor and try again.") from None


def reserve_disk(settings, size):
    root = Path(settings.content_media_dir).resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o750)
    if shutil.disk_usage(root).free < size * 2 + FREE_RESERVE:
        raise HTTPException(507, "There isn't enough storage for this video. Try a smaller file.")


def router_for(engine, settings):
    router = APIRouter()

    def read_access(request):
        with Session(engine) as db:
            authorize(db, request)

    def fetch(db, media_id):
        row = db.scalar(
            select(EditorialMedia).where(EditorialMedia.id == media_id).with_for_update()
        )
        if row is None:
            raise HTTPException(404, "Upload not found.")
        return row

    def create(request, data):
        if not isinstance(data, dict):
            raise HTTPException(422, "Choose a video file.")
        name, size, fingerprint = data.get("filename"), data.get("size"), data.get("fingerprint")
        if (
            not isinstance(name, str)
            or not name
            or len(name) > 200
            or Path(name).name != name
            or "\\" in name
            or any(ord(c) < 32 for c in name)
            or Path(name).suffix.lower() not in {".mov", ".mp4", ".m4v"}
        ):
            raise HTTPException(422, "Choose an MP4, MOV or M4V video.")
        if type(size) is not int or not 0 < size <= MAX_FILE:
            raise HTTPException(422, "Videos must be 1 GB or smaller.")
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            raise HTTPException(422, "Reselect the video and try again.")
        with Session(engine) as db, db.begin():
            person = authorize(db, request, lock=True)
            # Bound concurrent storage reservations across admins and app workers.
            db.execute(text("SELECT pg_advisory_xact_lock(4242112416)"))
            existing = db.scalar(
                select(EditorialMedia).where(
                    EditorialMedia.owner_id == person.id, EditorialMedia.fingerprint == fingerprint
                )
            )
            if existing:
                if existing.size != size or existing.filename != name:
                    raise HTTPException(409, "This selection doesn't match the original upload.")
                if existing.status == "cancelled":
                    lockfile = Path(settings.content_media_dir).resolve() / ".video-worker.lock"
                    with lockfile.open("a") as lease:
                        try:
                            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            raise HTTPException(
                                409, "The previous upload is still stopping. Try again shortly."
                            ) from None
                        shutil.rmtree(directory(settings, existing.id), ignore_errors=True)
                    reserved = db.scalar(
                        select(func.coalesce(func.sum(EditorialMedia.size), 0)).where(
                            EditorialMedia.status.in_(
                                ["uploading", "queued", "processing", "failed"]
                            )
                        )
                    )
                    active = db.scalar(
                        select(func.count())
                        .select_from(EditorialMedia)
                        .where(
                            EditorialMedia.owner_id == person.id,
                            EditorialMedia.status.in_(["uploading", "queued", "processing"]),
                        )
                    )
                    if reserved + size > MAX_RESERVED or active >= 3:
                        raise HTTPException(409, "Finish or cancel an existing upload first.")
                    reserve_disk(settings, size)
                    existing.status, existing.error, existing.received = "uploading", "", 0
                    existing.updated_at = now()
                return JSONResponse(media_view(existing), headers=PRIVATE)
            reserved = db.scalar(
                select(func.coalesce(func.sum(EditorialMedia.size), 0)).where(
                    EditorialMedia.status.in_(["uploading", "queued", "processing", "failed"])
                )
            )
            count = db.scalar(
                select(func.count())
                .select_from(EditorialMedia)
                .where(
                    EditorialMedia.owner_id == person.id,
                    EditorialMedia.status.in_(["uploading", "queued", "processing"]),
                )
            )
            if reserved + size > MAX_RESERVED or count >= 3:
                raise HTTPException(
                    409, "Finish or cancel an existing upload before starting another."
                )
            reserve_disk(settings, size)
            row = EditorialMedia(
                id=uuid4(),
                owner_id=person.id,
                fingerprint=fingerprint,
                filename=name,
                size=size,
                received=0,
                status="uploading",
                duration=0,
                error="",
            )
            db.add(row)
            db.flush()
            return JSONResponse(media_view(row), status_code=201, headers=PRIVATE)

    @router.post("/admin/content/uploads")
    async def start(request: Request):
        await run_in_threadpool(read_access, request)
        csrf(request, settings)
        try:
            data = await request.json()
        except (ValueError, UnicodeError):
            raise HTTPException(422, "Choose a video file.") from None
        return await run_in_threadpool(create, request, data)

    @router.get("/admin/content/uploads/{media_id}")
    def status(request: Request, media_id: UUID):
        with Session(engine) as db:
            authorize(db, request)
            row = db.get(EditorialMedia, media_id)
            if row is None:
                raise HTTPException(404)
            return JSONResponse(media_view(row), headers=PRIVATE)

    def write_chunk(request, media_id, raw, offset):
        with Session(engine) as db, db.begin():
            authorize(db, request, lock=True)
            row = fetch(db, media_id)
            if row.status != "uploading":
                raise HTTPException(409, "This upload is no longer receiving data.")
            if offset > row.received or offset + len(raw) > row.size:
                raise HTTPException(
                    409, "The upload position changed. Resume from its current position."
                )
            folder = directory(settings, row.id)
            folder.mkdir(parents=True, exist_ok=True, mode=0o750)
            target = folder / "original"
            if target.is_symlink():
                raise HTTPException(409, "Start a new upload.")
            if offset < row.received:
                if offset + len(raw) > row.received or not target.is_file():
                    raise HTTPException(409, "The upload position changed.")
                with target.open("rb") as f:
                    f.seek(offset)
                    if not hmac.compare_digest(
                        hashlib.sha256(f.read(len(raw))).digest(), hashlib.sha256(raw).digest()
                    ):
                        raise HTTPException(409, "This chunk doesn't match the uploaded file.")
                return JSONResponse(media_view(row), headers=PRIVATE)
            if target.exists() and target.stat().st_size < row.received:
                raise HTTPException(
                    409, "The stored upload is incomplete. Cancel and upload again."
                )
            reserve_disk(settings, len(raw))
            # fsync before DB checkpoint. After a crash, discard any uncommitted tail.
            fd = os.open(target, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "r+b") as f:
                f.truncate(row.received)
                f.seek(row.received)
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            row.received += len(raw)
            row.updated_at = now()
            return JSONResponse(media_view(row), headers=PRIVATE)

    @router.post("/admin/content/uploads/{media_id}/chunk")
    async def chunk(request: Request, media_id: UUID):
        await run_in_threadpool(read_access, request)
        csrf(request, settings)
        offset = request.headers.get("upload-offset", "")
        if not re.fullmatch(r"\d{1,12}", offset):
            raise HTTPException(422, "Invalid upload position.")
        raw = await request.body()
        if not 0 < len(raw) <= CHUNK:
            raise HTTPException(413, "Upload chunks must be between one byte and 8 MB.")
        return await run_in_threadpool(write_chunk, request, media_id, raw, int(offset))

    def action(request, media_id, command):
        csrf(request, settings)
        with Session(engine) as db, db.begin():
            authorize(db, request, lock=True)
            row = fetch(db, media_id)
            if command == "cancel":
                if db.scalar(select(referenced(row.id))):
                    raise HTTPException(
                        409, "This video is attached to a post. Remove it from that post first."
                    )
                if row.status != "processing":
                    shutil.rmtree(directory(settings, row.id), ignore_errors=True)
                row.status, row.error = "cancelled", ""
            elif command in {"complete", "retry"}:
                if row.status in {"queued", "processing", "ready"}:
                    return JSONResponse(media_view(row), headers=PRIVATE)
                if row.status not in {"uploading", "failed"} or (
                    row.status == "failed" and command != "retry"
                ):
                    raise HTTPException(409, "Retry or select the video again.")
                source = directory(settings, row.id) / "original"
                if (
                    row.received != row.size
                    or not source.is_file()
                    or source.stat().st_size != row.size
                ):
                    raise HTTPException(409, "Finish uploading the file first.")
                row.status, row.error = "queued", ""
            row.updated_at = now()
            return JSONResponse(media_view(row), headers=PRIVATE)

    @router.post("/admin/content/uploads/{media_id}/complete")
    def complete(request: Request, media_id: UUID):
        return action(request, media_id, "complete")

    @router.post("/admin/content/uploads/{media_id}/retry")
    def retry(request: Request, media_id: UUID):
        return action(request, media_id, "retry")

    @router.post("/admin/content/uploads/{media_id}/cancel")
    def cancel(request: Request, media_id: UUID):
        return action(request, media_id, "cancel")

    @router.get("/media/editorial-video/{media_id}/{filename}")
    def video(request: Request, media_id: UUID, filename: str):
        if filename not in {"film.mp4", "poster.webp"}:
            raise HTTPException(404)
        with Session(engine) as db:
            row = db.get(EditorialMedia, media_id)
            if not row or row.status != "ready":
                raise HTTPException(404)
            if not is_admin(person_for(db, request)) and not db.scalar(
                select(referenced(media_id, public=True))
            ):
                raise HTTPException(404)
        target = directory(settings, media_id) / filename
        if not target.is_file() or target.is_symlink():
            raise HTTPException(404)
        return FileResponse(
            target,
            media_type="video/mp4" if filename.endswith("mp4") else "image/webp",
            headers=PRIVATE,
        )

    return router


def probe(settings, path):
    result = subprocess.run(
        [
            settings.content_ffprobe,
            "-v",
            "error",
            "-protocol_whitelist",
            "file,pipe",
            "-f",
            "mov",
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        timeout=30,
        check=True,
    )
    data = json.loads(result.stdout)
    video = next(
        (
            s
            for s in data.get("streams", [])
            if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")
        ),
        None,
    )
    duration = float(data.get("format", {}).get("duration", 0))
    if not video or not math.isfinite(duration) or not 0.1 <= duration <= 3600:
        raise ValueError("Choose a video between one second and one hour long.")
    if not 0 < int(video.get("width", 0)) <= 8192 or not 0 < int(video.get("height", 0)) <= 8192:
        raise ValueError("The video dimensions are not supported.")
    return duration


def process_one(engine, settings):
    """One worker per media directory. A crash safely retries the same durable job."""
    root = Path(settings.content_media_dir).resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o750)
    with (root / ".video-worker.lock").open("a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "busy"
        with Session(engine) as db, db.begin():
            row = db.scalar(
                select(EditorialMedia)
                .where(EditorialMedia.status.in_(["queued", "processing"]))
                .order_by(EditorialMedia.created_at)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if row is None:
                return "idle"
            row.status, row.error, row.updated_at = "processing", "", now()
            media_id = row.id
        folder = directory(settings, media_id)
        output, poster = folder / "processing.mp4", folder / "processing.webp"
        failure = ""
        try:
            source_duration = probe(settings, folder / "original")
            # A long, highly compressed original can produce a much larger prepared MP4.
            # Reserve against the output bitrate as well as the incoming file.
            expected_output = math.ceil(source_duration * 2_596_000 / 8)
            reserve_disk(settings, max((folder / "original").stat().st_size, expected_output))
            subprocess.run(
                [
                    settings.content_ffmpeg,
                    "-v",
                    "error",
                    "-nostdin",
                    "-y",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-f",
                    "mov",
                    "-i",
                    str(folder / "original"),
                    "-map",
                    "0:V:0",
                    "-map",
                    "0:a:0?",
                    "-map_metadata",
                    "-1",
                    "-map_chapters",
                    "-1",
                    "-vf",
                    "scale=w='min(1280,iw)':h='min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "24",
                    "-maxrate",
                    "2500k",
                    "-bufsize",
                    "5000k",
                    "-pix_fmt",
                    "yuv420p",
                    "-threads",
                    "1",
                    "-filter_threads",
                    "1",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "96k",
                    "-ac",
                    "2",
                    "-movflags",
                    "+faststart",
                    "-f",
                    "mp4",
                    str(output),
                ],
                capture_output=True,
                timeout=900,
                check=True,
            )
            duration = probe(settings, output)
            frame = subprocess.run(
                [
                    settings.content_ffmpeg,
                    "-v",
                    "error",
                    "-nostdin",
                    "-y",
                    "-ss",
                    str(min(0.5, duration / 3)),
                    "-i",
                    str(output),
                    "-frames:v",
                    "1",
                    "-threads",
                    "1",
                    "-c:v",
                    "png",
                    "-f",
                    "image2pipe",
                    "pipe:1",
                ],
                capture_output=True,
                timeout=30,
                check=True,
            )
            with Image.open(io.BytesIO(frame.stdout)) as picture:
                picture.convert("RGB").save(poster, format="WEBP", quality=88)
            with Session(engine) as db, db.begin():
                row = db.scalar(
                    select(EditorialMedia).where(EditorialMedia.id == media_id).with_for_update()
                )
                if row.status == "cancelled":
                    shutil.rmtree(folder, ignore_errors=True)
                    return "cancelled"
                for source, filename in [(output, "film.mp4"), (poster, "poster.webp")]:
                    source.chmod(0o640)
                    with source.open("rb") as f:
                        os.fsync(f.fileno())
                    os.replace(source, folder / filename)
                row.status, row.duration, row.error, row.updated_at = "ready", duration, "", now()
            # Original is not a second permanent storage bill; retain only prepared media.
            try:
                (folder / "original").unlink(missing_ok=True)
            except OSError:
                pass  # Prepared media stays ready; an operator may remove this private original.
            return "ready"
        except FileNotFoundError:
            failure = "Video preparation is unavailable. Please retry after the media worker is configured."
        except ValueError as exc:
            failure = str(exc)
        except subprocess.TimeoutExpired:
            failure = "This video took too long to prepare. Try a shorter or smaller export."
        except (subprocess.CalledProcessError, OSError, HTTPException, json.JSONDecodeError):
            failure = (
                "This file could not be prepared. Try an MP4 or MOV exported from the original."
            )
        finally:
            output.unlink(missing_ok=True)
            poster.unlink(missing_ok=True)
        with Session(engine) as db, db.begin():
            row = db.scalar(
                select(EditorialMedia).where(EditorialMedia.id == media_id).with_for_update()
            )
            if row.status != "cancelled":
                row.status, row.error, row.updated_at = "failed", failure, now()
            else:
                shutil.rmtree(folder, ignore_errors=True)
        return "failed"


def expire_uploads(engine, settings):
    """Only abandoned unattached uploads; published/prepared media are never aged out."""
    count = 0
    with Session(engine) as db, db.begin():
        rows = db.scalars(
            select(EditorialMedia)
            .where(
                EditorialMedia.status.in_(["uploading", "failed", "cancelled"]),
                EditorialMedia.updated_at < now() - timedelta(days=7),
                ~referenced(EditorialMedia.id),
            )
            .with_for_update(skip_locked=True)
        )
        for row in rows:
            shutil.rmtree(directory(settings, row.id), ignore_errors=True)
            row.status, row.error, row.updated_at = "cancelled", "", now()
            count += 1
    return count
