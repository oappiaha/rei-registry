"""Provider-neutral launch policy: fail-closed preflight, a separate locked migration step and
read-only liveness/readiness probes for the web and worker processes.

Nothing here installs a service, chooses a host, sends mail or calls a provider. Every refusal is
a constant reason code; no setting value, DSN, exception text or database string is echoed. The
only database string reported is an Alembic revision, and only when it is one this source ships.
"""

import os
import stat
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from alembic.config import Config
from alembic.script import ScriptDirectory
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from alembic import command
from app.config import Settings
from app.db import make_engine
from app.monitoring import StatusUnreadable, Thresholds, check_heartbeat, select_queues
from app.worker import ConfigurationRejected, now

ROOT = Path(__file__).resolve().parent.parent
ROLES = ("web", "worker", "migrate")
# Session-level advisory key reserved for the migration step (distinct from every
# pg_advisory_xact_lock key the application takes, which are hashed per row/scope).
MIGRATION_LOCK_KEY = 0x7265695F6D6967  # "rei_mig"
MIGRATION_LOCK_WAIT = (0.0, 600.0)
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


class Rejected(Exception):
    """A launch refusal; `reason` is a constant code and `detail` holds only constants."""

    def __init__(self, reason, **detail):
        super().__init__(reason)
        self.reason, self.detail = reason, detail


def alembic_config():
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    config.set_main_option("path_separator", "os")
    return config


def script_revisions():
    """(head, every revision id this source ships)."""
    scripts = ScriptDirectory.from_config(alembic_config())
    heads = scripts.get_heads()
    if len(heads) != 1:
        raise Rejected("source_multiple_heads")
    return heads[0], {revision.revision for revision in scripts.walk_revisions()}


