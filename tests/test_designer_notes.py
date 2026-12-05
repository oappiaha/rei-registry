import pytest
from pydantic import ValidationError
from sqlalchemy import select
from test_inventory import manifest

from app.inventory import CatalogInput, import_batch
from app.models import Colorway, Vessel

pytest_plugins = ["test_checkout"]


def test_notes_store_per_piece_and_replay(checkout):
    _, _, settings, factory = checkout
    data = manifest().model_dump()
    data["designer_notes"] = "Limited fabric."
    data["units"][0]["designer_notes"] = "Hand stitching."
    data["units"].append(dict(data["units"][0], chip_id="mintrei235", edition=2, designer_notes=""))
    item = CatalogInput(**data)
    with factory() as db, db.begin():
        assert import_batch(db, settings, item)["status"] == "applied"
        assert (
            db.scalar(select(Colorway).where(Colorway.slug == item.colorway_slug)).designer_notes
            == "Limited fabric."
        )
        assert (
            db.scalar(select(Vessel).where(Vessel.chip_id == "mintrei234")).designer_notes
            == "Hand stitching."
        )
        assert db.scalar(select(Vessel).where(Vessel.chip_id == "mintrei235")).designer_notes == ""
    with factory() as db, db.begin():
        assert import_batch(db, settings, item)["status"] == "already_applied"
    item.units[0].designer_notes = "changed"
    with pytest.raises(ValueError), factory() as db, db.begin():
        import_batch(db, settings, item)


def test_notes_render_escaped_and_empty_omitted(checkout, monkeypatch):
    client, _, _, factory = checkout
    monkeypatch.setattr("app.main.Session", factory)
    assert "Designer’s note" not in client.get("/abcdef2345").text
    with factory() as db, db.begin():
        unit = db.scalar(select(Vessel).where(Vessel.chip_id == "abcdef2345"))
        unit.designer_notes = '<script>alert("no")</script>'
        unit.colorway.designer_notes = "Shared fabric."
    record = client.get("/abcdef2345").text
    assert "Designer’s note" in record and "Shared fabric." in record
    assert "&lt;script&gt;" in record and '<script>alert("no")</script>' not in record
    buy = client.get("/buy/abcdef2345").text
    assert "Shared fabric." in buy and "&lt;script&gt;" in buy
    color = client.get("/v/sample-haru-orange").text
    assert "Shared fabric." in color and "alert" not in color


@pytest.mark.parametrize("unit", [False, True])
def test_notes_limit(unit):
    data = manifest().model_dump()
    target = data["units"][0] if unit else data
    target["designer_notes"] = "x" * 2001
    with pytest.raises(ValidationError):
        CatalogInput(**data)
