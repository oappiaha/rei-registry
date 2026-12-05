"""Real committed database races; only the external order snapshot is substituted.

Each worker owns its Session/transaction. No savepoint-shared fixture or lock mocks.
"""

import base64
import copy
import json
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_commerce import SECRET, SHOP, headers, payload
from test_connected import snapshot

from app import models as m
from app import ownership
from app.checkout import create_intent, digest, process_next
from app.commerce import WEBHOOK_PATH
from app.config import Settings
from app.db import Base, make_engine
from app.main import create_app
from app.packing import pack_batch
from scripts.seed import seed


@pytest.fixture
def committed_commerce():
    settings = Settings(
        database_url=os.environ["TEST_DATABASE_URL"],
        app_env="test",
        mail_backend="local",
        shopify_shop_domain=SHOP,
        shopify_webhook_secret=SECRET,
        shopify_checkout_enabled=True,
        shopify_payment_mode="test",
        marketing_enabled=False,
    )
    engine = make_engine(settings)
    assert engine.url.host in {"127.0.0.1", "localhost"} and engine.url.database.endswith("_test")
    with engine.connect() as conn:
        assert conn.scalar(text("select version_num from alembic_version")) == "0017"
        # This fixture commits data. Refuse a nonempty database rather than deleting prior data.
        assert all(
            conn.scalar(select(func.count()).select_from(table)) == 0
            for table in Base.metadata.sorted_tables
            if table.name != "editorial_channels"
        )
    try:
        with Session(engine) as db, db.begin():
            seed(db)
            color = db.scalar(select(m.Colorway))
            color.shopify_variant_id, color.price_cents = 9001, 12500
            db.add(
                m.Vessel(
                    colorway_id=color.id,
                    chip_id="bbbbbbbbbb",
                    edition=8,
                    season="Sample season",
                    birthplace="Test",
                )
            )
        yield SimpleNamespace(settings=settings, engine=engine)
    finally:
        # Exclusive empty-at-start local DB lease; fixtures only, no workers remain at teardown.
        with Session(engine) as db, db.begin():
            for table in reversed(Base.metadata.sorted_tables):
                if table.name != "editorial_channels":
                    db.execute(delete(table))
        engine.dispose()


def intake(ctx, order, delivery=None):
    raw = json.dumps(order).encode()
    with TestClient(create_app(ctx.settings)) as client:
        response = client.post(WEBHOOK_PATH, content=raw, headers=headers(raw, delivery))
        return response.status_code


def one_order(ctx):
    with Session(ctx.engine) as db, db.begin():
        url = create_intent(db, ctx.settings, None, "abcdef2345")["checkout_url"]
    encoded = parse_qs(urlsplit(url).query)["properties"][0]
    props = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    order = payload()
    order["line_items"][0].update(
        price="125.00",
        total_discount="0.00",
        discount_allocations=[],
        properties=[{"name": k, "value": v} for k, v in props.items()],
    )
    return order


def consume(ctx):
    with Session(ctx.engine) as db, db.begin():
        return process_next(db, ctx.settings)


def counts(ctx):
    with Session(ctx.engine) as db:
        return {
            model.__tablename__: db.scalar(select(func.count()).select_from(model))
            for model in [
                m.ShopifyReceipt,
                m.Purchase,
                m.PurchaseEffect,
                m.Ownership,
                m.MailJob,
                m.MarketingConsent,
            ]
        }


def test_concurrent_identical_paid_delivery_commits_one_receipt(committed_commerce):
    ctx = committed_commerce
    order = one_order(ctx)
    delivery = str(uuid4())
    barrier = threading.Barrier(2)

    def send():
        barrier.wait(timeout=3)
        return intake(ctx, order, delivery)

    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(send) for _ in range(2)]
        assert [t.result(timeout=8) for t in tasks] == [200, 200]
    assert counts(ctx)["shopify_receipts"] == 1
    assert consume(ctx)["status"] == "processed"
    assert consume(ctx) is None
    observed = counts(ctx)
    assert observed["purchases"] == observed["purchase_effects"] == observed["mail_jobs"] == 1
    assert observed["ownerships"] == observed["marketing_consents"] == 0
    changed = copy.deepcopy(order)
    changed["id"] += 1
    assert intake(ctx, changed, delivery) == 409
    assert counts(ctx) == observed


