"""Bounded profile-only backfill. Run with release root on PYTHONPATH; never dispatches.
Default action is plan. Only enqueue writes DB jobs; provider access is GET-only.
"""

import argparse
import hashlib
import json
import os
import re
from pathlib import Path
from uuid import UUID

from app.privacy import email_lock
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.klaviyo import live_client
from app.marketing import MAX_OUTSTANDING, cipher, enqueue
from app.marketing_worker import ACTIVE, REVISION, membership
from app.models import RSVP, Event, MarketingConsent, MarketingContact, MarketingJob, Person


class Guard(Exception):
    pass


def require(ok, code):
    if not ok:
        raise Guard(code)


def key_for(activation, person):
    return f"backfill:{activation}:{person.id}"


def properties(db, person):
    result = {"rei_source": "verified_email", "name": person.name}
    if person.city:
        result["city"] = person.city
    latest = db.execute(
        select(Event.slug, RSVP.created_at)
        .join(RSVP, RSVP.event_id == Event.id)
        .where(RSVP.person_id == person.id)
        .order_by(RSVP.created_at.desc(), Event.slug)
        .limit(1)
    ).first()
    if latest:
        result.update(rei_event=latest.slug, rei_rsvp_at=latest.created_at.isoformat())
    return result


def local_state(db, person, contact):
    # Digest exact consent history, including historical text versions, without printing it.
    rows = db.scalars(
        select(MarketingConsent)
        .where(MarketingConsent.contact_id == contact.id)
        .order_by(MarketingConsent.revision)
    ).all()
    history = [
        {c.name: str(getattr(row, c.name)) for c in MarketingConsent.__table__.columns}
        for row in rows
    ]
    return {
        "allowed": contact.allowed,
        "room_emails": person.room_emails,
        "revision": contact.revision,
        "consent_digest": hashlib.sha256(json.dumps(history, sort_keys=True).encode()).hexdigest(),
    }


def provider_state(client, email, list_id, *, allow_missing=False):
    response = client.get(
        "/api/profiles",
        params={
            "filter": "equals(email," + json.dumps(email) + ")",
            "additional-fields[profile]": "subscriptions",
        },
        headers={"revision": REVISION, "accept": "application/vnd.api+json"},
    )
    require(response.status_code == 200, "provider_read_failed")
    body = response.json()
    rows = body.get("data")
    require(isinstance(rows, list), "provider_data_invalid")
    require(
        not body.get("links", {}).get("next") and (len(rows) == 1 or (allow_missing and not rows)),
        "provider_profile_not_unique_or_missing",
    )
    if not rows:
        return {"missing": True, "membership": "nonmember"}
    row = rows[0]
    attrs = row["attributes"]
    require(attrs["email"].lower() == email, "provider_identity_mismatch")
    subscription = attrs["subscriptions"]["email"]["marketing"]
    require(
        subscription["consent"] in {"SUBSCRIBED", "UNSUBSCRIBED", "NEVER_SUBSCRIBED"},
        "unknown_consent",
    )
    require(
        isinstance(subscription["suppression"], list)
        and isinstance(subscription["list_suppressions"], list),
        "unknown_suppression",
    )
    member = membership(client, row["id"], list_id)
    require(member in {"member", "nonmember"}, "unknown_membership")
    return {
        "properties": attrs.get("properties") or {},
        "subscriptions": attrs["subscriptions"],
        "membership": member,
    }


def provider_permission_matches(current, baseline):
    if baseline.get("missing"):
        marketing = current["subscriptions"]["email"]["marketing"]
        return (
            marketing["consent"] == "NEVER_SUBSCRIBED"
            and marketing["suppression"] == []
            and marketing["list_suppressions"] == []
            and current["membership"] == "nonmember"
        )
    return current["subscriptions"] == baseline["subscriptions"]


def save_snapshot(path, settings, data):
    # O_EXCL prevents accidentally replacing a baseline. Persist before DB commit; on crash
    # replay checks deterministic job keys and refuses ambiguous/partial state.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(cipher(settings).encrypt(json.dumps(data).encode()))
        output.flush()
        os.fsync(output.fileno())


