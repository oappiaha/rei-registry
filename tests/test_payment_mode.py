"""One explicit payment mode (SHOPIFY_PAYMENT_MODE, test by default, live by opt-in) governs every
payment gate: configuration, intent issuance, signed intake, queued processing, packing, the fresh
Admin check, individual and bulk claims, and readiness. A deployment never accepts both modes, a
missing or non-boolean `test` flag fails closed, and a mode switch holds older orders for review
instead of reinterpreting them. Synthetic fixtures only: no provider calls and no money."""

import copy
import json
import os
from datetime import timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, update
from test_buyer_access import counts, link_token, mails
from test_checkout import ingest, intent, process
from test_commerce import headers
from test_connected import guest, login_mail, online, snapshot
from test_identity import csrf
from test_multi_rei import (
    CHIPS,
    batch,
    by_status,
    confirm_claim_all,
    order_uuid,
    sign_in,
    start_claim_all,
)
from test_ownership import order_snapshot

from app.checkout import buyer_hash, digest
from app.commerce import WEBHOOK_PATH
from app.config import Settings
from app.identity import now
from app.models import (
    ClaimProof,
    OnlineSlot,
    Ownership,
    PackingCheck,
    Purchase,
    Reconciliation,
    ShopifyReceipt,
    Vessel,
)
from app.packing import pack, validate_online
from app.shopify_admin import validate_order
from app.worker import ConfigurationRejected, validate_selection

pytest_plugins = ["test_multi_rei"]

MODES = ("test", "live")
CROSS = {"test": "live_order_requires_reconciliation", "live": "test_order_in_live_mode"}


def flagged(snap, test):
    """The same synthetic Admin order, as a test or a live (test: false) order."""
    snap = copy.deepcopy(snap)
    snap["test"] = test
    for transaction in snap["transactions"]:
        transaction["test"] = test
    return snap


# --- Configuration matrix -------------------------------------------------------------------


def make_settings(monkeypatch, **overrides):
    monkeypatch.delenv("SHOPIFY_PAYMENT_MODE", raising=False)
    values = {
        "database_url": os.environ["TEST_DATABASE_URL"],
        "app_env": "test",
        "shopify_shop_domain": "rei-fixture.myshopify.com",
        "shopify_webhook_secret": "synthetic-local-signing-secret-only",
        "shopify_checkout_enabled": False,
        "shopify_admin_token": None,
        "shopify_client_id": None,
        "shopify_client_secret": None,
    }
    if overrides.get("app_env") == "production":
        values.update(
            mail_backend="resend",
            resend_api_key="synthetic-key",
            base_url="https://registry.example",
            chip_url_base="https://chip.example",
        )
    values.update(overrides)
    return Settings(**values)


ADMIN = {"shopify_admin_token": "synthetic-placeholder"}
CLIENT = {"shopify_client_id": "synthetic-id", "shopify_client_secret": "synthetic-secret"}


@pytest.mark.parametrize(
    "overrides,mode",
    [
        ({}, "test"),
        ({"shopify_checkout_enabled": True}, "test"),
        ({"shopify_checkout_enabled": True, "shopify_payment_mode": "test"}, "test"),
        ({"shopify_checkout_enabled": True, "shopify_payment_mode": "live", **ADMIN}, "live"),
        ({"shopify_checkout_enabled": True, "shopify_payment_mode": "live", **CLIENT}, "live"),
        ({"app_env": "development", "shopify_checkout_enabled": True}, "test"),
        # APP_ENV=production alone never selects live: checkout off, mode stays test.
        ({"app_env": "production"}, "test"),
        ({"app_env": "production", **ADMIN}, "test"),
        (
            {
                "app_env": "production",
                "shopify_checkout_enabled": True,
                "shopify_payment_mode": "live",
                **ADMIN,
            },
            "live",
        ),
    ],
)
def test_configuration_matrix_accepts_one_explicit_mode(monkeypatch, overrides, mode):
    settings = make_settings(monkeypatch, **overrides)
    assert settings.shopify_payment_mode == mode
    assert settings.accepted_order_test_flag is (mode == "test")


