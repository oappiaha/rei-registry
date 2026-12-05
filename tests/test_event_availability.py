"""Venue identity budgets and worker-owned claim transactions."""

import hashlib
import hmac
import threading

import pytest
from sqlalchemy import func, select, update
from test_identity import request_invite
from test_ownership import claim, proof

from app.identity import now
from app.models import ClaimProof, Ownership, Person, RateBucket, Vessel

pytest_plugins = ["test_identity", "test_ownership"]


def test_shared_ip_and_browser_budget(identity):
    client, conn, _, _, _ = identity
    for i in range(15):
        client.cookies.clear()
        assert request_invite(client, email=f"guest{i}@example.com").status_code == 200
    client.cookies.clear()
    for i in range(10):
        assert request_invite(client, email=f"browser{i}@example.com").status_code == 200
    assert request_invite(client, email="browser11@example.com").status_code == 429
    assert conn.scalar(select(func.max(RateBucket.count))) == 26


def test_email_budget_survives_new_browser(identity):
    client, _, _, _, _ = identity
    for expected in (200, 200, 200, 429):
        client.cookies.clear()
        assert request_invite(client, email="same@example.com").status_code == expected


def test_shared_ip_ceiling_hashed_and_forward_headers_ignored(identity):
    client, conn, settings, _, factory = identity
    key = hmac.new(
        settings.app_secret.get_secret_value().encode(), b"ip:testclient", hashlib.sha256
    ).hexdigest()
    with factory() as db, db.begin():
        db.add(RateBucket(key=key, window=int(now().timestamp()) // 3600, count=1199))
    assert request_invite(client, email="last@example.com").status_code == 200
    client.cookies.clear()
    client.headers["X-Forwarded-For"] = "198.51.100.10"
    assert request_invite(client, email="over@example.com").status_code == 429
    assert conn.scalar(select(RateBucket.count).where(RateBucket.key == key)) == 1201
    assert all(len(k) == 64 and int(k, 16) >= 0 for k in conn.scalars(select(RateBucket.key)))


def test_claim_worker_transaction_rolls_back(paid, monkeypatch):
    (client, conn, _, _), _, purchase = paid
    token = proof(client, purchase)
    import app.ownership

    original = app.ownership.confirm_claim
    threads = []

    def fail_after_write(*args):
        threads.append(threading.current_thread().name)
        original(*args)
        raise RuntimeError("synthetic transaction failure")

    monkeypatch.setattr(app.ownership, "confirm_claim", fail_after_write)
    with pytest.raises(RuntimeError, match="synthetic transaction failure"):
        claim(client, purchase, token)
    assert threads == ["AnyIO worker thread"]
    assert conn.scalar(select(func.count(Ownership.id))) == 0
    assert conn.scalar(select(Vessel.state)) == "sold"
    assert conn.scalar(select(ClaimProof.used_at)) is None
    monkeypatch.setattr(app.ownership, "confirm_claim", original)
    assert claim(client, purchase, token).status_code == 303


def test_unauthorized_claim_never_calls_provider(paid, monkeypatch):
    (client, conn, _, factory), _, purchase = paid
    token = proof(client, purchase)

    def unexpected(*args):
        pytest.fail("unauthorized claim reached provider")

    monkeypatch.setattr("app.ownership.fetch_order", unexpected)
    with factory() as db, db.begin():
        db.execute(update(Person).values(email_proven_at=None))
    assert claim(client, purchase, token).status_code == 403
    client.cookies.clear()
    assert claim(client, purchase, token).status_code == 401
    assert conn.scalar(select(func.count(Ownership.id))) == 0
    assert conn.scalar(select(ClaimProof.used_at)) is None
    assert conn.scalar(select(Vessel.state)) == "sold"
