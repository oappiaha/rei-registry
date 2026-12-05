"""Committed PostgreSQL workers: lock competition and crash-after-acceptance recovery.

No savepoint-shared fixture connections: every dispatch opens its own real connection.
The provider is deterministic and socket-free; separate runtime evidence uses loopback HTTP.
"""

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app import mailer
from app.config import Settings
from app.db import make_engine
from app.models import MailJob


@pytest.fixture
def committed_mail():
    settings = Settings(
        database_url=os.environ["TEST_DATABASE_URL"],
        mail_backend="local",
        marketing_enabled=False,
        shopify_checkout_enabled=False,
    )
    engine = make_engine(settings)
    assert engine.url.host in {"127.0.0.1", "localhost"}
    assert engine.url.database.endswith("_test")
    with engine.connect() as conn:
        assert conn.scalar(text("select version_num from alembic_version")) == "0017"
        assert conn.scalar(select(func.count()).select_from(MailJob)) == 0
    ids = []

    def add(created_at=None):
        with Session(engine) as db, db.begin():
            job = mailer.queue_mail(db, settings, "worker-fixture@example.com", "synthetic-only")
            if created_at is not None:
                job.created_at = created_at
            job.next_attempt_at = (created_at or datetime.now(UTC)) - timedelta(seconds=1)
            db.flush()
            ids.append(job.id)
            return job.id

    try:
        yield settings, engine, add
    finally:
        with Session(engine) as db, db.begin():
            db.execute(delete(MailJob).where(MailJob.id.in_(ids)))
        engine.dispose()


class AcceptedProvider:
    def __init__(self):
        self.calls = []
        self.messages = {}

    def handle(self, request):
        assert request.url == "https://api.resend.com/emails"
        assert request.method == "POST"
        assert request.headers["Authorization"] == "Bearer synthetic-no-network"
        key = request.headers["Idempotency-Key"]
        body = json.loads(request.content)
        self.calls.append((key, body))
        if key in self.messages:
            assert self.messages[key] == body
        else:
            self.messages[key] = body
        return httpx.Response(200, json={"id": "mock-" + key.split("/")[-1]})

    def send(self, settings, job_id, payload):
        settings = settings.model_copy(
            update={"mail_backend": "resend", "resend_api_key": SecretStr("synthetic-no-network")}
        )
        client = httpx.Client(transport=httpx.MockTransport(self.handle))
        return mailer.deliver(settings, job_id, payload, client=client)


@pytest.mark.parametrize("second_job", [False, True])
def test_independent_workers_skip_held_row(committed_mail, second_job):
    settings, engine, add = committed_mail
    first_id = add(datetime.now(UTC) - timedelta(seconds=2))
    second_id = add() if second_job else None
    entered, release = threading.Event(), threading.Event()
    calls = []

    def slow_sender(_settings, job_id, _payload):
        calls.append(job_id)
        assert job_id == first_id
        entered.set()
        assert release.wait(5), "test gate timed out"
        return "mock-first"

    def other_sender(_settings, job_id, _payload):
        calls.append(job_id)
        assert job_id == second_id
        return "mock-second"

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(mailer.dispatch_one, engine, settings, slow_sender)
        try:
            assert entered.wait(3)
            second = workers.submit(mailer.dispatch_one, engine, settings, other_sender)
            assert second.result(timeout=2) is second_job
            with Session(engine) as db:
                # An independent transaction still sees the held job's committed baseline.
                job = db.get(MailJob, first_id)
                assert job.status == "pending" and job.attempts == 0 and job.payload
                if second_job:
                    assert db.get(MailJob, second_id).status == "sent"
        finally:
            release.set()
        assert first.result(timeout=3)
    assert calls.count(first_id) == 1
    if second_job:
        assert calls.count(second_id) == 1
    with Session(engine) as db:
        assert all(db.get(MailJob, ident).status == "sent" for ident in calls)
    assert not mailer.dispatch_one(engine, settings, other_sender)


@pytest.mark.parametrize("commit_failures", [1, 9])
def test_accepted_send_real_commit_failure_restart_stable_identity(committed_mail, commit_failures):
    settings, engine, add = committed_mail
    ident = add()
    provider = AcceptedProvider()
    with Session(engine) as db:
        original_payload = db.get(MailJob, ident).payload

    def fail_commit(conn):
        # SQLAlchemy's commit event fires after ORM flush, before DBAPI COMMIT.
        # This is an actual PostgreSQL failure/aborted transaction, not a fake dispatch result.
        assert provider.calls
        conn.exec_driver_sql("SELECT 1 / 0")

    event.listen(engine, "commit", fail_commit)
    try:
        for _ in range(commit_failures):
            with pytest.raises(DBAPIError):
                mailer.dispatch_one(engine, settings, provider.send)
    finally:
        event.remove(engine, "commit", fail_commit)
    with Session(engine) as db:
        job = db.get(MailJob, ident)
        assert (job.status, job.attempts, job.first_attempt_at, job.provider_id) == (
            "pending",
            0,
            None,
            None,
        )
        assert job.payload == original_payload
    assert len(provider.messages) == 1
    engine.dispose()  # new physical connections, simulating worker restart
    assert mailer.dispatch_one(engine, settings, provider.send)
    assert len(provider.calls) == commit_failures + 1 and len(provider.messages) == 1
    assert all(call == provider.calls[0] for call in provider.calls)
    assert provider.calls[0][0] == f"rei-mail/{ident}"
    with Session(engine) as db:
        job = db.get(MailJob, ident)
        assert job.status == "sent" and job.payload is None and job.attempts == 1
        assert job.provider_id == "mock-" + str(ident)
    assert not mailer.dispatch_one(engine, settings, provider.send)
    assert len(provider.calls) == commit_failures + 1


