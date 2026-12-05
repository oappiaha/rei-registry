"""Real PostgreSQL + subprocess CLI acceptance; never uses the main database."""

import copy
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.catalog import CatalogError, edit_catalog, export_catalog, load_draft
from app.db import Base
from app.models import Colorway, Style, Vessel

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def catalog_db():
    # Explicit opt-in admin URL must target local postgres maintenance DB.
    admin_url = os.environ.get("CATALOG_TEST_ADMIN_URL")
    if not admin_url:
        pytest.skip("set CATALOG_TEST_ADMIN_URL to isolated local PostgreSQL admin URL")
    info = psycopg.conninfo.conninfo_to_dict(admin_url)
    assert info.get("host") in ("127.0.0.1", "localhost")
    assert info.get("dbname") == "postgres"
    name = "catalog_test_" + uuid4().hex
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    info["dbname"] = name
    url = f"postgresql+psycopg://{info.get('user', 'rei')}@{info['host']}:{info.get('port', '55432')}/{name}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    try:
        yield engine, url
    finally:
        engine.dispose()
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def exported(engine):
    with Session(engine) as db, db.begin():
        return export_catalog(db)


def fresh(engine):
    draft = exported(engine)
    draft["styles"] = [
        {
            "id": None,
            "product_handle": "rei-mini",
            "style_name": "Mini bag",
            "colorways": [
                {
                    "id": None,
                    "colorway_slug": "rei-mini-cherry",
                    "colorway_name": "Cherry",
                    "photo_path": "/static/red.png",
                    "hex": "#bc1234",
                    "designer_notes": "AW26",
                    "price_cents": 20000,
                    "currency": "USD",
                }
            ],
        }
    ]
    return draft


def cli(url, *args, cwd=ROOT):
    env = {key: os.environ[key] for key in ("PATH", "HOME", "TMPDIR") if key in os.environ}
    env["PYTHONPATH"] = str(ROOT)
    result = subprocess.run(
        [sys.executable, "-m", "scripts.catalog", "--database-url", url, *map(str, args)],
        cwd=cwd,
        env=env,
        capture_output=True,
        check=False,
        text=True,
    )
    return result


def snapshot(engine):
    with engine.connect() as conn:
        return {
            table.name: conn.execute(
                text(
                    f'SELECT row_to_json(t)::text FROM "{table.name}" t ORDER BY row_to_json(t)::text'
                )
            )
            .scalars()
            .all()
            for table in Base.metadata.sorted_tables
            if table.name not in ("styles", "colorways")
        }


