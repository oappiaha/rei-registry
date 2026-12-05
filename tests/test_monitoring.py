"""Read-only monitor: threshold and queue-selection boundaries, strict heartbeat parsing, judgement
over the real report, the child-process CLI and the no-write preservation guarantee."""

import json
import math
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest
import test_worker
from sqlalchemy import func, select, text
from test_identity import request_invite
from test_worker import cli_env

from app.mailer import queue_mail
from app.models import MailJob, ShopifyReceipt
from app.monitoring import (
    EXIT,
    MAX_STATUS_BYTES,
    StatusUnreadable,
    Thresholds,
    check_heartbeat,
    evaluate,
    not_checked,
    run_monitor,
    select_queues,
    validate_thresholds,
)
from app.worker import ConfigurationRejected, Worker

AT = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)


# The worker suite's seeded savepoint environment (app, engine, local mail, private status path).
env = test_worker.env


SENTINEL = "zz-secret-sentinel-zz"


def report_body(**queues):
    body = {"generated_at": AT.isoformat(), "queues": {}, "attention": {}}
    for queue, entry in queues.items():
        counts = entry.pop("counts", {})
        body["queues"][queue] = {
            "due": 0,
            "oldest_due_age_seconds": None,
            "counts": counts,
            **entry,
        }
        statuses = ("failed", "review", "uncertain", "blocked")
        if queue == "marketing":
            statuses += ("expired",)
        flagged = {s: counts[s] for s in statuses if counts.get(s)}
        if flagged:
            body["attention"][queue] = flagged
    return body


def heartbeat_file(tmp_path, **overrides):
    body = {
        "pid": 4242,
        "state": "running",
        "queues": ["mail", "commerce"],
        "interval": 2.0,
        "heartbeat_at": (AT - timedelta(seconds=3)).isoformat(),
        "last_cycle": {"ok": True, "lanes": {}},
        "totals": {"mail": {"processed": 9, "errors": 7}},
        "note": SENTINEL,
    }
    body.update(overrides)
    path = tmp_path / "status.json"
    path.write_text(json.dumps(body) if isinstance(body, dict) else body)
    return path


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_due_age_seconds": -1},
        {"max_due_age_seconds": math.nan},
        {"max_due_age_seconds": math.inf},
        {"max_due_age_seconds": True},
        {"max_due_count": -1},
        {"max_due_count": 1.5},
        {"max_attention": -1},
        {"max_heartbeat_age_seconds": -0.5},
        {"max_heartbeat_age_seconds": math.nan},
        {"max_due_age_seconds": 10**400},  # beyond float range: rejected, never OverflowError
    ],
)
def test_thresholds_must_be_finite_and_non_negative(kwargs):
    with pytest.raises(ConfigurationRejected) as info:
        validate_thresholds(**kwargs)
    assert info.value.reason == "threshold_out_of_range"


def test_threshold_defaults_and_zero_boundaries():
    assert validate_thresholds() == Thresholds()
    zero = validate_thresholds(max_due_age_seconds=0, max_due_count=0, max_attention=0)
    assert (zero.max_due_age_seconds, zero.max_due_count, zero.max_attention) == (0, 0, 0)
    assert validate_thresholds(max_heartbeat_age_seconds=0.0).max_heartbeat_age_seconds == 0.0
    assert validate_thresholds(max_due_count=10**400).max_due_count == 10**400  # counts are exact


def test_queue_selection_defaults_to_mail_and_commerce_and_marketing_is_explicit():
    assert select_queues(None) == ("mail", "commerce") == select_queues([])
    assert select_queues(["commerce", "mail"]) == ("mail", "commerce")
    assert select_queues(["marketing"]) == ("marketing",)
    assert select_queues(["marketing", "mail"]) == ("mail", "marketing")
    with pytest.raises(ConfigurationRejected) as unknown:
        select_queues(["mail", "sms"])
    with pytest.raises(ConfigurationRejected) as duplicate:
        select_queues(["mail", "mail"])
    assert (unknown.value.reason, duplicate.value.reason) == ("unknown_queue", "duplicate_queue")


