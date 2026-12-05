"""Committed PostgreSQL connections: confirmation lock ordering and HTTP progress."""

import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session
from test_identity import csrf

from app.config import Settings
from app.identity import digest, now
from app.main import create_app
from app.models import RSVP, Base, Event, LoginSession, MagicLink, Person
from app.privacy import email_lock
from scripts.seed import seed


@pytest.fixture
def committed(tmp_path):
    settings = Settings(
        database_url=os.environ["TEST_DATABASE_URL"],
        app_env="test",
        mail_backend="local",
        local_mail_dir=str(tmp_path / "mail"),
        shopify_checkout_enabled=False,
        marketing_enabled=False,
    )
    app = create_app(settings)
    engine = app.state.engine
    assert engine.url.host in {"localhost", "127.0.0.1"}
    assert engine.url.database.endswith("_test")

    def clear():
        with engine.begin() as conn:
            assert conn.scalar(text("select version_num from alembic_version")) == "0017"
            names = ", ".join(
                table.name
                for table in Base.metadata.sorted_tables
                if table.name != "editorial_channels"
            )
            conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))

    clear()
    with Session(engine) as db, db.begin():
        seed(db)
        db.execute(update(Event).values(starts_at=now() + timedelta(days=2)))
    with TestClient(app) as client:
        yield client, engine
    clear()
    engine.dispose()


def invitation(engine):
    raw = secrets.token_urlsafe(32)
    email = "concurrency@example.com"
    with Session(engine) as db, db.begin():
        event = db.scalar(select(Event).where(Event.slug == "sample-night-01"))
        db.add(
            MagicLink(
                token_hash=digest(raw),
                email=email,
                purpose="rsvp",
                event_id=event.id,
                pending_name="Synthetic",
                pending_city="Test",
                pending_consent=False,
                expires_at=now() + timedelta(days=1),
            )
        )
    return raw, email


def wait_for_lock(engine):
    end = time.monotonic() + 3
    while time.monotonic() < end:
        with engine.connect() as conn:
            if conn.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                    "AND wait_event_type='Lock'"
                )
            ):
                return
        time.sleep(0.02)
    pytest.fail("confirmation did not wait on the independent transaction")


def count(engine, model):
    with Session(engine) as db:
        return db.scalar(select(func.count()).select_from(model))


def test_closure_lock_wins_before_confirmation(committed):
    client, engine = committed
    raw, _ = invitation(engine)
    data = {"csrf": csrf(client, "/session"), "token": raw}
    with Session(engine) as blocker, ThreadPoolExecutor() as pool:
        event = blocker.scalar(select(Event).with_for_update())
        event.accepting_rsvps = False
        blocker.flush()
        future = pool.submit(client.post, "/session", data=data, follow_redirects=False)
        try:
            wait_for_lock(engine)
            assert not future.done()
        finally:
            blocker.commit()
        assert future.result(timeout=4).status_code == 409
    assert count(engine, RSVP) == count(engine, Person) == count(engine, LoginSession) == 0
    with Session(engine) as db:
        assert db.scalar(select(MagicLink.used_at)) is None
    assert client.get("/garden/sample-night-01", follow_redirects=False).status_code == 303


def test_email_lock_wait_does_not_block_unrelated_http(committed):
    client, engine = committed
    raw, email = invitation(engine)
    data = {"csrf": csrf(client, "/session"), "token": raw}
    # A separate transaction owns/releases its own Session in its own thread.
    held, release = threading.Event(), threading.Event()

    def hold():
        with Session(engine) as db, db.begin():
            email_lock(db, email)
            held.set()
            assert release.wait(5)

    with ThreadPoolExecutor() as pool:
        holder = pool.submit(hold)
        assert held.wait(3)
        future = pool.submit(client.post, "/session", data=data, follow_redirects=False)
        timer = None
        try:
            wait_for_lock(engine)
            timer = threading.Timer(2, release.set)
            timer.start()
            start = time.monotonic()
            response = client.get("/atlas")
            elapsed = time.monotonic() - start
            assert response.status_code == 200
            assert elapsed < 0.75, f"unrelated HTTP blocked for {elapsed:.3f}s"
        finally:
            release.set()
            if timer:
                timer.cancel()
            holder.result(timeout=4)
            result = future.result(timeout=4)
        assert result.status_code == 303
    assert count(engine, RSVP) == count(engine, Person) == count(engine, LoginSession) == 1
    assert client.post("/session", data={"token": raw}).status_code == 403
    assert client.post("/session", data=data, follow_redirects=False).status_code == 400


