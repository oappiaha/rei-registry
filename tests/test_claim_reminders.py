"""Real committed PostgreSQL campaign checks. No production credentials or external email."""

import copy
import importlib.util
import json
import os
import subprocess
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from test_checkout import ingest
from test_commerce import SECRET, SHOP
from test_pooled_payments import paid_order, paid_snapshot

from app.checkout import process_next
from app.config import Settings
from app.db import Base, make_engine
from app.mailer import DeliveryFailure
from app.main import create_app
from app.models import Colorway, Event, OnlineSlot, Ownership, Person, Purchase, Vessel
from app.packing import pack_batch
from scripts.seed import seed

SCRIPT = Path(__file__).resolve().parents[1] / "tools/event-ops/claim_reminders.py"
spec = importlib.util.spec_from_file_location("claim_reminders", SCRIPT)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


@pytest.fixture(autouse=True, params=["20261116", "20261120"])
def campaign(request):
    m.use_campaign(request.param)
    yield request.param
    m.use_campaign("20261116")


@pytest.fixture
def ctx(monkeypatch, tmp_path, campaign):
    url = os.environ["TEST_DATABASE_URL"]
    assert url.endswith(("/rei_claim_reminder_20261116", "/rei_claim_reminder_20261120"))
    s = Settings(
        _env_file=None,
        database_url=url,
        app_env="test",
        mail_backend="local",
        local_mail_dir=str(tmp_path / "mail"),
        app_secret="claim-test-secret-at-least-32-chars",
        shopify_shop_domain=SHOP,
        shopify_webhook_secret=SECRET,
        shopify_checkout_enabled=True,
        shopify_pooled_checkout=True,
        active_event=m.SLUG,
    )
    e = make_engine(s)
    with e.begin() as db:
        db.execute(
            text(
                "TRUNCATE "
                + ",".join(
                    t.name for t in Base.metadata.sorted_tables if t.name != "editorial_channels"
                )
                + " CASCADE"
            )
        )
    with Session(e) as db, db.begin():
        seed(db)
        db.scalar(select(Event)).slug = m.SLUG
        color = db.scalar(select(Colorway))
        color.shopify_variant_id, color.price_cents = 9001, 12500
        db.add(
            Vessel(
                colorway_id=color.id,
                chip_id="bbbbbbbbbb",
                edition=8,
                season="test",
                birthplace="test",
            )
        )
    order = paid_order()
    snapshot = paid_snapshot(order)
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: copy.deepcopy(snapshot))
    app = create_app(s)
    with TestClient(app) as client:
        ingest(client, order)
    app.state.engine.dispose()
    with Session(e) as db, db.begin():
        assert process_next(db, s)["status"] == "processed"
    plan, _ = m.discover(e, s)
    ledger = m.open_ledger(tmp_path / "ledger.sqlite3")
    yield SimpleNamespace(s=s, e=e, snapshot=snapshot, plan=plan, ledger=ledger, root=tmp_path)
    ledger.close()
    e.dispose()


def run(c, **kw):
    return m.run(c.e, c.s, c.plan, c.ledger, at=m.START, pace=0, **kw)


def fingerprint(c):
    with c.e.connect() as conn:
        return {
            t.name: [tuple(map(str, r)) for r in conn.execute(select(t)).all()]
            for t in Base.metadata.sorted_tables
        }


def claim_one(c, n=0):
    with Session(c.e) as db, db.begin():
        slot = db.scalars(select(OnlineSlot).order_by(OnlineSlot.slot_index)).all()[n]
        chip = ["abcdef2345", "bbbbbbbbbb"][n]
        pack_batch(db, c.s, [(slot.id, chip)], "test", "claim-test", notify=False)
        p = db.scalar(select(Purchase).where(Purchase.slot_id == slot.id))
        db.add(Ownership(vessel_id=p.vessel_id, purchase_id=p.id, person_id=p.person_id))


