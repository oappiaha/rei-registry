"""Clock-forward DOI withdrawal observation, bounded by the original payload expiry."""

import json
from datetime import UTC, timedelta

import pytest
from sqlalchemy import select, update

from app import marketing_worker as worker
from app.models import MarketingJob
from tests.test_marketing import csrf, drain, prove, signup
from tests.test_marketing_enrollment import LIST, calls, enable

pytest_plugins = ["tests.test_marketing"]


def prepare(m, monkeypatch):
    clock = [worker.now()]
    enable(m, double_opt_in=True)
    prove(m, signup(m, checked=True))
    drain(m)
    m[0].post("/consent", data={"csrf": csrf(m[0], "/you")})
    clock[0] = worker.now()
    monkeypatch.setattr(worker, "now", lambda: clock[0])
    drain(m)
    return clock


def withdrawal(m):
    return (
        m[1]
        .execute(
            select(
                MarketingJob.status,
                MarketingJob.error_code,
                MarketingJob.attempts,
                MarketingJob.next_attempt_at,
                MarketingJob.expires_at,
                MarketingJob.payload,
            ).where(MarketingJob.operation == "unsubscribe")
        )
        .one()
    )


def advance(m, clock, hours=1):
    clock[0] += timedelta(hours=hours)
    drain(m)


def provider(m, **changes):
    state = json.loads(m[6].read_text())
    state.update(changes)
    m[6].write_text(json.dumps(state))


def test_watch_days_late_confirmation_after_eight_polls(marketing, monkeypatch):
    m = marketing
    clock = prepare(m, monkeypatch)
    for _ in range(72):
        before = len(calls(m, "/api/profiles"))
        drain(m)
        assert len(calls(m, "/api/profiles")) == before
        advance(m, clock)
        row = withdrawal(m)
        assert row[:2] == ("pending", "withdrawal_awaiting_enrollment")
        assert row[2] <= 8 and row[3].astimezone(UTC) == clock[0] + timedelta(hours=1)
        assert row[5]
    assert withdrawal(m)[2] == 8
    state = json.loads(m[6].read_text())
    state["profiles"]["marketing@example.com"].update(consent="SUBSCRIBED", lists=[LIST])
    m[6].write_text(json.dumps(state))
    advance(m, clock)
    assert withdrawal(m)[:2] == ("accepted", "withdrawal_requested")
    advance(m, clock)
    assert withdrawal(m)[0] == "done"
    assert len(calls(m, "bulk-create-jobs")) == len(calls(m, "bulk-delete-jobs")) == 1


@pytest.mark.parametrize("fault", [503, 400, "timeout_after_accept"])
def test_watch_read_errors_remain_unresolved_and_recover(marketing, monkeypatch, fault):
    m = marketing
    clock = prepare(m, monkeypatch)
    provider(m, faults={"/api/profiles": [fault]})
    advance(m, clock, 48)
    assert withdrawal(m)[:2] == ("pending", "withdrawal_enrollment_unresolved")
    advance(m, clock)
    assert withdrawal(m)[:2] == ("pending", "withdrawal_awaiting_enrollment")
    assert calls(m, "bulk-delete-jobs") == []


@pytest.mark.parametrize("fault", [503, 400, "timeout_after_accept"])
def test_withdrawal_timeout_then_read_errors_keep_marker(marketing, monkeypatch, fault):
    m = marketing
    clock = prepare(m, monkeypatch)
    state = json.loads(m[6].read_text())
    state["profiles"]["marketing@example.com"].update(consent="SUBSCRIBED", lists=[LIST])
    state["faults"] = {"/api/profile-subscription-bulk-delete-jobs": ["timeout_after_accept"]}
    m[6].write_text(json.dumps(state))
    advance(m, clock, 72)
    assert withdrawal(m)[:2] == ("uncertain", "withdrawal_uncertain")
    provider(m, faults={"/api/profiles": [fault]})
    advance(m, clock)
    assert withdrawal(m)[1] in worker.WITHDRAWAL_SENT
    advance(m, clock)
    assert withdrawal(m)[0] == "done"
    assert len(calls(m, "bulk-delete-jobs")) == 1