def test_evaluate_flags_strictly_above_each_threshold_and_ignores_unselected_lanes():
    thresholds = Thresholds(max_due_age_seconds=10, max_due_count=2, max_attention=1)
    body = report_body(
        mail={"due": 2, "oldest_due_age_seconds": 10, "counts": {"failed": 1, "sent": 5}},
        commerce={"due": 0, "counts": {"review": 40}},
    )
    at_limit = evaluate(body, ("mail",), thresholds, not_checked(), AT)
    assert at_limit["status"] == "healthy" and at_limit["flags"] == []
    assert at_limit["queues"]["mail"]["attention"] == {"failed": 1}
    assert "commerce" not in at_limit["queues"] and EXIT[at_limit["status"]] == 0
    assert at_limit["heartbeat"] == {"checked": False, "result": "not_checked"}

    body = report_body(
        mail={"due": 3, "oldest_due_age_seconds": 11, "counts": {"failed": 1, "review": 1}},
        marketing={"due": 0, "stale_leases": 2, "counts": {"processing": 2}},
    )
    over = evaluate(body, ("mail", "marketing"), thresholds, not_checked(), AT)
    assert over["status"] == "attention" and EXIT["attention"] == 1
    assert over["flags"] == [
        "mail.due_count",
        "mail.due_age",
        "mail.attention",
        "marketing.attention",
    ]
    assert over["queues"]["marketing"]["attention_total"] == 2  # stale leases count as attention
    assert "counts" not in over["queues"]["mail"] and "generated_at" not in over


def test_expired_marketing_is_attention_but_expired_mail_semantics_are_unchanged():
    body = report_body(
        mail={"counts": {"expired": 4}},
        marketing={"stale_leases": 0, "counts": {"expired": 1}},
    )
    marketing = evaluate(body, ("marketing",), Thresholds(), not_checked(), AT)
    assert marketing["status"] == "attention"
    assert marketing["flags"] == ["marketing.attention"]
    assert marketing["queues"]["marketing"]["attention"] == {"expired": 1}
    assert evaluate(body, ("mail",), Thresholds(), not_checked(), AT)["status"] == "healthy"


@pytest.mark.parametrize(
    "overrides, flags",
    [
        ({}, []),
        ({"state": "stopped"}, ["worker_not_running"]),
        ({"state": "failed"}, ["worker_not_running"]),
        ({"state": "starting"}, ["worker_not_running"]),
        ({"heartbeat_at": (AT - timedelta(seconds=63)).isoformat()}, ["heartbeat_stale"]),
        ({"heartbeat_at": (AT - timedelta(seconds=62)).isoformat()}, []),
        (
            {"interval": None, "heartbeat_at": (AT - timedelta(seconds=66)).isoformat()},
            ["heartbeat_stale"],
        ),
        ({"queues": ["mail"]}, ["queue_not_covered"]),
        ({"queues": ["mail", "commerce", "marketing"]}, []),
        ({"last_cycle": {"ok": False}}, ["last_cycle_failed"]),
        ({"last_cycle": None}, []),
        ({"heartbeat_at": (AT + timedelta(seconds=4)).isoformat()}, []),
    ],
)
def test_heartbeat_judgement_uses_state_freshness_lanes_and_last_cycle_only(
    tmp_path, overrides, flags
):
    path = heartbeat_file(tmp_path, **overrides)
    result = check_heartbeat(path, AT, ("mail", "commerce"), Thresholds())
    assert result["flags"] == flags and result["checked"] is True
    assert result["not_verified"] == ["process_liveness", "environment_identity"]
    shown = json.dumps(result)
    assert SENTINEL not in shown and "4242" not in shown and str(tmp_path) not in shown
    assert "totals" not in result  # lifetime errors never make a recovered worker unhealthy


