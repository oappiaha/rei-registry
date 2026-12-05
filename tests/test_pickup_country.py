"""Foreign saved delivery countries must not hide event pickup inventory."""

import base64
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import func, select
from test_identity import csrf

from app.config import Settings
from app.models import CheckoutIntent

pytest_plugins = ["test_checkout"]


@pytest.mark.parametrize("pooled", [True, False])
def test_pickup_country_survives_native_checkout_handoff(checkout, pooled):
    client, conn, settings, _ = checkout
    settings.shopify_pooled_checkout = pooled
    settings.shopify_pickup_country = "US"
    response = client.post(
        "/buy/abcdef2345",
        data={"csrf": csrf(client, "/buy/abcdef2345")},
        follow_redirects=False,
    )
    assert response.status_code == 303
    url = urlsplit(response.headers["location"])
    assert url.hostname == settings.shopify_shop_domain
    assert url.path == "/cart/9001:1"
    query = parse_qs(url.query)
    assert query.pop("checkout[shipping_address][country]") == ["US"]
    if pooled:
        assert query == {}
        assert conn.scalar(select(func.count()).select_from(CheckoutIntent)) == 0
    else:
        encoded = query.pop("properties")[0]
        props = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        assert props["_chip"] == "abcdef2345" and len(props["_rei_intent"]) == 43
        assert query == {}


@pytest.mark.parametrize("value", ["", "us", "USA", "US&discount=bad", "US/CA"])
def test_invalid_pickup_country_rejected(value):
    with pytest.raises(ValueError, match="SHOPIFY_PICKUP_COUNTRY"):
        Settings(shopify_pickup_country=value)
