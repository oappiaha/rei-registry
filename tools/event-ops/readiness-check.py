"""Readiness snapshot with an explicitly enabled, bounded notification step."""

import argparse
import datetime
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from readiness_notifier import DEFAULT_STATE, DEFAULT_STATUS


def notify(args):
    command = [
        sys.executable,
        str(Path(__file__).with_name("readiness_notifier.py")),
        "--status-file",
        args.status_file,
        "--state-dir",
        args.state_dir,
    ]
    command += ["--mock-url", args.mock_url] if args.mock_url else ["--live"]
    if args.test_label:
        command += ["--test-label"]
    try:
        response = subprocess.run(command, capture_output=True, check=False, timeout=12)
        data = json.loads(response.stdout)
        # Child owns sanitized output. Do not forward stderr or arbitrary values.
        if data.get("delivery") not in {
            "none",
            "debounce",
            "cooldown",
            "deduplicated",
            "retry_wait",
            "retry_exhausted",
            "configuration_missing",
            "accepted",
            "uncertain",
            "notifier_failed",
        }:
            raise ValueError("notifier_output")
        return {"delivery": data["delivery"]}, response.returncode
    except Exception:  # noqa: BLE001 - privacy boundary: never expose driver/provider errors
        return {"delivery": "notifier_failed"}, 2


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--notify", action="store_true")
    p.add_argument("--test-label", action="store_true")
    p.add_argument(
        "--notify-existing", action="store_true", help="No health probes; use existing snapshot"
    )
    p.add_argument("--status-file", default=DEFAULT_STATUS)
    p.add_argument("--state-dir", default=DEFAULT_STATE)
    p.add_argument("--mock-url", help="Loopback mock; only with --notify-existing")
    args = p.parse_args()
    if args.test_label and not args.notify_existing:
        p.error("test label requires existing isolated snapshot")
    if args.mock_url and not args.notify_existing:
        p.error("mock requires existing snapshot")
    if args.notify_existing:
        if not args.notify:
            p.error("explicit --notify required")
        report, code = notify(args)
        print(json.dumps(report))
        return code
    ready_schema = None
    start = time.time()
    result = {"checked_at": start, "checks": {}}
    try:
        with urllib.request.urlopen("https://world.reibyrei.com/readyz", timeout=10) as r:
            readiness = json.load(r)
            result["checks"]["public_ready"] = r.status == 200 and readiness.get("status") == "ready"
            if result["checks"]["public_ready"]:
                ready_schema = readiness.get("schema")
    except Exception:  # noqa: BLE001 - privacy boundary: never expose driver/provider errors
        result["checks"]["public_ready"] = False
    try:
        r = subprocess.run(
            [
                "/opt/rei-world/current/.venv/bin/python",
                "-m",
                "scripts.monitor",
                "--queue",
                "mail",
                "--queue",
                "commerce",
                "--queue",
                "marketing",
                "--max-attention",
                "0",
                "--status-file",
                "/opt/rei-world/runtime/mail-status.json",
            ],
            cwd="/opt/rei-world/current",
            capture_output=True,
            check=False,
            timeout=25,
        )
        result["checks"]["queues_healthy"] = r.returncode == 0
    except Exception:  # noqa: BLE001 - privacy boundary: never expose driver/provider errors
        result["checks"]["queues_healthy"] = False
    try:
        metadata = json.loads(Path("/opt/rei-world/runtime/backups/latest.json").read_text())
        age = time.time() - datetime.datetime.fromisoformat(metadata["completed_at"]).timestamp()
        result["checks"]["backup_fresh"] = (
            0 <= age < 8 * 3600
            and isinstance(ready_schema, str)
            and bool(ready_schema)
            and metadata.get("schema") == ready_schema
        )
    except Exception:  # noqa: BLE001 - privacy boundary: never expose driver/provider errors
        result["checks"]["backup_fresh"] = False
    result["healthy"] = all(result["checks"].values())
    result["elapsed_seconds"] = round(time.time() - start, 2)
    path = Path(args.status_file)
    fd, temp = tempfile.mkstemp(prefix=".readiness-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(result, f)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    notify_code = 0
    if args.notify:
        result["notification"], notify_code = notify(args)
    print(json.dumps(result))
    return 1 if not result["healthy"] else (2 if notify_code else 0)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:  # noqa: BLE001 - privacy boundary: never expose driver/provider errors
        print('{"healthy":false,"notification":{"delivery":"monitor_failed"}}')
        raise SystemExit(2)
