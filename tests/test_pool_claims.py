"""Paid card selection, explicit claim boundary, and real committed lock contention."""

import copy
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session
from test_checkout import ingest, process
from test_commerce import SECRET, SHOP
from test_connected import login_mail
from test_ownership import claim, proof
from test_pooled_payments import paid_order, paid_snapshot

from app.checkout import process_next
from app.config import Settings
from app.db import Base, make_engine
from app.identity import now
from app.models import (
    Colorway,
    MailJob,
    OnlineOrder,
    OnlineSlot,
    Ownership,
    PackingAudit,
    PackingCheck,
    Person,
    Purchase,
    PurchaseEffect,
    Vessel,
)
from app.pool_claims import assign_paid_card
from app.shopify_admin import AdminUnavailable
from scripts.seed import seed

pytest_plugins = ["test_checkout"]


@pytest.fixture
def pooled(checkout, monkeypatch):
    client, conn, settings, factory = checkout
    # Root owns config; the worker branch deliberately does not edit it.
    object.__setattr__(settings, "shopify_pooled_checkout", True)
    order = paid_order()
    snap = paid_snapshot(order)
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: copy.deepcopy(snap))
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    with factory() as db, db.begin():
        person = db.scalar(select(Person).where(Person.email == order["email"]))
        person.email_proven_at = now()
        person_id = person.id
        color = db.scalar(select(Colorway))
        db.add(
            Vessel(
                colorway_id=color.id,
                chip_id="bbbbbbbbbb",
                edition=8,
                season="sample",
                birthplace="test",
            )
        )
    return SimpleNamespace(
        checkout=checkout,
        client=client,
        conn=conn,
        settings=settings,
        factory=factory,
        person_id=person_id,
        snapshot=snap,
    )


def assign(ctx, chip="abcdef2345", person_id=None):
    with ctx.factory() as db, db.begin():
        purchase = assign_paid_card(
            db, ctx.settings, db.get(Person, person_id or ctx.person_id), chip
        )
        return purchase.id


def commerce_state(conn):
    return {
        "counts": {
            model.__tablename__: conn.scalar(select(func.count()).select_from(model))
            for model in [Purchase, PurchaseEffect, Ownership, PackingAudit, PackingCheck, MailJob]
        },
        "slots": list(
            conn.execute(select(OnlineSlot.id, OnlineSlot.status).order_by(OnlineSlot.id))
        ),
        "units": list(conn.execute(select(Vessel.id, Vessel.state).order_by(Vessel.id))),
    }


def test_assign_retry_then_existing_explicit_claim(pooled):
    ctx = pooled
    purchase = assign(ctx)
    assert assign(ctx) == purchase
    state = commerce_state(ctx.conn)
    assert state["counts"] == {
        "purchases": 1,
        "purchase_effects": 1,
        "ownerships": 0,
        "packing_audits": 1,
        "packing_checks": 1,
        "mail_jobs": 1,
    }
    login_mail(ctx.client, ctx.conn, ctx.settings)
    token = proof(ctx.client, purchase)
    assert claim(ctx.client, purchase, token).status_code == 303
    assert assign(ctx) == purchase  # Claimed own card also returns the original Purchase.
    assert ctx.conn.scalar(select(func.count()).select_from(Ownership)) == 1
    assert ctx.conn.scalar(select(func.count()).select_from(MailJob)) == 1
    second = assign(ctx, "bbbbbbbbbb")
    assert second != purchase
    assert ctx.conn.scalar(select(func.count()).select_from(Purchase)) == 2


def test_assignment_and_prepare_share_one_transaction(pooled):
    from app.ownership import confirm_claim, prepare_claim

    ctx = pooled
    with ctx.factory() as db, db.begin():
        person = db.get(Person, ctx.person_id)
        purchase = assign_paid_card(db, ctx.settings, person, "abcdef2345")
        raw = prepare_claim(db, person, purchase.id)
        purchase_id = purchase.id
        assert db.scalar(select(func.count()).select_from(Ownership)) == 0
    with ctx.factory() as db, db.begin():
        assert confirm_claim(db, ctx.settings, db.get(Person, ctx.person_id), purchase_id, raw) == (
            "abcdef2345",
            "claimed",
        )
    assert ctx.conn.scalar(select(func.count()).select_from(MailJob)) == 1


