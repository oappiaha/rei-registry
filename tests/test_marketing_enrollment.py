"""New-subscriber list enrollment: proof gate, readback-only after 202, no duplicate opt-in."""

import contextlib
import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select, update

import app.marketing_worker as worker
from app.marketing import now
from app.models import MarketingContact, MarketingJob
from tests.test_marketing import csrf, drain, prove, signup

pytest_plugins = ["tests.test_marketing"]  # the `marketing` fixture

LIST = "synthetic-future-rooms"


def enable(m, **mock):
    m[2].marketing_subscribe_enabled = True
    m[6].write_text(json.dumps({"default_lists": [], **mock}))


def due(m):
    m[1].execute(update(MarketingJob).values(next_attempt_at=now() - timedelta(seconds=1)))


def calls(m, suffix):
    return [c for c in json.loads(m[6].read_text())["requests"] if c["path"].endswith(suffix)]


def sub(m):
    return (
        m[1]
        .execute(
            select(MarketingJob.status, MarketingJob.error_code)
            .where(MarketingJob.operation == "subscribe")
            .order_by(MarketingJob.revision.desc())
        )
        .first()
    )


def mock_profile(m):
    return json.loads(m[6].read_text())["profiles"]["marketing@example.com"]


def test_new_subscriber_enrolled_only_after_readback(marketing):
    m = marketing
    enable(m)
    assert prove(m, signup(m, checked=True)).status_code == 303
    drain(m)
    assert tuple(sub(m)) == ("accepted", "enrollment_requested")  # 202 is not success
    [post] = calls(m, "bulk-create-jobs")
    data = post["body"]["data"]
    assert data["relationships"]["list"]["data"] == {"type": "list", "id": LIST}
    assert data["attributes"]["historical_import"] is False
    assert data["attributes"]["profiles"]["data"][0]["attributes"]["subscriptions"] == {
        "email": {"marketing": {"consent": "SUBSCRIBED"}}
    }
    due(m)
    drain(m)
    assert tuple(sub(m)) == ("uncertain", "enrollment_unconfirmed")  # async job not applied yet
    due(m)
    drain(m)
    assert tuple(sub(m)) == ("done", None)
    assert mock_profile(m)["consent"] == "SUBSCRIBED" and LIST in mock_profile(m)["lists"]
    assert len(calls(m, "bulk-create-jobs")) == 1


@pytest.mark.parametrize("checked,proven", [(True, False), (False, True)])
def test_unchecked_or_unproven_never_enrolls(marketing, checked, proven):
    m = marketing
    enable(m)
    token = signup(m, checked=checked)
    if proven:
        assert prove(m, token).status_code == 303
    drain(m)
    assert sub(m) is None or sub(m)[0] != "done"
    assert calls(m, "bulk-create-jobs") == [] and calls(m, "/relationships/profiles") == []


def test_already_subscribed_nonmember_uses_add_to_list(marketing):
    m = marketing
    prove(m, signup(m, checked=True))
    enable(m, profiles={"marketing@example.com": {"id": "p-1", "consent": "SUBSCRIBED"}})
    drain(m)
    assert calls(m, "bulk-create-jobs") == []
    [add] = calls(m, "/relationships/profiles")
    assert add["path"] == f"/api/lists/{LIST}/relationships/profiles"
    assert add["body"] == {"data": [{"type": "profile", "id": "p-1"}]}
    due(m)
    drain(m)
    assert tuple(sub(m)) == ("done", None)


def test_suppression_after_acceptance_blocks_without_repost(marketing):
    m = marketing
    enable(m, subscribe_delay_reads=5)
    prove(m, signup(m, checked=True))
    drain(m)
    state = json.loads(m[6].read_text())
    state["subscribe_jobs"] = []  # provider dropped/never applied; user unsubscribed remotely
    state["profiles"]["marketing@example.com"]["consent"] = "UNSUBSCRIBED"
    m[6].write_text(json.dumps(state))
    due(m)
    drain(m)
    assert tuple(sub(m)) == ("blocked", "provider_permission_block")
    assert len(calls(m, "bulk-create-jobs")) == 1


def test_crash_after_marker_reads_back_only(marketing, monkeypatch):
    m = marketing
    enable(m)
    prove(m, signup(m, checked=True))
    original = worker.request

    def crash(client, method, path, body=None):
        if path.endswith("bulk-create-jobs"):
            raise KeyboardInterrupt  # worker dies with the write possibly in flight
        return original(client, method, path, body)

    monkeypatch.setattr(worker, "request", crash)
    # The fixture shares one connection, so the lock savepoint would also roll back the
    # marker; production uses separate connections (lock proven in the runtime proof).
    monkeypatch.setattr(worker, "email_held", lambda engine, email: contextlib.nullcontext())
    with pytest.raises(KeyboardInterrupt):
        drain(m)
    assert tuple(sub(m)) == ("processing", "enrollment_uncertain")  # marker committed first
    monkeypatch.setattr(worker, "request", original)
    m[1].execute(update(MarketingJob).values(lease_until=now() - timedelta(seconds=1)))
    due(m)
    drain(m)
    assert tuple(sub(m)) == ("uncertain", "enrollment_unconfirmed")
    assert calls(m, "bulk-create-jobs") == []


