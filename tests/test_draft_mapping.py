from copy import deepcopy
from types import SimpleNamespace

import pytest
from test_inventory import manifest

from app.inventory import verify_variant


def test_draft_mapping_is_explicit_and_only_when_closed(monkeypatch):
    item = manifest()
    settings = SimpleNamespace(shopify_checkout_enabled=False)
    data = {
        "shop": {"currencyCode": "USD"},
        "productVariant": {
            "id": "gid://shopify/ProductVariant/9003",
            "price": "20.00",
            "product": {"id": "gid://shopify/Product/9002", "status": "DRAFT"},
        },
    }
    monkeypatch.setattr("app.inventory.query", lambda *args: data)
    with pytest.raises(ValueError):
        verify_variant(settings, item)
    verify_variant(settings, item, allow_draft=True)
    settings.shopify_checkout_enabled = True
    with pytest.raises(ValueError, match="checkout disabled"):
        verify_variant(settings, item, allow_draft=True)
    settings.shopify_checkout_enabled = False
    for path, value in [
        ("status", "ARCHIVED"),
        ("price", "21.00"),
        ("id", "gid://shopify/ProductVariant/9"),
    ]:
        bad = deepcopy(data)
        target = bad["productVariant"]["product"] if path == "status" else bad["productVariant"]
        target[path] = value
        monkeypatch.setattr("app.inventory.query", lambda *args: bad)
        with pytest.raises(ValueError):
            verify_variant(settings, item, allow_draft=True)