@pytest.mark.parametrize("purge", [False, True])
def test_exact_expiry_is_unresolved_and_clears_payload(marketing, monkeypatch, purge):
    m = marketing
    clock = prepare(m, monkeypatch)
    clock[0] = withdrawal(m)[4] - timedelta(microseconds=1)
    drain(m)
    assert withdrawal(m)[0] == "pending" and withdrawal(m)[5]
    assert withdrawal(m)[3] == withdrawal(m)[4]
    clock[0] = withdrawal(m)[4]
    if purge:
        worker.purge_expired(m[1], clock[0])
    else:
        drain(m)
    assert withdrawal(m)[:2] == ("expired", "withdrawal_retention_unresolved")
    assert withdrawal(m)[5] is None
    advance(m, clock)
    assert calls(m, "bulk-delete-jobs") == []


def test_missing_profile_does_not_end_watch(marketing, monkeypatch):
    m = marketing
    clock = prepare(m, monkeypatch)
    provider(m, profiles={})
    advance(m, clock, 72)
    assert withdrawal(m)[:2] == ("pending", "withdrawal_awaiting_enrollment")


def test_regrant_stops_late_withdrawal_without_second_subscribe(marketing, monkeypatch):
    m = marketing
    clock = prepare(m, monkeypatch)
    advance(m, clock, 72)
    m[0].post("/consent", data={"csrf": csrf(m[0], "/you"), "room_emails": "yes"})
    advance(m, clock)
    assert withdrawal(m)[0] == "superseded"
    assert calls(m, "bulk-delete-jobs") == []
    assert len(calls(m, "bulk-create-jobs")) == 1


def test_earlier_enrollment_expiry_preserves_later_watch(marketing, monkeypatch):
    m = marketing
    clock = prepare(m, monkeypatch)
    # Reproduce a retained, earlier enrollment body at the expiry sweep boundary.
    # A superseded enrollment normally already has no body; both must retain evidence.
    m[1].execute(
        update(MarketingJob)
        .where(MarketingJob.operation == "subscribe")
        .values(payload="expired-ciphertext", expires_at=clock[0] + timedelta(hours=1))
    )
    advance(m, clock)
    prior = (
        m[1]
        .execute(
            select(MarketingJob.error_code, MarketingJob.payload).where(
                MarketingJob.operation == "subscribe"
            )
        )
        .one()
    )
    assert prior == ("enrollment_unconfirmed", None)
    for _ in range(10):
        advance(m, clock)
    assert withdrawal(m)[:2] == ("pending", "withdrawal_awaiting_enrollment")
    assert withdrawal(m)[5]


@pytest.mark.parametrize("sent", [False, True])
def test_unreadable_payload_keeps_unresolved_evidence(marketing, monkeypatch, sent):
    m = marketing
    clock = prepare(m, monkeypatch)
    values = {"payload": "invalid-ciphertext"}
    if sent:
        values["error_code"] = "withdrawal_requested"
    m[1].execute(
        update(MarketingJob).where(MarketingJob.operation == "unsubscribe").values(**values)
    )
    advance(m, clock)
    assert withdrawal(m)[:2] == (
        "failed",
        "withdrawal_requested" if sent else "withdrawal_enrollment_unresolved",
    )
    assert withdrawal(m)[5] is None
    assert calls(m, "bulk-delete-jobs") == []


def test_rejected_withdrawal_is_never_reposted(marketing, monkeypatch):
    m = marketing
    clock = prepare(m, monkeypatch)
    state = json.loads(m[6].read_text())
    state["profiles"]["marketing@example.com"].update(consent="SUBSCRIBED", lists=[LIST])
    state["faults"] = {"/api/profile-subscription-bulk-delete-jobs": [400]}
    m[6].write_text(json.dumps(state))
    for _ in range(12):
        advance(m, clock)
        assert withdrawal(m)[:2] == ("uncertain", "withdrawal_rejected_unresolved")
    assert len(calls(m, "bulk-delete-jobs")) == 1


def test_unknown_membership_is_monitored_without_write(marketing, monkeypatch):
    m = marketing
    clock = prepare(m, monkeypatch)
    monkeypatch.setattr(worker, "membership", lambda *args: "unknown")
    for _ in range(12):
        advance(m, clock)
        assert withdrawal(m)[:2] == ("pending", "withdrawal_enrollment_unresolved")
    assert calls(m, "bulk-delete-jobs") == []