@pytest.mark.parametrize(
    "overrides,message",
    [
        ({"shopify_payment_mode": "live", **ADMIN}, "requires SHOPIFY_CHECKOUT_ENABLED=true"),
        (
            {"app_env": "production", "shopify_payment_mode": "live", **ADMIN},
            "requires SHOPIFY_CHECKOUT_ENABLED=true",
        ),
        (
            {"shopify_checkout_enabled": True, "shopify_payment_mode": "live"},
            "requires Shopify Admin read credentials",
        ),
        (
            {"app_env": "production", "shopify_checkout_enabled": True, **ADMIN},
            "Production checkout requires SHOPIFY_PAYMENT_MODE=live",
        ),
        (
            {
                "app_env": "production",
                "shopify_checkout_enabled": True,
                "shopify_payment_mode": "test",
                **ADMIN,
            },
            "Production checkout requires SHOPIFY_PAYMENT_MODE=live",
        ),
        (
            {
                "shopify_checkout_enabled": True,
                "shopify_shop_domain": None,
                "shopify_webhook_secret": None,
            },
            "Checkout requires a configured shop",
        ),
    ],
)
def test_contradictory_configurations_fail_clearly(monkeypatch, overrides, message):
    with pytest.raises(ValidationError, match=message):
        make_settings(monkeypatch, **overrides)


@pytest.mark.parametrize("value", ["LIVE", "Live", "both", "true", "1", "", "production"])
def test_payment_mode_accepts_only_the_two_exact_values(monkeypatch, value):
    with pytest.raises(ValidationError):
        make_settings(monkeypatch, shopify_checkout_enabled=True, shopify_payment_mode=value)


def test_environment_variable_selects_live_only_when_explicit(monkeypatch):
    monkeypatch.setenv("SHOPIFY_PAYMENT_MODE", "live")
    settings = Settings(
        database_url=os.environ["TEST_DATABASE_URL"],
        app_env="test",
        shopify_shop_domain="rei-fixture.myshopify.com",
        shopify_webhook_secret="synthetic-local-signing-secret-only",
        shopify_checkout_enabled=True,
        **ADMIN,
    )
    assert settings.shopify_payment_mode == "live"


def test_worker_commerce_lane_follows_checkout_not_app_env(monkeypatch):
    production_live = make_settings(
        monkeypatch,
        app_env="production",
        shopify_checkout_enabled=True,
        shopify_payment_mode="live",
        **ADMIN,
    )
    assert validate_selection(production_live, ["commerce"]) == ("commerce",)
    with pytest.raises(ConfigurationRejected, match="commerce_processing_not_enabled"):
        validate_selection(make_settings(monkeypatch, app_env="production"), ["commerce"])


# --- Issuance, readiness, signed intake ------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_intent_and_readiness_report_the_mode(checkout, mode):
    client, _, settings, _ = checkout
    settings.shopify_payment_mode = mode
    response = client.post("/checkout/abcdef2345", data={"csrf": csrf(client, "/login")})
    assert response.status_code == 200
    body = response.json()
    assert body["payment_mode"] == mode and body["test_only"] is (mode == "test")
    assert client.get("/readyz").json()["payment_mode"] == mode


def test_disabled_checkout_issues_nothing(checkout):
    client, conn, settings, _ = checkout
    settings.shopify_checkout_enabled = False
    response = client.post("/checkout/abcdef2345", data={"csrf": csrf(client, "/login")})
    assert response.status_code == 503
    assert conn.scalar(select(func.count()).select_from(ShopifyReceipt)) == 0


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("test_flag", [True, False])
def test_intake_holds_cross_mode_orders_and_never_queues_them(checkout, mode, test_flag):
    client, conn, settings, _ = checkout
    settings.shopify_payment_mode = mode
    order = intent(client)
    order["test"] = test_flag
    ingest(client, order)
    row = conn.execute(select(ShopifyReceipt.status, ShopifyReceipt.reason)).one()
    if test_flag is (mode == "test"):
        assert tuple(row) == ("pending", "awaiting_intent_validation")
    else:
        assert tuple(row) == ("review", CROSS[mode])
        assert process(checkout) is None  # nothing pending to process
        assert conn.scalar(select(Vessel.state)) == "unclaimed"
        assert counts(conn)["purchases"] == counts(conn)["mail"] == 0


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("value", ["false", "true", 0, 1, None, "missing"])
def test_intake_rejects_missing_or_nonboolean_test_flag(checkout, mode, value):
    client, conn, settings, _ = checkout
    settings.shopify_payment_mode = mode
    order = intent(client)
    if value == "missing":
        del order["test"]
    else:
        order["test"] = value
    raw = json.dumps(order).encode()
    assert client.post(WEBHOOK_PATH, content=raw, headers=headers(raw)).status_code == 400
    assert conn.scalar(select(func.count()).select_from(ShopifyReceipt)) == 0