def test_commit_succeeded_but_worker_did_not_observe_completion(committed_mail, monkeypatch):
    settings, engine, add = committed_mail
    ident = add()
    provider = AcceptedProvider()

    class LostCompletion(Session):
        pass

    def fail_after_commit(_session):
        raise RuntimeError("synthetic-process-failure-after-commit")

    event.listen(LostCompletion, "after_commit", fail_after_commit)
    with monkeypatch.context() as patch:
        patch.setattr(mailer, "Session", LostCompletion)
        with pytest.raises(RuntimeError, match="synthetic-process-failure"):
            mailer.dispatch_one(engine, settings, provider.send)
    engine.dispose()
    with Session(engine) as db:
        assert db.get(MailJob, ident).status == "sent"
    assert not mailer.dispatch_one(engine, settings, provider.send)
    assert len(provider.calls) == len(provider.messages) == 1


def freeze(monkeypatch, instant):
    clock = [instant]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr(mailer, "datetime", Clock)
    return clock


def test_retry_window_cadence_and_exhaustion(committed_mail, monkeypatch):
    settings, engine, add = committed_mail
    clock = freeze(monkeypatch, datetime.now(UTC))
    ident = add(clock[0])
    calls = []

    def unavailable(_settings, job_id, _payload):
        calls.append(job_id)
        raise mailer.DeliveryFailure("synthetic-unavailable")

    first_attempt = clock[0]
    for attempt in range(1, 9):
        assert mailer.dispatch_one(engine, settings, unavailable)
        with Session(engine) as db:
            job = db.get(MailJob, ident)
            assert job.attempts == attempt and job.first_attempt_at == first_attempt
            if attempt < 8:
                delay = min(3600, 30 * 2**attempt)
                assert job.next_attempt_at - clock[0] == timedelta(seconds=delay)
                assert job.status == "pending"
                deadline = job.next_attempt_at
            else:
                assert job.status == "failed" and job.payload is None
        if attempt < 8:
            clock[0] = deadline - timedelta(microseconds=1)
            assert not mailer.dispatch_one(engine, settings, unavailable)
            clock[0] = deadline
    assert clock[0] - first_attempt == timedelta(seconds=7380)
    assert calls == [ident] * 8
    assert not mailer.dispatch_one(engine, settings, unavailable)


@pytest.mark.parametrize(
    "offset,expired",
    [(timedelta(microseconds=-1), False), (timedelta(0), False), (timedelta(microseconds=1), True)],
)
def test_creation_age_23h_boundary(committed_mail, monkeypatch, offset, expired):
    settings, engine, add = committed_mail
    instant = datetime.now(UTC)
    freeze(monkeypatch, instant)
    ident = add(instant - timedelta(hours=23) - offset)
    provider = AcceptedProvider()
    assert mailer.dispatch_one(engine, settings, provider.send)
    assert len(provider.calls) == (0 if expired else 1)
    with Session(engine) as db:
        job = db.get(MailJob, ident)
        assert job.status == ("failed" if expired else "sent")
        assert job.error_code == ("expired" if expired else None)
        assert job.payload is None


def test_accepted_commit_failure_does_not_resend_after_age_limit(committed_mail, monkeypatch):
    settings, engine, add = committed_mail
    instant = datetime.now(UTC)
    clock = freeze(monkeypatch, instant)
    ident = add(instant)
    provider = AcceptedProvider()

    def fail_commit(conn):
        conn.exec_driver_sql("SELECT 1 / 0")

    event.listen(engine, "commit", fail_commit)
    try:
        with pytest.raises(DBAPIError):
            mailer.dispatch_one(engine, settings, provider.send)
    finally:
        event.remove(engine, "commit", fail_commit)
    clock[0] = instant + timedelta(hours=23, microseconds=1)
    assert mailer.dispatch_one(engine, settings, provider.send)
    with Session(engine) as db:
        job = db.get(MailJob, ident)
        assert job.status == "failed" and job.error_code == "expired" and job.payload is None
    assert len(provider.calls) == len(provider.messages) == 1
