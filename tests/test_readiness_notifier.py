"""Actual subprocess CLI + loopback HTTP acceptance; no provider credentials."""

import json
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "tools/event-ops/readiness_notifier.py"
CHECKER = ROOT / "tools/event-ops/readiness-check.py"


@pytest.fixture
def mock():
    # Binding checks availability; never kill/reuse someone else's listener.
    requests = []
    accepted = {}
    control = {"mode": "ok"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            key = self.headers["Idempotency-Key"]
            requests.append((key, body))
            assert self.path == "/emails"
            assert self.headers["Authorization"] == "Bearer mock-only"
            if control["mode"] != "fail":
                if key in accepted:
                    assert accepted[key] == body
                accepted[key] = body
            if control["mode"] == "drop":
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            self.send_response(500 if control["mode"] == "fail" else 200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"id":"synthetic","error":"PRIVATE_DRIVER_SENTINEL"}')

    server = ThreadingHTTPServer(("127.0.0.1", 8880), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield requests, accepted, control
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def cli(tmp_path, mock):
    state = tmp_path / "state"
    status = tmp_path / "status.json"
    env = {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"}

    def run(*extra, checker=False, raw=False):
        command = [
            sys.executable,
            str(CHECKER if checker else HELPER),
            "--state-dir",
            str(state),
            "--status-file",
            str(status),
        ]
        if checker:
            command += ["--notify", "--notify-existing"]
        command += list(extra or ["--mock-url", "http://127.0.0.1:8880/emails"])
        response = subprocess.run(command, env=env, capture_output=True, check=False, timeout=15)
        assert b"PRIVATE_DRIVER_SENTINEL" not in response.stdout + response.stderr
        if raw:
            return response
        assert not response.stderr
        return json.loads(response.stdout), response.returncode

    def snapshot(bad=True, age=0, unknown=False):
        checks = {"public_ready": not bad, "queues_healthy": True, "backup_fresh": True}
        if unknown:
            checks["PRIVATE_DRIVER_SENTINEL"] = False
        status.write_text(
            json.dumps(
                {"checked_at": time.time() - age, "checks": checks, "healthy": all(checks.values())}
            )
        )
        status.chmod(0o600)

    def read():
        return json.loads((state / "state.json").read_text())

    def age(seconds=61):
        data = read()
        data["last_sample"] -= seconds
        data["last_send"] -= seconds
        if data["incident"]:
            data["incident"]["last_attempt"] -= seconds
            data["incident"]["first_attempt"] -= seconds
        (state / "state.json").write_text(json.dumps(data))

    result, code = run("--initialize")
    assert code == 0 and result["status"] == "initialized"
    return run, snapshot, read, age, state, status


def outage(cli, checker=False):
    run, snapshot, _read, _age, *_ = cli
    snapshot(age=61)
    assert run(checker=checker)[0]["delivery"] == "debounce"
    snapshot()
    assert run(checker=checker)[0]["delivery"] == "accepted"


def test_one_email_changed_failure_and_checker_integration(cli, mock):
    run, _snapshot, _read, _age, state, status = cli
    outage(cli, checker=True)
    for _ in range(3):
        assert run(checker=True)[0]["delivery"] == "deduplicated"
    data = json.loads(status.read_text())
    data["checks"]["backup_fresh"] = False
    status.write_text(json.dumps(data))
    assert run()[0]["delivery"] == "deduplicated"
    assert len(mock[0]) == len(mock[1]) == 1
    email = mock[0][0][1]
    assert email["to"] == ["reibyrei@gmail.com"]
    assert email["text"] == "https://world.reibyrei.com\nFailed checks: public_ready"
    assert state.stat().st_mode & 0o777 == 0o700
    assert (state / "state.json").stat().st_mode & 0o777 == 0o600


def test_recovery_no_email_then_cooldown_and_new_incident(cli, mock):
    run, snapshot, read, age, *_ = cli
    outage(cli)
    first = read()["incident"]["id"]
    age()
    snapshot(bad=False)
    assert run()[0]["status"] == "healthy"
    assert read()["incident"]["id"] == first
    age()
    snapshot(bad=False)
    run()
    assert read()["incident"] is None and len(mock[0]) == 1
    age()
    snapshot()
    run()
    age()
    snapshot()
    assert run()[0]["delivery"] == "cooldown"
    age(3601)
    snapshot()
    assert run()[0]["delivery"] == "accepted"
    assert len(mock[1]) == 2 and read()["incident"]["id"] != first


def test_ambiguous_delivery_same_key_payload_no_duplicate(cli, mock):
    run, snapshot, _read, age, *_ = cli
    mock[2]["mode"] = "drop"
    snapshot(age=61)
    run()
    snapshot()
    assert run()[0]["delivery"] == "uncertain"
    assert run()[0]["delivery"] == "retry_wait"
    mock[2]["mode"] = "ok"
    age(301)
    snapshot(unknown=True)
    assert run()[0]["delivery"] == "accepted"
    assert len(mock[0]) == 2 and len(mock[1]) == 1
    assert mock[0][0] == mock[0][1]


def test_retry_bounded_and_provider_window_expired(cli, mock):
    run, snapshot, read, age, state, _ = cli
    mock[2]["mode"] = "fail"
    snapshot(age=61)
    run()
    snapshot()
    assert run()[1] == 2
    for _ in range(2):
        age(301)
        snapshot()
        assert run()[0]["delivery"] == "uncertain"
    age(301)
    snapshot()
    assert run()[0]["delivery"] == "retry_exhausted" and len(mock[0]) == 3
    data = read()
    data["incident"]["attempts"] = 1
    (state / "state.json").write_text(json.dumps(data))
    age(24 * 3600)
    snapshot()
    assert run()[0]["delivery"] == "retry_exhausted" and len(mock[0]) == 3


def test_malformed_stale_status_allowlist_and_no_credential_leak(cli, mock):
    run, snapshot, _read, age, state, _status = cli
    snapshot(unknown=True)
    run()
    age()
    snapshot(unknown=True)
    assert run()[0]["delivery"] == "accepted"
    assert mock[0][0][1]["text"].endswith("readiness_status_invalid")
    assert "PRIVATE_DRIVER_SENTINEL" not in (state / "state.json").read_text()
    age()
    snapshot(bad=False)
    run()
    age()
    snapshot(bad=False)
    run()
    age(3601)
    snapshot(age=999)
    run()
    age()
    snapshot(age=999)
    assert run()[0]["delivery"] == "accepted"
    assert mock[0][-1][1]["text"].endswith("readiness_status_stale")


def test_corrupt_missing_unsafe_state_fail_closed(cli, mock):
    run, snapshot, _read, _age, state, _ = cli
    snapshot(age=61)
    run()
    snapshot()
    data = (state / "state.json").read_text()
    (state / "state.json").write_text("INVALID_PRIVATE_SENTINEL")
    assert run()[1] == 2
    assert run("--initialize")[1] == 2
    (state / "state.json").write_text(data)
    (state / "state.json").chmod(0o644)
    assert run()[1] == 2
    (state / "state.json").unlink()
    assert run()[1] == 2 and not mock[0]


def test_concurrent_cli_and_explicit_live_gate(cli, mock):
    run, snapshot, _read, _age, state, status = cli
    snapshot(age=61)
    run()
    snapshot()
    command = [
        sys.executable,
        str(HELPER),
        "--state-dir",
        str(state),
        "--status-file",
        str(status),
        "--mock-url",
        "http://127.0.0.1:8880/emails",
    ]
    processes = [
        subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
        )
        for _ in range(4)
    ]
    for process in processes:
        stdout, stderr = process.communicate(timeout=15)
        assert process.returncode == 0 and not stderr
        assert json.loads(stdout)["delivery"] in ("none", "accepted", "deduplicated")
    assert len(mock[0]) == 1
    assert run("--mock-url", "https://api.resend.com/emails")[1] == 2
    response = subprocess.run([sys.executable, str(HELPER)], capture_output=True, check=False)
    assert response.returncode == 2 and len(mock[0]) == 1


def test_live_mode_without_credentials_never_calls_provider(cli, mock):
    run, snapshot, read, _age, *_ = cli
    snapshot(age=61)
    run()
    snapshot()
    result, code = run("--live")
    assert code == 2 and result["delivery"] == "configuration_missing"
    assert read()["incident"]["attempts"] == 0 and not mock[0]


def test_monitor_preserves_failure_when_notifier_unknown(tmp_path, monkeypatch, capsys):
    import importlib.util

    monkeypatch.syspath_prepend(str(HELPER.parent))
    spec = importlib.util.spec_from_file_location("readiness_check_test", CHECKER)
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    snapshot = tmp_path / "status.json"
    monkeypatch.setattr(
        sys, "argv", ["readiness-check.py", "--notify", "--status-file", str(snapshot)]
    )

    def unavailable(*args, **kwargs):
        raise OSError("PRIVATE_DRIVER_SENTINEL")

    monkeypatch.setattr(checker.urllib.request, "urlopen", unavailable)
    monkeypatch.setattr(checker.subprocess, "run", unavailable)
    # Backup metadata is unavailable at the production-only path on this local runner.
    assert checker.main() == 1
    result = json.loads(snapshot.read_text())
    assert result["healthy"] is False
    assert result["checks"]["public_ready"] is False
    output = capsys.readouterr()
    assert "PRIVATE_DRIVER_SENTINEL" not in output.out + output.err
    assert json.loads(output.out)["notification"]["delivery"] == "notifier_failed"


def test_test_label_frozen_across_ambiguous_retry(cli, mock):
    run, snapshot, _read, age, *_ = cli
    mock[2]["mode"] = "drop"
    args = ("--mock-url", "http://127.0.0.1:8880/emails", "--test-label")
    snapshot(age=61)
    assert run(*args, checker=True)[0]["delivery"] == "debounce"
    snapshot()
    assert run(*args, checker=True)[0]["delivery"] == "uncertain"
    assert mock[0][0][1]["subject"] == "[TEST] Readiness alert: world.reibyrei.com"
    age(301)
    snapshot()
    mock[2]["mode"] = "ok"
    # Omitting the flag on retry cannot change persisted payload/idempotency.
    assert run(checker=True)[0]["delivery"] == "accepted"
    assert mock[0][0] == mock[0][1] and len(mock[1]) == 1


def test_test_label_refuses_operational_paths(cli, mock):
    run, _snapshot, _read, _age, *_ = cli
    result, code = run(
        "--mock-url",
        "http://127.0.0.1:8880/emails",
        "--test-label",
        "--status-file",
        "/opt/rei-world/runtime/readiness-status.json",
    )
    assert code == 2 and result["delivery"] == "notifier_failed" and not mock[0]
