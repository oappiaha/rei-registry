"""Local-only failure/recovery proof for this repository's owned dev cluster."""

import subprocess

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.models import Tap, Vessel

settings = Settings()
expected = "postgresql+psycopg://rei_registry@127.0.0.1:55432/rei_registry_foundation"
if settings.database_url.get_secret_value() != expected:
    raise SystemExit("Recovery checks require the isolated local foundation database")
engine = make_engine(settings)
with Session(engine) as session:
    unit = session.scalar(select(Vessel).where(Vessel.chip_id == "abcdef2345"))
    unit_id, original = unit.id, unit.state
try:
    with engine.begin() as conn:
        conn.execute(update(Vessel).where(Vessel.id == unit_id).values(state="sold"))
    with httpx.Client(base_url="http://127.0.0.1:8766", timeout=10) as client:
        assert "<dd>sold</dd>" in client.get("/abcdef2345").text
        print("PASS: authoritative database change visible in live page")
        with Session(engine) as session:
            taps = session.scalar(select(func.count(Tap.id)))
        engine.dispose()
        subprocess.run(["./scripts/dev-db.sh", "stop"], check=True)
        try:
            assert client.get("/healthz").status_code == 200
            assert client.get("/readyz").status_code == 503
            response = client.get("/abcdef2345")
            assert response.status_code == 503
            assert "registry is resting" in response.text
            assert "postgresql" not in response.text
            print("PASS: database outage preserves liveness; readiness and record return safe 503")
        finally:
            subprocess.run(["./scripts/dev-db.sh", "start"], check=True)
        assert client.get("/readyz").status_code == 200
        with Session(engine) as session:
            assert session.get(Vessel, unit_id).state == "sold"
            assert session.scalar(select(func.count(Tap.id))) == taps
        assert "<dd>sold</dd>" in client.get("/abcdef2345").text
        print("PASS: database restart preserves record and taps; connection pool recovers")
finally:
    with engine.begin() as conn:
        conn.execute(update(Vessel).where(Vessel.id == unit_id).values(state=original))
    engine.dispose()
