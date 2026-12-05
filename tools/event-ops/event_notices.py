"""Bounded, deduplicated AW26 attendee notices. Dry-run by default; no marketing enrollment."""

import argparse
import fcntl
import html
import json
import os
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from app.invitation_reminders import try_email_lock
from app.privacy import subject_hash
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.mailer import DeliveryFailure, cipher, deliver
from app.models import RSVP, Event, Person

SLUG = "the-garden-aw26"
WINDOWS = {
    "flyer": datetime(2026, 11, 13, 15, tzinfo=UTC),
    "doors": datetime(2026, 11, 13, 22, tzinfo=UTC),
}
START = datetime(2026, 11, 13, 23, tzinfo=UTC)
END = datetime(2026, 11, 14, 3, tzinfo=UTC)
ADDRESS = "352 Troutman St, Brooklyn, NY 11237"
ART = "https://world.reibyrei.com/assets/event-mail-aw26/flyer.jpg"
MAP = "https://www.google.com/maps/search/?api=1&query=352%20Troutman%20St%2C%20Brooklyn%2C%20NY%2011237"


def now():
    return datetime.now(UTC)


def valid_event(event):
    return bool(
        event
        and event.slug == SLUG
        and event.starts_at == START
        and event.ends_at == END
        and event.state in ("announced", "open")
        and event.venue_announced
        and event.private_venue == "No Such Thing"
        and event.private_location == ADDRESS
    )


def key_for(settings, event_id, email, stage):
    return str(
        uuid5(
            NAMESPACE_URL,
            f"rei-attendee-notice-v1:{event_id}:{subject_hash(settings, email)}:{stage}",
        )
    )


def compose(settings, email, stage):
    subject = (
        "The Garden Is Today" if stage == "flyer" else "The Garden Opens at 6"
    ) + " · rei by Rei"
    intro = "See you tonight." if stage == "flyer" else "The Garden opens in one hour."
    lines = [intro, "Friday, November 13 · 6–10 PM EST", "No Such Thing", ADDRESS]
    garden = settings.base_url + "/garden/" + SLUG
    text = (
        "\n".join(lines)
        + "\n\nDirections: "
        + MAP
        + "\nThe Garden: "
        + garden
        + "\n\nEvent update for your confirmed RSVP."
    )
    image = (
        f'<img src="{ART}" alt="The Garden — Season 1 Popup, November 13, 6–10 PM, 352 Troutman St" width="560" style="display:block;width:100%;max-width:560px;height:auto;border:0;margin:0 auto 24px">'
        if stage == "flyer"
        else ""
    )
    body = "".join(f'<p style="margin:8px 0">{html.escape(line)}</p>' for line in lines)
    markup = (
        '<!doctype html><html><body style="margin:0;background:#fff;color:#0b0b0b">'
        '<table role="presentation" width="100%"><tr><td align="center" style="padding:24px 16px">'
        '<table role="presentation" width="100%" style="max-width:560px"><tr><td align="center" style="font:18px/1.5 Georgia,serif;text-align:center">'
        + image
        + body
        + f'<p style="margin:24px 0"><a href="{html.escape(MAP, quote=True)}" style="display:inline-block;background:#0b0b0b;color:white;padding:14px 28px;text-decoration:none">Get directions</a></p>'
        + f'<p><a href="{html.escape(garden, quote=True)}" style="color:#0b0b0b">The Garden</a></p>'
        + '<p style="font-size:12px;color:#666;margin-top:28px">Event update for your confirmed RSVP.</p></td></tr></table></td></tr></table></body></html>'
    )
    return {
        "from": settings.email_from,
        "to": [email],
        "subject": subject,
        "text": text,
        "html": markup,
    }


