"""Provider-write fencing: erasure, consent supersession, reclaim past the lease, crash recovery.

Real commits on the disposable test database with separate connections (the `live` fixture of
test_privacy), deterministic gates, and the synthetic MockTransport provider wrapped so a
request can be paused or crashed before the mock processes it. Socket proof is separate.
"""

import json
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.orm import Session
from test_identity import csrf
from test_privacy import Gate, background, erase_live, finish, provider_requests, waiting_on_lock

from app import marketing_worker
from app.db import make_engine
from app.marketing import choice_for, contact_for, enqueue, now
from app.marketing_mock import mock_client
from app.models import MarketingContact, MarketingJob, PrivacyErasure
from app.privacy import FOLLOWUP

pytest_plugins = ["test_privacy"]  # the `live` fixture

EMAIL = "amara@example.com"
LIST = "synthetic-future-rooms"
WRITES = {
    "profile": "/api/profile-import",
    "purchase": "/api/events",
    "unsubscribe": "/api/profile-subscription-bulk-delete-jobs",
}


class Provider:
    """The mock behind a hook: pause or crash before a matching request reaches it."""

    def __init__(self, state, pause=None, crash=None, gate=None):
        self.inner, self.pause, self.crash, self.gate = mock_client(state), pause, crash, gate
        self.processed_at = None

    def hook(self, path):
        if self.crash and path.endswith(self.crash):
            raise KeyboardInterrupt  # the worker process dies here
        if self.pause and path.endswith(self.pause) and not self.gate.reached.is_set():
            self.gate.reached.set()
            assert self.gate.release.wait(5)

    def request(self, method, path, **kwargs):
        self.hook(path)
        response = self.inner.request(method, path, **kwargs)
        if method == "POST":
            self.processed_at = datetime.now(UTC)
        return response

    def get(self, path, **kwargs):
        self.hook(path)
        return self.inner.get(path, **kwargs)


@pytest.fixture
def fenced(live):
    client, settings, engine, _ = live
    settings.marketing_enabled, settings.marketing_list_id = True, LIST
    state = live[3].parent / "provider.json"
    state.write_text(
        json.dumps(
            {
                "default_lists": [LIST],
                "profiles": {EMAIL: {"id": "p-1", "consent": "SUBSCRIBED", "lists": [LIST]}},
            }
        )
    )
    worker_engine = make_engine(settings)
    yield client, settings, engine, worker_engine, state
    worker_engine.dispose()


def paused_after_claim(worker_engine, gate):
    """Stall the worker right after its claim commits: lease held, nothing sent yet."""

    def paused(session):
        if session.bind is worker_engine and not gate.reached.is_set():
            gate.reached.set()
            assert gate.release.wait(5)

    event.listen(Session, "after_commit", paused)
    return lambda: event.remove(Session, "after_commit", paused)


def make_job(f, operation):
    client, settings, engine, *_ = f
    if operation == "profile":
        values = {"csrf": csrf(client, "/join"), "email": EMAIL, "name": "Amara"}
        assert client.post("/join", data=values).status_code == 200
        return
    with Session(engine) as db, db.begin():
        contact = contact_for(db, EMAIL)
        if operation == "purchase":
            body = {"data": {"type": "event", "attributes": {"unique_id": "paid:fence:1"}}}
            enqueue(db, settings, contact, "purchase", "paid:fence:1", body)
        else:
            choice_for(db, settings, contact, "withdraw", "account", "v-test")


def expire_lease(engine):
    with engine.begin() as conn:
        conn.execute(
            update(MarketingJob)
            .where(MarketingJob.status == "processing")
            .values(lease_until=now() - timedelta(seconds=1))
        )


def job(engine, operation):
    with Session(engine) as db:
        return db.execute(
            select(MarketingJob.status, MarketingJob.error_code, MarketingJob.attempts).where(
                MarketingJob.operation == operation
            )
        ).one()


def writes(state):
    return [path for method, path in provider_requests(state) if method == "POST"]


@pytest.mark.parametrize("operation", ["profile", "purchase", "unsubscribe"])
def test_stall_before_send_then_erasure_sends_nothing(fenced, operation):
    """Acceptance 1: the lease ran out before the write, erasure proceeds, the write never lands."""
    _, settings, engine, worker_engine, state = fenced
    make_job(fenced, operation)
    gate = Gate()
    remove = paused_after_claim(worker_engine, gate)
    try:
        dispatching = background(
            marketing_worker.dispatch_one, worker_engine, settings, Provider(state)
        )
        assert gate.reached.wait(3)  # claim committed, body decrypted in memory
        expire_lease(engine)
        erased = erase_live(engine, settings, reference="fence-" + operation)
        assert (erased["status"], erased["provider_followup"]) == ("erased", FOLLOWUP)
        gate.release.set()
        finish(dispatching)
    finally:
        gate.release.set()
        remove()
    assert writes(state) == []  # before the fix: one late write recreating the subject
    assert job(engine, operation)[:2] == ("superseded", "erased")
    with Session(engine) as db:
        assert db.scalar(select(MarketingContact.provider_id)) is None