@pytest.mark.parametrize("fault", ["timeout_after_accept", 503])
def test_ambiguous_write_never_reposted(marketing, fault):
    m = marketing
    enable(m, faults={"/api/profile-subscription-bulk-create-jobs": [fault]})
    prove(m, signup(m, checked=True))
    drain(m)
    assert tuple(sub(m)) == ("uncertain", "enrollment_uncertain")
    for _ in range(3):
        due(m)
        drain(m)
    assert len(calls(m, "bulk-create-jobs")) == 1
    expected = (
        ("done", None)
        if fault == "timeout_after_accept"
        else ("uncertain", "enrollment_unconfirmed")
    )
    assert tuple(sub(m)) == expected


def test_rate_limited_write_is_refusal_and_rereads(marketing):
    m = marketing
    enable(m, faults={"/api/profile-subscription-bulk-create-jobs": [429]})
    prove(m, signup(m, checked=True))
    drain(m)
    assert tuple(sub(m)) == ("pending", "rate_limited")
    due(m)
    drain(m)
    assert tuple(sub(m)) == ("accepted", "enrollment_requested")
    assert len(calls(m, "bulk-create-jobs")) == 2


def test_readback_transport_error_keeps_sent_marker(marketing):
    m = marketing
    enable(m)
    prove(m, signup(m, checked=True))
    drain(m)
    state = json.loads(m[6].read_text())
    state["faults"] = {"/api/profiles": ["timeout_after_accept"]}
    m[6].write_text(json.dumps(state))
    due(m)
    drain(m)
    assert tuple(sub(m)) == ("uncertain", "enrollment_requested")
    due(m)
    drain(m)
    assert len(calls(m, "bulk-create-jobs")) == 1


def test_repeated_grant_before_confirmation_sends_one_optin(marketing):
    m = marketing
    enable(m, double_opt_in=True)
    prove(m, signup(m, checked=True))
    drain(m)
    assert tuple(sub(m)) == ("accepted", "enrollment_requested")
    # Save with the preference already on, and a second checked signup + proof.
    m[0].post("/consent", data={"csrf": csrf(m[0], "/you"), "room_emails": "yes"})
    prove(m, signup(m, checked=True))
    for _ in range(3):
        due(m)
        drain(m)
    assert len(calls(m, "bulk-create-jobs")) == 1
    assert tuple(sub(m)) == ("uncertain", "enrollment_unconfirmed")
    assert mock_profile(m)["doi_pending"] == LIST
    state = json.loads(m[6].read_text())  # subscriber confirms the one opt-in email
    state["profiles"]["marketing@example.com"].update(consent="SUBSCRIBED", lists=[LIST])
    m[6].write_text(json.dumps(state))
    due(m)
    drain(m)
    assert tuple(sub(m)) == ("done", None)
    assert len(calls(m, "bulk-create-jobs")) == 1


def test_withdrawal_with_pending_double_optin_is_reviewable(marketing):
    m = marketing
    enable(m, double_opt_in=True)
    prove(m, signup(m, checked=True))
    drain(m)
    m[0].post("/consent", data={"csrf": csrf(m[0], "/you")})
    assert m[1].scalar(select(MarketingContact.allowed)) is False
    statuses = []
    for _ in range(6):
        due(m)
        drain(m)
        statuses.append(
            tuple(
                m[1]
                .execute(
                    select(MarketingJob.status, MarketingJob.error_code).where(
                        MarketingJob.operation == "unsubscribe"
                    )
                )
                .one()
            )
        )
    assert statuses[0] == ("pending", "withdrawal_awaiting_enrollment")
    assert statuses[-1] == ("pending", "withdrawal_awaiting_enrollment")
    assert calls(m, "bulk-delete-jobs") == []
    assert sub(m)[0] == "superseded" and sub(m)[1] in worker.ENROLLMENT_SENT


def test_withdrawal_between_readback_and_write_sends_nothing(marketing, monkeypatch):
    m = marketing
    enable(m)
    prove(m, signup(m, checked=True))
    original = worker.read_state

    def withdraw_then_read(client, email, list_id=None):
        result = original(client, email, list_id)
        m[0].post("/consent", data={"csrf": csrf(m[0], "/you")})
        return result

    monkeypatch.setattr(worker, "read_state", withdraw_then_read)
    drain(m)
    assert calls(m, "bulk-create-jobs") == []
    # Stale before the marker: the locked re-check rejects it and no marker is written.
    assert (
        m[1].scalar(
            select(MarketingJob.error_code).where(
                MarketingJob.operation == "subscribe", MarketingJob.status == "superseded"
            )
        )
        not in worker.ENROLLMENT_SENT
    )
    assert m[1].scalar(select(MarketingContact.allowed)) is False


def test_mock_transport_is_not_a_live_provider(marketing):
    # Label: everything above is httpx.MockTransport, never a Klaviyo account.
    assert isinstance(marketing[5]._transport, httpx.MockTransport)
