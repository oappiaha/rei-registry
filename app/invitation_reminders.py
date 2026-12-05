"""Two bounded invitation reminders, with send-time eligibility and durable mail IDs.

The ordinary mail dispatcher excludes reminder:* jobs. This dispatcher uses the
same event -> email -> row lock order as confirmation, retaining locks through
bounded provider I/O. A reminder is an alias of the original one-use link.
"""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from cryptography.fernet import InvalidToken
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.events import render_night
from app.mailer import DeliveryFailure, cipher, deliver, queue_mail
from app.models import RSVP, Event, MagicLink, MailJob, Person
from app.privacy import erased_since, subject_hash
from app.reminder_tokens import issue

TEST_EMAILS = frozenset({"reibyrei@gmail.com", "ooappiahagyeman@gmail.com"})
STAGES = ("24h", "event_day")
GAP = timedelta(hours=24)


def try_email_lock(db, email):
    # Do not wait behind erasure while holding the event row: signed-in routes may
    # hold person -> event, and erasure holds email -> person. Skip this cycle instead.
    key = int(hashlib.sha256(email.encode()).hexdigest()[:15], 16)
    return db.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key})


def now():
    return datetime.now(UTC)


def job_id(settings, event_id, email, stage):
    return uuid5(
        NAMESPACE_URL, f"rei-reminder-v1:{event_id}:{subject_hash(settings, email)}:{stage}"
    )


def latest_link(db, event_id, email):
    return db.scalar(
        select(MagicLink)
        .where(
            MagicLink.event_id == event_id,
            MagicLink.email == email,
            MagicLink.purpose == "rsvp",
        )
        .order_by(MagicLink.created_at.desc(), MagicLink.token_hash)
        .limit(1)
    )


def eligible(db, settings, event, email, moment):
    if (
        not event
        or event.state != "announced"
        or not event.accepting_rsvps
        or moment >= event.starts_at
    ):
        return None, "event_unavailable"
    link = latest_link(db, event.id, email)
    if not link or link.used_at or not link.pending_name or not link.pending_city:
        return None, "no_pending_invitation"
    if erased_since(db, settings, email, link.created_at):
        return None, "erased"
    person = db.scalar(select(Person).where(Person.email == email))
    if person and (
        person.erased_at
        or db.scalar(
            select(RSVP.id).where(
                RSVP.person_id == person.id,
                RSVP.event_id == event.id,
            )
        )
    ):
        return None, "confirmed_or_erased"
    if moment < link.created_at + GAP:
        return None, "recent_request"
    return link, None


def stage_at(event, moment, day_hour):
    local = moment.astimezone(ZoneInfo(event.timezone))
    day = event.starts_at.astimezone(ZoneInfo(event.timezone)).date()
    if local.date() == day:
        return "event_day" if local.hour >= day_hour else None
    return "24h" if local.date() < day else None


def reserve(engine, settings, event_slug, email, *, day_hour=10, apply=False, at=None):
    """One transaction per candidate. Dry-run never queues, renews or sends anything."""
    moment = at or now()
    with Session(engine) as db, db.begin():
        event = db.scalar(select(Event).where(Event.slug == event_slug).with_for_update())
        if not try_email_lock(db, email):
            return {"status": "excluded", "reason": "busy"}
        moment = at or now()  # Refresh after lock waits, including the event opening boundary.
        link, reason = eligible(db, settings, event, email, moment)
        if reason:
            return {"status": "excluded", "reason": reason}
        stage = stage_at(event, moment, day_hour)
        if stage is None:
            return {"status": "excluded", "reason": "outside_window"}
        key = job_id(settings, event.id, email, stage)
        if db.get(MailJob, key):
            return {"status": "excluded", "reason": "already_reserved"}
        other = db.get(MailJob, job_id(settings, event.id, email, STAGES[1 - STAGES.index(stage)]))
        if other:
            # Failed/ambiguous delivery still counts for spacing; never blast a second stage.
            last = last_possible_delivery(other)
            if other.status == "pending" or moment < last + GAP:
                return {"status": "excluded", "reason": "reminder_gap"}
        if not apply:
            return {"status": "eligible", "stage": stage}
        # Keep the same pending choice, one-use state and privacy provenance. An expired
        # original can be renewed by a reminder, but never past the event opening.
        link.expires_at = min(moment + timedelta(days=7), event.starts_at)
        job = queue_mail(
            db,
            settings,
            email,
            issue(settings, link),
            purpose="reminder_" + stage,
            context={"event": event.name, "when": render_night(event)},
            confirm_room_emails=bool(link.pending_consent),
        )
        job.id = key
        job.created_at = job.next_attempt_at = moment
        job.error_code = "reminder:pending"
        payload = json.loads(cipher(settings).decrypt(job.payload.encode()))
        payload["_reminder"] = {"event": str(event.id), "source": link.token_hash, "stage": stage}
        job.payload = cipher(settings).encrypt(json.dumps(payload).encode()).decode()
        return {"status": "reserved", "stage": stage}


