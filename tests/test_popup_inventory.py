import hashlib
import json

from sqlalchemy import select
from test_inventory import manifest

from app.inventory import CatalogInput, import_batch
from app.models import Colorway, InventoryBatch

pytest_plugins = ["test_checkout"]


def test_new_manifest_without_retired_field_imports(checkout):
    _, _, settings, factory = checkout
    data = manifest().model_dump()
    data.pop("feeling")
    item = CatalogInput(**data)
    with factory() as db, db.begin():
        assert import_batch(db, settings, item)["status"] == "applied"
        assert db.scalar(select(Colorway).where(Colorway.slug == item.colorway_slug)).feeling == ""


def test_legacy_manifest_fingerprint_replays(checkout):
    _, _, settings, factory = checkout
    item = manifest()
    data = item.model_dump()
    data.pop("designer_notes")
    for unit in data["units"]:
        unit.pop("designer_notes")
    old_hash = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    with factory() as db, db.begin():
        db.add(InventoryBatch(key=item.batch, content_hash=old_hash, unit_count=1))
    with factory() as db, db.begin():
        assert import_batch(db, settings, item)["status"] == "already_applied"


def test_new_batch_for_legacy_colorway_does_not_require_copy(checkout):
    _, _, settings, factory = checkout
    item = manifest()
    with factory() as db, db.begin():
        import_batch(db, settings, item)
    data = item.model_dump()
    data.pop("feeling")
    data["batch"] = "second-batch"
    data["units"][0].update(chip_id="mintrei235", edition=2)
    with factory() as db, db.begin():
        assert import_batch(db, settings, CatalogInput(**data))["status"] == "applied"
        assert (
            db.scalar(select(Colorway).where(Colorway.slug == item.colorway_slug)).feeling
            == "Test inventory"
        )
