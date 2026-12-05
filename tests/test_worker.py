"""Supervised worker: refusal before mutation, lane isolation, bounded once/loop, graceful stop,
redacted report/status and the malformed mail payload guard."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session
from test_checkout import ingest, intent
from test_commerce import SECRET, SHOP
from test_identity import request_invite

from app.config import Settings
from app.identity import COOKIE, digest, now
from app.mailer import cipher, deliver, dispatch_one, queue_mail
from app.main import create_app
from app.marketing_mock import mock_client
from app.models import (
    Colorway,
    LoginSession,
    MailJob,
    MarketingJob,
    Purchase,
    ShopifyReceipt,
    Vessel,
)
from app.models import Person as PersonModel
from app.worker import (
    ConfigurationRejected,
    Worker,
    acquire_status_lock,
    marketing_adapter,
    report,
    validate_bounds,
    validate_selection,
    write_private_json,
)
from scripts.seed import seed

SESSIONS = (
    "app.identity.Session",
    "app.mailer.Session",
    "app.commerce.Session",
    "app.marketing_worker.Session",
    "app.worker.Session",
)


def local_settings(tmp_path, **extra):
    values = {
        "database_url": os.environ["TEST_DATABASE_URL"],
        "app_env": "test",
        "mail_backend": "local",
        "local_mail_dir": str(tmp_path / "mail"),
        "shopify_shop_domain": SHOP,
        "shopify_webhook_secret": SECRET,
        "shopify_checkout_enabled": True,
        "marketing_enabled": True,
        "marketing_subscribe_enabled": False,
        "marketing_list_id": "synthetic-future-rooms",
    }
    values.update(extra)
    return Settings(**values)


@pytest.fixture
def env(monkeypatch, tmp_path):
    settings = local_settings(tmp_path)
    app = create_app(settings)
    engine = app.state.engine
    conn = engine.connect()
    transaction = conn.begin()

    def factory(*args, **kwargs):
        return Session(bind=conn, join_transaction_mode="create_savepoint")

    for name in SESSIONS:
        monkeypatch.setattr(name, factory)
    raw = "member-session-token-" + "0" * 22  # 43 url-safe characters like token_urlsafe(32)
    with factory() as db, db.begin():
        seed(db)
        db.execute(update(Colorway).values(shopify_variant_id=9001, price_cents=12500))
        person = PersonModel(email="amara@example.com", name="Amara", city="Brooklyn", source="t")
        db.add(person)
        db.flush()
        db.add(
            LoginSession(
                token_hash=digest(raw), person_id=person.id, expires_at=now() + timedelta(days=1)
            )
        )
    mock = tmp_path / "mock.json"
    mock.write_text(json.dumps({"default_lists": ["synthetic-future-rooms"]}))
    with TestClient(app) as client:
        client.cookies.set(COOKIE, raw)
        yield {
            "client": client,
            "conn": conn,
            "settings": settings,
            "engine": engine,
            "factory": factory,
            "mail_dir": tmp_path / "mail",
            "mock": mock,
            "status": tmp_path / "status.json",
        }
    transaction.rollback()
    conn.close()
    engine.dispose()


def mail_rows(conn):
    return conn.execute(
        select(MailJob.status, MailJob.attempts, MailJob.error_code, MailJob.payload).order_by(
            MailJob.created_at
        )
    ).all()


def mail_files(e):
    return sorted(p.name for p in e["mail_dir"].glob("*.json")) if e["mail_dir"].exists() else []


def worker(e, queues, **kwargs):
    kwargs.setdefault("status_path", e["status"])
    return Worker(e["engine"], e["settings"], queues, **kwargs)


def status_text(e):
    assert oct(e["status"].stat().st_mode & 0o777) == "0o600"
    return e["status"].read_text()


def test_startup_refusals_before_any_queue_is_touched(env, tmp_path):
    e = env
    request_invite(e["client"], email="refusal@example.com")
    before = mail_rows(e["conn"])
    assert [row.status for row in before] == ["pending"]
    live_mail = local_settings(tmp_path, mail_backend="resend", resend_api_key="synthetic-key")
    disabled_commerce = local_settings(tmp_path, shopify_checkout_enabled=False)
    no_marketing = local_settings(tmp_path, marketing_enabled=False)
    production = Settings(
        database_url=os.environ["TEST_DATABASE_URL"],
        app_env="production",
        mail_backend="resend",
        resend_api_key="synthetic-key",
        base_url="https://registry.example",
        chip_url_base="https://chip.example",
        marketing_enabled=True,
        marketing_list_id="synthetic-future-rooms",
    )
    mock = str(e["mock"])
    cases = [
        (e["settings"], ["mail", "commerce", "sms"], {}, "unknown_queue"),
        (e["settings"], [], {}, "no_queue_selected"),
        (e["settings"], ["mail", "mail"], {}, "duplicate_queue"),
        (disabled_commerce, ["mail", "commerce"], {}, "commerce_processing_not_enabled"),
        (production, ["mail", "commerce"], {"live": True}, "commerce_processing_not_enabled"),
        (live_mail, ["mail"], {}, "live_transport_requires_flag"),
        (e["settings"], ["mail"], {"live": True}, "live_flag_without_live_transport"),
        (e["settings"], ["mail", "marketing"], {}, "marketing_requires_mock_state"),
        (
            e["settings"],
            ["marketing"],
            {"mock_state": str(tmp_path / "absent.json")},
            "mock_state_missing",
        ),
        (no_marketing, ["marketing"], {"mock_state": mock}, "marketing_not_enabled"),
        (
            e["settings"],
            ["marketing"],
            {"mock_state": mock, "live": True},
            "live_and_mock_conflict",
        ),
        (e["settings"], ["mail"], {"mock_state": mock}, "mock_state_without_marketing"),
        (production, ["marketing"], {"mock_state": mock}, "mock_in_production"),
    ]
    for settings, queues, options, reason in cases:
        with pytest.raises(ConfigurationRejected) as info:
            validate_selection(settings, queues, **options)
        assert info.value.reason == reason, (queues, options)
    assert validate_selection(e["settings"], ["commerce", "mail"]) == ("mail", "commerce")
    assert validate_selection(e["settings"], ["marketing"], mock_state=mock) == ("marketing",)
    assert validate_selection(live_mail, ["mail"], live=True) == ("mail",)
    # Nothing above touched the queue or the mailbox.
    assert mail_rows(e["conn"]) == before and mail_files(e) == []
    for value, interval in ((0, None), (101, None), ("5", None), (20, 0.5), (20, 301)):
        with pytest.raises(ConfigurationRejected):
            validate_bounds(value, interval)
    validate_bounds(1, 1.0)
    validate_bounds(100, 300)


def test_once_cycle_delivers_due_mail_only_and_writes_private_status(env):
    e = env
    request_invite(e["client"], email="due@example.com")
    with e["factory"]() as db, db.begin():
        job = queue_mail(db, e["settings"], "later@example.com", "synthetic-token")
        job.next_attempt_at = now() + timedelta(minutes=30)
    cycle = worker(e, ["mail"]).run_once()
    assert cycle["ok"] and cycle["lanes"] == {
        "mail": {"processed": 1, "error": None, "saturated": False, "interrupted": False}
    }
    rows = mail_rows(e["conn"])
    assert [row.status for row in rows] == ["sent", "pending"]
    assert rows[1].attempts == 0 and len(mail_files(e)) == 1
    delivered = json.loads(next(e["mail_dir"].glob("*.json")).read_text())
    assert delivered["to"] == ["due@example.com"]
    text = status_text(e)
    status = json.loads(text)
    assert status["state"] == "stopped" and status["mode"] == "once"
    assert status["stop_reason"] == "once_complete" and status["pid"] == os.getpid()
    assert status["totals"] == {"mail": {"processed": 1, "errors": 0}}
    assert "@" not in text and "token" not in text and "postgresql" not in text
    assert not (e["status"].parent / (e["status"].name + ".tmp")).exists()
    # Second cycle finds nothing due and the future job is still untouched.
    assert worker(e, ["mail"]).run_once()["lanes"]["mail"]["processed"] == 0
    assert mail_rows(e["conn"])[1].status == "pending"


def test_commerce_and_marketing_lanes_process_signed_receipt_once(env):
    e = env
    client, conn = e["client"], e["conn"]
    order = intent(client)
    ingest(client, order)
    assert conn.scalar(select(ShopifyReceipt.status)) == "pending"
    with mock_client(e["mock"]) as provider:
        cycle = worker(e, ["mail", "commerce", "marketing"], marketing_client=provider).run_once()
        assert cycle["ok"]
        lanes = cycle["lanes"]
        assert lanes["commerce"]["processed"] == 1
        assert conn.scalar(select(func.count()).select_from(Purchase)) == 1
        assert conn.scalar(select(Vessel.state)) == "sold"
        assert conn.scalar(select(ShopifyReceipt.status)) == "processed"
        # The paid event the sale enqueued was dispatched to the mock in the same cycle.
        assert lanes["marketing"]["processed"] >= 1
        assert (
            conn.scalar(
                select(func.count()).where(
                    MarketingJob.operation == "purchase", MarketingJob.status == "accepted"
                )
            )
            == 1
        )
        assert json.loads(e["mock"].read_text())["events"]
        # Business replay: a new delivery of the same order is a duplicate, not a second sale.
        ingest(client, order)
        second = worker(e, ["commerce", "marketing"], marketing_client=provider).run_once()
        assert second["lanes"]["commerce"]["processed"] == 1
    statuses = sorted(conn.scalars(select(ShopifyReceipt.status)))
    assert statuses == ["duplicate", "processed"]
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 1
    report_text = json.dumps(report(e["engine"]))
    assert "@" not in report_text and "example" not in report_text


def test_lane_failure_is_isolated_rolled_back_and_sanitized(env):
    e = env
    client, conn = e["client"], e["conn"]
    request_invite(client, email="isolated@example.com")
    order = intent(client)
    ingest(client, order)

    def explode(db, settings):
        raise RuntimeError("postgresql://leaked:secret@db/x")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.worker.process_next", explode)
        cycle = worker(e, ["mail", "commerce"]).run_once()
    assert not cycle["ok"]
    assert cycle["lanes"]["mail"]["processed"] == 1
    assert cycle["lanes"]["commerce"] == {
        "processed": 0,
        "error": "RuntimeError",
        "saturated": False,
        "interrupted": False,
    }
    assert conn.scalar(select(ShopifyReceipt.status)) == "pending"
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    text = status_text(e)
    assert json.loads(text)["state"] == "failed"
    assert "leaked" not in text and "secret" not in text and "postgresql" not in text
    recovered = worker(e, ["commerce"]).run_once()
    assert recovered["ok"] and conn.scalar(select(ShopifyReceipt.status)) == "processed"


def test_terminal_and_ambiguous_statuses_are_never_reset(env):
    e = env
    client, conn = e["client"], e["conn"]
    request_invite(client, email="terminal@example.com")
    order = intent(client)
    ingest(client, order)
    with e["factory"]() as db, db.begin():
        db.execute(
            update(MailJob).values(status="failed", payload=None, attempts=8, error_code="http_422")
        )
        db.execute(update(ShopifyReceipt).values(status="review", reason="payment_requires_review"))
        db.execute(update(MarketingJob).values(status="uncertain", attempts=3))
        db.execute(
            update(MarketingJob)
            .where(MarketingJob.operation == "profile")
            .values(status="blocked", payload=None, error_code="provider_permission_block")
        )
    snapshot = (
        mail_rows(conn),
        conn.execute(select(ShopifyReceipt.status, ShopifyReceipt.reason)).all(),
        conn.execute(
            select(MarketingJob.status, MarketingJob.attempts, MarketingJob.error_code)
        ).all(),
    )
    with mock_client(e["mock"]) as provider:
        cycle = worker(e, ["mail", "commerce", "marketing"], marketing_client=provider).run_once()
    assert cycle["ok"] and all(lane["processed"] == 0 for lane in cycle["lanes"].values())
    assert (
        mail_rows(conn),
        conn.execute(select(ShopifyReceipt.status, ShopifyReceipt.reason)).all(),
        conn.execute(
            select(MarketingJob.status, MarketingJob.attempts, MarketingJob.error_code)
        ).all(),
    ) == snapshot
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    result = report(e["engine"])
    assert result["attention"]["mail"] == {"failed": 1}
    assert result["attention"]["commerce"] == {"review": 1}
    assert result["attention"]["marketing"]["blocked"] == 1
    assert result["queues"]["mail"]["due"] == 0 and result["queues"]["commerce"]["due"] == 0


def test_malformed_mail_payload_fails_closed_without_poison_loop(env):
    e = env
    settings, conn = e["settings"], e["conn"]
    with e["factory"]() as db, db.begin():
        for raw in (b"not json", b"[1, 2]", b'"string"'):
            db.add(MailJob(created_at=now(), payload=cipher(settings).encrypt(raw).decode()))
        db.add(MailJob(created_at=now(), payload=None))
    processed = 0
    while dispatch_one(e["engine"], settings):
        processed += 1
    assert processed == 4
    rows = mail_rows(conn)
    failed = [row for row in rows if row.status == "failed"]
    assert len(failed) == 3
    assert all(row.error_code == "payload_unreadable" and row.payload is None for row in failed)
    assert all(row.attempts == 1 for row in failed)
    # Unreadable ciphertext keeps the existing bounded retry semantics (not a hot loop).
    empty = next(row for row in rows if row.status == "pending")
    assert empty.error_code == "local_delivery_error" and empty.attempts == 1
    retry_at = conn.scalar(select(MailJob.next_attempt_at).where(MailJob.status == "pending"))
    assert retry_at > now() + timedelta(seconds=30)
    assert mail_files(e) == []
    # A healthy job still delivers through the same code path.
    with e["factory"]() as db, db.begin():
        queue_mail(db, settings, "healthy@example.com", "synthetic-token")
    assert dispatch_one(e["engine"], settings) is True
    assert len(mail_files(e)) == 1
    assert dispatch_one(e["engine"], settings) is False


def test_report_is_aggregate_redacted_and_read_only(env):
    e = env
    client, conn = e["client"], e["conn"]
    request_invite(client, email="report@example.com")
    with e["factory"]() as db, db.begin():
        job = queue_mail(db, e["settings"], "later@example.com", "synthetic-token")
        job.next_attempt_at = now() + timedelta(hours=1)
    ingest(client, intent(client))
    before = (
        mail_rows(conn),
        conn.execute(select(ShopifyReceipt.status, ShopifyReceipt.payload)).all(),
    )
    result = report(e["engine"], ("mail", "commerce", "marketing"))
    mail = result["queues"]["mail"]
    assert mail["counts"] == {"pending": 2} and mail["due"] == 1
    assert mail["scheduled_retries"] == 1 and mail["next_retry_at"]
    assert mail["oldest_due_at"] and mail["oldest_due_age_seconds"] >= 0
    commerce = result["queues"]["commerce"]
    assert commerce["counts"] == {"pending": 1} and commerce["due"] == 1
    marketing = result["queues"]["marketing"]
    assert marketing["counts"]["pending"] >= 1 and marketing["stale_leases"] == 0
    assert result["attention"] == {}
    text = json.dumps(result)
    assert "@" not in text and "example.com" not in text and "token" not in text
    assert "abcdef2345" not in text and "9001" not in text
    assert (
        mail_rows(conn),
        conn.execute(select(ShopifyReceipt.status, ShopifyReceipt.payload)).all(),
    ) == before


def test_loop_stop_finishes_current_job_and_idle_stop_is_prompt(env):
    e = env
    settings = e["settings"]
    with e["factory"]() as db, db.begin():
        for index in range(2):
            queue_mail(db, settings, f"loop-{index}@example.com", "synthetic-token")
    active = worker(e, ["mail"], interval=30.0)

    def slow_sender(settings_, job_id, payload):
        active.request_stop("signal")  # SIGTERM arrives while this job is mid-delivery.
        time.sleep(0.3)
        return deliver(settings_, job_id, payload)

    started = time.monotonic()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "app.worker.dispatch_mail",
            lambda engine, settings_: dispatch_one(engine, settings_, sender=slow_sender),
        )
        thread = threading.Thread(target=active.run_loop)
        thread.start()
        thread.join(10)
    assert not thread.is_alive() and time.monotonic() - started < 5
    rows = mail_rows(e["conn"])
    assert sorted(row.status for row in rows) == ["pending", "sent"]
    assert len(mail_files(e)) == 1
    assert active.state == "stopped" and active.stop_reason == "signal"
    assert active.last_cycle["interrupted"] and active.last_cycle["lanes"]["mail"]["processed"] == 1
    # Restart drains the job the interrupted worker never started.
    assert worker(e, ["mail"]).run_once()["lanes"]["mail"]["processed"] == 1
    assert len(mail_files(e)) == 2
    idle = worker(e, ["mail"], interval=60.0)
    thread = threading.Thread(target=idle.run_loop)
    thread.start()
    deadline = time.monotonic() + 5
    while idle.cycles == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    started = time.monotonic()
    idle.request_stop("signal")
    thread.join(5)
    assert not thread.is_alive() and time.monotonic() - started < 1
    assert idle.cycles == 1 and idle.state == "stopped"
    status = json.loads(status_text(e))
    assert status["state"] == "stopped" and status["stop_reason"] == "signal"


def test_write_private_json_is_atomic_private_and_never_follows_symlinks(tmp_path):
    target = tmp_path / "status.json"
    write_private_json(target, {"a": 1})
    write_private_json(target, {"a": 2})
    assert json.loads(target.read_text()) == {"a": 2}
    assert oct(target.stat().st_mode & 0o777) == "0o600"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["status.json"]
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    planted = tmp_path / "planted.json"
    planted.symlink_to(victim)
    write_private_json(planted, {"a": 3})
    assert victim.read_text() == "keep me" and not planted.is_symlink()
    assert json.loads(planted.read_text()) == {"a": 3}
    with pytest.raises(OSError):
        write_private_json(tmp_path / "missing-dir" / "status.json", {"a": 4})
    assert not list((tmp_path).glob("*.tmp"))


def test_status_lock_is_exclusive_and_non_blocking(tmp_path):
    path = tmp_path / "status.json"
    first = acquire_status_lock(path)
    with pytest.raises(ConfigurationRejected) as info:
        acquire_status_lock(path)
    assert info.value.reason == "status_file_in_use"
    os.close(first)
    second = acquire_status_lock(path)
    os.close(second)
    with pytest.raises(ConfigurationRejected) as info:
        acquire_status_lock(tmp_path / "absent" / "status.json")
    assert info.value.reason == "status_file_unwritable"
    assert oct((tmp_path / "status.json.lock").stat().st_mode & 0o777) == "0o600"


def test_adapter_preflight_sanitizes_bad_mock_and_live_configuration(env, tmp_path):
    e = env
    request_invite(e["client"], email="adapter@example.com")
    before = mail_rows(e["conn"])
    bad = tmp_path / "bad.json"
    for content in ("{not json", "[1, 2]", "\xff"):
        bad.write_bytes(content.encode("latin-1"))
        with pytest.raises(ConfigurationRejected) as info:
            marketing_adapter(e["settings"], mock_state=str(bad))
        assert info.value.reason == "mock_state_unreadable"
    with pytest.raises(ConfigurationRejected) as info:
        marketing_adapter(e["settings"], mock_state=str(tmp_path / "absent.json"))
    assert info.value.reason == "mock_state_unreadable"
    # Klaviyo configured without a destination list passes Settings but has no live transport.
    live = local_settings(
        tmp_path,
        marketing_backend="klaviyo",
        marketing_api_key="synthetic-key",
        marketing_list_id=None,
    )
    assert validate_selection(live, ["marketing"], live=True) == ("marketing",)
    with pytest.raises(ConfigurationRejected) as info:
        marketing_adapter(live, live=True)
    assert info.value.reason == "live_transport_not_configured"
    with marketing_adapter(e["settings"], mock_state=str(e["mock"])) as client:
        assert str(client.base_url).startswith("https://a.klaviyo.com")
    assert mail_rows(e["conn"]) == before and mail_files(e) == []


def test_unwritable_status_path_refuses_strictly_and_degrades_while_running(env, tmp_path):
    e = env
    request_invite(e["client"], email="status@example.com")
    before = mail_rows(e["conn"])
    blocked = Worker(e["engine"], e["settings"], ["mail"], status_path=tmp_path)
    with pytest.raises(ConfigurationRejected) as info:
        blocked.write_status(strict=True)
    assert info.value.reason == "status_file_unwritable"
    assert mail_rows(e["conn"]) == before and mail_files(e) == []
    # Lost write access mid-run: processing continues, failures are counted, no traceback.
    degraded = Worker(e["engine"], e["settings"], ["mail"], status_path=tmp_path)
    cycle = degraded.run_once()
    assert cycle["ok"] and cycle["lanes"]["mail"]["processed"] == 1
    assert degraded.status_failures >= 1 and degraded.status_error == "IsADirectoryError"
    assert len(mail_files(e)) == 1


def cli_env(tmp_path, **extra):
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("SHOPIFY_", "MARKETING_", "RESEND_", "MAIL_"))
    }
    env.update(
        DATABASE_URL=os.environ["TEST_DATABASE_URL"],
        APP_ENV="test",
        APP_SECRET="test-secret-" + "0" * 40,
        MAIL_BACKEND="local",
        LOCAL_MAIL_DIR=str(tmp_path / "cli-mail"),
        PYTHONPATH=".",
    )
    env.update(extra)
    return env


def run_cli(tmp_path, *argv, **extra):
    done = subprocess.run(
        [sys.executable, "-m", "scripts.worker", *argv],
        capture_output=True,
        text=True,
        env=cli_env(tmp_path, **extra),
        check=False,
        timeout=60,
    )
    assert "Traceback" not in done.stderr and "postgresql" not in done.stdout + done.stderr
    return done


@pytest.mark.parametrize(
    "argv, code, reason",
    [
        (["run", "--queue", "commerce", "--once"], 2, "commerce_processing_not_enabled"),
        (["run", "--queue", "mail", "--once", "--live"], 2, "live_flag_without_live_transport"),
        (["run", "--queue", "marketing", "--once"], 2, "marketing_not_enabled"),
        (["run", "--queue", "mail", "--once", "--max-jobs", "0"], 2, "max_jobs_out_of_range"),
        (["run", "--queue", "mail", "--loop", "--interval", "0.1"], 2, "interval_out_of_range"),
        (["run", "--queue", "mail"], 2, None),
        (["run", "--queue", "sms", "--once"], 2, None),
        (["dispatch"], 2, None),
        (
            ["run", "--queue", "mail", "--queue", "marketing", "--once", "--mock-state", "BAD"],
            2,
            "mock_state_unreadable",
        ),
        (
            ["run", "--queue", "mail", "--once", "--status-file", "DIR"],
            2,
            "status_file_unwritable",
        ),
    ],
)
def test_cli_rejects_before_processing_with_json_and_no_traceback(tmp_path, argv, code, reason):
    bad = tmp_path / "bad-mock.json"
    bad.write_text("{not json")
    argv = [str(bad) if a == "BAD" else str(tmp_path) if a == "DIR" else a for a in argv]
    extra = {"MARKETING_ENABLED": "true", "MARKETING_LIST_ID": "synthetic-future-rooms"}
    done = run_cli(tmp_path, *argv, **(extra if str(bad) in argv else {}))
    assert done.returncode == code
    if reason:
        assert json.loads(done.stdout) == {"status": "rejected", "reason": reason}
    assert not (tmp_path / "cli-mail").exists()


def test_cli_marks_written_status_failed_when_database_preflight_fails(tmp_path):
    status_file = tmp_path / "status.json"
    done = run_cli(
        tmp_path,
        "run",
        "--queue",
        "mail",
        "--once",
        "--status-file",
        str(status_file),
        DATABASE_URL="postgresql+psycopg://rei_registry@127.0.0.1:1/unreachable",
    )
    assert done.returncode == 2
    assert json.loads(done.stdout) == {"status": "rejected", "reason": "database_unavailable"}
    final = json.loads(status_file.read_text())
    assert final["state"] == "failed" and final["stop_reason"] == "database_unavailable"
    assert final["cycles"] == 0 and oct(status_file.stat().st_mode & 0o777) == "0o600"
    assert not (tmp_path / "cli-mail").exists()


def test_cli_once_report_and_loop_sigterm(tmp_path):
    once = run_cli(tmp_path, "run", "--queue", "mail", "--once")
    assert once.returncode == 0
    lines = [json.loads(line) for line in once.stdout.splitlines()]
    assert lines[0]["status"] == "started" and lines[-1]["status"] == "stopped"
    assert lines[-1]["cycle"]["ok"] and lines[-1]["cycle"]["lanes"]["mail"]["processed"] == 0
    shown = run_cli(tmp_path, "report")
    assert shown.returncode == 0
    body = json.loads(shown.stdout)
    assert body["status"] == "ok" and set(body["queues"]) == {"mail", "commerce", "marketing"}
    status_file = tmp_path / "status.json"
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "scripts.worker",
            "run",
            "--queue",
            "mail",
            "--loop",
            "--interval",
            "30",
            "--status-file",
            str(status_file),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=cli_env(tmp_path),
    )
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if status_file.exists() and json.loads(status_file.read_text())["cycles"] >= 1:
                break
            time.sleep(0.05)
        running = json.loads(status_file.read_text())
        assert running["state"] == "running" and running["pid"] == process.pid
        assert running["mode"] == "loop" and running["queues"] == ["mail"]
        assert oct(status_file.stat().st_mode & 0o777) == "0o600"
        # A second worker may not reuse a live status path; the first keeps running.
        clash = run_cli(
            tmp_path, "run", "--queue", "mail", "--once", "--status-file", str(status_file)
        )
        assert clash.returncode == 2
        assert json.loads(clash.stdout) == {"status": "rejected", "reason": "status_file_in_use"}
        assert process.poll() is None
        assert json.loads(status_file.read_text())["pid"] == process.pid
        signalled = time.monotonic()
        process.send_signal(signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=10)
        assert time.monotonic() - signalled < 3
    finally:
        if process.poll() is None:
            process.kill()
    assert process.returncode == 0 and "Traceback" not in stderr
    final = json.loads(status_file.read_text())
    assert final["state"] == "stopped" and final["stop_reason"] == "signal"
    last = json.loads(stdout.splitlines()[-1])
    assert last["status"] == "stopped" and last["stop_reason"] == "signal"
