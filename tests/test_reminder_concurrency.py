"""Independent PostgreSQL transactions: reserve race, provider acceptance/commit loss, lock skip."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete
from sqlalchemy import event as sql_event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_mail_concurrency import AcceptedProvider

from app.config import Settings
from app.db import make_engine
from app.invitation_reminders import dispatch, job_id, reserve
from app.models import Event, MagicLink, MailJob
from app.privacy import email_lock


@pytest.fixture
def committed():
    s = Settings(database_url=os.environ["TEST_DATABASE_URL"], mail_backend="local")
    e = make_engine(s)
    assert e.url.host in ("localhost", "127.0.0.1") and e.url.database.endswith("_test")
    moment = datetime.now(UTC)
    slug = "reminder-" + uuid4().hex[:12]
    email = "reibyrei@gmail.com"
    with Session(e) as db, db.begin():
        night = Event(
            slug=slug,
            name="The Garden",
            city="NYC",
            state="announced",
            accepting_rsvps=True,
            starts_at=moment + timedelta(days=4),
            timezone="America/New_York",
        )
        db.add(night)
        db.flush()
        eid = night.id
        db.add(
            MagicLink(
                token_hash=uuid4().hex * 2,
                email=email,
                purpose="rsvp",
                event_id=eid,
                pending_name="Owner",
                pending_city="NYC",
                pending_consent=False,
                created_at=moment - timedelta(hours=25),
                expires_at=moment + timedelta(days=1),
            )
        )
    k = job_id(s, eid, email, "24h")
    try:
        yield s, e, slug, email, eid, k, moment
    finally:
        with Session(e) as db, db.begin():
            db.execute(
                delete(MailJob).where(MailJob.id.in_([k, job_id(s, eid, email, "event_day")]))
            )
            db.execute(delete(MagicLink).where(MagicLink.event_id == eid))
            db.execute(delete(Event).where(Event.id == eid))
        e.dispose()


def test_reservation_and_dispatch_races(committed):
    s, e, slug, email, _, k, t = committed
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: reserve(e, s, slug, email, at=t, apply=True), range(4)))
    assert sum(x["status"] == "reserved" for x in results) == 1
    calls = []

    def sender(_s, key, p):
        calls.append(key)
        return "accepted"

    with ThreadPoolExecutor(max_workers=4) as pool:
        statuses = list(pool.map(lambda _: dispatch(e, s, k, at=t, sender=sender), range(4)))
    assert statuses.count("sent") == 1 and calls == [k]


def test_accepted_then_database_commit_lost(committed):
    s, e, slug, email, _, k, t = committed
    reserve(e, s, slug, email, at=t, apply=True)
    provider = AcceptedProvider()

    def fail_commit(conn):
        conn.exec_driver_sql("SELECT 1/0")

    sql_event.listen(e, "commit", fail_commit)
    try:
        with pytest.raises(DBAPIError):
            dispatch(e, s, k, at=t, sender=provider.send)
    finally:
        sql_event.remove(e, "commit", fail_commit)
    with Session(e) as db:
        assert db.get(MailJob, k).status == "pending"
    assert dispatch(e, s, k, at=t + timedelta(minutes=1), sender=provider.send) == "sent"
    assert len(provider.calls) == 2 and len(provider.messages) == 1
    assert provider.calls[0] == provider.calls[1]


def test_email_lock_skip_prevents_cycle(committed):
    s, e, slug, email, _, _, t = committed
    held = threading.Event()
    release = threading.Event()

    def hold():
        with Session(e) as db, db.begin():
            email_lock(db, email)
            held.set()
            assert release.wait(5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(hold)
        assert held.wait(3)
        try:
            assert reserve(e, s, slug, email, at=t, apply=True)["reason"] == "busy"
        finally:
            release.set()
            task.result(timeout=3)


def test_busy_recipient_does_not_starve_next_owner(committed):
    from app.invitation_reminders import run

    s, e, slug, email, eid, _k, t = committed
    second = "ooappiahagyeman@gmail.com"
    with Session(e) as db, db.begin():
        db.add(
            MagicLink(
                token_hash=uuid4().hex * 2,
                email=second,
                purpose="rsvp",
                event_id=eid,
                pending_name="Other",
                pending_city="NYC",
                pending_consent=False,
                created_at=t - timedelta(hours=25),
                expires_at=t + timedelta(days=1),
            )
        )
    reserve(e, s, slug, email, at=t, apply=True)
    reserve(e, s, slug, second, at=t, apply=True)
    with Session(e) as db, db.begin():
        db.get(MailJob, job_id(s, eid, email, "24h")).created_at = t - timedelta(seconds=1)
    held = threading.Event()
    release = threading.Event()
    sent = []

    def hold():
        with Session(e) as db, db.begin():
            email_lock(db, email)
            held.set()
            assert release.wait(8)

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(hold)
            assert held.wait(3)
            try:
                result = run(
                    e,
                    s,
                    slug,
                    at=t,
                    apply=True,
                    limit=1,
                    sender=lambda _s, _k, p: sent.append(p["to"]) or "id",
                )
                assert result["busy"] == 1
                assert result["sent"] == 1 and sent == [[second]]
            finally:
                release.set()
                task.result(timeout=3)
    finally:
        with Session(e) as db, db.begin():
            db.execute(delete(MailJob).where(MailJob.id == job_id(s, eid, second, "24h")))