@pytest.mark.parametrize(
    "kind,status",
    [
        ("unverified", 409),
        ("erased", 404),
        ("disabled", 404),
        ("unknown", 404),
        ("wrong_variant", 409),
        ("wrong_price", 409),
        ("excluded", 409),
        ("claimed", 409),
        ("sold", 409),
        ("refund", 409),
        ("edited", 409),
        ("other_buyer", 409),
        ("unavailable", 503),
        ("rate", 429),
    ],
)
def test_denials_leave_commerce_unchanged(pooled, monkeypatch, kind, status):
    ctx = pooled
    chip = "abcdef2345"
    person_id = ctx.person_id
    with ctx.factory() as db, db.begin():
        person = db.get(Person, person_id)
        unit = db.scalar(select(Vessel).where(Vessel.chip_id == chip))
        color = db.get(Colorway, unit.colorway_id)
        if kind == "unverified":
            person.email_proven_at = None
        elif kind == "erased":
            person.erased_at = now()
        elif kind == "disabled":
            object.__setattr__(ctx.settings, "shopify_pooled_checkout", False)
        elif kind == "unknown":
            chip = "cccccccccc"
        elif kind == "wrong_variant":
            color.shopify_variant_id = 777
        elif kind == "wrong_price":
            color.price_cents = 12000
        elif kind == "excluded":
            unit.sale_eligible = False
            unit.sale_exclusion_reason = "synthetic exclusion"
        elif kind in {"claimed", "sold"}:
            unit.state = kind
        elif kind == "refund":
            ctx.snapshot["refunds"] = [{"id": "refund"}]
        elif kind == "edited":
            ctx.snapshot["edited"] = True
        elif kind == "other_buyer":
            other = Person(
                email="other@example.com",
                name="Other",
                city="",
                source="test",
                email_proven_at=now(),
            )
            db.add(other)
            db.flush()
            person_id = other.id
        elif kind == "unavailable":

            def unavailable(*args):
                raise AdminUnavailable("admin_unavailable")

            monkeypatch.setattr("app.packing.fetch_order", unavailable)
        elif kind == "rate":
            from app.ownership import claim_rate

            for _ in range(30):
                claim_rate(db, person)
    before = commerce_state(ctx.conn)
    # Catch inside the outer transaction to prove even a caller that commits a refusal
    # cannot persist PackingCheck/hold or any partial assignment from the savepoint.
    with ctx.factory() as db, db.begin():
        with pytest.raises(HTTPException) as error:
            assign_paid_card(db, ctx.settings, db.get(Person, person_id), chip)
        assert error.value.status_code == status
    assert commerce_state(ctx.conn) == before


def test_transient_failure_then_retry_same_slot(pooled, monkeypatch):
    ctx = pooled

    def unavailable(*args):
        raise AdminUnavailable("admin_http_or_version")

    monkeypatch.setattr("app.packing.fetch_order", unavailable)
    with pytest.raises(HTTPException) as error:
        assign(ctx)
    assert error.value.status_code == 503
    assert ctx.conn.scalar(select(func.count()).select_from(PackingCheck)) == 0
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: ctx.snapshot)
    assert assign(ctx)
    assert ctx.conn.scalar(select(func.count()).select_from(MailJob)) == 1


def test_older_refunded_order_does_not_hide_new_paid_slot(pooled, monkeypatch):
    ctx = pooled
    order = paid_order(order_id=10413, quantity=1, discount="12.50")
    snap = paid_snapshot(order)
    monkeypatch.setattr(
        "app.packing.fetch_order",
        lambda settings, order_id: ctx.snapshot if order_id == 10412 else snap,
    )
    ingest(ctx.client, order)
    assert process(ctx.checkout)["status"] == "processed"
    ctx.snapshot["refunds"] = [{"id": "old-refund"}]
    purchase_id = assign(ctx)
    with ctx.factory() as db:
        purchase = db.get(Purchase, purchase_id)
        assert purchase.order_id == 10413
        old_statuses = db.scalars(
            select(OnlineSlot.status).join(OnlineOrder).where(OnlineOrder.order_id == 10412)
        ).all()
        assert old_statuses == ["awaiting_packing", "awaiting_packing"]
        assert db.scalar(select(func.count()).select_from(PackingCheck)) == 1
    assert ctx.conn.scalar(select(func.count()).select_from(MailJob)) == 2


def test_another_buyer_cannot_overwrite_existing_assignment(pooled):
    ctx = pooled
    first = assign(ctx)
    with ctx.factory() as db, db.begin():
        other = Person(
            email="other@example.com", name="Other", city="", source="test", email_proven_at=now()
        )
        db.add(other)
        db.flush()
        other_id = other.id
    before = commerce_state(ctx.conn)
    with pytest.raises(HTTPException):
        assign(ctx, person_id=other_id)
    assert commerce_state(ctx.conn) == before
    assert assign(ctx) == first


def test_card_failure_after_provider_check_rolls_back_audit(pooled, monkeypatch):
    # A competing staff assignment/exclusion can happen between the initial read
    # and pack_batch's locked read. Exercise that second guard, not only prechecks.
    from app.packing import pack_batch

    ctx = pooled
    before = commerce_state(ctx.conn)

    def excluded(db, settings, *args, **kwargs):
        db.execute(
            update(Vessel).values(sale_eligible=False, sale_exclusion_reason="synthetic exclusion")
        )
        return pack_batch(db, settings, *args, **kwargs)

    monkeypatch.setattr("app.pool_claims.pack_batch", excluded)
    with ctx.factory() as db, db.begin(), pytest.raises(HTTPException):
        assign_paid_card(db, ctx.settings, db.get(Person, ctx.person_id), "abcdef2345")
    assert commerce_state(ctx.conn) == before