def test_heartbeat_age_keeps_fractions_for_the_comparison(tmp_path):
    path = heartbeat_file(tmp_path, heartbeat_at=(AT - timedelta(milliseconds=500)).isoformat())
    stale = check_heartbeat(path, AT, ("mail",), Thresholds(max_heartbeat_age_seconds=0.1))
    assert stale["flags"] == ["heartbeat_stale"] and stale["age_seconds"] == 0.5
    fresh = check_heartbeat(path, AT, ("mail",), Thresholds(max_heartbeat_age_seconds=0.5))
    assert fresh["flags"] == []  # exactly at the limit is not above it
    path = heartbeat_file(tmp_path, heartbeat_at=(AT - timedelta(microseconds=1)).isoformat())
    assert check_heartbeat(path, AT, ("mail",), Thresholds(max_heartbeat_age_seconds=0))[
        "flags"
    ] == ["heartbeat_stale"]


def test_heartbeat_explicit_limit_overrides_interval_rule(tmp_path):
    path = heartbeat_file(tmp_path, heartbeat_at=(AT - timedelta(seconds=30)).isoformat())
    strict = check_heartbeat(path, AT, ("mail",), Thresholds(max_heartbeat_age_seconds=29))
    loose = check_heartbeat(path, AT, ("mail",), Thresholds(max_heartbeat_age_seconds=30))
    assert strict["flags"] == ["heartbeat_stale"] and strict["max_age_seconds"] == 29
    assert loose["flags"] == [] and loose["age_seconds"] == 30


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"heartbeat_at": "not-a-time"}, "status_file_malformed"),
        ({"heartbeat_at": "2026-10-08T12:00:00"}, "status_file_malformed"),  # naive
        ({"heartbeat_at": 1759924800}, "status_file_malformed"),
        ({"heartbeat_at": (AT + timedelta(seconds=6)).isoformat()}, "heartbeat_in_future"),
        ({"state": "zombie"}, "status_file_malformed"),
        ({"queues": "mail"}, "status_file_malformed"),
        ({"queues": ["mail", "sms"]}, "status_file_malformed"),
        ({"interval": "2"}, "status_file_malformed"),
        ({"interval": 0.5}, "status_file_malformed"),
        ({"last_cycle": {"ok": "yes"}}, "status_file_malformed"),
        ("[1, 2]", "status_file_malformed"),
        ('{"state": "running", "interval": NaN}', "status_file_malformed"),
        ("{not json " + SENTINEL, "status_file_malformed"),
        ("", "status_file_malformed"),
        pytest.param("[" * 20_000 + "]" * 20_000, "status_file_malformed", id="deep-nesting"),
        ({"interval": 10**400}, "status_file_malformed"),  # huge integer: no OverflowError
        ({"heartbeat_at": "2" * 65}, "status_file_malformed"),
    ],
)
def test_malformed_heartbeats_are_rejected_without_echo(tmp_path, overrides, reason):
    path = heartbeat_file(tmp_path, **(overrides if isinstance(overrides, dict) else {}))
    if not isinstance(overrides, dict):
        path.write_text(overrides)
    with pytest.raises(StatusUnreadable) as info:
        check_heartbeat(path, AT, ("mail",), Thresholds())
    assert info.value.reason == reason
    assert SENTINEL not in str(info.value) and str(tmp_path) not in str(info.value)


def test_unreadable_heartbeat_paths_are_rejected_read_only(tmp_path):
    cases = {
        "status_file_missing": tmp_path / "absent.json",
        "status_file_not_regular": tmp_path,
        "status_file_unreadable": str(tmp_path / "nul\0byte.json"),
    }
    real = heartbeat_file(tmp_path)
    link = tmp_path / "link.json"
    link.symlink_to(real)
    cases["status_file_unreadable"] = link  # symlink never followed
    big = tmp_path / "big.json"
    big.write_bytes(b"{" + b" " * MAX_STATUS_BYTES + b"}")
    cases["status_file_too_large"] = big
    os.mkfifo(tmp_path / "fifo")
    cases["status_file_not_regular"] = tmp_path / "fifo"
    for reason, path in cases.items():
        with pytest.raises(StatusUnreadable) as info:
            check_heartbeat(path, AT, ("mail",), Thresholds())
        assert info.value.reason == reason, reason
    assert not (tmp_path / "status.json.lock").exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "big.json",
        "fifo",
        "link.json",
        "status.json",
    ]


