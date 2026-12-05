"""Shared Shopify stock must never be gated by a specific card's sale state."""

from urllib.parse import urlsplit

import pytest
from sqlalchemy import func, select, update
from test_checkout import intent
from test_identity import csrf

from app.mailer import compose
from app.models import CheckoutIntent, Vessel

pytest_plugins = ["test_checkout"]


@pytest.mark.parametrize("state", ["unclaimed", "sold", "claimed", "rehomed"])
def test_same_design_checkout_ignores_card_state_and_does_not_reserve(checkout, state):
    client, conn, settings, factory = checkout
    settings.shopify_pooled_checkout = True
    with factory() as db, db.begin():
        db.execute(update(Vessel).values(state=state))
    for _ in range(3):
        response = client.post("/guest-checkout/abcdef2345", data={"csrf": csrf(client, "/login")})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["inventory_mode"] == "shared" and body["expires_at"] is None
        url = urlsplit(body["checkout_url"])
        assert url.path == "/cart/9001:1" and not url.query and not url.fragment
    assert conn.scalar(select(func.count()).select_from(CheckoutIntent)) == 0
    assert conn.scalar(select(Vessel.state)) == state


def test_old_open_intent_does_not_block_new_pooled_checkout(checkout):
    client, conn, settings, _ = checkout
    intent(client)
    settings.shopify_pooled_checkout = True
    response = client.post("/checkout/abcdef2345", data={"csrf": csrf(client, "/login")})
    assert response.status_code == 200
    assert "properties" not in response.json()["checkout_url"]
    assert conn.scalar(select(func.count()).select_from(CheckoutIntent)) == 1
    assert conn.scalar(select(CheckoutIntent.status)) == "open"


def test_native_buy_page_and_post_work_for_claimed_card(checkout, monkeypatch):
    client, conn, settings, factory = checkout
    settings.shopify_pooled_checkout = True
    monkeypatch.setattr("app.main.Session", factory)
    with factory() as db, db.begin():
        db.execute(update(Vessel).values(state="claimed"))
    page = client.get("/abcdef2345")
    assert page.status_code == 200 and "buy this design" in page.text
    buy = client.get("/buy/abcdef2345")
    assert buy.status_code == 200 and "Free pickup" in buy.text
    assert "<dt>edition</dt>" not in buy.text
    response = client.post(
        "/buy/abcdef2345", data={"csrf": csrf(client, "/buy/abcdef2345")}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"].endswith("/cart/9001:1")
    assert conn.scalar(select(Vessel.state)) == "claimed"


def test_pooled_checkout_keeps_pause_exclusion_unknown_and_csrf_guards(checkout):
    client, conn, settings, factory = checkout
    settings.shopify_pooled_checkout = True
    assert client.post("/buy/abcdef2345", data={"csrf": "bad"}).status_code == 403
    settings.shopify_sales_paused = True
    assert (
        client.post("/guest-checkout/abcdef2345", data={"csrf": csrf(client, "/login")}).status_code
        == 409
    )
    settings.shopify_sales_paused = False
    with factory() as db, db.begin():
        db.execute(
            update(Vessel).values(sale_eligible=False, sale_exclusion_reason="isolated exclusion")
        )
    assert (
        client.post("/guest-checkout/abcdef2345", data={"csrf": csrf(client, "/login")}).status_code
        == 409
    )
    assert (
        client.post("/guest-checkout/unknownxyz", data={"csrf": csrf(client, "/login")}).status_code
        == 404
    )
    assert conn.scalar(select(func.count()).select_from(CheckoutIntent)) == 0


def test_pooled_mail_tells_buyer_to_scan_actual_card_without_assignment_promise():
    subject, body = compose("online", {"order_id": 123, "items": 2, "pickup": True})
    assert "ready to claim" in subject
    assert "tap the card on your bag" in body
    assert "email you again" not in body
    _, legacy = compose("online", {"order_id": 123, "items": 2})
    assert "awaiting assignment" in legacy