@pytest.mark.parametrize("competing_order", [False, True])
def test_duplicate_business_receipts_independent_processors(committed_commerce, competing_order):
    ctx = committed_commerce
    order = one_order(ctx)
    other = copy.deepcopy(order) if competing_order else order
    if competing_order:
        # Legacy pre-guard intents must retain receipt concurrency protection.
        raw = secrets.token_urlsafe(32)
        other["line_items"][0]["properties"][1]["value"] = raw
        with Session(ctx.engine) as db, db.begin():
            existing = db.scalar(select(m.CheckoutIntent))
            db.add(
                m.CheckoutIntent(
                    **{
                        name: getattr(existing, name)
                        for name in (
                            "person_id",
                            "buyer_hash",
                            "vessel_id",
                            "shop",
                            "variant_id",
                            "currency",
                            "price_cents",
                            "created_at",
                            "expires_at",
                        )
                    },
                    token_hash=digest(raw),
                )
            )
        other["id"] += 1
    assert intake(ctx, order) == intake(ctx, other) == 200
    held, release = threading.Event(), threading.Event()
    first_pid = []

    def gate(conn, cursor, statement, parameters, context, executemany):
        if (
            threading.current_thread().name.endswith("_0")
            and (
                ("FROM vessels" in statement and "FOR UPDATE" in statement)
                if competing_order
                else "pg_advisory_xact_lock" in statement
            )
            and not held.is_set()
        ):
            first_pid.append(conn.connection.driver_connection.info.backend_pid)
            held.set()
            assert release.wait(5)

    event.listen(ctx.engine, "after_cursor_execute", gate)
    try:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="paid-race") as pool:
            first = pool.submit(consume, ctx)
            try:
                assert held.wait(3)
                second = pool.submit(consume, ctx)
                # Second claims the other receipt and must wait on the real order lock.
                deadline = time.monotonic() + 2
                blocked = False
                while time.monotonic() < deadline:
                    with ctx.engine.connect() as conn:
                        blocked = bool(
                            conn.scalar(
                                text(
                                    "select count(*) from pg_stat_activity where datname=current_database() and wait_event_type='Lock' and :pid=any(pg_blocking_pids(pid))"
                                ),
                                {"pid": first_pid[0]},
                            )
                        )
                    if blocked:
                        break
                    time.sleep(0.01)
                assert blocked
            finally:
                release.set()
            results = [first.result(timeout=5), second.result(timeout=5)]
    finally:
        event.remove(ctx.engine, "after_cursor_execute", gate)
    assert sorted(r["status"] for r in results) == (
        ["processed", "review"] if competing_order else ["duplicate", "processed"]
    )
    if competing_order:
        assert any(r["reason"] == "unit_already_sold" for r in results)
    observed = counts(ctx)
    assert observed["purchases"] == observed["purchase_effects"] == observed["mail_jobs"] == 1
    assert observed["ownerships"] == observed["marketing_consents"] == 0
    with Session(ctx.engine) as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(m.CheckoutIntent)
                .where(m.CheckoutIntent.status == "consumed")
            )
            == 1
        )
        assert db.scalar(select(m.Vessel.state).where(m.Vessel.chip_id == "abcdef2345")) == "sold"
    assert consume(ctx) is None


def packed_order(ctx, monkeypatch):
    order = payload()
    order["line_items"][0].update(
        price="125.00", total_discount="0.00", discount_allocations=[], properties=[], quantity=2
    )
    assert intake(ctx, order) == 200
    assert consume(ctx)["status"] == "processed"
    current = snapshot(order)
    monkeypatch.setattr("app.packing.fetch_order", lambda *args: copy.deepcopy(current))
    with Session(ctx.engine) as db, db.begin():
        person = db.scalar(select(m.Person))
        person.email_proven_at = datetime.now(UTC)
        person_id = person.id
        order_id = db.scalar(select(m.OnlineOrder.id))
        slots = db.scalars(select(m.OnlineSlot).order_by(m.OnlineSlot.slot_index)).all()
        result = pack_batch(
            db,
            ctx.settings,
            [(slots[0].id, "abcdef2345"), (slots[1].id, "bbbbbbbbbb")],
            "test",
            "concurrency-fixture",
        )
        assert result["status"] == "packed"
    with Session(ctx.engine) as db:
        purchases = db.scalars(
            select(m.Purchase.id).join(m.OnlineSlot).order_by(m.OnlineSlot.slot_index)
        ).all()
    return person_id, order_id, purchases


