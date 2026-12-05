"""Read-only HTTP checks except a single intentional minimal tap."""

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.models import Tap

settings = Settings()
engine = make_engine(settings)
with Session(engine) as session, httpx.Client(base_url=settings.base_url) as client:
    before = session.scalar(select(func.count(Tap.id)))
    assert client.get("/readyz").json() == {"status": "ready", "schema": "0004"}
    assert client.get("/healthz").json()["version"] == "0.1.0"
    alias = client.get("/r/abcdef2345")
    assert alias.status_code == 308
    assert alias.headers["location"] == settings.chip_url_base + "/abcdef2345"
    known = client.get("/abcdef2345")
    assert known.status_code == 200 and "№ 007" in known.text
    assert "Haru · orange" in known.text
    assert known.headers["cache-control"] == "no-store"
    for path in ("/zzzzzzzzzz", "/invalid!", "/v/not-found"):
        unknown = client.get(path)
        assert unknown.status_code == 200 and "still finding its way" in unknown.text
    color = client.get("/v/sample-haru-orange")
    assert color.status_code == 200 and "№ 007" not in color.text
    assert client.get("/.env").status_code == 200
    assert "DATABASE_URL" not in client.get("/.env").text
    for path in ("/static/../.env", "/static/missing.png"):
        assert client.get(path).status_code in (200, 404)
    assert client.post("/abcdef2345").status_code == 405
    session.expire_all()
    after = session.scalar(select(func.count(Tap.id)))
    assert after == before + 1
    print(
        f"PASS: live service 0.1.0/schema 0004, pages, redirect, malformed links, POST rejection; taps {before} -> {after}"
    )
engine.dispose()