def open_ledger(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA synchronous=FULL")
    db.execute(
        "CREATE TABLE IF NOT EXISTS notices (id TEXT PRIMARY KEY, stage TEXT NOT NULL, status TEXT NOT NULL, payload TEXT, attempts INTEGER NOT NULL DEFAULT 0, next REAL NOT NULL DEFAULT 0, first REAL, provider TEXT)"
    )
    db.commit()
    return db


def run(engine, settings, stage, ledger=None, *, sender=deliver, at=None, limit=100, pace=1):
    start = WINDOWS[stage]
    moment = at or now()
    counts = {}

    def add(s):
        counts[s] = counts.get(s, 0) + 1

    if ledger and not start <= moment < start + timedelta(hours=1):
        return {"outside_window": 1}
    with Session(engine) as db:
        event = db.scalar(select(Event).where(Event.slug == SLUG))
        if not valid_event(event):
            return {"event_mismatch": 1}
        eid = event.id
        candidates = db.scalars(
            select(Person.email)
            .join(RSVP, RSVP.person_id == Person.id)
            .where(
                RSVP.event_id == eid,
                RSVP.created_at <= start,
                Person.erased_at.is_(None),
                Person.email_proven_at.is_not(None),
            )
            .order_by(Person.email)
        ).all()
    if ledger is None:
        return {"eligible_confirmed": len(candidates), "send": False}
    attempted = 0
    for email in candidates:
        key = key_for(settings, eid, email, stage)
        with Session(engine) as db, db.begin():
            event = db.scalar(select(Event).where(Event.id == eid).with_for_update())
            if not try_email_lock(db, email):
                add("busy")
                continue
            moment = at or now()
            if not start <= moment < start + timedelta(hours=1):
                add("outside_window")
                break
            person = db.scalar(
                select(Person)
                .join(RSVP, RSVP.person_id == Person.id)
                .where(
                    Person.email == email,
                    Person.erased_at.is_(None),
                    Person.email_proven_at.is_not(None),
                    RSVP.event_id == eid,
                    RSVP.created_at <= start,
                )
            )
            if not person or not valid_event(event):
                add("excluded")
                continue
            row = ledger.execute("SELECT * FROM notices WHERE id=?", (key,)).fetchone()
            if row and (row["status"] != "pending" or row["next"] > moment.timestamp()):
                add("already_handled")
                continue
            if row and row["attempts"] >= 4:
                ledger.execute("UPDATE notices SET status='failed',payload=NULL WHERE id=?", (key,))
                ledger.commit()
                add("failed")
                continue
            if row is None:
                payload = compose(settings, email, stage)
                ledger.execute(
                    "INSERT INTO notices(id,stage,status,payload) VALUES (?,?,?,?)",
                    (
                        key,
                        stage,
                        "pending",
                        cipher(settings).encrypt(json.dumps(payload).encode()).decode(),
                    ),
                )
                ledger.commit()
                row = ledger.execute("SELECT * FROM notices WHERE id=?", (key,)).fetchone()
            payload = json.loads(cipher(settings).decrypt(row["payload"].encode()))
            if set(payload) != {"from", "to", "subject", "text", "html"} or payload["to"] != [
                email
            ]:
                ledger.execute("UPDATE notices SET status='failed',payload=NULL WHERE id=?", (key,))
                ledger.commit()
                add("invalid")
                continue
            # Persist attempt before I/O. Crash/uncertain response retries exact payload and ID.
            attempts = row["attempts"] + 1
            ledger.execute(
                "UPDATE notices SET attempts=?,first=coalesce(first,?),next=? WHERE id=?",
                (attempts, moment.timestamp(), moment.timestamp() + 60 * 2**attempts, key),
            )
            ledger.commit()
            attempted += 1
            try:
                provider = sender(settings, key, payload)
            except (DeliveryFailure, OSError) as exc:
                retryable = isinstance(exc, OSError) or exc.retryable
                if not retryable or attempts >= 4:
                    ledger.execute(
                        "UPDATE notices SET status='failed',payload=NULL WHERE id=?", (key,)
                    )
                    ledger.commit()
                add("retry" if retryable and attempts < 4 else "failed")
            else:
                ledger.execute(
                    "UPDATE notices SET status='sent',payload=NULL,provider=? WHERE id=?",
                    (provider, key),
                )
                ledger.commit()
                add("sent")
        if attempted >= limit:
            break
        if pace:
            time.sleep(pace)
    return counts


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--stage", choices=WINDOWS, required=True)
    p.add_argument("--send", action="store_true")
    p.add_argument("--live", action="store_true")
    p.add_argument(
        "--state", type=Path, default=Path("/opt/rei-world/runtime/attendee-notices/ledger.sqlite3")
    )
    a = p.parse_args()
    s = Settings()
    if a.send and s.mail_backend == "resend" and not a.live:
        p.error("--live required")
    # Time gate before opening ledger or querying recipients; early/manual runs cannot send.
    if a.send and not WINDOWS[a.stage] <= now() < WINDOWS[a.stage] + timedelta(hours=1):
        if now() >= WINDOWS[a.stage] + timedelta(hours=1) and a.state.exists():
            with a.state.with_suffix(".lock").open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                ledger = open_ledger(a.state)
                try:
                    ledger.execute(
                        "UPDATE notices SET status='expired',payload=NULL WHERE stage=? AND status='pending'",
                        (a.stage,),
                    )
                    ledger.commit()
                finally:
                    ledger.close()
        print(json.dumps({"outside_window": 1}))
        return
    e = make_engine(s)
    try:
        if a.send:
            a.state.parent.mkdir(parents=True, exist_ok=True)
            with a.state.with_suffix(".lock").open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                ledger = open_ledger(a.state)
                try:
                    result = run(e, s, a.stage, ledger)
                finally:
                    ledger.close()
        else:
            result = run(e, s, a.stage)
        print(json.dumps(result))
    finally:
        e.dispose()


if __name__ == "__main__":
    main()