def test_signature_still_precedes_mode(checkout):
    client, conn, settings, _ = checkout
    settings.shopify_payment_mode = "live"
    order = intent(client)
    order["test"] = False
    raw = json.dumps(order).encode()
    bad = headers(raw, **{"x-shopify-hmac-sha256": "invalid"})
    assert client.post(WEBHOOK_PATH, content=raw, headers=bad).status_code == 401
    assert conn.scalar(select(func.count()).select_from(ShopifyReceipt)) == 0


# --- Queued processing and mode switches ------------------------------------------------------


def test_live_mode_sells_a_live_order_once_and_replay_adds_nothing(checkout):
    client, conn, settings, _ = checkout
    settings.shopify_payment_mode = "live"
    order = intent(client)
    order["test"] = False
    ingest(client, order)
    assert process(checkout) == {
        "id": str(conn.scalar(select(ShopifyReceipt.id))),
        "status": "processed",
        "reason": "live_sale_pending_reconciliation",
    }
    before = counts(conn)
    assert before["purchases"] == 1 and before["mail"] == 1
    ingest(client, order)  # new delivery ID, same business order
    assert process(checkout)["status"] == "duplicate"
    assert counts(conn) == before
    assert conn.scalar(select(Vessel.state)) == "sold"


@pytest.mark.parametrize("before,after", [("test", "live"), ("live", "test")])
def test_switch_holds_queued_receipts_of_the_other_mode(checkout, before, after):
    client, conn, settings, _ = checkout
    settings.shopify_payment_mode = before
    order = intent(client)
    order["test"] = before == "test"
    ingest(client, order)
    assert conn.scalar(select(ShopifyReceipt.status)) == "pending"
    settings.shopify_payment_mode = after
    assert process(checkout)["reason"] == CROSS[after]
    assert conn.scalar(select(Vessel.state)) == "unclaimed"
    assert counts(conn)["purchases"] == counts(conn)["mail"] == 0


# --- Fresh Admin validation -------------------------------------------------------------------


def admin_case(settings):
    raw = "A" * 43
    order = {
        "id": 10412,
        "email": "amara@example.com",
        "line_items": [
            {
                "id": 701,
                "variant_id": 9001,
                "properties": [
                    {"name": "_chip", "value": "abcdef2345"},
                    {"name": "_rei_intent", "value": raw},
                ],
            }
        ],
    }
    intent_row = SimpleNamespace(
        buyer_hash=buyer_hash(settings, "amara@example.com"),
        currency="USD",
        variant_id=9001,
        price_cents=12500,
        token_hash=digest(raw),
        created_at=now() - timedelta(minutes=5),
        expires_at=now() + timedelta(minutes=25),
    )
    return order_snapshot(order), intent_row


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("order_test", [True, False])
@pytest.mark.parametrize("transaction_test", [True, False])
def test_admin_order_and_paid_transaction_must_both_match_the_mode(
    monkeypatch, mode, order_test, transaction_test
):
    settings = make_settings(monkeypatch, shopify_checkout_enabled=True, **ADMIN)
    settings.shopify_payment_mode = mode
    snap, intent_row = admin_case(settings)
    snap["test"] = order_test
    snap["transactions"][0]["test"] = transaction_test
    result = validate_order(settings, snap, intent_row, 701, "abcdef2345", 10412)
    accepted = mode == "test"
    if order_test is accepted and transaction_test is accepted:
        assert result == "eligible"
    else:
        assert result == ("live_order_requires_review" if mode == "test" else CROSS["live"])


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("where", ["order", "transaction"])
@pytest.mark.parametrize("value", ["missing", None, "false", 0, 1])
def test_admin_missing_or_nonboolean_test_flag_is_incomplete(monkeypatch, mode, where, value):
    settings = make_settings(monkeypatch, shopify_checkout_enabled=True, **ADMIN)
    settings.shopify_payment_mode = mode
    snap, intent_row = admin_case(settings)
    snap = flagged(snap, mode == "test")
    target = snap if where == "order" else snap["transactions"][0]
    if value == "missing":
        del target["test"]
    else:
        target["test"] = value
    result = validate_order(settings, snap, intent_row, 701, "abcdef2345", 10412)
    assert result == "incomplete_order_data"


