"""Operator-only privacy erasure. Local database access is the authorization boundary.

One transaction per request, under the same per-email advisory lock as verification, paid-buyer
binding, marketing capture and every access notification:

1. refuse while commerce for the subject is active (nothing changes but one `refused` row);
2. delete every link and session, close claim proofs;
3. delete queued mail addressed to the subject and supersede its marketing jobs;
4. delete RSVPs and pulls; delete a person without commerce rows, otherwise anonymize it into a
   tombstone that keeps ownership and order records;
5. record counts only in the ledger, keyed by an HMAC of the address.

Retained links, mail, marketing jobs and receipts received before the erasure can never create,
bind, sign in or contact the subject again (guards in identity, packing, checkout, ownership).
Retention windows, scheduled sweeps, provider deletion and restore re-application are not here.
"""

import hashlib
import hmac
import json
from datetime import UTC, datetime

from cryptography.fernet import InvalidToken
from email_validator import EmailNotValidError, validate_email
from sqlalchemy import delete, exists, func, or_, select, text, update

from app.commerce import ReceiptUnusable, decode_receipt
from app.mailer import cipher as mail_cipher
from app.models import (
    RSVP,
    CheckoutIntent,
    ClaimProof,
    LoginSession,
    MagicLink,
    MailJob,
    MarketingContact,
    MarketingJob,
    OnlineOrder,
    OnlineSlot,
    Ownership,
    Person,
    PrivacyErasure,
    Pull,
    PullChange,
    Purchase,
    ShopifyReceipt,
)

ERASED = ("deleted", "anonymized")
PLACEHOLDER_DOMAIN = "erased.invalid"  # RFC 2606 reserved; email_validator never accepts it
FOLLOWUP = "klaviyo_profile_deletion_required"


class ErasureRejected(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class PersonErased(Exception):
    """A notification or binding reached a person who is erased; the caller must not proceed."""


def now():
    return datetime.now(UTC)


def normalized_email(value):
    try:
        return validate_email(str(value).strip(), check_deliverability=False).normalized.lower()
    except (EmailNotValidError, TypeError):
        return None


def email_lock(db, email):
    """The one per-email serialization point (identity, paid buyer, marketing, notifications)."""
    key = int(hashlib.sha256(email.encode()).hexdigest()[:15], 16)
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def subject_hash(settings, email):
    key = hashlib.sha256(
        ("privacy-erasure-v1:" + settings.app_secret.get_secret_value()).encode()
    ).digest()
    return hmac.new(key, email.encode(), hashlib.sha256).hexdigest()


def erased_since(db, settings, email, moment):
    """True when this address was erased at or after `moment` (a link or receipt time).

    Anything issued or received before the erasure is barred; later sign-ups and orders are new."""
    return bool(
        db.scalar(
            select(
                exists().where(
                    PrivacyErasure.subject_hash == subject_hash(settings, email),
                    PrivacyErasure.mode.in_(ERASED),
                    PrivacyErasure.completed_at >= moment,
                )
            )
        )
    )


def placeholder(row_id):
    return f"erased+{row_id.hex}@{PLACEHOLDER_DOMAIN}"


def label(value, limit, field):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ErasureRejected("invalid_" + field)
    return value


def reference_lock(db, reference):
    digest = hashlib.sha256(f"privacy-erasure:{reference}".encode()).digest()[:8]
    db.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": int.from_bytes(digest, "big", signed=True)},
    )


