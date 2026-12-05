import copy

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from test_checkout import ingest, intent, process
from test_connected import online, snapshot
from test_identity import csrf

from app.checkout import create_intent
from app.models import CheckoutIntent, OnlineSlot, Purchase, SaleEligibilityAudit, Vessel
from app.packing import pack_batch
from app.sale_eligibility import EligibilityError, change_eligibility

pytest_plugins = ["test_checkout"]


def manifest(db):
    unit = db.scalar(select(Vessel).where(Vessel.chip_id == "abcdef2345"))
    return {
        "applied": False,
        "reason": "Struck in master",
        "units": [
            {
                "write_order": "1",
                "handle": unit.colorway.style.slug,
                "unit_number": str(unit.edition),
                "chip_id": unit.chip_id,
                "url": "https://world.reibyrei.com/" + unit.chip_id,
            }
        ],
    }


def exclude(factory):
    with factory() as db, db.begin():
        return change_eligibility(
            db, manifest(db), action="exclude", operator="test", reference="exclude", apply=True
        )


def test_all_routes_and_identity(checkout, monkeypatch):
    client, conn, _, factory = checkout
    monkeypatch.setattr("app.main.Session", factory)
    before = conn.execute(
        select(Vessel.id, Vessel.chip_id, Vessel.edition, Vessel.state, Vessel.colorway_id)
    ).one()
    exclude(factory)
    record = client.get("/abcdef2345")
    assert record.status_code == 200 and "№ 007" in record.text
    assert 'href="/buy/abcdef2345"' not in record.text
    assert client.get("/buy/abcdef2345").status_code == 409
    token = csrf(client, "/login")
    for route in ("checkout", "guest-checkout", "buy"):
        assert client.post("/" + route + "/abcdef2345", data={"csrf": token}).status_code == 409
    assert conn.scalar(select(func.count()).select_from(CheckoutIntent)) == 0
    assert (
        conn.execute(
            select(Vessel.id, Vessel.chip_id, Vessel.edition, Vessel.state, Vessel.colorway_id)
        ).one()
        == before
    )


def test_dryrun_apply_replay_restore(checkout):
    _, conn, _, factory = checkout
    with factory() as db, db.begin():
        data = manifest(db)
        args = {"action": "exclude", "operator": "test", "reference": "one"}
        assert change_eligibility(db, data, **args)["status"] == "dryrun"
        assert db.scalar(select(Vessel)).sale_eligible
        assert change_eligibility(db, data, **args, apply=True)["status"] == "applied"
        assert change_eligibility(db, data, **args, apply=True)["status"] == "replayed"
        change_eligibility(db, data, action="restore", operator="test", reference="two", apply=True)
        assert change_eligibility(db, data, **args, apply=True)["status"] == "replayed"
        assert db.scalar(select(Vessel)).sale_eligible
        with pytest.raises(EligibilityError):
            change_eligibility(
                db, data, action="restore", operator="test", reference="one", apply=True
            )
    assert conn.scalar(select(func.count()).select_from(SaleEligibilityAudit)) == 2
    intent(checkout[0])


def test_identity_mismatch_atomic(checkout):
    _, conn, _, factory = checkout
    with factory() as db, db.begin():
        data = manifest(db)
        bad = copy.deepcopy(data["units"][0])
        bad["chip_id"] = "bcdefg2345"
        bad["url"] = "https://world.reibyrei.com/bcdefg2345"
        data["units"].append(bad)
        with pytest.raises(EligibilityError):
            change_eligibility(
                db, data, action="exclude", operator="test", reference="bad", apply=True
            )
        assert db.scalar(select(Vessel)).sale_eligible
    assert conn.scalar(select(func.count()).select_from(SaleEligibilityAudit)) == 0


def test_paid_exact_unit_recovery_is_preserved(checkout):
    order = intent(checkout[0])
    exclude(checkout[3])
    ingest(checkout[0], order)
    assert process(checkout)["status"] == "processed"
    assert checkout[1].scalar(select(Vessel.state)) == "sold"
    assert checkout[1].scalar(select(Vessel.sale_eligible)) is False
    assert checkout[1].scalar(select(Purchase.reconciliation_required)) is True


def test_packing_batch_atomic_and_eligible_control(checkout, monkeypatch):
    client, conn, settings, factory = checkout
    order = online(client)
    order["line_items"] = order["line_items"][:1]
    ingest(client, order)
    process(checkout)
    monkeypatch.setattr("app.packing.fetch_order", lambda *args: snapshot(order))
    with factory() as db, db.begin():
        unit = db.scalar(select(Vessel).where(Vessel.chip_id == "abcdef2345"))
        db.add(
            Vessel(
                chip_id="bcdefg2345",
                colorway_id=unit.colorway_id,
                edition=8,
                season=unit.season,
                birthplace=unit.birthplace,
            )
        )
    exclude(factory)
    slots = conn.execute(select(OnlineSlot.id).order_by(OnlineSlot.slot_index)).scalars().all()
    with pytest.raises(HTTPException), factory() as db, db.begin():
        pack_batch(
            db, settings, [(slots[0], "bcdefg2345"), (slots[1], "abcdef2345")], "test", "batch"
        )
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    with factory() as db, db.begin():
        result = pack_batch(db, settings, [(slots[0], "bcdefg2345")], "test", "good")
        assert result["status"] == "packed"
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 1


def test_stale_loaded_unit_refreshes(checkout):
    _, _conn, settings, factory = checkout
    with factory() as db:
        unit = db.scalar(select(Vessel).where(Vessel.chip_id == "abcdef2345"))
        # Simulate a stale ORM identity without changing the underlying committed row.
        from sqlalchemy.orm.attributes import set_committed_value

        db.execute(
            Vessel.__table__.update().values(sale_eligible=False, sale_exclusion_reason="race")
        )
        set_committed_value(unit, "sale_eligible", True)
        with pytest.raises(HTTPException) as exc:
            create_intent(db, settings, None, unit.chip_id)
        assert exc.value.status_code == 409 and not unit.sale_eligible