@pytest.mark.parametrize("mode", MODES)
def test_admin_financial_checks_are_unchanged_in_both_modes(monkeypatch, mode):
    settings = make_settings(monkeypatch, shopify_checkout_enabled=True, **ADMIN)
    settings.shopify_payment_mode = mode
    base, intent_row = admin_case(settings)
    base = flagged(base, mode == "test")
    cases = {
        "refund": lambda s: s.update(refunds=[{"id": "gid://shopify/Refund/1"}]),
        "edited": lambda s: s.update(edited=True),
        "cancelled": lambda s: s.update(cancelledAt="2026-10-19T00:00:00Z"),
        "pending": lambda s: s.update(displayFinancialStatus="PENDING"),
        "two_sales": lambda s: s["transactions"].append(copy.deepcopy(s["transactions"][0])),
        "authorization_only": lambda s: s["transactions"][0].update(kind="AUTHORIZATION"),
        "refund_transaction": lambda s: s["transactions"].append(
            {**s["transactions"][0], "kind": "REFUND"}
        ),
        "discount": lambda s: s.update(
            totalDiscountsSet={"shopMoney": {"amount": "1.00", "currencyCode": "USD"}}
        ),
        "currency": lambda s: s.update(currencyCode="EUR"),
        "buyer": lambda s: s.update(email="other@example.com"),
        "quantity": lambda s: s["lineItems"]["nodes"][0].update(currentQuantity=0),
    }
    expected = {
        "refund": "payment_requires_review",
        "edited": "payment_requires_review",
        "cancelled": "payment_requires_review",
        "pending": "payment_requires_review",
        "two_sales": "payment_transaction_mismatch",
        "authorization_only": "payment_transaction_mismatch",
        "refund_transaction": "payment_requires_review",
        "discount": "discount_mismatch",
        "currency": "currency_mismatch",
        "buyer": "buyer_mismatch",
        "quantity": "line_mismatch",
    }
    assert validate_order(settings, base, intent_row, 701, "abcdef2345", 10412) == "eligible"
    for name, change in cases.items():
        snap = copy.deepcopy(base)
        change(snap)
        assert (
            validate_order(settings, snap, intent_row, 701, "abcdef2345", 10412) == (expected[name])
        ), name


# --- Packing (current order) and claims -------------------------------------------------------


def mode_online(checkout, monkeypatch, mode, quantity=2):
    """A signed ordinary order of the given mode, processed into slots, with matching Admin view."""
    client, conn, settings, _ = checkout
    settings.shopify_payment_mode = mode
    order = online(client, quantity=quantity)
    order["test"] = mode == "test"
    ingest(client, order)
    assert process(checkout)["reason"] == "online_paid_awaiting_packing"
    snap = flagged(snapshot(order), mode == "test")
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: copy.deepcopy(snap))
    slot = conn.scalar(
        select(OnlineSlot.id).where(OnlineSlot.line_id == 701, OnlineSlot.slot_index == 0)
    )
    return order, snap, slot


@pytest.mark.parametrize("mode", MODES)
def test_packing_validator_rejects_the_other_mode(checkout, monkeypatch, mode):
    _, _, settings, factory = checkout
    _, snap, _ = mode_online(checkout, monkeypatch, mode)
    with factory() as db:
        from app.models import OnlineOrder

        order_row = db.scalar(select(OnlineOrder))
        slots = db.scalars(select(OnlineSlot).where(OnlineSlot.order_id == order_row.id)).all()
        assert validate_online(settings, snap, order_row, slots) == "eligible"
        other = flagged(snap, mode != "test")
        expected = "payment_requires_review" if mode == "test" else CROSS["live"]
        assert validate_online(settings, other, order_row, slots) == expected
        mixed = copy.deepcopy(snap)
        mixed["transactions"][0]["test"] = mode != "test"
        assert validate_online(settings, mixed, order_row, slots) == expected
        del mixed["transactions"][0]["test"]
        assert validate_online(settings, mixed, order_row, slots) == "incomplete_order_data"


