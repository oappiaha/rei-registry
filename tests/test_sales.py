from datetime import timedelta

import pytest
from sqlalchemy import delete, select, update
from test_checkout import ingest, intent, process
from test_checkout_readiness import intents
from test_identity import csrf

from app.checkout import checkout_ready
from app.identity import now
from app.models import Colorway, Event, EventColorway, Vessel
from app.sales import sales_open
from app.worker import validate_selection

pytest_plugins = ["test_checkout_readiness"]


def production_gate(ready):
    _, _, settings, factory = ready
    # Only gate under test: avoid changing transport/cookie policy of the test client.
    settings.app_env = "production"
    settings.shopify_sales_paused = False
    with factory() as db, db.begin():
        db.execute(
            update(Event).values(
                state="open",
                starts_at=now() - timedelta(hours=1),
                ends_at=now() + timedelta(hours=1),
            )
        )
    return settings, factory


@pytest.mark.parametrize(
    "case",
    [
        "paused",
        "default",
        "announced",
        "closed",
        "early",
        "ended",
        "unbounded",
        "missing",
        "unrelated",
    ],
)
def test_all_issuance_surfaces_fail_closed(ready, case):
    client, conn, _, _ = ready
    token = csrf(client, "/login")
    settings, factory = production_gate(ready)
    with factory() as db, db.begin():
        if case == "paused":
            settings.shopify_sales_paused = True
        elif case == "default":
            settings.shopify_sales_paused = None
        elif case in ("announced", "closed"):
            db.execute(update(Event).values(state=case))
        elif case == "early":
            db.execute(update(Event).values(starts_at=now() + timedelta(minutes=10)))
        elif case == "ended":
            db.execute(update(Event).values(ends_at=now() - timedelta(minutes=10)))
        elif case == "unbounded":
            db.execute(update(Event).values(ends_at=None))
        elif case == "missing":
            settings.active_event = "absent"
        elif case == "unrelated":
            db.execute(delete(EventColorway))
    assert "bring this Rei home" not in client.get("/abcdef2345").text
    response = client.get("/buy/abcdef2345")
    assert response.status_code == 409 and "continue to checkout" not in response.text
    for prefix in ("buy", "checkout", "guest-checkout"):
        assert client.post(f"/{prefix}/abcdef2345", data={"csrf": token}).status_code == 409
    assert intents(conn) == 0


def test_open_event_and_exact_boundaries(ready):
    client, _, _, _ = ready
    settings, factory = production_gate(ready)
    assert "bring this Rei home" in client.get("/abcdef2345").text
    assert client.get("/buy/abcdef2345").status_code == 200
    with factory() as db:
        color = db.scalar(select(Colorway))
        event = db.scalar(select(Event))
        assert sales_open(settings, color, at=event.starts_at)
        assert not sales_open(settings, color, at=event.ends_at)
        db.expunge(color)
        assert not checkout_ready(settings, color)


def test_pause_does_not_block_paid_receipts_or_worker(ready):
    client, conn, settings, _ = ready
    order = intent(client)
    settings.shopify_sales_paused = True
    assert validate_selection(settings, ["commerce"]) == ("commerce",)
    ingest(client, order)
    assert process(ready)["status"] == "processed"
    assert conn.scalar(select(Vessel.state)) == "sold"


def test_live_worker_accepts_sales_pause(ready):
    settings = ready[2].model_copy(
        update={
            "shopify_sales_paused": True,
            "shopify_payment_mode": "live",
            "shopify_admin_token": "synthetic",
        }
    )
    # Real validator, not only unchecked model_copy.
    settings = type(settings).model_validate(settings.model_dump())
    assert validate_selection(settings, ["commerce"]) == ("commerce",)
