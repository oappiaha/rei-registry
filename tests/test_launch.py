"""Launch package: fail-closed preflight, the locked migration step, read-only probes, the exec
entrypoint's refusals and the deterministic, secret-scanned release bundle."""

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import create_engine, text
from test_worker import cli_env

from app import launch
from app.launch import MIGRATION_LOCK_KEY, Rejected, migrate, preflight, worker_heartbeat
from app.worker import ConfigurationRejected, write_private_json
from scripts import release
from scripts.launch import worker_plan

SENTINEL = "zz-launch-secret-sentinel-zz"
CLEARED = (
    "SHOPIFY_",
    "MARKETING_",
    "RESEND_",
    "MAIL_",
    "EMAIL_",
    "WORKER_",
    "BASE_URL",
    "CHIP_URL_BASE",
    "LOCAL_MAIL_DIR",
)


@pytest.fixture
def env(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith(CLEARED):
            monkeypatch.delenv(key)
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("APP_SECRET", SENTINEL + "0" * 32)
    monkeypatch.setenv("LOCAL_MAIL_DIR", str(tmp_path / "mail"))
    monkeypatch.chdir(tmp_path)
    return monkeypatch


def reason(call, *args, **kwargs):
    with pytest.raises(Rejected) as caught:
        call(*args, **kwargs)
    assert SENTINEL not in json.dumps(caught.value.detail)
    return caught.value.reason


def test_preflight_accepts_current_schema_and_reports_constants_only(env):
    summary, _ = preflight("web")
    assert summary["schema"] == {"database": "0017", "expected": "0017"}
    assert summary["egress"] == {
        "app_env": "test",
        "mail": "local",
        "marketing": "disabled",
        "shopify_intake": False,
        "shopify_admin_read": False,
        "checkout": False,
        "payment_mode": "test",
    }
    assert summary["env_file"] is False
    assert SENTINEL not in json.dumps(summary)


@pytest.mark.parametrize(
    "changes, code",
    [
        ({"APP_SECRET": SENTINEL}, "invalid_settings"),
        ({"APP_SECRET": None}, "invalid_settings"),
        ({"DATABASE_URL": "sqlite:///" + SENTINEL}, "invalid_settings"),
        ({"MAIL_BACKEND": "resend"}, "invalid_settings"),
        ({"APP_ENV": "production"}, "invalid_settings"),  # local mail in production
        (
            {
                "APP_ENV": "production",
                "MAIL_BACKEND": "resend",
                "RESEND_API_KEY": SENTINEL,
                "BASE_URL": "https://127.0.0.1",
                "CHIP_URL_BASE": "https://rei.example",
            },
            "loopback_origin_in_production",
        ),
        (
            {
                "APP_ENV": "production",
                "MAIL_BACKEND": "resend",
                "RESEND_API_KEY": SENTINEL,
                "BASE_URL": "https://registry.rei.example",
                "CHIP_URL_BASE": "https://rei.example",
            },
            "placeholder_sender_in_production",
        ),
        (
            {"DATABASE_URL": "postgresql+psycopg://rei_registry:" + SENTINEL + "@127.0.0.1:1/x"},
            "database_unavailable",
        ),
    ],
)
def test_preflight_rejects_contradictory_config_without_echoing_values(env, changes, code):
    for key, value in changes.items():
        if value is None:
            env.delenv(key, raising=False)
        else:
            env.setenv(key, value)
    assert reason(preflight, "web") == code


def test_invalid_settings_report_field_and_constant_message(env):
    env.setenv("MAIL_BACKEND", SENTINEL)
    with pytest.raises(Rejected) as caught:
        preflight("worker")
    errors = caught.value.detail["errors"]
    assert [error["field"] for error in errors] == ["mail_backend"]
    assert SENTINEL not in json.dumps(errors)


def test_env_file_must_be_private_regular_file(env, tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text("ACTIVE_EVENT=sample-night-01\n")
    dotenv.chmod(0o644)
    assert reason(preflight, "web") == "env_file_permissions"
    dotenv.chmod(0o600)
    assert preflight("web")[0]["env_file"] is True
    dotenv.unlink()
    (tmp_path / "elsewhere").write_text("")
    dotenv.symlink_to(tmp_path / "elsewhere")
    assert reason(preflight, "web") == "env_file_not_regular"


@pytest.mark.parametrize(
    "state, role, code",
    [
        ({"present": False, "revision": None, "known": True}, "web", "schema_missing"),
        ({"present": True, "revision": "0008", "known": True}, "worker", "schema_not_current"),
        ({"present": True, "revision": None, "known": False}, "web", "schema_unknown_revision"),
        ({"present": True, "revision": None, "known": False}, "migrate", "schema_unknown_revision"),
    ],
)
def test_schema_gate(env, monkeypatch, state, role, code):
    monkeypatch.setattr(launch, "schema_state", lambda engine, known: state)
    assert reason(preflight, role) == code


def test_migrate_role_accepts_older_or_empty_schema(env, monkeypatch):
    for state in (
        {"present": False, "revision": None, "known": True},
        {"present": True, "revision": "0008", "known": True},
    ):
        monkeypatch.setattr(launch, "schema_state", lambda engine, known, s=state: s)
        assert preflight("migrate")[0]["schema"]["database"] == state["revision"]


def test_unknown_database_revision_is_not_echoed():
    class Fake:
        def connect(self):
            return FakeConnection()

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, statement):
            sql = str(statement)
            rows = ["alembic_version"] if "to_regclass" in sql else [SENTINEL]
            return FakeResult(rows)

    class FakeResult:
        def __init__(self, rows):
            self.rows = rows

        def scalar(self):
            return self.rows[0]

        def scalars(self):
            return self

        def all(self):
            return self.rows

    assert launch.schema_state(Fake(), {"0017"}) == {
        "present": True,
        "revision": None,
        "known": False,
    }


def test_migrate_check_and_idempotent_upgrade_at_head(env):
    assert migrate(check=True)["pending"] is False
    body = migrate()
    assert body["applied"] is False and body["to"] == "0017" and body["from"] == "0017"


def test_concurrent_migration_is_refused_after_bounded_wait(env):
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    with engine.connect() as holder:
        assert holder.execute(
            text("SELECT pg_try_advisory_lock(:k)"), {"k": MIGRATION_LOCK_KEY}
        ).scalar()
        holder.commit()
        try:
            assert reason(migrate, lock_wait=0.5) == "migration_in_progress"
            assert migrate(check=True)["pending"] is False  # check never takes the lock
        finally:
            holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": MIGRATION_LOCK_KEY})
            holder.commit()
    engine.dispose()
    assert migrate()["applied"] is False


def test_migration_failure_is_sanitized_and_releases_lock(env, monkeypatch):
    from alembic.util import CommandError

    monkeypatch.setattr(
        launch,
        "schema_state",
        lambda engine, known: {"present": True, "revision": "0008", "known": True},
    )

    def broken(config, target):
        raise CommandError("boom " + SENTINEL)

    monkeypatch.setattr(launch.command, "upgrade", broken)
    with pytest.raises(Rejected) as caught:
        migrate(lock_wait=1)
    assert caught.value.reason == "migration_failed"
    assert caught.value.detail == {"error": "CommandError"}
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    with engine.connect() as probe:  # the advisory lock was released despite the failure
        assert probe.execute(
            text("SELECT pg_try_advisory_lock(:k)"), {"k": MIGRATION_LOCK_KEY}
        ).scalar()
        probe.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": MIGRATION_LOCK_KEY})
    engine.dispose()


@pytest.mark.parametrize("wait", [-1, 601, float("nan"), "5"])
def test_migrate_lock_wait_bounds(env, wait):
    assert reason(migrate, lock_wait=wait) == "lock_wait_out_of_range"


def test_worker_plan_requires_heartbeat_for_loop(env, tmp_path):
    assert reason(worker_plan, []) == "status_file_required"
    env.setenv("WORKER_STATUS_FILE", str(tmp_path / "beat.json"))
    args, _selection = worker_plan([])
    assert args[-2:] == ["--status-file", str(tmp_path / "beat.json")]
    assert args[:2] == ["--queue", "mail"]
    once, _ = worker_plan(["--", "--queue", "mail", "--once"])
    assert once == ["--queue", "mail", "--once", "--status-file", str(tmp_path / "beat.json")]
    assert reason(worker_plan, ["--queue", "nope", "--once"]) == "invalid_worker_arguments"


@pytest.mark.parametrize(
    "argv, code",
    [
        (["--queue", "commerce", "--once"], "commerce_processing_not_enabled"),
        (["--queue", "marketing", "--once"], "marketing_not_enabled"),
        (["--queue", "mail", "--once", "--live"], "live_flag_without_live_transport"),
        (["--queue", "mail", "--once", "--max-jobs", "0"], "max_jobs_out_of_range"),
    ],
)
def test_worker_preflight_reuses_worker_policy(env, argv, code):
    _, selection = worker_plan(argv)
    assert reason(preflight, "worker", worker_selection=selection) == code


def test_worker_preflight_requires_writable_local_mail_dir(env, tmp_path):
    env.setenv("LOCAL_MAIL_DIR", str(tmp_path / "missing" / "mail"))
    assert reason(preflight, "worker") == "local_mail_dir_unwritable"


def beat(path, *, state="running", age=0.0, interval=5.0, ok=True, pid=None):
    at = datetime.now(UTC) - timedelta(seconds=age)
    write_private_json(
        path,
        {
            "pid": os.getpid() if pid is None else pid,
            "state": state,
            "queues": ["mail"],
            "interval": interval,
            "heartbeat_at": at.isoformat(),
            "last_cycle": {"ok": ok},
        },
    )


def test_worker_heartbeat_probe(tmp_path):
    path = tmp_path / "beat.json"
    assert worker_heartbeat(path)["reason"] == "status_file_missing"
    beat(path)
    assert worker_heartbeat(path)["status"] == "healthy"
    assert worker_heartbeat(path, check_pid=True)["status"] == "healthy"
    beat(path, age=70)
    assert worker_heartbeat(path)["flags"] == ["heartbeat_stale"]
    beat(path, age=3)
    assert worker_heartbeat(path, max_age=1)["flags"] == ["heartbeat_stale"]
    beat(path, state="stopped")
    assert worker_heartbeat(path)["flags"] == ["worker_not_running"]
    beat(path, ok=False)
    assert worker_heartbeat(path)["flags"] == ["last_cycle_failed"]
    assert worker_heartbeat(path, queues=["commerce"])["flags"] == [
        "queue_not_covered",
        "last_cycle_failed",
    ]
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    beat(path, pid=dead.pid)
    probe = worker_heartbeat(path, check_pid=True)
    assert probe["flags"] == ["process_not_alive"]
    assert "process_liveness" not in probe["heartbeat"]["not_verified"]
    path.write_text("{")
    assert worker_heartbeat(path)["reason"] == "status_file_malformed"
    with pytest.raises(ConfigurationRejected):
        worker_heartbeat(path, max_age=-1)


def test_web_readiness_probe(monkeypatch):
    replies = iter(
        [
            httpx.Response(200, json={"status": "ready", "schema": "0017"}),
            httpx.Response(200, json={"status": "ready", "schema": "0008"}),
            httpx.Response(503, json={"status": "not_ready"}),
            httpx.Response(200, text="<html>"),
        ]
    )
    seen = []

    def fake_get(url, **kwargs):
        seen.append((url, kwargs))
        return next(replies)

    monkeypatch.setattr(httpx, "get", fake_get)
    assert launch.web_readiness("http://127.0.0.1:8793")["status"] == "healthy"
    assert launch.web_readiness("http://127.0.0.1:8793/")["schema_matches"] is False
    assert launch.web_readiness("http://127.0.0.1:8793")["http_status"] == 503
    assert launch.web_readiness("http://127.0.0.1:8793")["ready"] is False
    assert seen[0][0] == "http://127.0.0.1:8793/readyz"
    assert seen[0][1]["trust_env"] is False and seen[0][1]["follow_redirects"] is False
    for bad in ("ftp://x", "http://u:p@x", "http://x/readyz", "http://x?q=1", "x"):
        with pytest.raises(ConfigurationRejected):
            launch.web_readiness(bad)


def run_launch(tmp_path, *argv, **extra):
    done = subprocess.run(
        [sys.executable, "-m", "scripts.launch", *argv],
        capture_output=True,
        text=True,
        env=cli_env(tmp_path, **{"APP_SECRET": SENTINEL + "0" * 32, **extra}),
        check=False,
        timeout=60,
    )
    output = done.stdout + done.stderr
    assert "Traceback" not in output and SENTINEL not in output and "postgresql" not in output
    return done


@pytest.mark.parametrize(
    "argv, extra, code, why",
    [
        (["preflight", "web"], {}, 0, None),
        (["preflight", "worker", "--queue", "mail", "--once"], {}, 0, None),
        (["preflight", "web", "--queue", "mail"], {}, 2, "worker_args_without_worker"),
        (["web", "--port", "0"], {}, 2, "port_out_of_range"),
        (["web"], {"PORT": "not-a-port"}, 2, "port_out_of_range"),
        (["web", "--graceful-seconds", "0"], {}, 2, "graceful_seconds_out_of_range"),
        (["web"], {"APP_SECRET": SENTINEL}, 2, "invalid_settings"),
        (["worker"], {}, 2, "status_file_required"),
        (["worker", "--queue", "commerce", "--once"], {}, 2, "commerce_processing_not_enabled"),
        (["migrate", "--check"], {}, 0, None),
        (["migrate", "--lock-wait", "9999"], {}, 2, "lock_wait_out_of_range"),
        (["health", "worker"], {}, 2, "status_file_required"),
        (["health", "web", "--url", "file:///etc/passwd"], {}, 2, "invalid_url"),
        (["bogus", SENTINEL], {}, 2, "invalid_arguments"),
    ],
)
def test_launch_cli(tmp_path, argv, extra, code, why):
    done = run_launch(tmp_path, *argv, **extra)
    assert done.returncode == code, done.stdout
    body = json.loads(done.stdout.strip().splitlines()[-1])
    if why:
        assert body["reason"] == why
    else:
        assert body["status"] in {"ok", "current"}


def test_launch_worker_execs_real_worker_once(tmp_path):
    status = tmp_path / "beat.json"
    done = run_launch(tmp_path, "worker", "--queue", "mail", "--once", "--status-file", str(status))
    lines = [json.loads(line) for line in done.stdout.splitlines()]
    assert done.returncode == 0
    assert lines[0]["status"] == "exec" and lines[0]["role"] == "worker"
    assert lines[1]["status"] == "started" and lines[1]["pid"] == lines[0]["pid"]  # exec, same PID
    assert lines[-1]["stop_reason"] == "once_complete"
    assert json.loads(status.read_text())["state"] == "stopped"


# ---------------------------------------------------------------- release bundle


def source_copy(tmp_path):
    root = tmp_path / "src"
    for tree in release.TREES:
        shutil.copytree(
            release.ROOT / tree, root / tree, ignore=shutil.ignore_patterns("__pycache__")
        )
    for name in release.FILES:
        shutil.copy2(release.ROOT / name, root / name)
    return root


def test_release_is_byte_reproducible_allowlisted_and_verifiable(tmp_path):
    root = source_copy(tmp_path)
    (root / ".env").write_text("APP_SECRET=" + SENTINEL + "\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_x.py").write_text("")
    first = release.build(tmp_path / "a", root=root, environ={})
    os.utime(root / "app" / "main.py", (1, 1))  # timestamps never reach the bundle
    second = release.build(tmp_path / "b", root=root, environ={})
    assert first["sha256"] == second["sha256"] and first["schema_revision"] == "0017"
    with tarfile.open(first["bundle"]) as tar:
        names = tar.getnames()
        assert all(m.uid == 0 and m.mtime == 0 and m.uname == "" for m in tar.getmembers())
    assert names[0] == "RELEASE.json"
    assert "app/main.py" in names and "alembic/versions/0009_event_operations.py" in names
    assert not any(n.startswith(("tests/", ".")) or "/." in n or n.endswith(".pyc") for n in names)
    body = release.verify(first["bundle"], tmp_path / "x")
    assert body["files"] == first["files"] and body["source_digest"] == first["source_digest"]
    assert SENTINEL not in json.dumps(body)
    assert release.verify.__name__ and (tmp_path / "x" / "app" / "main.py").is_file()
    with pytest.raises(release.Refused) as caught:
        release.verify(first["bundle"], tmp_path / "x")
    assert caught.value.reason == "extract_target_exists"


@pytest.mark.parametrize(
    "plant, code",
    [
        (lambda r: (r / "app" / "local.env").write_text("x"), "denied_file_name"),
        (lambda r: (r / "app" / ".secrets").write_text("x"), "denied_file_name"),
        (lambda r: (r / "scripts" / "deploy.pem").write_text("x"), "denied_file_name"),
        (lambda r: (r / "app" / "link.py").symlink_to("/etc/hosts"), "symlink_in_source"),
        (
            lambda r: (r / "app" / "token.py").write_text("T = 'shpat_" + "a1" * 16 + "'\n"),
            "credential_pattern",
        ),
        (
            lambda r: (r / "app" / "k.py").write_text("-----BEGIN RSA PRIVATE KEY-----\n"),
            "credential_pattern",
        ),
        (
            lambda r: (r / "app" / "dsn.py").write_text(
                "D = 'postgresql+psycopg://u:hunter2hunter2@db/x'\n"
            ),
            "credential_pattern",
        ),
        (
            lambda r: (r / "app" / "leak.py").write_text("X = '" + SENTINEL + "'\n"),
            "secret_value_in_source",
        ),
    ],
)
def test_release_refuses_secrets_and_writes_nothing(tmp_path, plant, code):
    root = source_copy(tmp_path)
    (root / ".env").write_text("APP_SECRET=" + SENTINEL + "\n")
    plant(root)
    with pytest.raises(release.Refused) as caught:
        release.build(tmp_path / "out", root=root, environ={})
    assert caught.value.reason == code
    assert not (tmp_path / "out").exists()


def test_release_env_secret_value_is_scanned(tmp_path):
    root = source_copy(tmp_path)
    (root / "app" / "leak.py").write_text("X = 'resend-" + SENTINEL + "'\n")
    with pytest.raises(release.Refused) as caught:
        release.build(tmp_path / "out", root=root, environ={"RESEND_API_KEY": SENTINEL})
    assert caught.value.reason == "secret_value_in_source"


def test_release_verify_detects_tampering(tmp_path):
    root = source_copy(tmp_path)
    built = release.build(tmp_path / "a", root=root, environ={})
    tampered = tmp_path / "tampered.tar.gz"
    with tarfile.open(built["bundle"]) as src, tarfile.open(tampered, "w:gz") as dst:
        for member in src.getmembers():
            data = src.extractfile(member).read()
            if member.name == "app/config.py":
                data += b"\n# changed\n"
                member.size = len(data)
            dst.addfile(member, io.BytesIO(data))
    with pytest.raises(release.Refused) as caught:
        release.verify(tampered, tmp_path / "x")
    assert caught.value.reason == "file_hash_mismatch"


def test_release_rejects_modified_public_city_database(tmp_path):
    root = source_copy(tmp_path)
    (root / "app/data/cities.sqlite").write_bytes(b"changed data")
    with pytest.raises(release.Refused) as caught:
        release.select_files(root)
    assert caught.value.reason == "public_data_changed"