def test_live_packing_assigns_and_test_view_holds(checkout, monkeypatch):
    _, conn, settings, factory = checkout
    _, snap, slot = mode_online(checkout, monkeypatch, "live")
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: flagged(snap, True))
    with factory() as db, db.begin():
        held = pack(db, settings, slot, "abcdef2345", "staff-local", "bag-test-view")
    assert held == {"status": "held", "reason": "Current order hold: test_order_in_live_mode"}
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    assert conn.scalar(select(Vessel.state)) == "unclaimed"
    assert conn.scalar(select(PackingCheck.result)) == "test_order_in_live_mode"
    mail_before = counts(conn)["mail"]
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: copy.deepcopy(snap))
    with factory() as db, db.begin():
        assert pack(db, settings, slot, "abcdef2345", "staff-local", "bag-1")["status"] == "packed"
    assert conn.scalar(select(Vessel.state)) == "sold"
    assert counts(conn)["mail"] == mail_before + 1


def claim(client, purchase):
    from urllib.parse import parse_qs, urlsplit

    r = client.post(
        f"/purchases/{purchase}/claim",
        data={"csrf": csrf(client, "/login")},
        follow_redirects=False,
    )
    assert r.status_code == 303
    token = parse_qs(urlsplit(r.headers["location"]).fragment)["token"][0]
    return client.post(
        f"/claim/{purchase}",
        data={"csrf": csrf(client, "/login"), "token": token},
        follow_redirects=False,
    )


def test_live_guest_sale_claims_only_against_a_live_admin_view(checkout, monkeypatch):
    client, conn, settings, _ = checkout
    settings.shopify_payment_mode = "live"
    order = guest(client)
    order["test"] = False
    ingest(client, order)
    assert process(checkout)["reason"] == "live_sale_pending_reconciliation"
    purchase = conn.scalar(select(Purchase.id))
    login_mail(client, conn, settings)
    live_view = flagged(snapshot(order), False)
    monkeypatch.setattr("app.ownership.fetch_order", lambda *a: flagged(live_view, True))
    assert claim(client, purchase).status_code == 409
    assert conn.scalar(select(Reconciliation.result)) == "test_order_in_live_mode"
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 0
    monkeypatch.setattr("app.ownership.fetch_order", lambda *a: copy.deepcopy(live_view))
    assert claim(client, purchase).status_code == 303
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 1
    assert conn.scalar(select(Vessel.state)) == "claimed"


def test_outstanding_test_purchase_is_held_after_switch_to_live(checkout, monkeypatch):
    client, conn, settings, _ = checkout
    order = guest(client)
    ingest(client, order)
    assert process(checkout)["reason"] == "test_sale_pending_reconciliation"
    purchase = conn.scalar(select(Purchase.id))
    login_mail(client, conn, settings)
    test_view = snapshot(order)
    monkeypatch.setattr("app.ownership.fetch_order", lambda *a: copy.deepcopy(test_view))
    settings.shopify_payment_mode = "live"
    assert claim(client, purchase).status_code == 409
    assert conn.scalar(select(Reconciliation.result)) == "test_order_in_live_mode"
    assert conn.scalar(select(Purchase.reconciliation_required)) is True
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 0
    assert conn.scalar(select(Vessel.state)) == "sold"


@pytest.fixture(params=MODES)
def moded_five(request, checkout, monkeypatch):
    """Five mapped units of one ordinary order in the parametrized mode, packed in one batch."""
    client, conn, settings, factory = checkout
    mode = request.param
    monkeypatch.setattr("app.main.Session", factory)
    settings.shopify_payment_mode = mode
    order = online(client, quantity=5)
    order["test"] = mode == "test"
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    with factory() as db, db.begin():
        base = db.scalar(select(Vessel).where(Vessel.chip_id == CHIPS[0]))
        for edition, chip in enumerate(CHIPS[1:], start=8):
            db.add(
                Vessel(
                    colorway_id=base.colorway_id,
                    chip_id=chip,
                    edition=edition,
                    season="Sample season",
                    birthplace="New York",
                )
            )
    snap = flagged(snapshot(order), mode == "test")
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: copy.deepcopy(snap))
    slots = (
        conn.execute(
            select(OnlineSlot.id).where(OnlineSlot.line_id == 701).order_by(OnlineSlot.slot_index)
        )
        .scalars()
        .all()
    )
    fixture = (client, conn, settings, factory)
    assert batch(fixture, list(zip(slots, CHIPS, strict=True)), "crate-all")["notified"] == 5
    return SimpleNamespace(mode=mode, snap=snap, **dict(zip("csgf", fixture, strict=True)))


