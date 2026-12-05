"""Explicitly authorized Nov13 recovery. Original notice ledger is never altered."""

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import event_notices as original
import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.mailer import DeliveryFailure, cipher, deliver
from app.models import RSVP, Event, Person

ROOT = Path("/opt/rei-world/runtime/doors-recovery-20261113")
SOURCE = Path("/opt/rei-world/runtime/attendee-notices/ledger.sqlite3")
SUBJECT = "The Garden Is Open · rei by Rei"
STAGE = "doors-recovery-20261113-v1"
CUTOFF = datetime(2026, 11, 13, 22, tzinfo=UTC)


def emit(x):
    print(json.dumps(x), flush=True)


def payload(settings, email):
    p = original.compose(settings, email, "doors")
    p["subject"] = SUBJECT
    for key in ("text", "html"):
        p[key] = p[key].replace(
            "The Garden opens in one hour.", "The Garden is open. See you tonight."
        )
    assert set(p) == {"from", "to", "subject", "text", "html"} and p["to"] == [email]
    assert "one hour" not in p["html"] and "No Such Thing" in p["text"]
    return p


def recovery_id(key):
    return str(uuid5(NAMESPACE_URL, STAGE + ":" + key))


def connect_api(settings):
    return httpx.Client(
        timeout=12,
        headers={"Authorization": "Bearer " + settings.resend_api_key.get_secret_value()},
    )


def recent_emails(client):
    emails = []
    after = None
    for _ in range(20):
        params = {"limit": 100}
        if after:
            params["after"] = after
        r = client.get("https://api.resend.com/emails", params=params)
        r.raise_for_status()
        body = r.json()
        rows = body.get("data", [])
        emails.extend(rows)
        if (
            not body.get("has_more")
            or not rows
            or datetime.fromisoformat(rows[-1]["created_at"]) < CUTOFF
        ):
            return emails
        after = rows[-1]["id"]
        time.sleep(0.3)
    raise RuntimeError("provider_pagination_incomplete")


def send_one(ledger, settings, key, email, sender=deliver, moment=None):
    moment = moment or datetime.now(UTC)
    rid = recovery_id(key)
    row = ledger.execute("SELECT * FROM notices WHERE id=?", (rid,)).fetchone()
    if row and (row["status"] != "pending" or row["next"] > moment.timestamp()):
        return "already_handled"
    if row is None:
        p = payload(settings, email)
        ledger.execute(
            "INSERT INTO notices(id,stage,status,payload) VALUES (?,?,?,?)",
            (rid, STAGE, "pending", cipher(settings).encrypt(json.dumps(p).encode()).decode()),
        )
        ledger.commit()
        row = ledger.execute("SELECT * FROM notices WHERE id=?", (rid,)).fetchone()
    if row["attempts"] >= 4 or (row["first"] and moment.timestamp() - row["first"] >= 23 * 3600):
        return "exhausted"
    p = json.loads(cipher(settings).decrypt(row["payload"].encode()))
    assert (
        set(p) == {"from", "to", "subject", "text", "html"}
        and p["to"] == [email]
        and p["subject"] == SUBJECT
    )
    attempts = row["attempts"] + 1
    ledger.execute(
        "UPDATE notices SET attempts=?,first=coalesce(first,?),next=? WHERE id=?",
        (attempts, moment.timestamp(), moment.timestamp() + 60 * 2**attempts, rid),
    )
    ledger.commit()
    try:
        provider = sender(settings, rid, p)
    except DeliveryFailure as exc:
        if not exc.retryable or attempts >= 4:
            ledger.execute("UPDATE notices SET status='failed',payload=NULL WHERE id=?", (rid,))
            ledger.commit()
        emit({"send_error": exc.code, "attempt": attempts})
        return "retry" if exc.retryable and attempts < 4 else "failed"
    except OSError:
        return "uncertain"
    ledger.execute(
        "UPDATE notices SET status='sent',payload=NULL,provider=? WHERE id=?", (provider, rid)
    )
    ledger.commit()
    return "sent"