def test_monitor_over_real_report_overdue_then_drained_then_old_attention(env):
    e = env
    thresholds = Thresholds(max_due_age_seconds=60, max_due_count=100, max_attention=0)
    assert run_monitor(e["engine"], ("mail", "commerce"), thresholds)["status"] == "healthy"
    request_invite(e["client"], email="overdue@example.com")
    with e["factory"]() as db, db.begin():
        db.execute(
            MailJob.__table__.update().values(
                next_attempt_at=datetime.now(UTC) - timedelta(minutes=5)
            )
        )
    overdue = run_monitor(e["engine"], ("mail", "commerce"), thresholds)
    assert overdue["status"] == "attention" and overdue["flags"] == ["mail.due_age"]
    assert overdue["queues"]["mail"]["due"] == 1
    assert overdue["queues"]["mail"]["oldest_due_age_seconds"] >= 299
    # Due age counts from the retry deadline, not from creation: a scheduled retry is not due.
    with e["factory"]() as db, db.begin():
        job = queue_mail(db, e["settings"], "later@example.com", "synthetic-token")
        job.next_attempt_at = datetime.now(UTC) + timedelta(minutes=30)
    assert run_monitor(e["engine"], ("mail",), thresholds)["queues"]["mail"]["due"] == 1
    # The ordinary worker drains the legitimately due job; the monitor itself never did.
    Worker(e["engine"], e["settings"], ["mail"], status_path=e["status"]).run_once()
    assert run_monitor(e["engine"], ("mail", "commerce"), thresholds)["status"] == "healthy"
    # Old review rows still alert truthfully until an operator raises the limit on purpose.
    with e["factory"]() as db, db.begin():
        db.add(
            ShopifyReceipt(
                shop="rei-fixture.myshopify.com",
                delivery_id="00000000-0000-4000-8000-000000000001",
                topic="orders/paid",
                api_version="2026-07",
                body_hash="0" * 64,
                order_id=1,
                payload=None,
                status="review",
                reason="payload_unreadable",
                expires_at=datetime.now(UTC) + timedelta(days=30),
            )
        )
    stale = run_monitor(e["engine"], ("mail", "commerce"), thresholds)
    assert stale["status"] == "attention" and stale["flags"] == ["commerce.attention"]
    assert stale["queues"]["commerce"]["attention"] == {"review": 1}
    raised = Thresholds(max_due_age_seconds=60, max_attention=1)
    assert run_monitor(e["engine"], ("mail", "commerce"), raised)["status"] == "healthy"
    shown = json.dumps(stale)
    assert "@" not in shown and "token" not in shown and "myshopify" not in shown


def test_monitor_combines_heartbeat_with_queues_and_never_writes(env, tmp_path):
    e = env
    with e["factory"]() as db, db.begin():
        db.execute(text("SET TRANSACTION READ ONLY"))
        before = db.execute(select(func.count()).select_from(MailJob)).scalar()
    worker = Worker(e["engine"], e["settings"], ["mail", "commerce"], status_path=e["status"])
    worker.write_status()
    fresh = run_monitor(e["engine"], ("mail", "commerce"), Thresholds(), status_path=e["status"])
    assert fresh["status"] == "attention" and fresh["flags"] == ["heartbeat.worker_not_running"]
    worker.state = "running"
    worker.write_status()
    assert (
        run_monitor(e["engine"], ("mail", "commerce"), Thresholds(), e["status"])["status"]
        == "healthy"
    )
    mail_only = run_monitor(e["engine"], ("mail", "commerce"), Thresholds(), e["status"])
    worker.queues = ("mail",)
    worker.write_status()
    mail_only = run_monitor(e["engine"], ("mail", "commerce"), Thresholds(), e["status"])
    assert mail_only["flags"] == ["heartbeat.queue_not_covered"]
    assert run_monitor(e["engine"], ("mail",), Thresholds(), e["status"])["status"] == "healthy"
    assert run_monitor(e["engine"], ("mail",), Thresholds(), "")["reason"] == "status_file_missing"
    broken = run_monitor(e["engine"], ("mail",), Thresholds(), tmp_path / "missing.json")
    assert broken == {
        "status": "unknown",
        "reason": "status_file_missing",
        "checked_at": broken["checked_at"],
        "queues_selected": ["mail"],
    }
    with e["factory"]() as db, db.begin():
        assert db.execute(select(func.count()).select_from(MailJob)).scalar() == before
    assert not (e["status"].parent / (e["status"].name + ".lock")).exists()
    assert oct(e["status"].stat().st_mode & 0o777) == "0o600"