def check_env_file(path=".env"):
    """Settings reads `.env` from the working directory; when present it must be private."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise Rejected("env_file_not_regular")
    if info.st_mode & 0o077:
        raise Rejected("env_file_permissions")
    return True


def load_settings():
    try:
        return Settings()
    except ValidationError as exc:
        # Field locations and validator messages are constants; `input` is never reported.
        errors = [
            {
                "field": ".".join(str(part) for part in error["loc"]) or "settings",
                "message": error["msg"],
            }
            for error in exc.errors(include_input=False, include_url=False)
        ]
        raise Rejected("invalid_settings", errors=errors) from None


def egress(settings):
    """Which external transports this configuration could use; booleans and enum constants only."""
    return {
        "app_env": settings.app_env,
        "mail": settings.mail_backend,
        "marketing": settings.marketing_backend if settings.marketing_enabled else "disabled",
        "shopify_intake": bool(settings.shopify_shop_domain),
        "shopify_admin_read": bool(settings.shopify_admin_token or settings.shopify_client_id),
        "checkout": settings.shopify_checkout_enabled,
        "payment_mode": settings.shopify_payment_mode,
    }


def check_production(settings):
    """Launch-time rules on top of app.config for a deployment that claims to be production."""
    if settings.app_env != "production":
        return
    for name in ("base_url", "chip_url_base"):
        if urlsplit(getattr(settings, name)).hostname in LOOPBACK_HOSTS:
            raise Rejected("loopback_origin_in_production", setting=name.upper())
    if "@example." in settings.email_from:
        raise Rejected("placeholder_sender_in_production")


def schema_state(engine, known):
    """The database revision, reported only when this source ships it."""
    with engine.connect() as connection:
        table = connection.execute(text("SELECT to_regclass('alembic_version')")).scalar()
        if table is None:
            return {"present": False, "revision": None, "known": True}
        rows = connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
    if len(rows) != 1:
        return {"present": True, "revision": None, "known": not rows}
    return {
        "present": True,
        "revision": rows[0] if rows[0] in known else None,
        "known": rows[0] in known,
    }


def check_local_mail_dir(settings):
    if settings.mail_backend != "local":
        return
    path = Path(settings.local_mail_dir)
    target = path if path.exists() else path.parent
    if not target.is_dir() or not os.access(target, os.W_OK | os.X_OK):
        raise Rejected("local_mail_dir_unwritable")


def preflight(role, *, worker_selection=None):
    """Validate everything a role needs before it binds a port, touches a queue or migrates.

    Returns a constant-only summary or raises Rejected. `worker_selection` is a callable taking
    the settings and raising ConfigurationRejected, so the worker's own policy is reused as is.
    """
    if role not in ROLES:
        raise Rejected("unknown_role")
    env_file = check_env_file()
    settings = load_settings()
    check_production(settings)
    if role == "worker":
        check_local_mail_dir(settings)
        if worker_selection is not None:
            try:
                worker_selection(settings)
            except ConfigurationRejected as exc:
                raise Rejected(exc.reason) from None
    head, known = script_revisions()
    if role != "migrate":
        from app.main import SCHEMA_REVISION  # settings are valid, so the import cannot fail

        if SCHEMA_REVISION != head:
            raise Rejected("source_schema_mismatch")
    engine = make_engine(settings)
    try:
        state = schema_state(engine, known)
    except SQLAlchemyError:
        raise Rejected("database_unavailable") from None
    finally:
        engine.dispose()
    schema = {"database": state["revision"], "expected": head}
    if not state["known"]:
        raise Rejected("schema_unknown_revision", schema=schema)
    if role != "migrate" and state["revision"] != head:
        raise Rejected(
            "schema_missing" if not state["present"] else "schema_not_current", schema=schema
        )
    return {
        "role": role,
        "schema": schema,
        "env_file": env_file,
        "egress": egress(settings),
    }, settings


def migrate(*, check=False, lock_wait=60.0):
    """The only schema writer: upgrade to head under a session advisory lock.

    `check` never writes: it reports whether an upgrade is pending. Concurrent callers wait up to
    `lock_wait` seconds and then refuse with `migration_in_progress` rather than racing.
    """
    if not (
        isinstance(lock_wait, (int, float))
        and MIGRATION_LOCK_WAIT[0] <= lock_wait <= MIGRATION_LOCK_WAIT[1]
    ):
        raise Rejected("lock_wait_out_of_range")
    summary, settings = preflight("migrate")
    head = summary["schema"]["expected"]
    before = summary["schema"]["database"]
    if check:
        return {**summary, "pending": before != head}
    engine = make_engine(settings)
    try:
        with engine.connect() as lock:
            deadline = time.monotonic() + lock_wait
            while not lock.execute(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": MIGRATION_LOCK_KEY}
            ).scalar():
                lock.rollback()
                if time.monotonic() >= deadline:
                    raise Rejected("migration_in_progress")
                time.sleep(0.25)
            lock.commit()
            try:
                # Re-read under the lock: another runner may have finished while we waited.
                before = schema_state(engine, script_revisions()[1])["revision"]
                if before != head:
                    command.upgrade(alembic_config(), "head")
                after = schema_state(engine, script_revisions()[1])
            finally:
                lock.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK_KEY})
                lock.commit()
    except Rejected:
        raise
    except Exception as exc:  # noqa: BLE001 - Alembic/DB errors: class name only, never text
        raise Rejected("migration_failed", error=type(exc).__name__) from None
    finally:
        engine.dispose()
    if after["revision"] != head:
        raise Rejected(
            "migration_incomplete", schema={"database": after["revision"], "expected": head}
        )
    return {
        **summary,
        "schema": {"database": head, "expected": head},
        "from": before,
        "to": head,
        "applied": before != head,
    }


def worker_heartbeat(status_file, *, max_age=None, queues=None, check_pid=False, at=None):
    """Liveness of one worker from its private status file only: no database, no writes.

    Healthy means state `running`, a fresh heartbeat (default: its interval + 60 s), coverage of
    any named lanes and a successful last cycle. `check_pid` additionally requires the recorded
    PID to exist, which is meaningful only when the probe shares the worker's PID namespace.
    """
    at = at or now()
    selected = select_queues(queues) if queues else ()
    if max_age is not None and not (
        isinstance(max_age, (int, float)) and not isinstance(max_age, bool) and max_age >= 0
    ):
        raise ConfigurationRejected("threshold_out_of_range")
    try:
        result = check_heartbeat(
            status_file, at, selected, Thresholds(max_heartbeat_age_seconds=max_age)
        )
    except StatusUnreadable as exc:
        return {"status": "unknown", "reason": exc.reason, "checked_at": at.isoformat()}
    flags = list(result["flags"])
    if check_pid:
        from app.monitoring import read_status_file

        try:
            pid = read_status_file(status_file).get("pid")
        except StatusUnreadable as exc:
            return {"status": "unknown", "reason": exc.reason, "checked_at": at.isoformat()}
        alive = isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
        if alive:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                alive = False
            except PermissionError:
                pass  # exists, owned by someone else
        if not alive:
            flags.append("process_not_alive")
        result["not_verified"] = [
            item for item in result["not_verified"] if item != "process_liveness"
        ]
    return {
        "status": "unhealthy" if flags else "healthy",
        "checked_at": at.isoformat(),
        "heartbeat": {
            key: result[key]
            for key in ("state", "age_seconds", "max_age_seconds", "last_cycle_ok", "not_verified")
        },
        "flags": flags,
    }


def web_readiness(url, *, expected=None, timeout=3.0):
    """GET {origin}/readyz without proxies or redirects; healthy only on 200 ready at `expected`."""
    parts = urlsplit(url)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
    ):
        raise ConfigurationRejected("invalid_url")
    if expected is None:
        expected = script_revisions()[0]
    origin = f"{parts.scheme}://{parts.netloc}"
    try:
        response = httpx.get(
            origin + "/readyz", timeout=timeout, follow_redirects=False, trust_env=False
        )
    except httpx.HTTPError as exc:
        return {"status": "unhealthy", "reason": "unreachable", "error": type(exc).__name__}
    try:
        body = response.json()
    except ValueError:
        body = {}
    ready = (
        response.status_code == 200
        and isinstance(body, dict)
        and body.get("status") == "ready"
        and body.get("schema") == expected
    )
    return {
        "status": "healthy" if ready else "unhealthy",
        "http_status": response.status_code,
        "ready": ready,
        "schema_matches": isinstance(body, dict) and body.get("schema") == expected,
    }
