"""One supervised process drains selected durable queues through the existing dispatchers.

Selection and transport policy are validated before any queue is touched. Every job runs in
the transaction its existing processor opens; a lane failure rolls back only that job and never
skips the other selected lanes. Nothing here resets a status, forces a retry, decrypts a payload
or prints exception text.
"""

import fcntl
import json
import os
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from app.checkout import process_next
from app.mailer import dispatch_one as dispatch_mail
from app.marketing_worker import ACTIVE
from app.marketing_worker import dispatch_one as dispatch_marketing
from app.models import MailJob, MarketingJob, ShopifyReceipt

QUEUES = ("mail", "commerce", "marketing")
MAX_JOBS_RANGE = (1, 100)
INTERVAL_RANGE = (1.0, 300.0)
ATTENTION = ("failed", "review", "uncertain", "blocked")


class ConfigurationRejected(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def now():
    return datetime.now(UTC)


def validate_selection(settings, queues, *, live=False, mock_state=None):
    """Return the normalized lane tuple or raise before any queue is read or written."""
    if not queues:
        raise ConfigurationRejected("no_queue_selected")
    if any(queue not in QUEUES for queue in queues):
        raise ConfigurationRejected("unknown_queue")
    if len(set(queues)) != len(queues):
        raise ConfigurationRejected("duplicate_queue")
    selected = tuple(queue for queue in QUEUES if queue in queues)
    if live and mock_state:
        raise ConfigurationRejected("live_and_mock_conflict")
    live_transports = []
    if "mail" in selected and settings.mail_backend == "resend":
        live_transports.append("mail")
    # SHOPIFY_SALES_PAUSED only gates issuance; commerce must continue while paused.
    # Production checkout implies live payment mode (app.config); APP_ENV alone never gates it.
    if "commerce" in selected and (
        not settings.shopify_checkout_enabled or not settings.shopify_shop_domain
    ):
        raise ConfigurationRejected("commerce_processing_not_enabled")
    if "marketing" in selected:
        if not settings.marketing_enabled:
            raise ConfigurationRejected("marketing_not_enabled")
        if settings.marketing_backend == "klaviyo":
            live_transports.append("marketing")
        elif not mock_state:
            raise ConfigurationRejected("marketing_requires_mock_state")
        elif settings.app_env == "production":
            raise ConfigurationRejected("mock_in_production")
        elif not Path(mock_state).is_file():
            raise ConfigurationRejected("mock_state_missing")
    elif mock_state:
        raise ConfigurationRejected("mock_state_without_marketing")
    if live_transports and not live:
        raise ConfigurationRejected("live_transport_requires_flag")
    if live and not live_transports:
        raise ConfigurationRejected("live_flag_without_live_transport")
    return selected


def validate_bounds(max_jobs, interval=None):
    if not isinstance(max_jobs, int) or not MAX_JOBS_RANGE[0] <= max_jobs <= MAX_JOBS_RANGE[1]:
        raise ConfigurationRejected("max_jobs_out_of_range")
    if interval is not None and not (
        isinstance(interval, (int, float)) and INTERVAL_RANGE[0] <= interval <= INTERVAL_RANGE[1]
    ):
        raise ConfigurationRejected("interval_out_of_range")


def error_code(exc):
    # Class name only: messages may carry DSNs, addresses or provider responses.
    return type(exc).__name__


def write_private_json(path, data):
    """Atomic replace from a unique 0600 temp file in the same directory.

    mkstemp never follows a pre-existing path, two writers never share a temp name, and
    os.replace swaps the directory entry, so a symlink planted at the target is replaced,
    not written through.
    """
    path = Path(path)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(data, file, indent=1, sort_keys=True)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def acquire_status_lock(path):
    """Non-blocking exclusive ownership of a status path; the fd must stay open while running."""
    lock_path = Path(path).with_name(Path(path).name + ".lock")
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError:
        raise ConfigurationRejected("status_file_unwritable") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise ConfigurationRejected("status_file_in_use") from None
    except OSError:
        os.close(fd)
        raise ConfigurationRejected("status_file_unwritable") from None
    return fd


def marketing_adapter(settings, *, live=False, mock_state=None):
    """Construct the marketing transport before any lane runs; failures are sanitized codes."""
    if live:
        from app.klaviyo import live_client

        try:
            return live_client(settings)
        except ValueError:
            raise ConfigurationRejected("live_transport_not_configured") from None
    from app.marketing_mock import mock_client

    try:
        state = json.loads(Path(mock_state).read_text())
    except (OSError, ValueError):
        raise ConfigurationRejected("mock_state_unreadable") from None
    if not isinstance(state, dict):
        raise ConfigurationRejected("mock_state_unreadable")
    return mock_client(mock_state)


class Worker:
    """Fixed lane order, bounded jobs per lane per cycle, fresh transaction per job."""

    def __init__(
        self,
        engine,
        settings,
        queues,
        *,
        max_jobs=20,
        interval=None,
        marketing_client=None,
        status_path=None,
    ):
        self.engine, self.settings, self.queues = engine, settings, tuple(queues)
        self.max_jobs, self.interval, self.client = max_jobs, interval, marketing_client
        self.status_path = Path(status_path) if status_path else None
        self.stop = threading.Event()
        self.started_at = now()
        self.state, self.stop_reason = "starting", None
        self.cycles, self.last_cycle = 0, None
        self.totals = {queue: {"processed": 0, "errors": 0} for queue in self.queues}
        self.status_failures, self.status_error = 0, None

    def request_stop(self, reason="signal"):
        if self.stop_reason is None:
            self.stop_reason = reason
        self.stop.set()

    def _step(self, queue):
        if queue == "mail":
            return bool(dispatch_mail(self.engine, self.settings))
        if queue == "commerce":
            with Session(self.engine) as db, db.begin():
                return process_next(db, self.settings) is not None
        return dispatch_marketing(self.engine, self.settings, self.client) is not None

    def run_cycle(self):
        self.state = "running"
        started = now()
        lanes = {}
        for queue in self.queues:
            lane = {"processed": 0, "error": None, "saturated": False, "interrupted": False}
            lanes[queue] = lane
            for _ in range(self.max_jobs):
                if self.stop.is_set():
                    lane["interrupted"] = True
                    break
                try:
                    more = self._step(queue)
                except Exception as exc:  # noqa: BLE001 - sanitized, isolated per lane
                    lane["error"] = error_code(exc)
                    self.totals[queue]["errors"] += 1
                    break
                if not more:
                    break
                lane["processed"] += 1
                self.totals[queue]["processed"] += 1
                self.write_status()
            else:
                lane["saturated"] = True
            self.write_status()
        self.cycles += 1
        self.last_cycle = {
            "started_at": started.isoformat(),
            "finished_at": now().isoformat(),
            "lanes": lanes,
            "ok": all(lane["error"] is None for lane in lanes.values()),
            "interrupted": any(lane["interrupted"] for lane in lanes.values()),
        }
        self.write_status()
        return self.last_cycle

    def run_once(self):
        self.write_status()
        cycle = self.run_cycle()
        if self.stop.is_set():
            self.finish("stopped")
        else:
            self.finish("stopped" if cycle["ok"] else "failed", "once_complete")
        return cycle

    def run_loop(self, on_cycle=None):
        self.write_status()
        while not self.stop.is_set():
            cycle = self.run_cycle()
            if on_cycle is not None:
                on_cycle(cycle)
            if self.stop.is_set():
                break
            lanes = cycle["lanes"].values()
            # Drain a backlog immediately; failures and idle lanes wait the bounded interval.
            if cycle["ok"] and any(lane["saturated"] for lane in lanes):
                continue
            self.stop.wait(self.interval)
        self.finish("stopped")

    def finish(self, state, reason=None):
        self.state = state
        if self.stop_reason is None:
            self.stop_reason = reason
        self.write_status()

    def status(self):
        return {
            "pid": os.getpid(),
            "state": self.state,
            "queues": list(self.queues),
            "max_jobs": self.max_jobs,
            "interval": self.interval,
            "mode": "loop" if self.interval is not None else "once",
            "started_at": self.started_at.isoformat(),
            "heartbeat_at": now().isoformat(),
            "cycles": self.cycles,
            "totals": self.totals,
            "last_cycle": self.last_cycle,
            "stop_reason": self.stop_reason,
            "status_failures": self.status_failures,
        }

    def write_status(self, strict=False):
        """Heartbeat is best effort while processing; strict only during startup preflight."""
        if self.status_path is None:
            return
        try:
            write_private_json(self.status_path, self.status())
        except OSError as exc:
            self.status_failures += 1
            self.status_error = error_code(exc)
            if strict:
                raise ConfigurationRejected("status_file_unwritable") from None


def _age(moment, at):
    return None if moment is None else max(0, int((at - moment).total_seconds()))


def _due(db, at, statement):
    count, oldest = db.execute(statement).one()
    return {
        "due": count,
        "oldest_due_at": oldest.isoformat() if oldest else None,
        "oldest_due_age_seconds": _age(oldest, at),
    }


def report(engine, queues=QUEUES):
    """Aggregate counts only: no payloads, addresses, identifiers or provider calls."""
    at = now()
    out = {"generated_at": at.isoformat(), "queues": {}, "attention": {}}
    with Session(engine) as db, db.begin():
        db.execute(text("SET TRANSACTION READ ONLY"))
        for queue in queues:
            if queue == "mail":
                counts = dict(
                    db.execute(select(MailJob.status, func.count()).group_by(MailJob.status)).all()
                )
                pending = MailJob.status == "pending"
                entry = _due(
                    db,
                    at,
                    select(func.count(), func.min(MailJob.next_attempt_at)).where(
                        pending, MailJob.next_attempt_at <= at
                    ),
                )
                scheduled, next_at = db.execute(
                    select(func.count(), func.min(MailJob.next_attempt_at)).where(
                        pending, MailJob.next_attempt_at > at
                    )
                ).one()
                entry.update(
                    scheduled_retries=scheduled,
                    next_retry_at=next_at.isoformat() if next_at else None,
                )
            elif queue == "commerce":
                counts = dict(
                    db.execute(
                        select(ShopifyReceipt.status, func.count()).group_by(ShopifyReceipt.status)
                    ).all()
                )
                entry = _due(
                    db,
                    at,
                    select(func.count(), func.min(ShopifyReceipt.created_at)).where(
                        ShopifyReceipt.status == "pending"
                    ),
                )
            else:
                counts = dict(
                    db.execute(
                        select(MarketingJob.status, func.count()).group_by(MarketingJob.status)
                    ).all()
                )
                entry = _due(
                    db,
                    at,
                    select(func.count(), func.min(MarketingJob.next_attempt_at)).where(
                        MarketingJob.status.in_(ACTIVE),
                        ~(
                            (MarketingJob.operation == "purchase")
                            & (MarketingJob.status == "accepted")
                        ),
                        MarketingJob.next_attempt_at <= at,
                        or_(MarketingJob.lease_until.is_(None), MarketingJob.lease_until <= at),
                    ),
                )
                entry["stale_leases"] = db.scalar(
                    select(func.count()).where(
                        MarketingJob.status == "processing", MarketingJob.lease_until <= at
                    )
                )
            entry["counts"] = {status: counts.get(status, 0) for status in sorted(counts)}
            out["queues"][queue] = entry
            attention_statuses = ATTENTION + (("expired",) if queue == "marketing" else ())
            flagged = {
                status: counts[status] for status in attention_statuses if counts.get(status)
            }
            if flagged:
                out["attention"][queue] = flagged
    return out
