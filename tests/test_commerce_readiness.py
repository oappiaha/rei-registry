import json
import os
import subprocess
import sys

import pytest
from sqlalchemy import select, update

from app.inventory import commerce_readiness
from app.models import Colorway, Event, Vessel

pytest_plugins = ["test_identity"]


def test_readiness_names_closed_sale_missing_mapping_and_units(identity):
    _, conn, settings, _, factory = identity
    with factory() as db, db.begin():
        color = db.scalar(select(Colorway))
        color_slug = color.slug
        db.execute(update(Event).values(state="announced"))
        db.execute(update(Colorway).values(shopify_variant_id=None, price_cents=12500))
        db.execute(update(Vessel).values(state="sold"))
        result = commerce_readiness(db, settings)
    assert result["status"] == "blocked"
    assert result["sale"] == {
        "checkout_enabled": False,
        "payment_mode": "test",
        "sales_paused": False,
        "opens_at": conn.scalar(select(Event.starts_at)).isoformat(),
        "ends_at": None,
    }
    assert result["catalog"] == {"colorways": 1, "physical_units": 1, "available_units": 0}
    assert result["colorways"] == [
        {
            "slug": color_slug,
            "variant_mapped": False,
            "physical_units": 1,
            "available_units": 0,
            "blockers": ["missing_variant_mapping", "no_available_units"],
        }
    ]
    assert result["blockers"] == [
        {"code": "checkout_closed"},
        {"code": "event_sale_not_open", "state": "announced"},
        {"code": "missing_variant_mapping", "colorway": color_slug},
        {"code": "no_available_units", "colorway": color_slug},
    ]


def test_readiness_ready_only_with_open_event_mapping_inventory_and_checkout(identity):
    _, _, settings, _, factory = identity
    settings.shopify_checkout_enabled = True
    with factory() as db, db.begin():
        db.execute(update(Event).values(state="open"))
        db.execute(update(Colorway).values(shopify_variant_id=9001, price_cents=12500))
        result = commerce_readiness(db, settings)
    assert result["status"] == "ready"
    assert result["blockers"] == []
    assert result["catalog"]["available_units"] == 1


def test_actual_cli_outputs_blockers_and_nonzero(identity):
    _, _, settings, _, _ = identity
    env = {
        **os.environ,
        "DATABASE_URL": settings.database_url.get_secret_value(),
        "APP_ENV": "test",
        "APP_SECRET": settings.app_secret.get_secret_value(),
        "ACTIVE_EVENT": settings.active_event,
        "SHOPIFY_CHECKOUT_ENABLED": "false",
    }
    completed = subprocess.run(
        [sys.executable, "-m", "scripts.commerce_review", "readiness"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 1
    body = json.loads(completed.stdout)
    assert body["status"] == "blocked"
    assert {item["code"] for item in body["blockers"]} >= {"checkout_closed"}
    assert "APP_SECRET" not in completed.stdout + completed.stderr


@pytest.mark.parametrize(
    ("values", "blocker"),
    [
        ({"price_cents": 0}, "invalid_price"),
        ({"currency": "GBP"}, "unsupported_currency"),
        ({"shopify_variant_id": 0}, "missing_variant_mapping"),
    ],
)
def test_readiness_cannot_pass_when_checkout_rejects_catalog(identity, values, blocker):
    from app.checkout import checkout_ready

    _, _, settings, _, factory = identity
    settings.shopify_checkout_enabled = True
    with factory() as db, db.begin():
        db.execute(update(Event).values(state="open"))
        db.execute(
            update(Colorway).values(shopify_variant_id=9001, price_cents=100, currency="USD")
        )
        db.execute(update(Colorway).values(**values))
        color = db.scalar(select(Colorway))
        assert not checkout_ready(settings, color)
        result = commerce_readiness(db, settings)
    assert result["status"] == "blocked"
    assert blocker in {item["code"] for item in result["blockers"]}


@pytest.mark.parametrize(
    "environment,pause,blocked",
    [
        ("test", True, True),
        ("production", None, True),
        ("production", True, True),
        ("production", False, False),
    ],
)
def test_readiness_observes_effective_sales_pause(identity, environment, pause, blocked):
    from datetime import UTC, datetime, timedelta

    _, _, settings, _, factory = identity
    settings.shopify_checkout_enabled = True
    settings.app_env = environment
    settings.shopify_sales_paused = pause
    now = datetime.now(UTC)
    with factory() as db, db.begin():
        db.execute(
            update(Event).values(
                state="open", starts_at=now - timedelta(hours=1), ends_at=now + timedelta(hours=1)
            )
        )
        db.execute(update(Colorway).values(shopify_variant_id=9001, price_cents=12500))
        result = commerce_readiness(db, settings)
    assert result["sale"]["sales_paused"] is blocked
    assert result["status"] == ("blocked" if blocked else "ready")
    assert ({"code": "sales_paused"} in result["blockers"]) is blocked


@pytest.mark.parametrize("window", ["future", "past", "unbounded"])
def test_production_readiness_observes_sale_window(identity, window):
    from datetime import UTC, datetime, timedelta

    _, _, settings, _, factory = identity
    settings.shopify_checkout_enabled = True
    settings.app_env = "production"
    settings.shopify_sales_paused = False
    now = datetime.now(UTC)
    start = now + timedelta(hours=1) if window == "future" else now - timedelta(hours=2)
    end = (
        None
        if window == "unbounded"
        else now + timedelta(hours=2)
        if window == "future"
        else now - timedelta(hours=1)
    )
    with factory() as db, db.begin():
        db.execute(update(Event).values(state="open", starts_at=start, ends_at=end))
        db.execute(update(Colorway).values(shopify_variant_id=9001, price_cents=12500))
        result = commerce_readiness(db, settings)
    assert result["status"] == "blocked"
    assert {
        "code": "event_end_missing" if window == "unbounded" else "outside_sale_window"
    } in result["blockers"]


def test_missing_event_preserves_pause_evidence(identity):
    _, _, settings, _, factory = identity
    settings.active_event = "missing-event"
    settings.shopify_sales_paused = True
    with factory() as db:
        result = commerce_readiness(db, settings)
    assert result["sale"]["sales_paused"] is True
    assert {"code": "sales_paused"} in result["blockers"]
    assert {"code": "active_event_missing"} in result["blockers"]
