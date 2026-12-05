"""Optional marketing journal. Contact capture never authenticates or subscribes."""

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from cryptography.fernet import Fernet
from email_validator import validate_email
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from app.models import RSVP, Event, MarketingConsent, MarketingContact, MarketingJob

MAX_PAYLOAD = 48 * 1024
MAX_OUTSTANDING = 100
RETENTION = timedelta(days=7)


def now():
    return datetime.now(UTC)


def cipher(settings):
    key = hashlib.sha256(
        ("marketing-outbox-v1:" + settings.app_secret.get_secret_value()).encode()
    ).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def contact_for(db, email):
    email = validate_email(email, check_deliverability=False).normalized.lower()
    # Same serialization boundary as identity and paid_buyer.
    key = int(hashlib.sha256(email.encode()).hexdigest()[:15], 16)
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
    contact = db.scalar(select(MarketingContact).where(MarketingContact.email == email))
    if contact is None:
        contact = MarketingContact(email=email)
        db.add(contact)
        db.flush()
    return contact


def enqueue(db, settings, contact, operation, key, body, revision=None):
    if db.scalar(select(MarketingJob.id).where(MarketingJob.dedupe_key == key)):
        return
    raw = json.dumps(body, separators=(",", ":")).encode()
    if len(raw) > MAX_PAYLOAD:
        raise ValueError("marketing_payload_limit")
    # One of 100 slots is reserved for withdrawal. Old withdrawals are compacted
    # by choice_for under the contact lock, so ordinary saturation cannot block it.
    count = db.scalar(
        select(func.count())
        .select_from(MarketingJob)
        .where(
            MarketingJob.contact_id == contact.id,
            MarketingJob.operation != "unsubscribe",
            MarketingJob.payload.is_not(None),
            MarketingJob.status.in_(["pending", "processing", "uncertain", "accepted"]),
        )
    )
    if operation != "unsubscribe" and count >= MAX_OUTSTANDING - 1:
        db.execute(
            update(MarketingJob)
            .where(
                MarketingJob.contact_id == contact.id,
                MarketingJob.operation == "profile",
                MarketingJob.status == "pending",
            )
            .values(status="superseded", payload=None)
        )
        count = db.scalar(
            select(func.count())
            .select_from(MarketingJob)
            .where(
                MarketingJob.contact_id == contact.id,
                MarketingJob.operation != "unsubscribe",
                MarketingJob.payload.is_not(None),
                MarketingJob.status.in_(["pending", "processing", "uncertain", "accepted"]),
            )
        )
    if operation != "unsubscribe" and count >= MAX_OUTSTANDING - 1:
        body_cipher, status, error = None, "failed", "outbox_capacity"
    else:
        body_cipher, status, error = cipher(settings).encrypt(raw).decode(), "pending", None
    db.execute(
        insert(MarketingJob)
        .values(
            id=uuid4(),
            contact_id=contact.id,
            operation=operation,
            dedupe_key=key,
            revision=revision,
            payload=body_cipher,
            status=status,
            error_code=error,
            expires_at=now() + RETENTION,
            next_attempt_at=now(),
        )
        .on_conflict_do_nothing(index_elements=["dedupe_key"])
    )


def profile(db, settings, contact, key, source, person=None):
    properties = {"rei_source": source}
    # Only canonical data bound to a proven email may enrich a captured profile.
    # Custom name preserves a full name without guessing given/family-name boundaries.
    if person is not None and person.email_proven_at and not person.erased_at:
        properties["name"] = person.name
        if person.city:
            properties["city"] = person.city
        latest = db.execute(
            select(Event.slug, RSVP.created_at)
            .join(RSVP, RSVP.event_id == Event.id)
            .where(RSVP.person_id == person.id)
            .order_by(RSVP.created_at.desc(), Event.slug)
            .limit(1)
        ).first()
        if latest:
            properties.update(rei_event=latest.slug, rei_rsvp_at=latest.created_at.isoformat())
    if person is not None and person.email_proven_at and not person.erased_at:
        # A retried older proof must not overwrite this newer canonical snapshot.
        # prove() holds the same email lock as dispatch before reaching this point.
        db.execute(
            update(MarketingJob)
            .where(
                MarketingJob.contact_id == contact.id,
                MarketingJob.operation == "profile",
                MarketingJob.dedupe_key.like("proof:%"),
                MarketingJob.dedupe_key != key,
                MarketingJob.status.in_(["pending", "processing"]),
            )
            .values(status="superseded", payload=None, lease_id=None, lease_until=None)
        )
    enqueue(
        db,
        settings,
        contact,
        "profile",
        key,
        {
            "data": {
                "type": "profile",
                "attributes": {
                    "email": contact.email,
                    "properties": properties,
                },
            }
        },
    )