def test_real_cli_lifecycle_atomicity_and_preservation(catalog_db, tmp_path):
    engine, url = catalog_db
    document = fresh(engine)
    file = tmp_path / "draft.json"

    def submit(data, commit=False, ok=True):
        file.write_text(json.dumps(data))
        result = cli(url, "apply", file, *(["--apply"] if commit else []))
        assert (result.returncode == 0) == ok, result.stderr
        return result

    before = exported(engine)
    assert cli(url, "list").returncode == 0
    submit(document)
    assert exported(engine) == before
    file.write_text(json.dumps(document))
    assert cli(url, "validate", file).returncode == 0
    submit(document, True)
    created = exported(engine)
    with Session(engine) as db, db.begin():
        style = db.scalar(select(Style))
        color = db.scalar(select(Colorway))
        assert style.shopify_product_id is None and color.shopify_variant_id is None
        assert db.scalar(select(text("count(*)")).select_from(Vessel)) == 0
        # A real physical piece and complete ownership chain must survive edits unchanged.
        unit = Vessel(
            colorway_id=color.id,
            chip_id="abcdef2345",
            edition=1,
            state="claimed",
            season="AW26",
            birthplace="Test",
        )
        db.add(unit)
        db.flush()
        person, receipt, intent, purchase = [uuid4() for _ in range(4)]
        db.execute(
            text(
                "INSERT INTO people (id,email,name,city,source,room_emails) VALUES (:id,'catalog@example.test','Test','Test','test',false)"
            ),
            {"id": person},
        )
        db.execute(
            text(
                "INSERT INTO shopify_receipts (id,shop,delivery_id,topic,api_version,body_hash,order_id,status,reason,expires_at) VALUES (:id,'fixture','fixture','test','test','hash',1,'processed','test',now())"
            ),
            {"id": receipt},
        )
        db.execute(
            text(
                "INSERT INTO checkout_intents (id,token_hash,person_id,vessel_id,shop,variant_id,currency,price_cents,expires_at) VALUES (:id,'hash',:person,:unit,'fixture',1,'USD',20000,now())"
            ),
            {"id": intent, "person": person, "unit": unit.id},
        )
        db.execute(
            text(
                "INSERT INTO purchases (id,shop,order_id,line_id,intent_id,vessel_id,receipt_id,business_hash) VALUES (:id,'fixture',1,1,:intent,:unit,:receipt,'hash')"
            ),
            {"id": purchase, "intent": intent, "unit": unit.id, "receipt": receipt},
        )
        db.execute(
            text(
                "INSERT INTO ownerships (id,vessel_id,purchase_id,person_id) VALUES (:id,:unit,:purchase,:person)"
            ),
            {"id": uuid4(), "unit": unit.id, "purchase": purchase, "person": person},
        )
    physical = snapshot(engine)
    assert "stale" in submit(document, True, ok=False).stderr
    submit(created, True)  # fresh replay is a no-op
    assert exported(engine) == created
    edit = copy.deepcopy(created)
    edit["styles"][0]["style_name"] = "Shoulder bag"
    child = edit["styles"][0]["colorways"][0]
    child.update(
        colorway_name="Rose",
        photo_path="/static/pink.png",
        hex="#ff8899",
        designer_notes="Edited",
        price_cents=21000,
    )
    submit(edit, True)
    edited = exported(engine)
    assert edited["styles"][0]["colorways"][0]["designer_notes"] == "Edited"
    assert snapshot(engine) == physical
    submit(edit, True, ok=False)
    # Earlier valid edits plus a later invalid immutable identifier must all roll back.
    broken = copy.deepcopy(edited)
    broken["styles"][0]["style_name"] = "Must roll back"
    extra = copy.deepcopy(broken["styles"][0]["colorways"][0])
    extra["colorway_slug"] = "unknown"
    broken["styles"][0]["colorways"].append(extra)
    submit(broken, True, ok=False)
    assert exported(engine) == edited
    # Omission is not deletion.
    omitted = copy.deepcopy(edited)
    omitted["styles"] = []
    submit(omitted, True)
    assert exported(engine) == edited
    with Session(engine) as db, db.begin():
        db.scalar(select(Colorway)).shopify_variant_id = 123456
    mapped = exported(engine)
    changed = copy.deepcopy(mapped)
    changed["styles"][0]["style_name"] = "Must also roll back"
    changed["styles"][0]["colorways"][0]["price_cents"] += 1
    assert "verified mapping" in submit(changed, True, ok=False).stderr
    assert exported(engine) == mapped
    changed = copy.deepcopy(mapped)
    changed["styles"][0]["colorways"][0]["designer_notes"] = "Mapped metadata edit"
    submit(changed, True)
    assert snapshot(engine) == physical
    assert json.loads(cli(url, "export").stdout) == exported(engine)


@pytest.mark.parametrize(
    "field,value",
    [
        ("price_cents", 0),
        ("price_cents", -1),
        ("price_cents", True),
        ("price_cents", "20000"),
        ("currency", "EUR"),
        ("photo_path", "/static/no-such.png"),
        ("photo_path", "/static/../red.png"),
        ("photo_path", "/static//red.png"),
        ("photo_path", "https://example.test/red.png"),
        ("photo_path", "/static/red.png?x=1"),
        ("photo_path", "/static/%72ed.png"),
        ("photo_path", "/etc/passwd"),
        ("variant_id", 123),
        ("units", []),
    ],
)
def test_strict_input(catalog_db, field, value):
    data = fresh(catalog_db[0])
    data["styles"][0]["colorways"][0][field] = value
    with pytest.raises(ValueError):
        load_draft(json.dumps(data))