def run_cli(tmp_path, *argv, **extra):
    done = subprocess.run(
        [sys.executable, "-m", "scripts.monitor", *argv],
        capture_output=True,
        text=True,
        env=cli_env(tmp_path, **extra),
        check=False,
        timeout=60,
    )
    assert "Traceback" not in done.stderr and "postgresql" not in done.stdout + done.stderr
    assert str(tmp_path) not in done.stdout
    return done


def test_cli_healthy_unknown_and_attention_exit_codes(tmp_path):
    healthy = run_cli(tmp_path)
    body = json.loads(healthy.stdout)
    assert healthy.returncode == 0 and body["status"] == "healthy"
    assert (
        list(body["queues"]) == ["commerce", "mail"]
        and body["heartbeat"]["result"] == "not_checked"
    )
    explicit = json.loads(run_cli(tmp_path, "--queue", "marketing").stdout)
    assert list(explicit["queues"]) == ["marketing"]

    down = run_cli(
        tmp_path, DATABASE_URL="postgresql+psycopg://rei_registry@127.0.0.1:1/unreachable"
    )
    assert down.returncode == 2
    assert json.loads(down.stdout) == {
        "status": "unknown",
        "reason": "database_unavailable",
        "checked_at": json.loads(down.stdout)["checked_at"],
        "queues_selected": ["mail", "commerce"],
    }
    for argv in (["--max-due-age", "nan"], ["--max-due-count", "-1"], ["--max-due-age", "inf"]):
        bad = run_cli(tmp_path, *argv)
        assert bad.returncode == 2 and json.loads(bad.stdout)["reason"] == "threshold_out_of_range"
    for argv in (["--queue", "sms" + SENTINEL], ["--max-due-count", SENTINEL], ["--bogus"]):
        usage = run_cli(tmp_path, *argv)
        assert usage.returncode == 2 and usage.stderr == ""
        assert json.loads(usage.stdout)["reason"] == "invalid_arguments"
        assert SENTINEL not in usage.stdout
    empty = run_cli(tmp_path, "--status-file", "")
    assert empty.returncode == 2 and json.loads(empty.stdout)["reason"] == "status_file_missing"
    orphan = run_cli(tmp_path, "--max-heartbeat-age", "30")
    assert orphan.returncode == 2
    assert json.loads(orphan.stdout)["reason"] == "heartbeat_limit_without_status_file"
    settings = run_cli(tmp_path, APP_SECRET="short")
    assert settings.returncode == 2 and json.loads(settings.stdout)["reason"] == "invalid_settings"

    stopped = tmp_path / "status.json"
    stopped.write_text(
        json.dumps(
            {
                "state": "stopped",
                "queues": ["mail", "commerce"],
                "interval": 5,
                "heartbeat_at": datetime.now(UTC).isoformat(),
                "pid": 1,
                "note": SENTINEL,
            }
        )
    )
    attention = run_cli(tmp_path, "--status-file", str(stopped))
    body = json.loads(attention.stdout)
    assert attention.returncode == 1 and body["flags"] == ["heartbeat.worker_not_running"]
    assert SENTINEL not in attention.stdout
    stopped.write_text("{" + SENTINEL)
    malformed = run_cli(tmp_path, "--status-file", str(stopped))
    assert (
        malformed.returncode == 2
        and json.loads(malformed.stdout)["reason"] == "status_file_malformed"
    )
    assert SENTINEL not in malformed.stdout
    assert sorted(p.name for p in tmp_path.iterdir()) == ["status.json"]