def refusal(db, settings, email, person, contact):
    """Why this subject cannot be erased now, or None. Reads only; never changes commerce."""
    # Receipts still to be processed or reviewed. Payloads are bounded by 30-day retention.
    receipts = db.scalars(
        select(ShopifyReceipt.payload).where(
            ShopifyReceipt.status.in_(["pending", "review"]),
            ShopifyReceipt.payload.is_not(None),
            ShopifyReceipt.reason != "buyer_erased",
        )
    )
    for ciphertext in receipts:
        try:
            buyer = decode_receipt(settings, ciphertext)["email"]
        except ReceiptUnusable:
            continue
        if buyer and normalized_email(buyer) == email:
            return "pending_receipt"
    if person is not None:
        if db.scalar(
            select(
                exists().where(
                    CheckoutIntent.person_id == person.id,
                    CheckoutIntent.status == "open",
                    CheckoutIntent.expires_at > now(),
                )
            )
        ):
            return "open_checkout"
        if db.scalar(
            select(
                exists().where(
                    OnlineSlot.order_id == OnlineOrder.id,
                    OnlineOrder.person_id == person.id,
                    OnlineSlot.status != "packed",
                )
            )
        ):
            return "unpacked_order"
        unclaimed = (
            select(Purchase.id)
            .outerjoin(CheckoutIntent, Purchase.intent_id == CheckoutIntent.id)
            .outerjoin(Ownership, Ownership.purchase_id == Purchase.id)
            .where(
                or_(Purchase.person_id == person.id, CheckoutIntent.person_id == person.id),
                Ownership.id.is_(None),
            )
            .limit(1)
        )
        if db.scalar(unclaimed):
            return "unclaimed_purchase"
    if contact is not None and db.scalar(
        select(
            exists().where(
                MarketingJob.contact_id == contact.id,
                MarketingJob.status == "processing",
                MarketingJob.lease_until > now(),
            )
        )
    ):
        # A leased job may be talking to the provider right now; retry after the lease.
        return "marketing_in_flight"
    return None


def cancel_mail(db, settings, email):
    """Delete queued mail addressed only to this subject.

    FOR UPDATE waits for a dispatcher holding a row during delivery: that message completes
    before the erasure does, and the row is no longer pending when the wait ends."""
    jobs = db.scalars(
        select(MailJob)
        .where(MailJob.status == "pending", MailJob.payload.is_not(None))
        .order_by(MailJob.id)
        .with_for_update()
    ).all()
    doomed = []
    for job in jobs:
        try:
            body = json.loads(mail_cipher(settings).decrypt(job.payload.encode()))
            recipients = body["to"]
        except (InvalidToken, ValueError, TypeError, KeyError):
            continue  # Unreadable payloads fail closed in the dispatcher.
        if isinstance(recipients, list) and [normalized_email(r) for r in recipients] == [email]:
            doomed.append(job.id)
    if doomed:
        db.execute(delete(MailJob).where(MailJob.id.in_(doomed)))
    return len(doomed)


def restricted(db, person):
    """Commerce rows that must keep pointing at this person (RESTRICT foreign keys)."""
    return any(
        db.scalar(select(exists().where(column == person.id)))
        for column in (
            CheckoutIntent.person_id,
            Purchase.person_id,
            ClaimProof.person_id,
            Ownership.person_id,
            OnlineOrder.person_id,
        )
    )


def outcome(row, **extra):
    return {
        "status": extra.pop("status", "refused" if row.mode == "refused" else "erased"),
        "mode": row.mode,
        "reference": row.reference,
        "refusal_reason": row.refusal_reason,
        "provider_followup": row.provider_followup,
        "counts": json.loads(row.counts),
        "ledger_id": str(row.id),
        **extra,
    }