def test_bulk_claim_succeeds_in_its_own_mode(moded_five):
    client, conn, settings = moded_five.c, moded_five.s, moded_five.g
    sign_in(client, conn, settings)
    token = start_claim_all(client, conn)
    assert confirm_claim_all(client, conn, token).status_code == 303
    assert counts(conn)["ownerships"] == 5
    assert by_status(conn, Vessel.state) == {"claimed": 5}
    assert confirm_claim_all(client, conn, token).status_code == 409  # one-use
    assert counts(conn)["ownerships"] == 5


def test_bulk_claim_after_mode_switch_claims_nothing(moded_five):
    client, conn, settings = moded_five.c, moded_five.s, moded_five.g
    sign_in(client, conn, settings)
    token = start_claim_all(client, conn)
    other = "live" if moded_five.mode == "test" else "test"
    settings.shopify_payment_mode = other
    failed = confirm_claim_all(client, conn, token)
    assert failed.status_code == 409
    expected = "payment_requires_review" if other == "test" else CROSS["live"]
    assert conn.execute(
        select(Reconciliation.result, func.count()).group_by(Reconciliation.result)
    ).all() == [(expected, 5)]
    assert counts(conn)["ownerships"] == 0
    assert conn.scalar(select(func.count()).where(ClaimProof.used_at.is_not(None))) == 0
    assert by_status(conn, Vessel.state) == {"sold": 5}
    # Switching back is not reinterpretation either: the same unspent proof needs its own mode.
    settings.shopify_payment_mode = moded_five.mode
    assert confirm_claim_all(client, conn, token).status_code == 303
    assert counts(conn)["ownerships"] == 5
    assert order_uuid(conn) is not None
    assert len(mails(conn, settings)) >= 2 and link_token(mails(conn, settings)[-1])


# --- Signed snapshot and fresh Admin view must both match the mode ----------------------------


def test_claim_holds_when_signed_snapshot_and_admin_disagree_across_a_switch(checkout, monkeypatch):
    """A live webhook later seen as a test order in test mode is held, not reinterpreted."""
    client, conn, settings, factory = checkout
    settings.shopify_payment_mode = "live"
    order = guest(client)
    order["test"] = False
    ingest(client, order)
    assert process(checkout)["reason"] == "live_sale_pending_reconciliation"
    purchase = conn.scalar(select(Purchase.id))
    login_mail(client, conn, settings)
    settings.shopify_payment_mode = "test"
    monkeypatch.setattr("app.ownership.fetch_order", lambda *a: flagged(snapshot(order), True))
    assert claim(client, purchase).status_code == 409
    assert conn.scalar(select(Reconciliation.result)) == "live_order_requires_review"
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 0
    # After the retention purge only the Admin view remains: documented limit, not a bypass of
    # the Admin check itself (which still has to match the mode).
    with factory() as db, db.begin():
        db.execute(update(ShopifyReceipt).values(payload=None, status="expired"))
    monkeypatch.setattr("app.ownership.fetch_order", lambda *a: flagged(snapshot(order), False))
    assert claim(client, purchase).status_code == 409
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 0


def test_packing_and_bulk_claim_hold_when_signed_snapshot_disagrees(checkout, monkeypatch):
    client, conn, settings, factory = checkout
    _, snap, slot = mode_online(checkout, monkeypatch, "live")
    with factory() as db, db.begin():
        assert pack(db, settings, slot, "abcdef2345", "staff-local", "bag-1")["status"] == "packed"
    settings.shopify_payment_mode = "test"
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: flagged(snap, True))
    monkeypatch.setattr("app.main.Session", factory)
    sign_in(client, conn, settings)
    token = start_claim_all(client, conn)
    assert confirm_claim_all(client, conn, token).status_code == 409
    assert conn.scalar(select(Reconciliation.result)) == "payment_requires_review"
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 0
    other = conn.scalar(
        select(OnlineSlot.id).where(OnlineSlot.line_id == 701, OnlineSlot.slot_index == 1)
    )
    with factory() as db, db.begin():
        db.add(
            Vessel(
                colorway_id=db.scalar(select(Vessel.colorway_id)),
                chip_id=CHIPS[1],
                edition=8,
                season="Sample season",
                birthplace="New York",
            )
        )
    with factory() as db, db.begin():
        held = pack(db, settings, other, CHIPS[1], "staff-local", "bag-2")
    assert held["status"] == "held" and held["reason"].endswith("payment_requires_review")