def test_guest_multiple_items_one_email_and_replay(ctx):
    c = ctx
    assert len(c.plan["recipients"]) == 1 and len(c.plan["recipients"][0]["items"]) == 2
    assert not c.plan["recipients"][0]["email_proven"]
    before = fingerprint(c)
    assert m.run(c.e, c.s, c.plan) == {"eligible_buyers": 1, "eligible_units": 2}
    assert run(c) == {"accepted": 1}
    for _ in range(4):
        assert run(c) == {"already_handled": 1}
    files = list((c.root / "mail").glob("*.json"))
    assert len(files) == 1
    p = json.loads(files[0].read_text())
    assert p["to"] == ["amara@example.com"] and p["subject"] == "Claim your Rei!"
    assert set(p) == {"from", "to", "subject", "text", "html"}
    assert "/login" in p["text"] and "#token" not in p["text"]
    assert "Tap the card" in p["html"] and "Make it yours" not in p["html"]
    assert fingerprint(c) == before


@pytest.mark.parametrize("offset", [-1, 3600, 86400])
def test_time_gate_before_preflight(ctx, offset):
    result = m.run(
        ctx.e,
        ctx.s,
        ctx.plan,
        ctx.ledger,
        at=m.START + timedelta(seconds=offset),
        preflight=lambda *_: pytest.fail("preflight outside window"),
    )
    assert result == {"outside_window": 1}
    assert ctx.ledger.execute("SELECT count(*) FROM sends").fetchone()[0] == 0


def test_partial_claim_still_one_reminder_all_claimed_skips(ctx):
    claim_one(ctx)
    assert m.run(ctx.e, ctx.s, ctx.plan) == {"eligible_buyers": 1, "eligible_units": 1}
    claim_one(ctx, 1)
    assert run(ctx) == {"no_unclaimed_purchase": 1}


@pytest.mark.parametrize(
    "change", ["erased", "email", "review", "rehearsal", "refund", "other_buyer"]
)
def test_send_time_exclusions(ctx, change):
    with Session(ctx.e) as db, db.begin():
        person = db.scalar(select(Person))
        if change == "erased":
            person.erased_at = m.now()
        elif change == "email":
            person.email = "changed@example.com"
        elif change == "review":
            for slot in db.scalars(select(OnlineSlot)):
                slot.status = "review_price"
        elif change == "rehearsal":
            db.scalar(select(Colorway)).slug = "payment-rehearsal-test"
        elif change == "other_buyer":
            for ref in ctx.plan["recipients"][0]["items"]:
                ref["id"] = "00000000-0000-0000-0000-000000000001"
            ctx.plan["recipients"][0]["items"] = ctx.plan["recipients"][0]["items"][:1]
    if change == "refund":
        ctx.snapshot["displayFinancialStatus"] = "REFUNDED"
    result = run(ctx, sender=lambda *_: pytest.fail("excluded email"))
    assert result in ({"no_unclaimed_purchase": 1}, {"erased_or_changed": 1})


@pytest.mark.parametrize("which", ["suppressed", "prior_campaign"])
def test_provider_exclusions(ctx, which):
    sets = (
        ({"amara@example.com"}, set()) if which == "suppressed" else (set(), {"amara@example.com"})
    )
    assert run(
        ctx, preflight=lambda *_: sets, sender=lambda *_: pytest.fail("blocked recipient")
    ) == {which: 1}


@pytest.mark.parametrize("crash", [False, True])
def test_unknown_provider_result_cannot_resend(ctx, crash):
    calls = []

    def lost(s, key, payload):
        calls.append(key)
        if crash:
            raise KeyboardInterrupt()
        raise DeliveryFailure("transport")

    if crash:
        with pytest.raises(KeyboardInterrupt):
            run(ctx, sender=lost)
    else:
        assert run(ctx, sender=lost) == {"unresolved": 1}
    assert run(ctx, sender=lambda *_: pytest.fail("duplicate")) == {"already_handled": 1}
    assert len(calls) == 1
    assert ctx.ledger.execute("SELECT attempts FROM sends").fetchone()[0] == 1