def erase(db, settings, email, operator, reference):
    """Erase or anonymize one subject inside the caller's transaction; returns counts only."""
    email = normalized_email(email)
    if email is None:
        raise ErasureRejected("invalid_email")
    operator = label(operator, 100, "operator")
    reference = label(reference, 200, "reference")
    subject = subject_hash(settings, email)
    reference_lock(db, reference)
    prior = db.scalar(
        select(PrivacyErasure).where(PrivacyErasure.reference == reference).with_for_update()
    )
    if prior is not None:
        if not hmac.compare_digest(prior.subject_hash, subject):
            raise ErasureRejected("reference_conflict")
        if prior.mode != "refused":
            return outcome(prior, status="replayed")
    # Lock order everywhere: email lock, then person row, then queue rows.
    email_lock(db, email)
    person = db.scalar(
        select(Person)
        .where(Person.email == email)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    contact = db.scalar(
        select(MarketingContact).where(MarketingContact.email == email).with_for_update()
    )
    marketing_jobs = []
    if contact is not None:
        marketing_jobs = db.scalars(
            select(MarketingJob)
            .where(MarketingJob.contact_id == contact.id)
            .order_by(MarketingJob.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    row = prior or PrivacyErasure(subject_hash=subject, reference=reference)
    row.operator = operator
    row.person_id = person.id if person is not None else None
    reason = refusal(db, settings, email, person, contact)
    if reason is not None:
        row.mode, row.refusal_reason, row.counts = "refused", reason, json.dumps({})
        row.completed_at = row.provider_followup = None
        db.add(row)
        db.flush()
        return outcome(row)

    counts = {}

    def count(name, result):
        counts[name] = counts.get(name, 0) + (
            result if isinstance(result, int) else result.rowcount
        )

    count("magic_links", db.execute(delete(MagicLink).where(MagicLink.email == email)))
    count("mail_jobs", cancel_mail(db, settings, email))
    if person is not None:
        count(
            "login_sessions",
            db.execute(delete(LoginSession).where(LoginSession.person_id == person.id)),
        )
        count(
            "claim_proofs",
            db.execute(
                update(ClaimProof)
                .where(ClaimProof.person_id == person.id, ClaimProof.used_at.is_(None))
                .values(used_at=now())
            ),
        )
        count("rsvps", db.execute(delete(RSVP).where(RSVP.person_id == person.id)))
        count("pulls", db.execute(delete(Pull).where(Pull.person_id == person.id)))
        count(
            "pull_changes", db.execute(delete(PullChange).where(PullChange.person_id == person.id))
        )
    followup = None
    if contact is not None:
        live = [
            job
            for job in marketing_jobs
            if job.payload is not None
            or job.status in {"pending", "processing", "accepted", "uncertain", "blocked"}
        ]
        for job in live:
            job.status, job.payload, job.error_code = "superseded", None, "erased"
            job.lease_id = job.lease_until = None
        count("marketing_jobs", len(live))
        contact.email = placeholder(contact.id)
        contact.allowed, contact.proven_at = False, None
        count("marketing_contacts", 1)
        # A dispatched job may have reached the provider without its id coming back (lost reply,
        # purchase event, discarded completion), so any attempt counts, not only a stored id.
        if contact.provider_id or any(job.attempts > 0 for job in marketing_jobs):
            followup = FOLLOWUP
    mode = "deleted"
    if person is not None:
        if restricted(db, person):
            mode = "anonymized"
            person.email, person.name, person.city = placeholder(person.id), "", ""
            person.phone = None
            person.room_emails, person.email_proven_at = False, None
        else:
            if contact is not None and contact.person_id == person.id:
                contact.person_id = None
            db.flush()
            db.delete(person)
            row.person_id = None
        count("people", 1)
    db.flush()
    # Database clock at the end of the work: every link or receipt before this is barred.
    completed = db.scalar(select(func.clock_timestamp()))
    if mode == "anonymized":
        person.erased_at = completed
    row.mode, row.refusal_reason, row.completed_at = mode, None, completed
    row.counts = json.dumps(counts, sort_keys=True)
    row.provider_followup = followup
    db.add(row)
    db.flush()
    return outcome(row)


def report(db):
    """Aggregate counts only: no hashes, references, operators or identifiers."""
    modes = dict(
        db.execute(select(PrivacyErasure.mode, func.count()).group_by(PrivacyErasure.mode)).all()
    )
    return {
        "erasures": {mode: modes.get(mode, 0) for mode in ("deleted", "anonymized", "refused")},
        "tombstones": db.scalar(
            select(func.count()).select_from(Person).where(Person.erased_at.is_not(None))
        ),
        "provider_followups": db.scalar(
            select(func.count())
            .select_from(PrivacyErasure)
            .where(PrivacyErasure.provider_followup.is_not(None))
        ),
    }
