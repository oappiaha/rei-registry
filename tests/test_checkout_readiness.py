"""One checkout-readiness rule: the record CTA, the buy page and every intent route agree."""

import pytest
from sqlalchemy import func, select, update
from test_identity import csrf

from app.models import CheckoutIntent, Colorway, Vessel

pytest_plugins = ["test_checkout"]

UNAVAILABLE = {"detail": "This rei is not available for checkout"}
UNREADY = {
    "zero_price": {"price_cents": 0},
    "unmapped_variant": {"shopify_variant_id": None},
    "unsupported_currency": {"currency": "EUR"},
}


@pytest.fixture
def ready(checkout, monkeypatch):
    monkeypatch.setattr("app.main.Session", checkout[3])
    return checkout


def catalog(factory, **values):
    with factory() as db, db.begin():
        db.execute(update(Colorway).values(**values))


def intents(conn):
    return conn.scalar(select(func.count()).select_from(CheckoutIntent))


def test_ready_unit_keeps_its_checkout(ready):
    client, conn, _, _ = ready
    record = client.get("/abcdef2345").text
    assert 'href="/buy/abcdef2345">bring this Rei home — $125</a>' in record
    assert "coming soon" not in record
    buy = client.get("/buy/abcdef2345")
    assert buy.status_code == 200 and "continue to checkout" in buy.text
    assert "USD 125.00" in buy.text
    token = csrf(client, "/buy/abcdef2345")
    response = client.post("/buy/abcdef2345", data={"csrf": token}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("https://rei-fixture.myshopify.com/cart/9001:1?")
    assert conn.scalar(select(CheckoutIntent.price_cents)) == 12500
    assert intents(conn) == 1


@pytest.mark.parametrize("values", UNREADY.values(), ids=UNREADY.keys())
def test_unready_unit_offers_no_checkout(ready, values):
    client, conn, _, factory = ready
    token = csrf(client, "/buy/abcdef2345")
    catalog(factory, **values)
    record = client.get("/abcdef2345")
    assert record.status_code == 200
    assert "coming soon · not ready to bring home yet." in record.text
    assert "bring this Rei home" not in record.text and "/buy/abcdef2345" not in record.text
    assert "$0" not in record.text
    # An old buy link to a known, unsold rei says "coming soon"; no price, form or checkout.
    buy = client.get("/buy/abcdef2345")
    assert buy.status_code == 409 and buy.headers["cache-control"] == "no-store"
    assert '<h1 class="q">coming soon.</h1>' in buy.text
    assert "this Rei isn&#39;t ready to bring home yet." in buy.text
    assert '<a href="/abcdef2345">back to this Rei</a>' in buy.text
    assert "continue to checkout" not in buy.text and 'action="/buy/' not in buy.text
    assert "0.00" not in buy.text and "125" not in buy.text and "$" not in buy.text
    post = client.post("/buy/abcdef2345", data={"csrf": token}, follow_redirects=False)
    assert post.status_code == 409 and post.json() == UNAVAILABLE
    assert "location" not in post.headers
    assert client.post("/guest-checkout/abcdef2345", data={"csrf": token}).status_code == 409
    assert client.post("/checkout/abcdef2345", data={"csrf": token}).status_code == 409
    assert intents(conn) == 0
    # The unit itself is untouched; readiness is a catalog fact, not a unit state.
    assert conn.scalar(select(Vessel.state).where(Vessel.chip_id == "abcdef2345")) == "unclaimed"


def test_unready_answers_match_sold_and_missing(ready):
    client, conn, _, factory = ready
    token = csrf(client, "/buy/abcdef2345")
    catalog(factory, price_cents=0)
    unready = client.post("/buy/abcdef2345", data={"csrf": token}).json()
    missing = client.post("/buy/zzzzzzzzzz", data={"csrf": token})
    assert missing.status_code == 409 and missing.json() == unready == UNAVAILABLE
    assert client.get("/buy/zzzzzzzzzz").json() == UNAVAILABLE
    catalog(factory, price_cents=12500)
    with factory() as db, db.begin():
        db.execute(update(Vessel).values(state="sold"))
    sold = client.post("/buy/abcdef2345", data={"csrf": token})
    assert sold.status_code == 409 and sold.json() == UNAVAILABLE
    assert intents(conn) == 0


@pytest.mark.parametrize("state", ["sold", "claimed"])
def test_sold_and_claimed_records_unchanged(ready, state):
    client, _, _, factory = ready
    with factory() as db, db.begin():
        db.execute(update(Vessel).values(state=state))
    record = client.get("/abcdef2345").text
    assert "bring this Rei home" not in record and "coming soon" not in record
    assert ("claim it in your account" in record) == (state == "sold")
    # Sold and claimed stay generic even when the catalog is also unready.
    catalog(factory, price_cents=0)
    for path in ("/buy/abcdef2345", "/buy/zzzzzzzzzz"):
        buy = client.get(path)
        assert buy.status_code == 409 and buy.json() == UNAVAILABLE


def test_disabled_checkout_keeps_its_copy(ready):
    client, _, settings, factory = ready
    catalog(factory, price_cents=0)
    settings.shopify_checkout_enabled = False
    record = client.get("/abcdef2345").text
    assert "not available to buy here yet." in record and "coming soon" not in record
    buy = client.get("/buy/abcdef2345")
    assert buy.status_code == 409 and buy.json() == UNAVAILABLE


def test_colorway_record_never_shows_a_zero_price(ready):
    client, _, _, factory = ready
    slug = ready[1].scalar(select(Colorway.slug))
    assert "<dd>$125</dd>" in client.get(f"/v/{slug}").text
    for values in ({"price_cents": 0}, {"price_cents": 12500, "currency": "EUR"}):
        catalog(factory, **values)
        page = client.get(f"/v/{slug}").text
        assert "<dd>coming soon</dd>" in page and "$0" not in page and "$125" not in page