def test_legacy_own_purchase_is_preserved(checkout, monkeypatch):
    from test_checkout import intent

    client, conn, settings, factory = checkout
    order = intent(client)
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    original = conn.scalar(select(Purchase.id))
    object.__setattr__(settings, "shopify_pooled_checkout", True)
    with factory() as db, db.begin():
        person = db.scalar(select(Person))
        person.email_proven_at = now()
        assert assign_paid_card(db, settings, person, "abcdef2345").id == original
    assert conn.scalar(select(func.count()).select_from(MailJob)) == 1


@pytest.fixture
def committed_pool():
    settings = Settings(
        _env_file=None,
        database_url=os.environ["TEST_DATABASE_URL"],
        app_env="test",
        mail_backend="local",
        shopify_shop_domain=SHOP,
        shopify_webhook_secret=SECRET,
        shopify_checkout_enabled=True,
        marketing_enabled=False,
    )
    object.__setattr__(settings, "shopify_pooled_checkout", True)
    engine = make_engine(settings)
    assert engine.url.host in {"127.0.0.1", "localhost"}
    assert engine.url.database.startswith("rei_pooled_")
    with engine.connect() as conn:
        assert all(
            conn.scalar(select(func.count()).select_from(table)) == 0
            for table in Base.metadata.sorted_tables
            if table.name != "editorial_channels"
        )
    try:
        with Session(engine) as db, db.begin():
            unit = seed(db)
            color = db.get(Colorway, unit.colorway_id)
            color.shopify_variant_id, color.price_cents = 9001, 12500
            db.add(
                Vessel(
                    colorway_id=color.id,
                    chip_id="bbbbbbbbbb",
                    edition=8,
                    season="sample",
                    birthplace="test",
                )
            )
        yield SimpleNamespace(settings=settings, engine=engine)
    finally:
        with Session(engine) as db, db.begin():
            for table in reversed(Base.metadata.sorted_tables):
                if table.name != "editorial_channels":
                    db.execute(delete(table))
        engine.dispose()


@pytest.mark.parametrize("scenario", ["same_card", "same_slot", "other_buyer"])
def test_real_concurrent_assignments(committed_pool, monkeypatch, scenario):
    from fastapi.testclient import TestClient

    from app.main import create_app

    ctx = committed_pool
    orders = [paid_order(quantity=1, discount="12.50")]
    if scenario == "other_buyer":
        orders.append(
            paid_order(quantity=1, discount="12.50", order_id=10413, email="other@example.com")
        )
    snaps = {order["id"]: paid_snapshot(order) for order in orders}
    monkeypatch.setattr("app.packing.fetch_order", lambda settings, order: snaps[order])
    with TestClient(create_app(ctx.settings)) as client:
        for order in orders:
            ingest(client, order)
            with Session(ctx.engine) as db, db.begin():
                assert process_next(db, ctx.settings)["status"] == "processed"
    with Session(ctx.engine) as db, db.begin():
        db.execute(update(Person).values(email_proven_at=now()))
        people = db.scalars(select(Person).order_by(Person.email)).all()
        ids = [people[0].id, people[-1].id]
    barrier = threading.Barrier(2)
    entered, release = threading.Event(), threading.Event()

    def slow_fetch(settings, order):
        entered.set()
        assert release.wait(10)
        return snaps[order]

    monkeypatch.setattr("app.packing.fetch_order", slow_fetch)

    def run(index):
        chip = "bbbbbbbbbb" if scenario == "same_slot" and index else "abcdef2345"
        with Session(ctx.engine) as db:
            try:
                with db.begin():
                    person = db.get(Person, ids[index])
                    barrier.wait(10)
                    purchase = assign_paid_card(db, ctx.settings, person, chip)
                    result = str(purchase.id)
                return result
            except HTTPException as exc:
                return exc.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run, index) for index in range(2)]
        try:
            assert entered.wait(10)
        finally:
            release.set()
        results = [f.result(timeout=15) for f in futures]
    with ctx.engine.connect() as conn:
        state = commerce_state(conn)
        assert state["counts"]["purchases"] == state["counts"]["packing_audits"] == 1
        assert state["counts"]["ownerships"] == 0
        assert state["counts"]["mail_jobs"] == len(orders)
    if scenario == "same_card":
        assert results[0] == results[1] and isinstance(results[0], str)
    else:
        assert sum(isinstance(r, str) for r in results) == 1 and 409 in results
