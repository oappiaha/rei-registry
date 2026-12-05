"""Read-only operational monitor over the existing worker report and an optional heartbeat file.

Nothing here dispatches, decrypts, retries, locks or writes. The queue picture comes from
`app.worker.report` (aggregate counts in a READ ONLY transaction); the heartbeat picture comes
from the private status file `scripts.worker --status-file` writes, opened read-only without
following symlinks. Output values are either integers computed here, threshold values the
operator supplied, or constants from the allowlists below: no untrusted string from the status
file, the database or the environment is ever echoed.

Semantics worth knowing before reading the numbers:

- `due` / `oldest_due_age_seconds` describe work that is *ready for processing now*. For mail and
  marketing the age counts from the row's retry deadline (`next_attempt_at`), for commerce from
  when the pending receipt was recorded. It is never the age of a purchase, invitation or order.
- A heartbeat is judged on its current `state`, freshness, whether it covers the selected lanes
  and whether its *last* cycle succeeded. Lifetime `totals` are deliberately ignored so a worker
  that recovered after an earlier error is reported healthy again.
- A fresh heartbeat proves that *some* process wrote the file recently. It is not proof that the
  recorded PID is alive, nor that the writer runs against the database this monitor reads; both
  are reported as `not_verified` and remain the operator's responsibility.
"""

import json
import math
import os
import stat
from dataclasses import asdict, dataclass
from datetime import datetime

from sqlalchemy.exc import SQLAlchemyError

from app.worker import ATTENTION, INTERVAL_RANGE, QUEUES, ConfigurationRejected, now, report

DEFAULT_QUEUES = ("mail", "commerce")
STATES = ("starting", "running", "stopped", "failed")
STATUS = ("healthy", "attention", "unknown")
EXIT = {"healthy": 0, "attention": 1, "unknown": 2}
MAX_STATUS_BYTES = 64 * 1024
FUTURE_SKEW_SECONDS = 5
# Local defaults for a worker polling every few seconds. They are starting points for an
# operator, not a service-level commitment; override every one of them on the command line.
DEFAULT_MAX_DUE_AGE_SECONDS = 300
DEFAULT_MAX_DUE_COUNT = 100
DEFAULT_MAX_ATTENTION = 0
STALE_GRACE_SECONDS = 60  # the documented worker rule: dead when older than interval + 60 s
DEFAULT_WORKER_INTERVAL = 5.0  # scripts.worker --interval default, used when the file has none
NOT_VERIFIED = ("process_liveness", "environment_identity")


class StatusUnreadable(Exception):
    """The heartbeat file cannot be judged; the reason is a constant code, never file content."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Thresholds:
    max_due_age_seconds: float = DEFAULT_MAX_DUE_AGE_SECONDS
    max_due_count: int = DEFAULT_MAX_DUE_COUNT
    max_attention: int = DEFAULT_MAX_ATTENTION
    max_heartbeat_age_seconds: float | None = None  # None: use the file's interval + 60 s


def _is_finite(value):
    """math.isfinite raises OverflowError for integers beyond the float range; treat as not finite."""
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _finite_non_negative(value, *, integer):
    if isinstance(value, bool):
        return False
    if integer:
        return isinstance(value, int) and value >= 0
    return isinstance(value, (int, float)) and _is_finite(value) and value >= 0


def validate_thresholds(
    *,
    max_due_age_seconds=None,
    max_due_count=None,
    max_attention=None,
    max_heartbeat_age_seconds=None,
):
    """Return Thresholds or raise `threshold_out_of_range`; None keeps the documented default."""
    defaults = Thresholds()
    chosen = {
        "max_due_age_seconds": (max_due_age_seconds, False),
        "max_due_count": (max_due_count, True),
        "max_attention": (max_attention, True),
    }
    values = {}
    for name, (value, integer) in chosen.items():
        if value is None:
            value = getattr(defaults, name)
        elif not _finite_non_negative(value, integer=integer):
            raise ConfigurationRejected("threshold_out_of_range")
        values[name] = value
    if max_heartbeat_age_seconds is not None and not _finite_non_negative(
        max_heartbeat_age_seconds, integer=False
    ):
        raise ConfigurationRejected("threshold_out_of_range")
    return Thresholds(max_heartbeat_age_seconds=max_heartbeat_age_seconds, **values)


def select_queues(queues=None):
    """Mail and commerce unless lanes are named explicitly; marketing is never implied."""
    if not queues:
        return DEFAULT_QUEUES
    if any(queue not in QUEUES for queue in queues):
        raise ConfigurationRejected("unknown_queue")
    if len(set(queues)) != len(queues):
        raise ConfigurationRejected("duplicate_queue")
    return tuple(queue for queue in QUEUES if queue in queues)


def _reject_constant(_):
    raise ValueError("non-finite JSON constant")


def read_status_file(path):
    """Read at most MAX_STATUS_BYTES from a regular file without following a symlink or locking."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        raise StatusUnreadable("status_file_missing") from None
    except (OSError, ValueError, TypeError):  # ValueError: embedded NUL in the path
        raise StatusUnreadable("status_file_unreadable") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise StatusUnreadable("status_file_not_regular")
        if info.st_size > MAX_STATUS_BYTES:
            raise StatusUnreadable("status_file_too_large")
        chunks, remaining = [], MAX_STATUS_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except OSError:
        raise StatusUnreadable("status_file_unreadable") from None
    finally:
        os.close(fd)
    if len(raw) > MAX_STATUS_BYTES:
        raise StatusUnreadable("status_file_too_large")
    try:
        body = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise StatusUnreadable("status_file_malformed") from None
    return body