def test_external_review_duplicate_keys_schema():
    with pytest.raises(CatalogError, match="rei-bulk-review"):
        load_draft('{"kind":"rei-bulk-review"}')
    with pytest.raises(CatalogError, match="duplicate"):
        load_draft('{"kind":"a","kind":"b"}')
    with pytest.raises(CatalogError, match="integer"):
        load_draft('{"schema":true}')


def test_advisory_lock_and_stale_session(catalog_db):
    engine, _ = catalog_db
    draft = load_draft(json.dumps(fresh(engine)))
    with Session(engine) as db, db.begin():
        edit_catalog(db, draft, apply=True)
        with engine.connect() as second:
            assert second.scalar(text("SELECT pg_try_advisory_xact_lock(72634902)")) is False
    with Session(engine) as db, db.begin(), pytest.raises(CatalogError, match="stale"):
        edit_catalog(db, draft, apply=True)


def test_cli_ignores_dotenv_and_sanitizes_errors(catalog_db, tmp_path):
    _, url = catalog_db
    sentinel = "DO_NOT_LEAK_CATALOG_SENTINEL"
    (tmp_path / ".env").write_text(
        f"DATABASE_URL=postgresql://bad:{sentinel}@invalid.invalid/main\n"
        f"SHOPIFY_ADMIN_TOKEN={sentinel}\nAPP_SECRET={sentinel}\n"
    )
    good = cli(url, "export", cwd=tmp_path)
    assert good.returncode == 0, good.stderr
    assert json.loads(good.stdout)["styles"] == []
    bad = cli(f"postgresql+psycopg://bad:{sentinel}@127.0.0.1:1/missing", "export", cwd=tmp_path)
    assert bad.returncode == 1
    assert sentinel not in bad.stdout + bad.stderr
    assert "Traceback" not in bad.stderr


def test_color_row_lock_wait_refreshes_revision(catalog_db, tmp_path):
    engine, url = catalog_db
    with Session(engine) as db, db.begin():
        edit_catalog(db, load_draft(json.dumps(fresh(engine))), apply=True)
    draft = exported(engine)
    draft["styles"][0]["colorways"][0]["designer_notes"] = "Stale operator edit"
    file = tmp_path / "draft.json"
    file.write_text(json.dumps(draft))
    with engine.connect() as blocker, ThreadPoolExecutor(max_workers=1) as pool:
        transaction = blocker.begin()
        pid = blocker.scalar(text("SELECT pg_backend_pid()"))
        blocker.execute(text("SELECT id FROM colorways FOR UPDATE"))
        pending = pool.submit(cli, url, "apply", file, "--apply")
        try:
            deadline = time.monotonic() + 5
            blocked = False
            while time.monotonic() < deadline:
                with engine.connect() as observer:
                    blocked = observer.scalar(
                        text(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid)))"
                        ),
                        {"pid": pid},
                    )
                if blocked:
                    break
                time.sleep(0.02)
            assert blocked, "CLI must wait on the color row lock used by checkout"
            blocker.execute(text("UPDATE colorways SET designer_notes='Concurrent edit'"))
            transaction.commit()
        finally:
            if transaction.is_active:
                transaction.rollback()
        result = pending.result(timeout=12)
        assert result.returncode == 1 and "stale" in result.stderr
    assert exported(engine)["styles"][0]["colorways"][0]["designer_notes"] == "Concurrent edit"


def test_notes_limit():
    from app.catalog import ColorDraft

    fields = {
        "id": None,
        "colorway_slug": "test",
        "colorway_name": "Test",
        "photo_path": "/static/red.png",
        "hex": "#000000",
        "price_cents": 1,
        "currency": "USD",
    }
    ColorDraft(**fields, designer_notes="x" * 2000)
    with pytest.raises(ValueError):
        ColorDraft(**fields, designer_notes="x" * 2001)
