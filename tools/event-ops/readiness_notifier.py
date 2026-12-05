"""Bounded readiness alerts. No guest data, exception strings or provider bodies in output."""

import argparse
import fcntl
import json
import math
import os
import stat
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx

SITE = "https://world.reibyrei.com"
RECIPIENT = "reibyrei@gmail.com"
CHECKS = ("public_ready", "queues_healthy", "backup_fresh")
SAFE_CHECKS = (*CHECKS, "readiness_status_invalid", "readiness_status_stale")
DEFAULT_STATUS = "/opt/rei-world/runtime/readiness-status.json"
DEFAULT_STATE = "/opt/rei-world/runtime/readiness-alerts"
COOLDOWN = 3600
RETRY = 300
WINDOW = 23 * 3600


def number(value):
    return type(value) in (float, int) and math.isfinite(value)


def read_private(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as f:
        s = os.fstat(f.fileno())
        if not stat.S_ISREG(s.st_mode) or stat.S_IMODE(s.st_mode) != 0o600:
            raise ValueError("private_file_required")
        if s.st_uid != os.geteuid() or s.st_size > 16384:
            raise ValueError("private_file_required")
        return json.load(f)


def write_state(directory, state):
    fd, name = tempfile.mkstemp(prefix=".state-", dir=directory)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, allow_nan=False, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, directory / "state.json")
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def validate(state):
    if set(state) != {"version", "last_sample", "failures", "healthy", "incident", "last_send"}:
        raise ValueError("state_shape")
    if state["version"] != 1 or not all(number(state[k]) for k in ("last_sample", "last_send")):
        raise ValueError("state_shape")
    if any(type(state[k]) is not int or not 0 <= state[k] <= 2 for k in ("failures", "healthy")):
        raise ValueError("state_shape")
    incident = state["incident"]
    if incident is not None:
        if set(incident) - {"test_label"} != {
            "id",
            "checks",
            "attempts",
            "first_attempt",
            "last_attempt",
            "sent",
            "sender",
        }:
            raise ValueError("incident_shape")
        if type(incident.get("test_label", False)) is not bool:
            raise ValueError("incident_shape")
        uuid.UUID(incident["id"])
        if not isinstance(incident["checks"], list) or not incident["checks"]:
            raise ValueError("incident_shape")
        if any(c not in SAFE_CHECKS for c in incident["checks"]):
            raise ValueError("incident_shape")
        if type(incident["attempts"]) is not int or not 0 <= incident["attempts"] <= 3:
            raise ValueError("incident_shape")
        if type(incident["sent"]) is not bool or not isinstance(incident["sender"], str):
            raise ValueError("incident_shape")
        if not all(number(incident[k]) for k in ("first_attempt", "last_attempt")):
            raise ValueError("incident_shape")
    return state


def observation(path, now):
    try:
        result = read_private(path)
        timestamp = result["checked_at"]
        checks = result["checks"]
        if not number(timestamp) or not -5 <= now - timestamp <= 180:
            return ["readiness_status_stale"], now
        if not isinstance(checks, dict) or set(checks) != set(CHECKS):
            raise ValueError("status_shape")
        if any(type(v) is not bool for v in checks.values()):
            raise ValueError("status_shape")
        if type(result["healthy"]) is not bool or result["healthy"] != all(checks.values()):
            raise ValueError("status_shape")
        return sorted(k for k, v in checks.items() if not v), timestamp
    except Exception:  # noqa: BLE001 - privacy boundary: never expose driver/provider errors
        return ["readiness_status_invalid"], now


def payload(incident):
    return {
        "from": incident["sender"],
        "to": [RECIPIENT],
        "subject": ("[TEST] " if incident.get("test_label", False) else "")
        + "Readiness alert: world.reibyrei.com",
        "text": SITE + "\nFailed checks: " + ", ".join(incident["checks"]),
    }


def deliver(endpoint, key, incident):
    try:
        with httpx.Client(timeout=3, trust_env=False, follow_redirects=False) as client:  # noqa: SIM117
            with client.stream(
                "POST",
                endpoint,
                json=payload(incident),
                headers={
                    "Authorization": "Bearer " + key,
                    "Idempotency-Key": "rei-readiness/" + incident["id"],
                },
            ) as response:
                if response.status_code not in (200, 201):
                    return False
                raw = b""
                for chunk in response.iter_bytes():
                    raw += chunk
                    if len(raw) > 4096:
                        return False
                data = json.loads(raw)
                return isinstance(data.get("id"), str) and 0 < len(data["id"]) <= 200
    except Exception:  # noqa: BLE001 - privacy boundary: never expose driver/provider errors
        return False