@pytest.mark.parametrize("operation", ["profile", "unsubscribe"])
def test_erasure_during_write_waits_for_it(fenced, operation):
    """Acceptance 2: erasure arriving mid-write (lease already expired) completes after it."""
    _, settings, engine, worker_engine, state = fenced
    make_job(fenced, operation)
    gate = Gate()
    provider = Provider(state, pause=WRITES[operation], gate=gate)
    dispatching = background(marketing_worker.dispatch_one, worker_engine, settings, provider)
    try:
        assert gate.reached.wait(3)  # the write is on its way to the provider
        expire_lease(engine)
        erasing = background(erase_live, engine, settings, EMAIL, "fence-during-" + operation)
        waiting_on_lock(engine)  # before the fix: erasure finishes here, ahead of the write
        gate.release.set()
        done, erased = finish(dispatching), finish(erasing)
    finally:
        gate.release.set()
    assert done["status"] in {"done", "accepted"}
    assert (erased["status"], erased["provider_followup"]) == ("erased", FOLLOWUP)
    with Session(engine) as db:
        completed = db.scalar(select(PrivacyErasure.completed_at))
    assert writes(state) == [WRITES[operation]] and provider.processed_at < completed


@pytest.mark.parametrize("operation", ["profile", "purchase"])
def test_reclaim_past_lease_does_not_overlap_write(fenced, operation):
    """Acceptance 3: a second worker skips a job whose write outlived its lease, without waiting."""
    _, settings, engine, worker_engine, state = fenced
    make_job(fenced, operation)
    gate = Gate()
    provider = Provider(state, pause=WRITES[operation], gate=gate)
    first = background(marketing_worker.dispatch_one, worker_engine, settings, provider)
    try:
        assert gate.reached.wait(3)
        expire_lease(engine)
        started = time.monotonic()
        second = marketing_worker.dispatch_one(engine, settings, Provider(state))
        elapsed = time.monotonic() - started
        gate.release.set()
        done = finish(first)
    finally:
        gate.release.set()
    assert second is None and elapsed < 1  # skipped busy, not blocked behind the write
    assert writes(state) == [WRITES[operation]]  # before the fix: a concurrent second write
    assert done["status"] in {"done", "accepted"} and job(engine, operation)[2] == 1


def withdrawal_recovery(fenced, crash):
    _, settings, engine, _, state = fenced
    make_job(fenced, "unsubscribe")
    with pytest.raises(KeyboardInterrupt):
        marketing_worker.dispatch_one(engine, settings, Provider(state, crash=crash))
    marker = job(engine, "unsubscribe")
    expire_lease(engine)
    result = marketing_worker.dispatch_one(engine, settings, Provider(state))
    return marker, result


def test_unsubscribe_crash_before_send_sends_once(fenced):
    """Acceptance 4: died during the read, no marker, so the reclaim sends exactly once."""
    _, settings, engine, _, state = fenced
    marker, result = withdrawal_recovery(fenced, crash="/api/profiles")
    assert marker[:2] == ("processing", None)
    assert result["status"] == "accepted"  # before the fix: readback only, never sent
    assert writes(state) == [WRITES["unsubscribe"]]
    with engine.begin() as conn:
        conn.execute(update(MarketingJob).values(next_attempt_at=now()))
    assert marketing_worker.dispatch_one(engine, settings, Provider(state))["status"] == "done"
    assert writes(state) == [WRITES["unsubscribe"]]


def test_unsubscribe_crash_after_marker_reads_back_only(fenced):
    """Acceptance 4 mirror: the durable maybe-sent marker makes every later pass readback-only."""
    state = fenced[4]
    marker, result = withdrawal_recovery(fenced, crash=WRITES["unsubscribe"])
    assert marker[:2] == ("processing", "withdrawal_requested")  # committed before the write
    assert (result["status"], result["error"]) == ("uncertain", "withdrawal_unconfirmed")
    assert writes(state) == []


def test_regrant_fences_stalled_withdrawal(fenced):
    """Acceptance 5: a re-grant committed while the withdrawal is stalled stops its write."""
    _, settings, engine, worker_engine, state = fenced
    make_job(fenced, "unsubscribe")
    gate = Gate()
    remove = paused_after_claim(worker_engine, gate)
    try:
        dispatching = background(
            marketing_worker.dispatch_one, worker_engine, settings, Provider(state)
        )
        assert gate.reached.wait(3)  # lease still live: no expiry is needed for this race
        with Session(engine) as db, db.begin():
            contact = contact_for(db, EMAIL)
            choice_for(db, settings, contact, "grant", "account", "v-test", proven_at=now())
        gate.release.set()
        finish(dispatching)
    finally:
        gate.release.set()
        remove()
    assert (
        writes(state) == []
    )  # before the fix: a late bulk-delete unsubscribes a consenting person
    assert job(engine, "unsubscribe")[0] == "superseded"
    with Session(engine) as db:
        assert db.scalar(select(MarketingContact.allowed)) is True
        assert (
            db.scalar(
                select(func.count())
                .select_from(MarketingJob)
                .where(MarketingJob.operation == "subscribe", MarketingJob.status == "pending")
            )
            == 1
        )
    assert LIST in json.loads(state.read_text())["profiles"][EMAIL]["lists"]