def self_test():
    from tempfile import TemporaryDirectory

    s = Settings(
        app_env="test",
        mail_backend="local",
        app_secret="recovery-test-secret-32-characters",
        base_url="https://test.invalid",
    )
    with TemporaryDirectory() as tmp:
        l = original.open_ledger(Path(tmp) / "test.sqlite3")
        calls = []

        def ok(settings, key, p):
            calls.append((key, p))
            return "local:1"

        t = datetime.now(UTC)
        assert send_one(l, s, "source-a", "a@example.test", ok, t) == "sent"
        assert (
            send_one(l, s, "source-a", "a@example.test", ok, t) == "already_handled"
            and len(calls) == 1
        )
        first = []

        def uncertain(settings, key, p):
            first.append((key, p))
            raise DeliveryFailure("transport")

        assert send_one(l, s, "source-b", "b@example.test", uncertain, t) == "retry"
        assert send_one(l, s, "source-b", "b@example.test", ok, t) == "already_handled"
        assert (
            send_one(l, s, "source-b", "b@example.test", ok, t + timedelta(seconds=121)) == "sent"
        )
        assert first[0] == calls[-1]
        assert len({x[0] for x in calls}) == 2
        assert (
            l.execute("SELECT count(*) FROM notices WHERE payload IS NOT NULL").fetchone()[0] == 0
        )
        l.close()
    emit(
        {
            "self_test": "passed",
            "proof": [
                "one_send_on_replay",
                "same_key_payload_on_retry",
                "backoff",
                "single_recipient",
                "terminal_payload_purged",
            ],
        }
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    os.umask(0o077)
    s = Settings()
    assert (
        s.app_env == "production"
        and s.base_url == "https://world.reibyrei.com"
        and s.mail_backend == "resend"
    )
    if args.verify:
        l = sqlite3.connect("file:" + str(ROOT / "ledger.sqlite3") + "?mode=ro", uri=True)
        l.row_factory = sqlite3.Row
        rows = list(l.execute("SELECT status,attempts,provider FROM notices"))
        ids = {r["provider"] for r in rows if r["provider"]}
        with connect_api(s) as api:
            found = [x for x in recent_emails(api) if x["id"] in ids]
        emit(
            {
                "ledger": dict(Counter(r["status"] for r in rows)),
                "attempts": dict(Counter(r["attempts"] for r in rows)),
                "provider_found": len(found),
                "events": dict(Counter(x.get("last_event") for x in found)),
                "duplicate_recipients": len(found) - len({tuple(x.get("to") or []) for x in found}),
                "invalid_recipients": sum(
                    len(x.get("to") or []) != 1 or bool(x.get("cc")) or bool(x.get("bcc"))
                    for x in found
                ),
            }
        )
        l.close()
        return
    with connect_api(s) as api:
        r = api.get("https://api.resend.com/usage")
        r.raise_for_status()
        usage = r.json()["emails"]
        assert (
            usage["daily"]["limit"] is None
            and usage["monthly"]["limit"] - usage["monthly"]["used"] >= 147
        ), "upgrade_not_ready"
        history = recent_emails(api)
    src = sqlite3.connect("file:" + str(SOURCE) + "?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    records = {r["id"]: dict(r) for r in src.execute("SELECT * FROM notices WHERE stage='doors'")}
    src.close()
    assert (
        len(records) == 147 and len({r["provider"] for r in records.values() if r["provider"]}) == 3
    ), "source_audience_changed"
    source_hash = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    engine = make_engine(s)
    with Session(engine) as db:
        ev = db.scalar(select(Event).where(Event.slug == original.SLUG))
        assert original.valid_event(ev)
        eid = ev.id
        candidates = db.execute(
            select(Person.email, Person.id)
            .join(RSVP, RSVP.person_id == Person.id)
            .where(
                RSVP.event_id == eid,
                RSVP.created_at <= CUTOFF,
                Person.email_proven_at.is_not(None),
                Person.erased_at.is_(None),
            )
        ).all()
    targets = []
    blocked = Counter()
    for email, pid in candidates:
        key = original.key_for(s, eid, email, "doors")
        if key not in records:
            continue
        old = [
            x
            for x in history
            if x.get("subject") == "The Garden Opens at 6 · rei by Rei"
            and x.get("to") == [email]
            and datetime.fromisoformat(x["created_at"]) >= CUTOFF
        ]
        rec = records[key]
        if rec["provider"] and not any(x["id"] == rec["provider"] for x in old):
            blocked["missing_provider_proof"] += 1
            continue
        if any(x.get("last_event") != "failed" for x in old):
            blocked["prior_delivery_or_nonretryable"] += 1
            continue
        targets.append((key, email, pid))
    assert len({x[0] for x in targets}) == len(targets)
    emit(
        {
            "dry_run": not args.send,
            "original_audience": len(records),
            "eligible": len(targets),
            "blocked": dict(blocked),
            "daily_cap": usage["daily"]["limit"],
            "subject": SUBJECT,
        }
    )
    if not args.send:
        engine.dispose()
        return
    assert len(targets) + sum(blocked.values()) == 147, "audience_not_fully_reconciled"
    assert datetime(2026, 11, 13, 23, tzinfo=UTC) <= datetime.now(UTC) < original.END, (
        "outside_recovery_window"
    )
    ROOT.mkdir(parents=True, exist_ok=True)
    counts = Counter()
    with (ROOT / "send.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ledger = original.open_ledger(ROOT / "ledger.sqlite3")
        for idx, (key, email, pid) in enumerate(sorted(targets), 1):
            if datetime.now(UTC) >= original.END:
                counts["event_closed"] += 1
                break
            with Session(engine) as db, db.begin():
                event = db.scalar(select(Event).where(Event.id == eid).with_for_update())
                if not original.try_email_lock(db, email):
                    counts["busy"] += 1
                    continue
                person = db.scalar(
                    select(Person)
                    .join(RSVP, RSVP.person_id == Person.id)
                    .where(
                        Person.id == pid,
                        Person.email == email,
                        Person.email_proven_at.is_not(None),
                        Person.erased_at.is_(None),
                        RSVP.event_id == eid,
                        RSVP.created_at <= CUTOFF,
                    )
                )
                if not person or not original.valid_event(event):
                    counts["excluded"] += 1
                    continue
                result = send_one(ledger, s, key, email)
                counts[result] += 1
            if idx % 10 == 0 or idx == len(targets):
                emit({"progress": idx, "total": len(targets), "counts": dict(counts)})
            if result in ("sent", "retry", "failed", "uncertain"):
                time.sleep(1)
            if result in ("failed", "retry", "uncertain"):
                emit({"stopped_for_provider_error": True})
                break
        ledger.close()
    assert source_hash == hashlib.sha256(SOURCE.read_bytes()).hexdigest(), "original_ledger_changed"
    emit({"finished": dict(counts), "source_unchanged": True})
    engine.dispose()


if __name__ == "__main__":
    main()