def load_snapshot(path, settings, activation):
    data = json.loads(cipher(settings).decrypt(path.read_bytes()))
    require(
        data["activation"] == activation and data["list_id"] == settings.marketing_list_id,
        "snapshot_mismatch",
    )
    return data


def run(
    engine,
    settings,
    action,
    activation,
    snapshot,
    expected=4,
    expected_allowed=2,
    expected_members=2,
    client=None,
):
    require(bool(re.fullmatch(r"[A-Za-z0-9_-]{8,64}", activation)), "invalid_activation")
    require(1 <= expected <= 20, "invalid_bound")
    snapshot = Path(snapshot)
    require(
        settings.marketing_enabled and bool(settings.marketing_list_id), "marketing_not_configured"
    )
    with Session(engine) as db, db.begin():
        db.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {
                "key": int(
                    hashlib.sha256(("profile-backfill:" + activation).encode()).hexdigest()[:15], 16
                )
            },
        )
        if action in {"verify", "rollback"} or (action == "enqueue" and snapshot.exists()):
            baseline = load_snapshot(snapshot, settings, activation)
            results = []
            for row in baseline["rows"]:
                person = db.get(Person, UUID(row["person_id"]))
                require(person is not None, "person_missing")
                email_lock(db, person.email)
                db.refresh(person)
                contact = db.get(MarketingContact, UUID(row["contact_id"]))
                job = db.scalar(
                    select(MarketingJob)
                    .where(MarketingJob.dedupe_key == row["key"])
                    .with_for_update()
                )
                require(
                    job is not None and job.operation == "profile" and job.contact_id == contact.id,
                    "activation_not_committed_or_mismatched",
                )
                if action == "enqueue":
                    results.append({"replayed": True})
                    continue
                if action == "rollback":
                    cancelled = job.status == "pending" and job.attempts == 0
                    if cancelled:
                        job.status, job.payload = "superseded", None
                    results.append(
                        {
                            "cancelled": cancelled,
                            "already_cancelled": job.status == "superseded",
                            "cannot_undo_sent_or_attempted": job.attempts > 0
                            or job.status == "done",
                        }
                    )
                    continue
                require(
                    person.erased_at is None
                    and person.email_proven_at is not None
                    and person.email == contact.email,
                    "identity_no_longer_eligible",
                )
                provider = provider_state(client, person.email, settings.marketing_list_id)
                current = properties(db, person)
                results.append(
                    {
                        "job_done": job.status == "done",
                        "canonical_unchanged": current == row["expected"],
                        "fields_match": {
                            k: provider["properties"].get(k) == v for k, v in current.items()
                        },
                        "local_consent_unchanged": local_state(db, person, contact) == row["local"],
                        "provider_consent_suppression_unchanged": provider_permission_matches(
                            provider, row["provider"]
                        ),
                        "list_membership_unchanged": provider["membership"]
                        == row["provider"]["membership"],
                    }
                )
            return {"action": action, "profiles": len(results), "results": results}
        require(action in {"plan", "enqueue"}, "invalid_action")
        people = db.scalars(
            select(Person)
            .where(Person.erased_at.is_(None), Person.email_proven_at.is_not(None))
            .order_by(Person.email)
            .limit(expected + 1)
        ).all()
        require(len(people) == expected, "eligible_count_changed")
        rows = []
        for person in people:
            email_lock(db, person.email)
            db.refresh(person)
            require(
                person.erased_at is None and person.email_proven_at is not None, "identity_changed"
            )
            contact = db.scalar(
                select(MarketingContact).where(MarketingContact.email == person.email)
            )
            require(contact is not None and contact.person_id == person.id, "contact_not_linked")
            active = db.scalar(
                select(func.count())
                .select_from(MarketingJob)
                .where(MarketingJob.contact_id == contact.id, MarketingJob.status.in_(ACTIVE))
            )
            require(active == 0, "active_jobs_require_drain_or_review")
            outstanding = db.scalar(
                select(func.count())
                .select_from(MarketingJob)
                .where(
                    MarketingJob.contact_id == contact.id,
                    MarketingJob.payload.is_not(None),
                    MarketingJob.status.in_(ACTIVE),
                )
            )
            require(outstanding < MAX_OUTSTANDING - 1, "outbox_capacity")
            key = key_for(activation, person)
            require(
                db.scalar(select(MarketingJob.id).where(MarketingJob.dedupe_key == key)) is None,
                "activation_exists_restore_snapshot",
            )
            rows.append(
                {
                    "person_id": str(person.id),
                    "contact_id": str(contact.id),
                    "key": key,
                    "expected": properties(db, person),
                    "local": local_state(db, person, contact),
                }
            )
        require(
            sum(r["local"]["allowed"] for r in rows) == expected_allowed, "allowed_count_changed"
        )
        require(
            sum(r["local"]["room_emails"] for r in rows) == expected_allowed,
            "person_consent_count_changed",
        )
        if action == "plan":
            return {
                "action": action,
                "eligible": len(rows),
                "allowed": expected_allowed,
                "profile_jobs_to_enqueue": len(rows),
                "subscription_jobs": 0,
                "mail_jobs": 0,
            }
        require(client is not None, "provider_readback_required")
        for person, row in zip(people, rows, strict=True):
            row["provider"] = provider_state(
                client,
                person.email,
                settings.marketing_list_id,
                allow_missing=not row["local"]["allowed"] and not row["local"]["room_emails"],
            )
        require(
            sum(r["provider"]["membership"] == "member" for r in rows) == expected_members,
            "list_count_changed",
        )
        for person, row in zip(people, rows, strict=True):
            contact = db.get(MarketingContact, UUID(row["contact_id"]))
            enqueue(
                db,
                settings,
                contact,
                "profile",
                row["key"],
                {
                    "data": {
                        "type": "profile",
                        "attributes": {"email": person.email, "properties": row["expected"]},
                    }
                },
            )
            job = db.scalar(select(MarketingJob).where(MarketingJob.dedupe_key == row["key"]))
            require(job is not None and job.status == "pending", "enqueue_failed")
        save_snapshot(
            snapshot,
            settings,
            {"activation": activation, "list_id": settings.marketing_list_id, "rows": rows},
        )
        return {
            "action": action,
            "profile_jobs_enqueued": len(rows),
            "profiles_to_create": sum(bool(r["provider"].get("missing")) for r in rows),
            "subscription_jobs": 0,
            "mail_jobs": 0,
            "local_consent_unchanged": True,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=["plan", "enqueue", "verify", "rollback"], nargs="?", default="plan"
    )
    parser.add_argument("--activation", required=True)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--expected", type=int, default=4)
    parser.add_argument("--expected-allowed", type=int, default=2)
    parser.add_argument("--expected-members", type=int, default=2)
    args = parser.parse_args()
    engine = None
    try:
        settings = Settings()
        engine = make_engine(settings)
        kwargs = {
            "engine": engine,
            "settings": settings,
            "action": args.action,
            "activation": args.activation,
            "snapshot": args.snapshot,
            "expected": args.expected,
            "expected_allowed": args.expected_allowed,
            "expected_members": args.expected_members,
        }
        if args.action in {"enqueue", "verify"}:
            with live_client(settings) as client:
                result = run(**kwargs, client=client)
        else:
            result = run(**kwargs)
        print(json.dumps(result, sort_keys=True))
        if args.action == "verify":
            checks = [v for row in result["results"] for k, v in row.items() if k != "fields_match"]
            checks += [v for row in result["results"] for v in row["fields_match"].values()]
            return 0 if all(checks) else 2
        return 0
    except Guard as exc:
        print(json.dumps({"ok": False, "guard": str(exc)}))
        return 2
    except Exception:  # noqa: BLE001 - redact all external/driver errors at CLI boundary
        # Never stringify driver/provider exceptions: they can carry URLs, emails or SQL values.
        print(json.dumps({"ok": False, "guard": "unexpected_failure_details_redacted"}))
        return 2
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
