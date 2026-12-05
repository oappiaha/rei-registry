"""Finite, explicitly authorized AW26 purchase reminders. Dry-run default."""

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
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app import packing
from app.config import Settings
from app.db import make_engine
from app.invitation_reminders import try_email_lock
from app.mailer import DeliveryFailure, cipher, deliver, render_html
from app.models import (
    CheckoutIntent,
    Colorway,
    Event,
    EventColorway,
    OnlineOrder,
    OnlineSlot,
    Ownership,
    Person,
    Purchase,
    Vessel,
)
from app.privacy import subject_hash
from app.shopify_admin import AdminUnavailable, fetch_order, validate_order

CAMPAIGN = "rei-claim-20261116-v1"
START = datetime(2026, 11, 16, 13, tzinfo=UTC)
END = START + timedelta(hours=1)
SLUG = "the-garden-aw26"
SUBJECT = "Claim your Rei!"
INTRO = (
    "Your Rei’s are waiting to be claimed.\n"
    "Sign in with your checkout email. Tap the card that came with each Rei, "
    "then choose Claim this Rei.\n"
    "Add your name and city in You to find your Rei’s on the Atlas. You can hide them anytime."
)
FOOTER = "A reminder about your purchase from rei by Rei."
ROOT = Path("/opt/rei-world/runtime/claim-reminders-20261116")
MAX_RECIPIENTS = 100
LEGACY_INTRO = INTRO


def use_campaign(name):
    """Only the two owner-authorized rounds; no recurring or arbitrary-date sends."""
    global CAMPAIGN, START, END, ROOT, INTRO
    if name not in {"20261116", "20261120"}:
        raise Blocked("unknown_campaign")
    CAMPAIGN = f"rei-claim-{name}-v1"
    START = datetime(2026, 11, int(name[-2:]), 13, tzinfo=UTC)
    END = START + timedelta(hours=1)
    ROOT = Path(f"/opt/rei-world/runtime/claim-reminders-{name}")
    INTRO = (
        LEGACY_INTRO
        if name == "20261116"
        else (
            "Your Rei’s are waiting to be claimed.\n"
            "Tap the card that came with your Rei. Sign in with your checkout email, "
            "then choose Claim this Rei.\n"
            "Choose your city to see your Rei on the Atlas. You can hide it anytime."
        )
    )


class Blocked(Exception):
    """Sanitized failure: never expose addresses, payloads or API credentials."""


def now():
    return datetime.now(UTC)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def compose(settings, email):
    link = settings.base_url + "/login"
    return {
        "from": settings.email_from,
        "to": [email],
        "subject": SUBJECT,
        "text": INTRO + "\n\nOpen your Rei’s: " + link + "\n\n" + FOOTER,
        "html": render_html(
            SUBJECT, INTRO, link, settings.base_url, cta="Open your Rei’s", footer=FOOTER
        ),
    }


def content_hash(settings):
    return sha(
        json.dumps(
            compose(settings, "recipient@example.invalid"), sort_keys=True, ensure_ascii=False
        ).encode()
    )


def key_for(settings, email):
    return str(uuid5(NAMESPACE_URL, CAMPAIGN + ":" + subject_hash(settings, email)))


def event_colors(db):
    event = db.scalar(select(Event).where(Event.slug == SLUG))
    if event is None:
        raise Blocked("event_missing")
    return set(
        db.scalars(select(EventColorway.colorway_id).where(EventColorway.event_id == event.id))
    )


def person_items(db, person):
    # Slot identity remains stable if a card is assigned between freeze and send.
    slots = db.scalars(
        select(OnlineSlot).join(OnlineOrder).where(OnlineOrder.person_id == person.id)
    )
    legacy = db.scalars(
        select(Purchase)
        .join(CheckoutIntent)
        .where(CheckoutIntent.person_id == person.id, Purchase.slot_id.is_(None))
    )
    return [{"kind": "slot", "id": str(s.id)} for s in slots] + [
        {"kind": "purchase", "id": str(p.id)} for p in legacy
    ]