def test_fixed_plan_hash_content_and_unique_audience(ctx):
    path = ctx.root / "plan.enc"
    h = m.write_plan(path, ctx.s, ctx.plan)
    assert "amara" not in path.read_text()
    assert m.read_plan(path, ctx.s, h) == ctx.plan
    with pytest.raises(FileExistsError):
        m.write_plan(path, ctx.s, ctx.plan)
    with pytest.raises(m.Blocked):
        m.read_plan(path, ctx.s, "0" * 64)
    bad = copy.deepcopy(ctx.plan)
    bad["recipients"].append(bad["recipients"][0])
    with pytest.raises(m.Blocked):
        m.validate_plan(bad, ctx.s)
    ctx.s.email_from = "changed@example.com"
    with pytest.raises(m.Blocked):
        m.validate_plan(ctx.plan, ctx.s)


def test_claim_lock_contention_skips(ctx):
    pid = ctx.plan["recipients"][0]["person_id"]
    key = int(m.hashlib.sha256(("claim-lock:" + pid).encode()).hexdigest()[:15], 16)
    with ctx.e.begin() as db:
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
        assert run(ctx, sender=lambda *_: pytest.fail("concurrent claim")) == {"busy": 1}
    assert run(ctx) == {"accepted": 1}


def test_preflight_error_and_quota_fail_closed(ctx):
    ctx.s.mail_backend = "resend"

    def server(req):
        return httpx.Response(
            200,
            json={
                "emails": {"daily": {"limit": 0, "used": 0}, "monthly": {"limit": 50000, "used": 0}}
            },
        )

    with pytest.raises(m.Blocked, match="provider_quota"):
        m.provider_preflight(ctx.s, ctx.plan, httpx.Client(transport=httpx.MockTransport(server)))
    with pytest.raises(m.Blocked, match="http_403"):
        m.provider_preflight(
            ctx.s,
            ctx.plan,
            httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(403))),
        )


def test_real_cli_prestart_does_not_access_database(ctx, campaign):
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(SCRIPT.parents[2]),
        "DATABASE_URL": "invalid",
        "APP_ENV": "test",
    }
    result = subprocess.run(
        [os.sys.executable, str(SCRIPT), "--campaign", campaign, "--send", "--live"],
        env=env,
        cwd=ctx.root,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"outside_window": 1, "emails_sent": 0}


def test_previous_round_not_excluded_but_current_duplicate_is(ctx):
    ctx.s.mail_backend = "resend"
    created = m.datetime.fromisoformat(ctx.plan["created_at"])

    def server(req):
        if req.url.path == "/usage":
            return httpx.Response(
                200,
                json={
                    "emails": {
                        "daily": {"limit": None, "used": 0},
                        "monthly": {"limit": 50000, "used": 0},
                    }
                },
            )
        if req.url.path == "/suppressions":
            return httpx.Response(
                200,
                json={
                    "has_more": False,
                    "data": [
                        {"email": "blocked@example.com"},
                    ],
                },
            )
        assert req.url.path == "/emails"
        return httpx.Response(
            200,
            json={
                "has_more": False,
                "data": [
                    {
                        "id": "new",
                        "subject": m.SUBJECT,
                        "to": ["duplicate@example.com"],
                        "created_at": (created + timedelta(seconds=1)).isoformat(),
                    },
                    {
                        "id": "old",
                        "subject": m.SUBJECT,
                        "to": ["amara@example.com"],
                        "created_at": (created - timedelta(days=4)).isoformat(),
                    },
                ],
            },
        )

    api = httpx.Client(transport=httpx.MockTransport(server))
    assert m.provider_preflight(ctx.s, ctx.plan, api) == (
        {"blocked@example.com"},
        {"duplicate@example.com"},
    )


def test_round_identity_and_content_cannot_cross(ctx, campaign):
    key = m.key_for(ctx.s, "amara@example.com")
    m.use_campaign("20261120" if campaign == "20261116" else "20261116")
    assert key != m.key_for(ctx.s, "amara@example.com")
    with pytest.raises(m.Blocked, match="plan_mismatch"):
        m.validate_plan(ctx.plan, ctx.s)
    with pytest.raises(m.Blocked, match="unknown_campaign"):
        m.use_campaign("tomorrow")
