from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select, update
from test_checkout_readiness import intents
from test_identity import csrf

from app.config import Settings
from app.inventory import commerce_readiness
from app.models import Colorway, Event
from app.sales import sales_open

pytest_plugins = ["test_checkout_readiness"]


def opening(ready):
    client, _, settings, factory = ready
    token = csrf(client, "/login")
    settings.app_env = "production"
    settings.shopify_sales_paused = False
    settings.shopify_sales_event_slug = settings.active_event
    settings.shopify_sales_opens_at = datetime.now(UTC) - timedelta(hours=1)
    with factory() as db, db.begin():
        db.execute(
            update(Event).values(
                state="announced",
                accepting_rsvps=True,
                starts_at=datetime.now(UTC) + timedelta(hours=8),
                ends_at=datetime.now(UTC) + timedelta(hours=12),
            )
        )
    return token


def test_explicit_opening_preserves_invitation_and_rsvp(ready):
    client, conn, settings, factory = ready
    token = opening(ready)
    with factory() as db:
        event = db.scalar(select(Event))
        before = (event.starts_at, event.ends_at, event.state, event.accepting_rsvps)
        color = db.scalar(select(Colorway))
        assert sales_open(settings, color, at=settings.shopify_sales_opens_at)
        assert not sales_open(
            settings, color, at=settings.shopify_sales_opens_at - timedelta(microseconds=1)
        )
        assert not sales_open(settings, color, at=event.ends_at)
        report = commerce_readiness(db, settings)
        assert report["status"] == "ready"
        assert report["sale"]["opens_at"] == settings.shopify_sales_opens_at.isoformat()
    assert "bring this Rei home" in client.get("/abcdef2345").text
    assert client.get("/buy/abcdef2345").status_code == 200
    r = client.post("/buy/abcdef2345", data={"csrf": token}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("https://rei-fixture.myshopify.com/cart/9001:1?")
    assert intents(conn) == 1
    with factory() as db:
        event = db.scalar(select(Event))
        assert (event.starts_at, event.ends_at, event.state, event.accepting_rsvps) == before


@pytest.mark.parametrize(
    "case",
    [
        "paused",
        "unset_pause",
        "closed",
        "ended",
        "no_end",
        "wrong_event",
        "too_early",
        "late_override",
    ],
)
def test_override_never_bypasses_other_gates(ready, case):
    client, conn, settings, factory = ready
    token = opening(ready)
    with factory() as db, db.begin():
        if case == "paused":
            settings.shopify_sales_paused = True
        elif case == "unset_pause":
            settings.shopify_sales_paused = None
        elif case == "closed":
            db.execute(update(Event).values(state=case))
        elif case == "ended":
            db.execute(
                update(Event).values(
                    starts_at=datetime.now(UTC) - timedelta(hours=2),
                    ends_at=datetime.now(UTC) - timedelta(seconds=1),
                )
            )
        elif case == "no_end":
            db.execute(update(Event).values(ends_at=None))
        elif case == "wrong_event":
            settings.shopify_sales_event_slug = "a-different-night"
        elif case == "too_early":
            settings.shopify_sales_opens_at = datetime.now(UTC) + timedelta(hours=1)
        elif case == "late_override":
            settings.shopify_sales_opens_at = datetime.now(UTC) + timedelta(days=2)
    assert "bring this Rei home" not in client.get("/abcdef2345").text
    assert client.get("/buy/abcdef2345").status_code == 409
    for prefix in ("buy", "checkout", "guest-checkout"):
        assert client.post(f"/{prefix}/abcdef2345", data={"csrf": token}).status_code == 409
    assert intents(conn) == 0
    with factory() as db:
        assert commerce_readiness(db, settings)["status"] == "blocked"


@pytest.mark.parametrize(
    "values",
    [
        {"shopify_sales_event_slug": "garden"},
        {"shopify_sales_opens_at": "2026-11-13T00:00:00-05:00"},
        {"shopify_sales_event_slug": "garden", "shopify_sales_opens_at": "2026-11-13T00:00:00"},
        {
            "shopify_sales_event_slug": "not a slug",
            "shopify_sales_opens_at": "2026-11-13T00:00:00-05:00",
        },
    ],
)
def test_invalid_opening_config_fails_startup(values):
    with pytest.raises(ValidationError):
        Settings(**values)


def test_custom_checkout_origin_is_only_allowed_on_buy(ready):
    client, _, settings, _ = ready
    settings.shopify_checkout_origin = "https://shop.rei.example"
    policy = client.get("/buy/abcdef2345").headers["content-security-policy"]
    assert (
        "form-action 'self' https://rei-fixture.myshopify.com https://shop.app https://shop.rei.example;"
        in policy
    )
    assert "shop.rei.example" not in client.get("/login").headers["content-security-policy"]


@pytest.mark.parametrize(
    "origin",
    [
        "http://shop.rei.example",
        "https://shop.rei.example/path",
        "https://shop.rei.example?q=1",
        "https://user@shop.rei.example",
        "https://*.rei.example",
        "https://shop.rei.example; https://evil.example",
    ],
)
def test_unsafe_checkout_origin_rejected(origin):
    with pytest.raises(ValidationError):
        Settings(shopify_checkout_origin=origin)


@pytest.mark.parametrize("pooled", [False, True])
def test_finite_closing_extension_restores_checkout_without_editing_event(ready, pooled):
    client, conn, settings, factory = ready
    token = opening(ready)
    settings.shopify_pooled_checkout = pooled
    settings.shopify_sales_closes_at = datetime.now(UTC) + timedelta(hours=4)
    with factory() as db, db.begin():
        db.execute(
            update(Event).values(
                starts_at=datetime.now(UTC) - timedelta(minutes=45),
                ends_at=datetime.now(UTC) - timedelta(minutes=5),
            )
        )
    with factory() as db:
        event = db.scalar(select(Event))
        before = (event.starts_at, event.ends_at, event.state, event.accepting_rsvps)
        color = db.scalar(select(Colorway))
        assert sales_open(settings, color)
        assert sales_open(
            settings, color, at=settings.shopify_sales_closes_at - timedelta(microseconds=1)
        )
        assert not sales_open(settings, color, at=settings.shopify_sales_closes_at)
        assert (
            commerce_readiness(db, settings)["sale"]["ends_at"]
            == settings.shopify_sales_closes_at.isoformat()
        )
    assert "bring this Rei home" in client.get("/abcdef2345").text
    assert client.get("/buy/abcdef2345").status_code == 200
    response = client.post("/buy/abcdef2345", data={"csrf": token}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("https://rei-fixture.myshopify.com/cart/9001:1")
    assert intents(conn) == (0 if pooled else 1)
    with factory() as db:
        event = db.scalar(select(Event))
        assert (event.starts_at, event.ends_at, event.state, event.accepting_rsvps) == before


@pytest.mark.parametrize(
    "case", ["paused", "closed", "wrong_event", "no_end", "expired", "excluded"]
)
def test_closing_extension_retains_guards(ready, case):
    from app.models import Vessel

    client, conn, settings, factory = ready
    token = opening(ready)
    settings.shopify_pooled_checkout = True
    settings.shopify_sales_closes_at = datetime.now(UTC) + timedelta(hours=4)
    with factory() as db, db.begin():
        db.execute(
            update(Event).values(
                starts_at=datetime.now(UTC) - timedelta(minutes=45),
                ends_at=datetime.now(UTC) - timedelta(minutes=5),
            )
        )
        if case == "paused":
            settings.shopify_sales_paused = True
        elif case == "closed":
            db.execute(update(Event).values(state="closed"))
        elif case == "wrong_event":
            settings.shopify_sales_event_slug = "another-event"
        elif case == "no_end":
            db.execute(update(Event).values(ends_at=None))
        elif case == "expired":
            settings.shopify_sales_closes_at = datetime.now(UTC) - timedelta(seconds=1)
        elif case == "excluded":
            db.execute(
                update(Vessel).values(sale_eligible=False, sale_exclusion_reason="fixture hold")
            )
    assert "bring this Rei home" not in client.get("/abcdef2345").text
    assert client.get("/buy/abcdef2345").status_code == 409
    assert (
        client.post("/buy/abcdef2345", data={"csrf": token}, follow_redirects=False).status_code
        == 409
    )
    assert intents(conn) == 0


@pytest.mark.parametrize(
    "values",
    [
        {"shopify_sales_closes_at": "2026-11-14T02:00:00-05:00"},
        {
            "shopify_sales_event_slug": "garden",
            "shopify_sales_opens_at": "2026-11-13T00:00:00-05:00",
            "shopify_sales_closes_at": "2026-11-14T02:00:00",
        },
        {
            "shopify_sales_event_slug": "garden",
            "shopify_sales_opens_at": "2026-11-13T00:00:00-05:00",
            "shopify_sales_closes_at": "2026-11-12T02:00:00-05:00",
        },
    ],
)
def test_invalid_closing_rejected(values):
    with pytest.raises(ValidationError):
        Settings(**values)