def eligible_items(db, settings, person, items):
    allowed = event_colors(db)
    eligible, reasons, checked = [], Counter(), {}
    for ref in items:
        purchase = None
        if ref["kind"] == "slot":
            slot = db.get(OnlineSlot, UUID(ref["id"]))
            order = db.get(OnlineOrder, slot.order_id) if slot else None
            if order is None or order.person_id != person.id:
                reasons["wrong_buyer"] += 1
                continue
            purchase = db.scalar(select(Purchase).where(Purchase.slot_id == slot.id))
            color = db.scalar(
                select(Colorway).where(Colorway.shopify_variant_id == slot.variant_id)
            )
            if slot.status not in {"awaiting_packing", "packed"} or (
                slot.status == "packed" and purchase is None
            ):
                reasons["held_or_review"] += 1
                continue
            if purchase and purchase.person_id != person.id:
                reasons["wrong_buyer"] += 1
                continue
            check_key = ("slot", order.id)
        elif ref["kind"] == "purchase":
            purchase = db.get(Purchase, UUID(ref["id"]))
            intent = (
                db.get(CheckoutIntent, purchase.intent_id)
                if purchase and purchase.intent_id
                else None
            )
            if intent is None or intent.person_id != person.id:
                reasons["wrong_buyer"] += 1
                continue
            unit = db.get(Vessel, purchase.vessel_id)
            color = db.get(Colorway, unit.colorway_id)
            check_key = ("purchase", purchase.id)
        else:
            raise Blocked("invalid_item_kind")
        if color is None or color.id not in allowed:
            reasons["outside_event"] += 1
            continue
        if (
            color.slug.startswith("payment-rehearsal-")
            or color.shopify_variant_id == 68043341267261
        ):
            reasons["rehearsal"] += 1
            continue
        if purchase and db.scalar(select(Ownership.id).where(Ownership.purchase_id == purchase.id)):
            reasons["claimed"] += 1
            continue
        if check_key not in checked:
            if ref["kind"] == "slot":
                reason = packing.reconcile_slot(db, settings, slot)
            elif purchase.shop != settings.shopify_shop_domain:
                reason = "shop_mismatch"
            else:
                try:
                    reason = packing.stored_mode_mismatch(
                        db, settings, purchase.receipt_id, "live_order_requires_review"
                    ) or validate_order(
                        settings,
                        fetch_order(settings, purchase.order_id),
                        intent,
                        purchase.line_id,
                        unit.chip_id,
                        purchase.order_id,
                    )
                except AdminUnavailable as exc:
                    reason = str(exc)
            if reason.startswith("admin_"):
                raise Blocked("payment_provider_unavailable")
            checked[check_key] = reason
        if checked[check_key] == "eligible":
            eligible.append(ref)
        else:
            reasons[checked[check_key]] += 1
    return eligible, dict(reasons)


def discover(engine, settings):
    targets, excluded = [], Counter()
    with Session(engine) as db, db.begin():
        db.execute(text("SET TRANSACTION READ ONLY"))
        for person in db.scalars(
            select(Person).where(Person.erased_at.is_(None)).order_by(Person.email)
        ):
            refs = person_items(db, person)
            if not refs:
                continue
            items, reasons = eligible_items(db, settings, person, refs)
            excluded.update(reasons)
            if items:
                targets.append(
                    {
                        "person_id": str(person.id),
                        "email": person.email,
                        "items": items,
                        "email_proven": bool(person.email_proven_at),
                    }
                )
    if not 0 < len(targets) <= MAX_RECIPIENTS:
        raise Blocked("audience_size")
    plan = {
        "campaign": CAMPAIGN,
        "created_at": now().isoformat(),
        "start": START.isoformat(),
        "end": END.isoformat(),
        "content_hash": content_hash(settings),
        "recipients": targets,
    }
    validate_plan(plan, settings)
    return plan, dict(excluded)


def validate_plan(plan, settings):
    if (
        plan["campaign"] != CAMPAIGN
        or plan["start"] != START.isoformat()
        or plan["end"] != END.isoformat()
        or plan["content_hash"] != content_hash(settings)
    ):
        raise Blocked("plan_mismatch")
    rows = plan["recipients"]
    if not 0 < len(rows) <= MAX_RECIPIENTS or len({r["email"] for r in rows}) != len(rows):
        raise Blocked("audience_size_or_duplicates")
    for row in rows:
        UUID(row["person_id"])
        email = row["email"]
        if email != email.strip().lower() or "@" not in email or any(x in email for x in "\r\n"):
            raise Blocked("invalid_recipient")
        if not row["items"] or len({(i["kind"], i["id"]) for i in row["items"]}) != len(
            row["items"]
        ):
            raise Blocked("invalid_items")