def capture(db, settings, email, source, proof_hash, choice=None, text_version="future-rooms-v1"):
    if not settings.marketing_enabled:
        return
    contact = contact_for(db, email)
    profile(db, settings, contact, "capture:" + proof_hash, source)
    if choice is not None:
        choice_for(
            db,
            settings,
            contact,
            "grant" if choice else "declined",
            source,
            text_version,
            proof_hash=proof_hash,
        )


def choice_for(db, settings, contact, choice, source, version, proof_hash=None, proven_at=None):
    contact.revision += 1
    # A captured checkbox alone never grants; an unchecked capture is not withdrawal.
    if choice == "withdraw" or (choice == "grant" and proven_at):
        contact.allowed = choice == "grant" and proven_at is not None
    db.execute(
        update(MarketingJob)
        .where(
            MarketingJob.contact_id == contact.id,
            MarketingJob.operation.in_(
                ["subscribe", "unsubscribe"]
                if choice == "withdraw" or (choice == "grant" and proven_at)
                else ["subscribe"]
            ),
            MarketingJob.status.in_(["pending", "processing", "uncertain", "accepted", "blocked"]),
        )
        .values(status="superseded", payload=None, lease_id=None, lease_until=None)
    )
    journal = MarketingConsent(
        contact_id=contact.id,
        revision=contact.revision,
        choice=choice,
        source=source,
        text_version=version,
        proof_hash=proof_hash,
        proven_at=proven_at,
    )
    db.add(journal)
    db.flush()
    if choice == "withdraw" or (choice == "grant" and proven_at):
        operation = "unsubscribe" if choice == "withdraw" else "subscribe"
        enqueue(
            db,
            settings,
            contact,
            operation,
            f"consent:{contact.id}:{contact.revision}",
            {"email": contact.email},
            contact.revision,
        )
    return journal


def prove(db, settings, person, proof_hash):
    if not settings.marketing_enabled:
        return
    contact = contact_for(db, person.email)
    contact.person_id, contact.proven_at = person.id, person.email_proven_at
    entry = db.scalar(select(MarketingConsent).where(MarketingConsent.proof_hash == proof_hash))
    if entry and entry.contact_id == contact.id and entry.revision == contact.revision:
        entry.proven_at = person.email_proven_at
        if entry.choice == "grant":
            contact.allowed = True
            enqueue(
                db,
                settings,
                contact,
                "subscribe",
                f"consent:{contact.id}:{contact.revision}",
                {"email": contact.email},
                contact.revision,
            )
        person.room_emails = contact.allowed
    else:
        person.room_emails = contact.allowed
    profile(db, settings, contact, "proof:" + proof_hash, "verified_email", person=person)


def change_consent(db, settings, person, granted, version):
    if not settings.marketing_enabled:
        return
    contact = contact_for(db, person.email)
    # Refresh after acquiring shared email lock: concurrent identity requests cannot lose revisions.
    db.refresh(person)
    contact.person_id, contact.proven_at = person.id, person.email_proven_at
    choice_for(
        db,
        settings,
        contact,
        "grant" if granted else "withdraw",
        "account",
        version,
        proven_at=person.email_proven_at,
    )
    person.room_emails = contact.allowed


def paid(db, settings, person, payload, shop):
    if not settings.marketing_enabled:
        return
    contact = contact_for(db, person.email)
    contact.person_id, contact.proven_at = person.id, person.email_proven_at
    key = f"paid:{shop}:{payload['id']}"
    profile(db, settings, contact, key + ":profile", "paid_checkout")
    lines = [
        {
            "line_id": line["id"],
            "variant_id": line["variant_id"],
            "quantity": line["quantity"],
            "unit_price": line["price"],
        }
        for line in payload["line_items"]
    ]
    enqueue(
        db,
        settings,
        contact,
        "purchase",
        key,
        {
            "data": {
                "type": "event",
                "attributes": {
                    "unique_id": key,
                    "time": now().isoformat(),
                    "metric": {
                        "data": {"type": "metric", "attributes": {"name": "rei Paid Order"}}
                    },
                    "profile": {"data": {"type": "profile", "attributes": {"email": person.email}}},
                    "properties": {
                        "shop": shop,
                        "order_id": payload["id"],
                        "currency": payload["currency"],
                        "lines": lines,
                        "payment_source": "signed_paid_receipt",
                    },
                },
            }
        },
    )
