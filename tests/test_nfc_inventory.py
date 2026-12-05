import csv
from copy import deepcopy

import pytest
from sqlalchemy import func, select
from test_inventory import manifest

from app.models import Colorway, Event, EventColorway, InventoryBatch, Style, Vessel
from scripts.nfc_inventory import Batch, bind_verified, export, register

pytest_plugins = ["test_identity"]


@pytest.fixture
def nfc(identity, monkeypatch):
    client, conn, settings, _, factory = identity
    settings.shopify_checkout_enabled = False
    monkeypatch.setattr("app.main.Session", factory)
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
        e = db.scalar(select(Event).where(Event.slug == "sample-night-01"))
        db.add(EventColorway(event_id=e.id, colorway_id=color.id))
    batch = Batch.model_validate(
        {
            "key": "nfc-test-batch",
            "event": "sample-night-01",
            "entries": [
                {
                    "slug": item.colorway_slug,
                    "name": item.colorway_name,
                    "style_slug": item.style_slug,
                    "style_name": item.style_name,
                    "price_cents": item.price_cents,
                    "currency": "USD",
                    "units": [
                        {
                            "chip_id": "nfcabc2345",
                            "edition": 1,
                            "season": "AW26",
                            "birthplace": "New York City",
                        },
                        {
                            "chip_id": "nfcabc2346",
                            "edition": 2,
                            "season": "AW26",
                            "birthplace": "New York City",
                        },
                    ],
                }
            ],
        }
    )
    return client, conn, settings, factory, batch, item


def test_register_replay_export_and_real_record(nfc, tmp_path):
    client, conn, settings, factory, batch, _ = nfc
    with factory() as db, db.begin():
        assert register(db, settings, batch) == "registered"
    with factory() as db, db.begin():
        assert register(db, settings, batch) == "already_registered"
        assert export(db, settings, batch, tmp_path) == 2
    assert conn.scalar(select(func.count()).select_from(InventoryBatch)) == 1
    links = list(csv.reader((tmp_path / "AW26-NFC-write.csv").open()))
    assert len(links) == 2 and all(len(row) == 1 for row in links)
    assert links[0][0] == settings.chip_url("nfcabc2345")
    page = client.get("/nfcabc2345")
    assert page.status_code == 200 and "AW26" in page.text and "New York City" in page.text
    assert 'href="/buy/nfcabc2345"' not in page.text


@pytest.mark.parametrize("mutation", ["chip", "quantity", "duplicate", "catalog", "event"])
def test_changes_rejected_without_additional_units(nfc, mutation):
    _, conn, settings, factory, batch, _ = nfc
    with factory() as db, db.begin():
        register(db, settings, batch)
    changed = deepcopy(batch)
    if mutation == "chip":
        changed.entries[0].units[0].chip_id = "nfcabc2347"
    elif mutation == "quantity":
        changed.entries[0].units.pop()
    elif mutation == "duplicate":
        changed.entries[0].units[1].chip_id = changed.entries[0].units[0].chip_id
    elif mutation == "catalog":
        changed.entries[0].price_cents += 1
    else:
        changed.event = "missing-event"
    with pytest.raises(ValueError), factory() as db, db.begin():
        register(db, settings, changed)
    assert (
        conn.scalar(select(func.count()).select_from(Vessel).where(Vessel.chip_id.like("nfc%")))
        == 2
    )


def test_dry_run_and_open_checkout_rejected(nfc):
    _, conn, settings, factory, batch, _ = nfc
    with factory() as db:
        register(db, settings, batch)
        db.rollback()
    assert conn.scalar(select(func.count()).select_from(InventoryBatch)) == 0
    settings.shopify_checkout_enabled = True
    with pytest.raises(ValueError), factory() as db, db.begin():
        register(db, settings, batch)


def test_verified_mapping_preserves_links_and_refuses_reassignment(nfc):
    _, conn, settings, factory, batch, mapping = nfc
    settings.shopify_shop_domain = mapping.shop
    mapping.units = deepcopy(batch.entries[0].units)
    with factory() as db, db.begin():
        register(db, settings, batch)
    ids = list(conn.execute(select(Vessel.id, Vessel.chip_id).order_by(Vessel.chip_id)))
    with factory() as db, db.begin():
        bind_verified(db, settings, batch, mapping)
    assert list(conn.execute(select(Vessel.id, Vessel.chip_id).order_by(Vessel.chip_id))) == ids
    mapping.variant_id += 1
    with pytest.raises(ValueError), factory() as db, db.begin():
        bind_verified(db, settings, batch, mapping)


def test_mapping_cannot_change_units_or_price(nfc):
    _, _, settings, factory, batch, mapping = nfc
    settings.shopify_shop_domain = mapping.shop
    with factory() as db, db.begin():
        register(db, settings, batch)
    with pytest.raises(ValueError), factory() as db, db.begin():
        bind_verified(db, settings, batch, mapping)
    mapping.units = deepcopy(batch.entries[0].units)
    mapping.price_cents += 1
    with pytest.raises(ValueError), factory() as db, db.begin():
        bind_verified(db, settings, batch, mapping)


def test_initial_duplicate_identity_and_nonempty_catalog_refused(nfc):
    _, _, settings, factory, batch, _ = nfc
    invalid = deepcopy(batch)
    invalid.entries[0].units[1].chip_id = invalid.entries[0].units[0].chip_id
    with pytest.raises(ValueError), factory() as db, db.begin():
        register(db, settings, invalid)
    with factory() as db, db.begin():
        register(db, settings, batch)
    invalid = deepcopy(batch)
    invalid.key = "nfc-different-batch"
    with pytest.raises(ValueError), factory() as db, db.begin():
        register(db, settings, invalid)


def test_replay_preserves_claimed_state(nfc):
    _, _, settings, factory, batch, _ = nfc
    with factory() as db, db.begin():
        register(db, settings, batch)
        unit = db.scalar(select(Vessel).where(Vessel.chip_id == "nfcabc2345"))
        unit.state = "claimed"
    with factory() as db, db.begin():
        assert register(db, settings, batch) == "already_registered"
        assert db.scalar(select(Vessel.state).where(Vessel.chip_id == "nfcabc2345")) == "claimed"