def write_plan(path, settings, plan):
    data = cipher(settings).encrypt(json.dumps(plan, sort_keys=True).encode())
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
    return sha(data)


def read_plan(path, settings, expected):
    data = path.read_bytes()
    if sha(data) != expected:
        raise Blocked("plan_hash_mismatch")
    plan = json.loads(cipher(settings).decrypt(data))
    validate_plan(plan, settings)
    return plan


def provider_preflight(settings, plan, client=None):
    if settings.mail_backend == "local":
        return set(), set()
    suppressed, prior = set(), set()
    with client or httpx.Client(
        timeout=10,
        headers={"Authorization": "Bearer " + settings.resend_api_key.get_secret_value()},
    ) as api:

        def get(path, params=None):
            response = api.get("https://api.resend.com" + path, params=params)
            if response.status_code != 200:
                raise Blocked("provider_preflight_http_" + str(response.status_code))
            return response.json()

        usage = get("/usage")["emails"]
        for period in ("daily", "monthly"):
            cap = usage[period]["limit"]
            if cap is not None and cap - usage[period]["used"] < len(plan["recipients"]):
                raise Blocked("provider_quota")
        for endpoint in ("/suppressions", "/emails"):
            after = None
            for _ in range(100):
                time.sleep(0.2)
                response = get(endpoint, {"limit": 100, **({"after": after} if after else {})})
                rows = response["data"]
                for row in rows:
                    if endpoint == "/suppressions":
                        suppressed.add(row["email"].strip().lower())
                    elif row["subject"] == SUBJECT and datetime.fromisoformat(
                        row["created_at"]
                    ) >= datetime.fromisoformat(plan["created_at"]):
                        prior.update(email.strip().lower() for email in row["to"])
                if not response["has_more"]:
                    break
                if not rows or rows[-1]["id"] == after:
                    raise Blocked("provider_pagination")
                if endpoint == "/emails" and datetime.fromisoformat(
                    rows[-1]["created_at"]
                ) < datetime.fromisoformat(plan["created_at"]):
                    break
                after = rows[-1]["id"]
            else:
                raise Blocked("provider_pagination")
    return suppressed, prior


