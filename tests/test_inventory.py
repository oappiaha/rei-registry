import pytest
from sqlalchemy import func, select

from app.inventory import CatalogInput, import_batch
from app.models import InventoryBatch, Vessel

pytest_plugins = ["test_checkout"]


def manifest():
    return CatalogInput(
        batch="synthetic-batch-1",
        shop="rei-fixture.myshopify.com",
        style_slug="inventory-style",
        style_name="Inventory style",
        product_id=9002,
        colorway_slug="inventory-color",
        colorway_name="blue",
        variant_id=9003,
        price_cents=2000,
        currency="USD",
        hex="#0000ff",
        feeling="Test inventory",
        photo_path="/static/orange.png",
        units=[{"chip_id": "mintrei234", "edition": 1, "season": "Test", "birthplace": "Test"}],
    )


def test_retry_preserves_claimed_and_conflicting_batch_rolls_back(checkout):
    _, conn, settings, factory = checkout
    item = manifest()
    with factory() as db, db.begin():
        assert import_batch(db, settings, item)["status"] == "applied"
    with factory() as db, db.begin():
        unit = db.scalar(select(Vessel).where(Vessel.chip_id == "mintrei234"))
        unit.state = "claimed"
    with factory() as db, db.begin():
        assert import_batch(db, settings, item)["status"] == "already_applied"
    assert conn.scalar(select(Vessel.state).where(Vessel.chip_id == "mintrei234")) == "claimed"
    item.price_cents = 3000
    with pytest.raises(ValueError), factory() as db, db.begin():
        import_batch(db, settings, item)
    assert conn.scalar(select(func.count()).select_from(InventoryBatch)) == 1


def test_existing_chip_cannot_be_reassigned(checkout):
    _, conn, settings, factory = checkout
    item = manifest()
    item.units[0].chip_id = "abcdef2345"
    with pytest.raises(ValueError), factory() as db, db.begin():
        import_batch(db, settings, item)
    assert conn.scalar(select(func.count()).select_from(InventoryBatch)) == 0
    assert conn.scalar(select(Vessel.state).where(Vessel.chip_id == "abcdef2345")) == "unclaimed"


def test_dry_run_and_wrong_shop(checkout):
    _, conn, settings, factory = checkout
    with factory() as db:
        import_batch(db, settings, manifest())
        db.rollback()
    assert conn.scalar(select(func.count()).select_from(InventoryBatch)) == 0
    item = manifest()
    item.shop = "other.myshopify.com"
    with pytest.raises(ValueError), factory() as db, db.begin():
        import_batch(db, settings, item)


def test_prelaunch_catalog_adopts_mapping_without_replacing_identity(checkout):
    from app.models import Colorway, Style

    _, _conn, settings, factory = checkout
    item = manifest()
    with factory() as db, db.begin():
        style = Style(slug=item.style_slug, name=item.style_name)
        color = Colorway(
            style=style,
            slug=item.colorway_slug,
            name=item.colorway_name,
            hex=item.hex,
            price_cents=item.price_cents,
            currency=item.currency,
            photo_path=item.photo_path,
            designer_notes="",
        )
        db.add(color)
        db.flush()
        color_id = color.id
    with factory() as db, db.begin():
        assert import_batch(db, settings, item)["status"] == "applied"
        color = db.get(Colorway, color_id)
        assert color.shopify_variant_id == item.variant_id
        assert color.style.shopify_product_id == item.product_id
        assert db.scalar(select(Vessel).where(Vessel.colorway_id == color_id)).edition == 1
    with factory() as db, db.begin():
        assert import_batch(db, settings, item)["status"] == "already_applied"
    changed = item.model_copy(update={"batch": "different-mapping", "variant_id": 9999})
    with pytest.raises(ValueError), factory() as db, db.begin():
        import_batch(db, settings, changed)


def test_prelaunch_mapping_mismatch_rolls_back_adoption(checkout):
    from app.models import Colorway, Style

    _, _conn, settings, factory = checkout
    item = manifest()
    with factory() as db, db.begin():
        style = Style(slug=item.style_slug, name=item.style_name)
        color = Colorway(
            style=style,
            slug=item.colorway_slug,
            name=item.colorway_name,
            hex=item.hex,
            price_cents=item.price_cents + 1,
            currency=item.currency,
            photo_path=item.photo_path,
            designer_notes="",
        )
        db.add(color)
        db.flush()
        color_id = color.id
    with pytest.raises(ValueError), factory() as db, db.begin():
        import_batch(db, settings, item)
    with factory() as db:
        color = db.get(Colorway, color_id)
        assert color.shopify_variant_id is None
        assert color.style.shopify_product_id is None
        assert db.scalar(select(func.count()).select_from(InventoryBatch)) == 0


@pytest.mark.parametrize(
    "status,allowed", [("ACTIVE", True), ("UNLISTED", True), ("DRAFT", False), ("ARCHIVED", False)]
)
def test_provider_status_for_inventory_top_up(monkeypatch, status, allowed):
    from app.config import Settings
    from app.inventory import verify_variant

    item = manifest()
    data = {
        "shop": {"currencyCode": "USD"},
        "productVariant": {
            "id": f"gid://shopify/ProductVariant/{item.variant_id}",
            "price": "20.00",
            "product": {"id": f"gid://shopify/Product/{item.product_id}", "status": status},
        },
    }
    monkeypatch.setattr("app.inventory.query", lambda *_: data)
    settings = Settings(shopify_checkout_enabled=True, shopify_shop_domain="rei-fixture.myshopify.com", shopify_webhook_secret="synthetic-only-secret")
    if allowed:
        verify_variant(settings, item)
    else:
        with pytest.raises(ValueError):
            verify_variant(settings, item)
    data["productVariant"]["price"] = "21.00"
    with pytest.raises(ValueError):
        verify_variant(settings, item)
