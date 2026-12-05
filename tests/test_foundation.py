"""Integration tests. TEST_DATABASE_URL must name a disposable migrated database."""

import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.main import create_app
from app.models import Tap, Vessel
from scripts.seed import CHIP, seed


@pytest.fixture()
def app():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail("Set TEST_DATABASE_URL to a disposable migrated PostgreSQL database")
    settings = Settings(database_url=url, app_env="test")
    app = create_app(settings)
    # All request transactions are savepoints inside one rolled-back test transaction.
    connection = app.state.engine.connect()
    outer = connection.begin()
    import app.main as module

    real_session = module.Session
    module.Session = lambda *args, **kwargs: Session(
        bind=connection, join_transaction_mode="create_savepoint"
    )
    with Session(bind=connection, join_transaction_mode="create_savepoint") as session:
        seed(session)
        session.commit()
    with TestClient(app) as client:
        yield client, connection, settings
    module.Session = real_session
    outer.rollback()
    connection.close()
    app.state.engine.dispose()


def test_public_record_and_tap(app):
    client, conn, _ = app
    before = conn.scalar(select(func.count(Tap.id)))
    response = client.get(f"/{CHIP}")
    assert response.status_code == 200
    assert "№ 007" in response.text and "Haru · orange" in response.text
    assert response.headers["cache-control"] == "no-store"
    assert conn.scalar(select(func.count(Tap.id))) == before + 1
    color = client.get("/v/sample-haru-orange")
    assert color.status_code == 200 and "№ 007" not in color.text
    assert conn.scalar(select(func.count(Tap.id))) == before + 1
    assert client.get("/healthz").json()["service"] == "rei-registry"


@pytest.mark.parametrize("path", ["/zzzzzzzzzz", "/invalid!", "/v/not-found"])
def test_unknown_is_gentle_without_tap(app, path):
    client, conn, _ = app
    before = conn.scalar(select(func.count(Tap.id)))
    response = client.get(path)
    assert response.status_code == 200
    assert "still finding its way" in response.text
    assert conn.scalar(select(func.count(Tap.id))) == before


def test_alias_logs_only_destination(app):
    client, conn, settings = app
    before = conn.scalar(select(func.count(Tap.id)))
    response = client.get(f"/r/{CHIP}", follow_redirects=False)
    assert response.status_code == 308
    assert response.headers["location"] == settings.chip_url(CHIP)
    assert conn.scalar(select(func.count(Tap.id))) == before


def test_seed_preserves_state_and_id(app):
    _, conn, _ = app
    with Session(bind=conn, join_transaction_mode="create_savepoint") as session:
        unit = seed(session)
        original_id = unit.id
        unit.state = "sold"
        session.commit()
        again = seed(session)
        assert again.id == original_id and again.state == "sold"
        assert session.scalar(select(func.count(Vessel.id))) == 1


@pytest.mark.parametrize(
    "mutation",
    [
        {"chip_id": "bad"},
        {"edition": 0},
        {"state": "invented"},
        {"chip_id": "bcdefg2345"},  # same colorway + edition
        {"edition": 8},  # same chip
        {"colorway_id": uuid4(), "edition": 8, "chip_id": "cdefgh2345"},
    ],
)
def test_database_rejects_invalid_units(app, mutation):
    _, conn, _ = app
    with Session(bind=conn, join_transaction_mode="create_savepoint") as session:
        source = session.scalar(select(Vessel).where(Vessel.chip_id == CHIP))
        values = dict(  # noqa: C408
            colorway_id=source.colorway_id,
            chip_id=CHIP,
            edition=7,
            state="unclaimed",
            season="sample",
            birthplace="sample",
        )
        values.update(mutation)
        with pytest.raises(IntegrityError), session.begin_nested():
            session.add(Vessel(**values))
            session.flush()


def test_no_personal_fields_in_tap_storage(app):
    _, conn, _ = app
    columns = (
        conn.execute(
            text("SELECT column_name FROM information_schema.columns WHERE table_name='taps'")
        )
        .scalars()
        .all()
    )
    assert set(columns) == {"id", "vessel_id", "created_at"}


def test_ready_checks_schema(app):
    client, _, _ = app
    assert client.get("/readyz").json() == {
        "status": "ready",
        "schema": "0017",
        "payment_mode": "test",
    }


def test_unavailable_database_is_safe():
    settings = Settings(
        database_url="postgresql+psycopg://rei_registry@127.0.0.1:1/missing", app_env="test"
    )
    with TestClient(create_app(settings)) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 503
        result = client.get(f"/{CHIP}")
        assert result.status_code == 503 and "registry is resting" in result.text
        assert "postgresql" not in result.text