def _number(value, *, low=None, high=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not _is_finite(value):
        return None
    if (low is not None and value < low) or (high is not None and value > high):
        return None
    return value


def parse_status(body, at):
    """Strict allowlisted view of a heartbeat document; anything else is `status_file_malformed`."""
    if not isinstance(body, dict):
        raise StatusUnreadable("status_file_malformed")
    state = body.get("state")
    queues = body.get("queues")
    moment = body.get("heartbeat_at")
    interval = body.get("interval")
    last_cycle = body.get("last_cycle")
    if state not in STATES:
        raise StatusUnreadable("status_file_malformed")
    if not isinstance(queues, list) or any(queue not in QUEUES for queue in queues):
        raise StatusUnreadable("status_file_malformed")
    if not isinstance(moment, str) or len(moment) > 64:
        raise StatusUnreadable("status_file_malformed")
    try:
        heartbeat_at = datetime.fromisoformat(moment)
    except ValueError:
        raise StatusUnreadable("status_file_malformed") from None
    if heartbeat_at.tzinfo is None:
        raise StatusUnreadable("status_file_malformed")
    if interval is not None:
        interval = _number(interval, low=INTERVAL_RANGE[0], high=INTERVAL_RANGE[1])
        if interval is None:
            raise StatusUnreadable("status_file_malformed")
    if last_cycle is not None:
        if not isinstance(last_cycle, dict) or not isinstance(last_cycle.get("ok"), bool):
            raise StatusUnreadable("status_file_malformed")
        last_cycle = last_cycle["ok"]
    age = (at - heartbeat_at).total_seconds()
    if age < -FUTURE_SKEW_SECONDS:
        raise StatusUnreadable("heartbeat_in_future")
    return {
        "state": state,
        "queues": tuple(queues),
        "age_seconds": max(0.0, age),  # fractional: compared exactly, rounded only for output
        "interval": interval,
        "last_cycle_ok": last_cycle,
    }


def check_heartbeat(path, at, selected, thresholds):
    """Judge a heartbeat file read-only; raises StatusUnreadable when it cannot be judged."""
    parsed = parse_status(read_status_file(path), at)
    limit = thresholds.max_heartbeat_age_seconds
    if limit is None:
        interval = parsed["interval"] if parsed["interval"] is not None else DEFAULT_WORKER_INTERVAL
        limit = interval + STALE_GRACE_SECONDS
    flags = []
    if parsed["state"] != "running":
        flags.append("worker_not_running")
    if parsed["age_seconds"] > limit:
        flags.append("heartbeat_stale")
    covered = all(queue in parsed["queues"] for queue in selected)
    if not covered:
        flags.append("queue_not_covered")
    if parsed["last_cycle_ok"] is False:
        flags.append("last_cycle_failed")
    return {
        "checked": True,
        "state": parsed["state"],
        "age_seconds": round(parsed["age_seconds"], 3),
        "max_age_seconds": limit,
        "queues_cover_selection": covered,
        "last_cycle_ok": parsed["last_cycle_ok"],
        "flags": flags,
        "not_verified": list(NOT_VERIFIED),
    }


def not_checked():
    return {"checked": False, "result": "not_checked"}


def evaluate(body, selected, thresholds, heartbeat, at):
    """Pure judgement of a report body (as `app.worker.report` returns it) plus a heartbeat view."""
    queues, flags = {}, []
    for queue in selected:
        entry = body["queues"][queue]
        attention_statuses = ATTENTION + (("expired",) if queue == "marketing" else ())
        attention = {
            status: int(body.get("attention", {}).get(queue, {}).get(status, 0))
            for status in attention_statuses
        }
        attention = {status: count for status, count in attention.items() if count}
        stale = int(entry.get("stale_leases", 0) or 0)
        total = sum(attention.values()) + stale
        age = entry.get("oldest_due_age_seconds")
        view = {
            "due": int(entry["due"]),
            "oldest_due_age_seconds": None if age is None else int(age),
            "attention": attention,
            "stale_leases": stale,
            "attention_total": total,
            "flags": [],
        }
        if view["due"] > thresholds.max_due_count:
            view["flags"].append("due_count")
        if age is not None and age > thresholds.max_due_age_seconds:
            view["flags"].append("due_age")
        if total > thresholds.max_attention:
            view["flags"].append("attention")
        flags.extend(f"{queue}.{flag}" for flag in view["flags"])
        queues[queue] = view
    flags.extend(f"heartbeat.{flag}" for flag in heartbeat.get("flags", ()))
    return {
        "status": "attention" if flags else "healthy",
        "checked_at": at.isoformat(),
        "queues": queues,
        "heartbeat": heartbeat,
        "thresholds": asdict(thresholds),
        "flags": flags,
    }


def unknown(reason, selected, at):
    return {
        "status": "unknown",
        "reason": reason,
        "checked_at": at.isoformat(),
        "queues_selected": list(selected),
    }


def run_monitor(engine, selected, thresholds, status_path=None, at=None):
    """Return the result document; `EXIT[result["status"]]` is the process exit code."""
    at = at or now()
    try:
        # `is not None`, not truthiness: an empty path is a request that must fail, never a bypass.
        heartbeat = (
            check_heartbeat(status_path, at, selected, thresholds)
            if status_path is not None
            else None
        )
    except StatusUnreadable as exc:
        return unknown(exc.reason, selected, at)
    try:
        body = report(engine, selected)
    except SQLAlchemyError:
        return unknown("database_unavailable", selected, at)
    return evaluate(body, selected, thresholds, heartbeat or not_checked(), at)