def last_possible_delivery(job):
    return job.sent_at or max(
        job.created_at, job.first_attempt_at or job.created_at, job.next_attempt_at
    )


def cancel(job, reason, moment):
    # Conservatively space the next stage from cancellation too: an earlier attempt
    # may have been accepted even if its transaction rolled back.
    job.next_attempt_at = moment
    job.status, job.payload, job.error_code = "failed", None, "reminder:" + reason


def dispatch(
    engine, settings, key, *, day_hour=10, audience="test", sender=deliver, at=None, event_slug=None
):
    """Recheck under locks immediately before delivery. Never accepts a recipient override."""
    moment = at or now()
    with Session(engine) as db, db.begin():
        snapshot = db.get(MailJob, key)
        if (
            not snapshot
            or snapshot.status != "pending"
            or not (snapshot.error_code or "").startswith("reminder:")
        ):
            return "not_pending"
        try:
            if not snapshot.payload or len(snapshot.payload) > 120_000:
                raise ValueError("payload size")
            decoded = cipher(settings).decrypt(snapshot.payload.encode())
            if len(decoded) > 60_000:
                raise ValueError("payload size")
            payload = json.loads(decoded)
            if not isinstance(payload, dict) or set(payload) != {
                "from",
                "to",
                "subject",
                "text",
                "html",
                "_reminder",
            }:
                raise ValueError("payload fields")
            for field in ("from", "subject", "text", "html"):
                if not isinstance(payload[field], str):
                    raise TypeError("payload text")
            metadata = payload["_reminder"]
            if not isinstance(metadata, dict) or set(metadata) != {"event", "source", "stage"}:
                raise ValueError("metadata fields")
            if not isinstance(metadata["source"], str) or not re.fullmatch(
                r"[0-9a-f]{64}", metadata["source"]
            ):
                raise ValueError("source")
            recipients = payload["to"]
            if (
                not isinstance(recipients, list)
                or len(recipients) != 1
                or not isinstance(recipients[0], str)
            ):
                raise ValueError("recipients")
            email = recipients[0]
            if audience == "test" and email not in TEST_EMAILS:
                return "test_recipient_excluded"
            if audience not in ("test", "all"):
                raise ValueError("audience")
            event_id = UUID(metadata["event"])
            stage = metadata["stage"]
            if stage not in STAGES or key != job_id(settings, event_id, email, stage):
                raise ValueError("identity")
        except (
            InvalidToken,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RecursionError,
        ):  # Fail closed; corrupted ciphertext must not reach any provider.
            invalid = db.scalar(
                select(MailJob)
                .where(MailJob.id == key)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if (
                invalid
                and invalid.status == "pending"
                and (invalid.error_code or "").startswith("reminder:")
            ):
                cancel(invalid, "invalid_payload", at or now())
            return "invalid_payload"
        event = db.scalar(select(Event).where(Event.id == event_id).with_for_update())
        if event_slug and (not event or event.slug != event_slug):
            return "event_excluded"
        if not try_email_lock(db, email):
            return "busy"
        job = db.scalar(
            select(MailJob)
            .where(MailJob.id == key)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        moment = at or now()
        if not job or job.status != "pending" or job.next_attempt_at > moment:
            return "not_due"
        if job.created_at < moment - timedelta(hours=23):
            cancel(job, "expired", moment)
            return "expired"
        link, reason = eligible(db, settings, event, email, moment)
        if not reason and link.token_hash != metadata["source"]:
            reason = "superseded_request"
        if not reason and stage_at(event, moment, day_hour) != stage:
            reason = "outside_window"
        if not reason and link.expires_at <= moment:
            reason = "link_expired"
        other = db.get(MailJob, job_id(settings, event_id, email, STAGES[1 - STAGES.index(stage)]))
        if not reason and other and moment < last_possible_delivery(other) + GAP:
            reason = "reminder_gap"
        if reason:
            cancel(job, reason, moment)
            return reason
        # Metadata is local only. Same immutable payload/id on every bounded retry.
        payload.pop("_reminder")
        job.first_attempt_at = job.first_attempt_at or moment
        job.next_attempt_at = moment
        job.attempts += 1
        try:
            provider_id = sender(settings, job.id, payload)
        except (DeliveryFailure, OSError) as exc:
            retryable = isinstance(exc, OSError) or exc.retryable
            code = exc.code if isinstance(exc, DeliveryFailure) else "local_delivery_error"
            if not retryable or job.attempts >= 8:
                cancel(job, "failed", moment)
            else:
                job.error_code = "reminder:" + code
                job.next_attempt_at = moment + timedelta(seconds=min(3600, 30 * 2**job.attempts))
            return "retry" if job.status == "pending" else "failed"
        job.status, job.sent_at, job.provider_id = "sent", moment, provider_id
        job.payload, job.error_code = None, "reminder:sent"
        return "sent"


def run(
    engine,
    settings,
    event_slug,
    *,
    day_hour=10,
    audience="test",
    apply=False,
    limit=20,
    at=None,
    sender=deliver,
):
    if audience not in ("test", "all") or not 0 <= day_hour <= 23 or not 1 <= limit <= 100:
        raise ValueError("invalid reminder configuration")
    counts = {}

    def count(status):
        counts[status] = counts.get(status, 0) + 1

    processed = 0
    # Retry committed jobs first. The normal mail worker cannot take this lane.
    if apply:
        with Session(engine) as db:
            keys = db.scalars(
                select(MailJob.id)
                .where(
                    MailJob.status == "pending",
                    MailJob.error_code.startswith("reminder:"),
                    MailJob.next_attempt_at <= (at or now()),
                )
                .order_by(MailJob.created_at)
            ).all()
        for key in keys:
            outcome = dispatch(
                engine,
                settings,
                key,
                day_hour=day_hour,
                audience=audience,
                sender=sender,
                at=at,
                event_slug=event_slug,
            )
            count(outcome)
            if outcome not in {
                "test_recipient_excluded",
                "event_excluded",
                "not_pending",
                "not_due",
                "busy",
            }:
                processed += 1
            if processed >= limit:
                return counts
    with Session(engine) as db:
        query = (
            select(MagicLink.email)
            .join(Event, Event.id == MagicLink.event_id)
            .where(
                Event.slug == event_slug,
                MagicLink.purpose == "rsvp",
            )
            .group_by(MagicLink.email)
            .order_by(func.min(MagicLink.created_at))
        )
        if audience == "test":
            query = query.where(MagicLink.email.in_(TEST_EMAILS))
        emails = db.scalars(query).all()
    reserved = 0
    for email in emails:
        result = reserve(engine, settings, event_slug, email, day_hour=day_hour, apply=apply, at=at)
        count(result.get("reason", result["status"]))
        if result["status"] == "reserved":
            reserved += 1
            with Session(engine) as db:
                event_id = db.scalar(select(Event.id).where(Event.slug == event_slug))
            count(
                dispatch(
                    engine,
                    settings,
                    job_id(settings, event_id, email, result["stage"]),
                    day_hour=day_hour,
                    audience=audience,
                    sender=sender,
                    at=at,
                    event_slug=event_slug,
                )
            )
        if reserved + processed >= limit:
            break
    return counts