def open_ledger(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    ledger = sqlite3.connect(path)
    ledger.row_factory = sqlite3.Row
    ledger.execute("PRAGMA synchronous=FULL")
    ledger.execute(
        "CREATE TABLE IF NOT EXISTS sends (id TEXT PRIMARY KEY, status TEXT NOT NULL, "
        "attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts<=1), provider TEXT, error TEXT, "
        "attempted_at TEXT, payload_hash TEXT)"
    )
    ledger.commit()
    return ledger


def submit_once(ledger, settings, email, *, sender=deliver):
    key = key_for(settings, email)
    payload = compose(settings, email)
    if ledger.execute("SELECT 1 FROM sends WHERE id=?", (key,)).fetchone():
        return "already_handled"
    ledger.execute(
        "INSERT INTO sends(id,status,attempts,attempted_at,payload_hash) VALUES (?,?,?,?,?)",
        (
            key,
            "attempting",
            1,
            now().isoformat(),
            sha(json.dumps(payload, sort_keys=True).encode()),
        ),
    )
    ledger.commit()  # A crash after this point can never trigger a second submission.
    try:
        provider = sender(settings, key, payload)
    except (DeliveryFailure, OSError) as exc:
        code = exc.code if isinstance(exc, DeliveryFailure) else "transport"
        ledger.execute("UPDATE sends SET status='unresolved',error=? WHERE id=?", (code, key))
        ledger.commit()
        return "unresolved"
    ledger.execute("UPDATE sends SET status='accepted',provider=? WHERE id=?", (provider, key))
    ledger.commit()
    return "accepted"


def run(
    engine,
    settings,
    plan,
    ledger=None,
    *,
    at=None,
    sender=deliver,
    preflight=provider_preflight,
    pace=1,
):
    validate_plan(plan, settings)
    if ledger is not None and not START <= (at or now()) < END:
        return {"outside_window": 1}
    suppressed, prior = preflight(settings, plan)
    counts = Counter()
    for recipient in plan["recipients"]:
        email = recipient["email"]
        if (
            ledger is not None
            and ledger.execute(
                "SELECT 1 FROM sends WHERE id=?", (key_for(settings, email),)
            ).fetchone()
        ):
            counts["already_handled"] += 1
            continue
        if email in suppressed or email in prior:
            counts["suppressed" if email in suppressed else "prior_campaign"] += 1
            continue
        with Session(engine) as db, db.begin():
            db.execute(text("SET TRANSACTION READ ONLY"))
            if not try_email_lock(db, email):
                counts["busy"] += 1
                continue
            claim_key = int(
                hashlib.sha256(("claim-lock:" + recipient["person_id"]).encode()).hexdigest()[:15],
                16,
            )
            if not db.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": claim_key}):
                counts["busy"] += 1
                continue
            person = db.get(Person, UUID(recipient["person_id"]))
            if person is None or person.erased_at is not None or person.email != email:
                counts["erased_or_changed"] += 1
                continue
            items, _ = eligible_items(db, settings, person, recipient["items"])
            if not items:
                counts["no_unclaimed_purchase"] += 1
                continue
            if ledger is None:
                counts["eligible_buyers"] += 1
                counts["eligible_units"] += len(items)
                continue
            if not START <= (at or now()) < END:
                counts["outside_window"] += 1
                break
            result = submit_once(ledger, settings, email, sender=sender)
            counts[result] += 1
        if result == "unresolved":
            break  # Do not continue a batch into a provider outage.
        if pace:
            time.sleep(pace)
    return dict(counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", choices=["20261116", "20261120"], default="20261116")
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--plan-sha")
    args = parser.parse_args()
    use_campaign(args.campaign)
    args.root = args.root or ROOT
    os.umask(0o077)
    if args.prepare and args.send:
        parser.error("prepare and send are separate")
    # Earliest guard: manual early runs do not query recipients or open a ledger.
    if args.send and not START <= now() < END:
        print(json.dumps({"outside_window": 1, "emails_sent": 0}))
        return
    settings = Settings()
    if settings.mail_backend != "local":
        if (
            settings.app_env != "production"
            or settings.base_url != "https://world.reibyrei.com"
            or settings.shopify_payment_mode != "live"
        ):
            raise Blocked("environment_mismatch")
        if args.send and not args.live:
            raise Blocked("live_flag_required")
    engine = make_engine(settings)
    try:
        if args.prepare:
            plan, excluded = discover(engine, settings)
            suppressed, prior = provider_preflight(settings, plan)
            plan["recipients"] = [
                r for r in plan["recipients"] if r["email"] not in suppressed | prior
            ]
            validate_plan(plan, settings)
            args.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            plan_hash = write_plan(args.root / "audience.enc", settings, plan)
            print(
                json.dumps(
                    {
                        "frozen_buyers": len(plan["recipients"]),
                        "units": sum(len(r["items"]) for r in plan["recipients"]),
                        "unverified_buyers": sum(not r["email_proven"] for r in plan["recipients"]),
                        "excluded": excluded,
                        "plan_sha": plan_hash,
                        "emails_sent": 0,
                    }
                )
            )
            return
        if not args.plan_sha:
            parser.error("--plan-sha required")
        plan = read_plan(args.root / "audience.enc", settings, args.plan_sha)
        if not args.send:
            print(
                json.dumps(
                    {
                        "dry_run": run(engine, settings, plan),
                        "subject": SUBJECT,
                        "at": START.isoformat(),
                        "emails_sent": 0,
                    }
                )
            )
            return
        with (args.root / "send.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            ledger = open_ledger(args.root / "ledger.sqlite3")
            try:
                print(json.dumps(run(engine, settings, plan, ledger)), flush=True)
            finally:
                ledger.close()
    finally:
        engine.dispose()


if __name__ == "__main__":
    try:
        main()
    except Blocked as exc:
        print(json.dumps({"blocked": str(exc), "no_blind_retry": True}), flush=True)
        raise SystemExit(2) from None
    except Exception:  # noqa: BLE001 — scheduler logs must never expose private provider responses.
        print(json.dumps({"blocked": "unexpected_error", "no_blind_retry": True}), flush=True)
        raise SystemExit(2) from None