def test_confirmation_lock_wins_before_closure(committed, monkeypatch):
    from app import marketing

    client, engine = committed
    raw, _ = invitation(engine)
    data = {"csrf": csrf(client, "/session"), "token": raw}
    held, release = threading.Event(), threading.Event()
    original = marketing.prove

    def paused(*args, **kwargs):
        held.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(marketing, "prove", paused)

    def close():
        with Session(engine) as db, db.begin():
            event = db.scalar(select(Event).with_for_update())
            event.accepting_rsvps = False

    with ThreadPoolExecutor() as pool:
        confirming = pool.submit(client.post, "/session", data=data, follow_redirects=False)
        assert held.wait(3)
        closing = pool.submit(close)
        try:
            wait_for_lock(engine)
            assert not closing.done()
        finally:
            release.set()
        assert confirming.result(timeout=4).status_code == 303
        closing.result(timeout=4)
    assert count(engine, RSVP) == count(engine, Person) == count(engine, LoginSession) == 1
    with Session(engine) as db:
        assert db.scalar(select(Event.accepting_rsvps)) is False


@pytest.mark.parametrize(
    "path,lock_kind,closed",
    [
        ("/invite", "event", False),
        ("/invite", "email", False),
        ("/join", "email", False),
        ("/login", "email", False),
        ("/invite", "event", True),
    ],
)
def test_entry_lock_wait_keeps_http_responsive(committed, path, lock_kind, closed):
    from app.models import MailJob

    client, engine = committed
    email = "entry@example.com"
    if path == "/login":
        with Session(engine) as db, db.begin():
            db.add(Person(email=email, name="Existing", city="Test", source="test"))
    data = {
        "csrf": csrf(client, path),
        "email": email,
        "name": "Synthetic",
        "city": "Test",
        "room_emails": "no",
    }
    held, release = threading.Event(), threading.Event()

    def hold():
        with Session(engine) as db, db.begin():
            if lock_kind == "event":
                event = db.scalar(select(Event).with_for_update())
                if closed:
                    event.accepting_rsvps = False
                    db.flush()
            else:
                email_lock(db, email)
            held.set()
            assert release.wait(5)

    with ThreadPoolExecutor() as pool:
        holder = pool.submit(hold)
        assert held.wait(3)
        posting = pool.submit(client.post, path, data=data)
        timer = None
        try:
            wait_for_lock(engine)
            timer = threading.Timer(2, release.set)
            timer.start()
            start = time.monotonic()
            response = client.get("/atlas")
            elapsed = time.monotonic() - start
            assert response.status_code == 200
            assert elapsed < 0.75, f"{path} blocked HTTP for {elapsed:.3f}s"
        finally:
            release.set()
            if timer:
                timer.cancel()
            holder.result(timeout=4)
            result = posting.result(timeout=4)
    assert result.status_code == (409 if closed else 200)
    if not closed:
        assert "check your inbox" in result.text
    assert count(engine, MagicLink) == count(engine, MailJob) == (0 if closed else 1)
    assert count(engine, Person) == (1 if path == "/login" else 0)
    assert count(engine, RSVP) == count(engine, LoginSession) == 0
    assert client.post(path, data={"email": email}).status_code == 403
    assert (
        client.post(path, data=data, headers={"Origin": "https://wrong.example"}).status_code == 403
    )
    if not closed:
        # The threaded boundary must not bypass durable quotas or issue extra jobs.
        assert client.post(path, data=data).status_code == 200
        assert client.post(path, data=data).status_code == 200
        assert client.post(path, data=data).status_code == 429
        assert count(engine, MagicLink) == count(engine, MailJob) == 3
    assert client.get("/garden/sample-night-01", follow_redirects=False).status_code == 303
