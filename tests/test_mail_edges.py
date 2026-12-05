"""Transactional-mail ambiguity/exhaustion with no external delivery."""

from datetime import timedelta

import pytest
from sqlalchemy import select, update
from test_identity import identity, request_invite  # noqa: F401

from app.identity import now
from app.mailer import DeliveryFailure, dispatch_one
from app.models import MailJob


def make_due(factory):
    with factory() as db, db.begin():
        db.execute(update(MailJob).values(next_attempt_at=now() - timedelta(seconds=1)))


def test_accepted_then_timeout_retries_same_logical_message(identity):  # noqa: F811
    client, conn, settings, engine, factory = identity
    request_invite(client)
    accepted = {}
    attempts = []

    def sender(_settings, job_id, payload):
        attempts.append(job_id)
        if job_id not in accepted:
            accepted[job_id] = payload
            raise DeliveryFailure("transport")
        assert accepted[job_id] == payload
        return "mock-accepted-on-first-attempt"

    assert dispatch_one(engine, settings, sender)
    assert conn.scalar(select(MailJob.status)) == "pending"
    assert not dispatch_one(engine, settings, sender)
    make_due(factory)
    assert dispatch_one(engine, settings, sender)
    assert len(accepted) == 1 and len(attempts) == 2 and attempts[0] == attempts[1]
    assert conn.scalar(select(MailJob.status)) == "sent"
    assert conn.scalar(select(MailJob.payload)) is None
    assert not dispatch_one(engine, settings, sender)


@pytest.mark.parametrize("retryable,limit", [(True, 8), (False, 1)])
def test_mail_retry_exhaustion_and_permanent_refusal(identity, retryable, limit):  # noqa: F811
    client, conn, settings, engine, factory = identity
    request_invite(client)
    attempts = []

    def sender(_settings, job_id, _payload):
        attempts.append(job_id)
        raise DeliveryFailure("synthetic-refusal", retryable)

    for n in range(1, limit + 1):
        make_due(factory)
        assert dispatch_one(engine, settings, sender)
        assert conn.scalar(select(MailJob.attempts)) == n
        assert conn.scalar(select(MailJob.status)) == ("failed" if n == limit else "pending")
        if n < limit:
            assert conn.scalar(select(MailJob.next_attempt_at)) > now()
            assert not dispatch_one(engine, settings, sender)
    assert len(set(attempts)) == 1
    assert conn.scalar(select(MailJob.payload)) is None
    make_due(factory)
    assert not dispatch_one(engine, settings, sender)