def test_individual_vs_bulk_confirmation_lock_order(committed_commerce, monkeypatch):
    ctx = committed_commerce
    person_id, order_id, purchases = packed_order(ctx, monkeypatch)
    # Two legitimate browser preparations: later bulk preparation rotates the individual
    # proof. The stale individual confirmation must fail safely, not deadlock with bulk.
    with Session(ctx.engine) as db, db.begin():
        individual = ownership.prepare_claim(db, db.get(m.Person, person_id), purchases[0])
    with Session(ctx.engine) as db, db.begin():
        bulk, _ = ownership.prepare_bulk_claim(db, db.get(m.Person, person_id), order_id)
    before = counts(ctx)
    first_lock_held, release = threading.Event(), threading.Event()
    first_pid = []

    def gate(conn, cursor, statement, parameters, context, executemany):
        # Gate the first real contended lock, not a mocked application helper. After a
        # common-lock-order fix this still works: bulk waits for that same first lock.
        lock_statement = (
            "FOR UPDATE" in statement
            or "pg_advisory_xact_lock" in statement
            or statement.startswith("INSERT INTO rate_buckets")
        )
        if (
            conn.info.get("race_role") == "individual"
            and lock_statement
            and not first_lock_held.is_set()
        ):
            first_pid.append(conn.connection.driver_connection.info.backend_pid)
            first_lock_held.set()
            assert release.wait(5)

    def claim(role):
        try:
            with ctx.engine.connect() as conn:
                conn.info["race_role"] = role
                try:
                    with Session(bind=conn) as db, db.begin():
                        person = db.get(m.Person, person_id)
                        if role == "individual":
                            return ownership.confirm_claim(
                                db, ctx.settings, person, purchases[0], individual
                            )
                        return ownership.confirm_bulk_claim(
                            db, ctx.settings, person, order_id, bulk
                        )[0]
                finally:
                    conn.info.pop("race_role", None)
        except HTTPException as exc:
            return {"http": exc.status_code}
        except DBAPIError as exc:
            return {"sqlstate": getattr(exc.orig, "sqlstate", None)}

    event.listen(ctx.engine, "after_cursor_execute", gate)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(claim, "individual")
            try:
                assert first_lock_held.wait(3)
                second = pool.submit(claim, "bulk")
                deadline = time.monotonic() + 2
                blocked = False
                while time.monotonic() < deadline:
                    with ctx.engine.connect() as conn:
                        blocked = bool(
                            conn.scalar(
                                text(
                                    "select count(*) from pg_stat_activity where datname=current_database() and wait_event_type='Lock' and :pid=any(pg_blocking_pids(pid))"
                                ),
                                {"pid": first_pid[0]},
                            )
                        )
                    if blocked:
                        break
                    time.sleep(0.01)
                assert blocked, "second worker never reached the contended real lock"
            finally:
                release.set()
            results = [first.result(timeout=7), second.result(timeout=7)]
    finally:
        event.remove(ctx.engine, "after_cursor_execute", gate)
    with Session(ctx.engine) as db:
        owned = db.scalars(select(m.Ownership)).all()
        assert len({o.vessel_id for o in owned}) == len(owned)
        assert all(o.person_id == person_id for o in owned)
        assert all(db.get(m.Vessel, o.vessel_id).state == "claimed" for o in owned)
        readback = {
            "ownerships": len(owned),
            "unique_units": len({o.vessel_id for o in owned}),
            "claim_proofs_used": db.scalar(
                select(func.count())
                .select_from(m.ClaimProof)
                .where(m.ClaimProof.used_at.is_not(None))
            ),
        }
    print("CLAIM_RACE " + json.dumps({"results": results, "readback": readback}, sort_keys=True))
    assert not any(isinstance(r, dict) and "sqlstate" in r for r in results), results
    assert results[0] == {"http": 409}
    assert readback["ownerships"] == readback["unique_units"] == 2
    assert counts(ctx) == {**before, "ownerships": 2}