def tick(status, directory, endpoint, key, sender, now, test_label=False):
    state = validate(read_private(directory / "state.json"))
    failed, sample = observation(status, now)
    # Re-reading a snapshot cannot fake sustained failure/recovery; stale/missing gets now.
    if sample - state["last_sample"] >= 30:
        state["last_sample"] = sample
        if failed:
            state["failures"] = min(2, state["failures"] + 1)
            state["healthy"] = 0
        else:
            state["healthy"] = min(2, state["healthy"] + 1)
            state["failures"] = 0
    if not failed:
        if state["healthy"] >= 2:
            state["incident"] = None
        write_state(directory, state)
        return {"status": "healthy", "delivery": "none"}
    if state["failures"] < 2:
        write_state(directory, state)
        return {"status": "pending", "delivery": "debounce"}
    if state["incident"] is None:
        state["incident"] = {
            "id": str(uuid.uuid4()),
            "checks": failed,
            "attempts": 0,
            "first_attempt": 0,
            "last_attempt": 0,
            "sent": False,
            "sender": "",
            "test_label": test_label,
        }
    incident = state["incident"]
    outcome = "deduplicated"
    if not incident["sent"]:
        if incident["attempts"] == 0 and now - state["last_send"] < COOLDOWN:
            outcome = "cooldown"
        elif incident["attempts"] >= 3 or (
            incident["attempts"] and now - incident["first_attempt"] >= WINDOW
        ):
            outcome = "retry_exhausted"
        elif incident["attempts"] and now - incident["last_attempt"] < RETRY:
            outcome = "retry_wait"
        else:
            if not key or not sender or "\n" in sender or "\r" in sender:
                write_state(directory, state)
                return {"status": "unknown", "delivery": "configuration_missing"}
            if incident["attempts"] == 0:
                incident["sender"] = sender
                incident["first_attempt"] = now
                state["last_send"] = now
            # Persist before I/O: crash/timeout retries keep the same key AND frozen payload.
            incident["attempts"] += 1
            incident["last_attempt"] = now
            write_state(directory, state)
            incident["sent"] = deliver(endpoint, key, incident)
            outcome = "accepted" if incident["sent"] else "uncertain"
    write_state(directory, state)
    return {"status": "attention", "delivery": outcome}


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--status-file", default=DEFAULT_STATUS)
    p.add_argument("--state-dir", default=DEFAULT_STATE)
    p.add_argument(
        "--test-label", action="store_true", help="[TEST] subject; isolated paths required"
    )
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--initialize", action="store_true")
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--mock-url")
    a = p.parse_args()
    try:
        directory = Path(a.state_dir)
        if a.test_label and (
            directory.resolve() == Path(DEFAULT_STATE).resolve()
            or Path(a.status_file).resolve() == Path(DEFAULT_STATUS).resolve()
        ):
            raise ValueError("test_requires_isolated_paths")
        if a.initialize:
            directory.mkdir(mode=0o700, parents=False, exist_ok=True)
        s = directory.lstat()
        if not stat.S_ISDIR(s.st_mode) or stat.S_IMODE(s.st_mode) != 0o700:
            raise ValueError("state_directory")
        if s.st_uid != os.geteuid():
            raise ValueError("state_owner")
        fd = os.open(directory / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print('{"status":"busy","delivery":"none"}')
                return 0
            if a.initialize:
                # Never reset an existing or corrupt state: that could resend an incident.
                if (directory / "state.json").exists() or (directory / "state.json").is_symlink():
                    raise ValueError("state_exists")
                write_state(
                    directory,
                    {
                        "version": 1,
                        "last_sample": 0,
                        "failures": 0,
                        "healthy": 0,
                        "incident": None,
                        "last_send": 0,
                    },
                )
                result = {"status": "initialized", "delivery": "none"}
            else:
                endpoint = "https://api.resend.com/emails"
                key = os.environ.get("RESEND_API_KEY", "")
                sender = os.environ.get("EMAIL_FROM", "")
                if a.mock_url:
                    u = urlsplit(a.mock_url)
                    if (
                        u.scheme != "http"
                        or u.hostname != "127.0.0.1"
                        or u.port not in (8880, 8881)
                    ):
                        raise ValueError("mock_url")
                    if u.path != "/emails" or u.query or u.fragment or u.username or u.password:
                        raise ValueError("mock_url")
                    endpoint, key, sender = a.mock_url, "mock-only", "test@example.invalid"
                result = tick(
                    a.status_file, directory, endpoint, key, sender, time.time(), a.test_label
                )
        print(json.dumps(result, sort_keys=True))
        return (
            2
            if result["delivery"] in ("uncertain", "configuration_missing", "retry_exhausted")
            else 0
        )
    except Exception:  # noqa: BLE001 - privacy boundary: never expose driver/provider errors
        print('{"status":"unknown","delivery":"notifier_failed"}')
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
