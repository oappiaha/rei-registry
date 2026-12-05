"""Leased outbox dispatch through an injected transport; CLI exposes mocks only.

Enrollment writes one list-scoped Bulk Subscribe only after a fresh readback shows a
missing or never-subscribed, unsuppressed profile. Klaviyo removes suppressions on
subscribe and offers no conditional write, so the GET-to-POST window stays a provider
race; a 202 is acceptance only and is never repeated, and done requires readback.

Every provider write runs fence -> request -> completion under the shared per-email advisory
lock, and the claim skips a job whose email lock is busy instead of reclaiming it, so neither
erasure, a consent change nor an expired lease can let a stale or overlapping write through.
"""

import hashlib
import json
import random
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from uuid import uuid4

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy import case, or_, select, text, update
from sqlalchemy.orm import Session

from app.marketing import cipher, now
from app.models import MarketingContact, MarketingJob

REVISION = "2026-07-15"
FINAL = {"done", "blocked", "superseded", "failed", "expired"}
ACTIVE = {"pending", "processing", "accepted", "uncertain"}
ENROLLMENT_SENT = {"enrollment_requested", "enrollment_uncertain", "enrollment_unconfirmed"}
WITHDRAWAL_SENT = {
    "withdrawal_requested",
    "withdrawal_uncertain",
    "withdrawal_unconfirmed",
    "withdrawal_rejected_unresolved",
}


class Retry(Exception):
    def __init__(self, code, delay=0):
        self.code, self.delay = code, delay


class Permanent(Exception):
    pass


def request(client, method, path, body=None):
    response = client.request(
        method,
        path,
        json=body,
        headers={
            "revision": REVISION,
            "accept": "application/vnd.api+json",
            "content-type": "application/vnd.api+json",
        },
    )
    if response.status_code == 429:
        try:
            delay = max(1, int(response.headers.get("Retry-After", "60")))
        except ValueError:
            delay = 60
        raise Retry("rate_limited", delay)
    if response.status_code >= 500:
        raise Retry("provider_unavailable")
    if response.status_code not in {200, 201, 202, 204}:
        raise Permanent("provider_rejected")
    return response


def read_state(client, email, list_id=None):
    response = client.get(
        "/api/profiles",
        params={
            "filter": "equals(email," + json.dumps(email) + ")",
            "additional-fields[profile]": "subscriptions",
        },
        headers={"revision": REVISION, "accept": "application/vnd.api+json"},
    )
    if response.status_code == 429:
        try:
            delay = max(1, int(response.headers.get("Retry-After", "60")))
        except ValueError:
            delay = 60
        raise Retry("rate_limited", delay)
    if response.status_code >= 500:
        raise Retry("provider_unavailable")
    if response.status_code != 200:
        raise Permanent("status_read_rejected")
    try:
        rows = response.json()["data"]
        if not rows:
            return None, "missing"
        if len(rows) != 1 or rows[0]["attributes"]["email"].lower() != email:
            raise ValueError
        row = rows[0]
        state = row["attributes"]["subscriptions"]["email"]["marketing"]
        list_suppressed = state["list_suppressions"]
        if list_id is not None:
            list_suppressed = [s for s in list_suppressed if s["list_id"] == list_id]
        if state["suppression"] or list_suppressed:
            return row["id"], "suppressed"
        consent = state["consent"]
        if consent not in {"SUBSCRIBED", "UNSUBSCRIBED", "NEVER_SUBSCRIBED"}:
            raise ValueError
        return row["id"], consent.lower()
    except (KeyError, TypeError, ValueError, AttributeError):
        raise Retry("status_unknown") from None


def membership(client, profile_id, list_id):
    # Complete one-page result required; unknown/truncated membership never writes.
    response = request(client, "GET", f"/api/profiles/{profile_id}/lists")
    try:
        data = response.json()
        if data.get("links", {}).get("next"):
            return "unknown"
        rows = data["data"]
        if not isinstance(rows, list) or any(not isinstance(row.get("id"), str) for row in rows):
            return "unknown"
        return "member" if any(row["id"] == list_id for row in rows) else "nonmember"
    except (KeyError, ValueError, TypeError, AttributeError):
        return "unknown"


def subscribe_body(email, list_id):
    # Official Bulk Subscribe shape; historical_import false keeps list double opt-in.
    return {
        "data": {
            "type": "profile-subscription-bulk-create-job",
            "attributes": {
                "profiles": {
                    "data": [
                        {
                            "type": "profile",
                            "attributes": {
                                "email": email,
                                "subscriptions": {
                                    "email": {"marketing": {"consent": "SUBSCRIBED"}}
                                },
                            },
                        }
                    ]
                },
                "historical_import": False,
            },
            "relationships": {"list": {"data": {"type": "list", "id": list_id}}},
        }
    }


def email_key(email):
    return int(hashlib.sha256(email.encode()).hexdigest()[:15], 16)


@contextmanager
def email_held(engine, email):
    """Hold the shared per-email advisory lock (privacy.email_lock key) across fence + write.

    Consent changes and erasure take this lock first, so none can commit between the
    re-check and the provider write. Transaction-scoped: released on exit or disconnect.
    """
    with Session(engine) as db, db.begin():
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": email_key(email)})
        yield


def fence(engine, job_id, lease, contact_id, email, operation):
    """Re-check the claim under contact-first locks and commit any sent marker before a write."""
    with Session(engine) as db, db.begin():
        contact = db.scalar(
            select(MarketingContact).where(MarketingContact.id == contact_id).with_for_update()
        )
        job = db.scalar(select(MarketingJob).where(MarketingJob.id == job_id).with_for_update())
        if (
            contact is None
            or contact.email != email  # erased placeholder
            or job.lease_id != lease
            or job.status != "processing"
        ):
            return None
        if operation == "unsubscribe":
            if contact.allowed:
                return None
            # Durable maybe-sent marker: a reclaim after this point reads back only.
            job.error_code = "withdrawal_requested"
            return "send"
        if operation != "subscribe":
            return "send"
        if job.revision != contact.revision or not contact.allowed or contact.proven_at is None:
            return None
        prior = db.scalar(
            select(MarketingJob.id)
            .where(
                MarketingJob.contact_id == contact_id,
                MarketingJob.operation == "subscribe",
                MarketingJob.id != job_id,
                MarketingJob.error_code.in_(ENROLLMENT_SENT),
            )
            .limit(1)
        )
        # An earlier revision's write may still be pending (async or double opt-in):
        # adopt it as readback-only instead of sending a second subscription email.
        job.error_code = "enrollment_unconfirmed" if prior else "enrollment_uncertain"
        return "prior" if prior else "send"


def fenced(held, engine, job_id, lease, contact_id, email, operation):
    """Take the email lock until completion commits, then fence under it."""
    held.enter_context(email_held(engine, email))
    return fence(engine, job_id, lease, contact_id, email, operation)


def enroll(engine, client, job_id, lease, contact_id, email, list_id, member, provider_ref):
    """Marker, then one write, all under email_held. Returns status, error, delay, marker."""
    decision = fence(engine, job_id, lease, contact_id, email, "subscribe")
    if not decision:
        return "superseded", "stale_revision", 0, None
    if decision == "prior":
        return "uncertain", "enrollment_unconfirmed", 300, "enrollment_unconfirmed"
    # Durable sent marker is committed; from here every outcome reads back only.
    if member == "nonmember":
        # Already subscribed elsewhere: list membership only, consent untouched.
        path = f"/api/lists/{list_id}/relationships/profiles"
        payload = {"data": [{"type": "profile", "id": provider_ref}]}
    else:
        path = "/api/profile-subscription-bulk-create-jobs"
        payload = subscribe_body(email, list_id)
    try:
        request(client, "POST", path, payload)
    except Retry as exc:
        if exc.code != "rate_limited":
            return "uncertain", "enrollment_uncertain", 60, "enrollment_uncertain"
        # 429 is a refusal, not acceptance: clear the marker so a re-read may write.
        return "pending", exc.code, exc.delay, None
    except Permanent:
        return "failed", "enrollment_rejected", 0, None
    except httpx.TransportError:
        return "uncertain", "enrollment_uncertain", 60, "enrollment_uncertain"
    return "accepted", "enrollment_requested", 30, "enrollment_requested"


def withdraw(engine, client, job_id, lease, contact_id, email, list_id):
    """Marker, then one list-scoped bulk delete, all under email_held. Same returns as enroll."""
    if not fence(engine, job_id, lease, contact_id, email, "unsubscribe"):
        return "superseded", "stale_revision", 0, None
    try:
        request(
            client,
            "POST",
            "/api/profile-subscription-bulk-delete-jobs",
            {
                "data": {
                    "type": "profile-subscription-bulk-delete-job",
                    "relationships": {"list": {"data": {"type": "list", "id": list_id}}},
                    "attributes": {
                        "profiles": {
                            "data": [
                                {
                                    "type": "profile",
                                    "attributes": {
                                        "email": email,
                                        "subscriptions": {
                                            "email": {"marketing": {"consent": "UNSUBSCRIBED"}}
                                        },
                                    },
                                }
                            ]
                        }
                    },
                }
            },
        )
    except Retry as exc:
        if exc.code != "rate_limited":
            return "uncertain", "withdrawal_uncertain", 60, "withdrawal_uncertain"
        # 429 is a refusal, not acceptance: the next pass re-reads and may send once.
        return "pending", exc.code, exc.delay, None
    except Permanent:
        # A permanent refusal is not a reason to submit the same write every watch poll.
        return "failed", "withdrawal_rejected_unresolved", 0, "withdrawal_rejected_unresolved"
    except httpx.TransportError:
        return "uncertain", "withdrawal_uncertain", 60, "withdrawal_uncertain"
    return "accepted", "withdrawal_requested", 30, "withdrawal_requested"


def purge_expired(db, at):
    """Clear retained bodies without hiding unresolved writes from operators."""
    return db.execute(
        update(MarketingJob)
        .where(MarketingJob.expires_at <= at, MarketingJob.payload.is_not(None))
        .values(
            payload=None,
            status="expired",
            lease_id=None,
            lease_until=None,
            error_code=case(
                (
                    (MarketingJob.operation == "unsubscribe")
                    & MarketingJob.status.not_in(["done", "superseded"]),
                    "withdrawal_retention_unresolved",
                ),
                (MarketingJob.error_code.in_(ENROLLMENT_SENT), "enrollment_unconfirmed"),
                else_="retention_expired",
            ),
        )
    )


def dispatch_one(engine, settings, client):
    if not settings.marketing_enabled:
        return None
    at = now()
    with Session(engine) as db, db.begin():
        # Every invocation expires payloads, including blocked work. No PII resurrection.
        purge_expired(db, at)
        busy = []
        while True:
            job = db.scalar(
                select(MarketingJob)
                .where(
                    MarketingJob.status.in_(ACTIVE),
                    ~((MarketingJob.operation == "purchase") & (MarketingJob.status == "accepted")),
                    MarketingJob.next_attempt_at <= at,
                    or_(MarketingJob.lease_until.is_(None), MarketingJob.lease_until <= at),
                    MarketingJob.id.not_in(busy),
                )
                .order_by(
                    case(
                        (MarketingJob.operation == "profile", 0),
                        (MarketingJob.operation == "unsubscribe", 1),
                        else_=2,
                    ),
                    MarketingJob.created_at,
                    MarketingJob.id,
                )
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if job is None:
                return None
            contact = db.get(MarketingContact, job.contact_id)
            # Try, never wait (so no inversion with email -> contact -> job): a held lock means
            # a write that may have outlived its lease, or erasure/consent, is in flight. Skip
            # it with its lease and attempts untouched rather than reclaim it on expiry alone.
            if db.scalar(
                text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": email_key(contact.email)}
            ):
                break
            busy.append(job.id)
        if (job.operation == "subscribe" and job.revision != contact.revision) or (
            job.operation == "unsubscribe" and contact.allowed
        ):
            job.status, job.payload = "superseded", None
            return {"id": str(job.id), "status": job.status}
        enrolled = job.operation == "unsubscribe" and db.scalar(
            select(MarketingJob.id)
            .where(
                MarketingJob.contact_id == contact.id,
                MarketingJob.operation == "subscribe",
                MarketingJob.error_code.in_(ENROLLMENT_SENT),
            )
            .limit(1)
        )
        # Observation is bounded by retention and cadence, not the write retry budget.
        watch = job.operation == "unsubscribe" and (
            enrolled
            or job.error_code in WITHDRAWAL_SENT
            or job.error_code
            in {"withdrawal_awaiting_enrollment", "withdrawal_enrollment_unresolved"}
        )
        if (job.attempts >= 8 and not watch) or job.expires_at <= at or not job.payload:
            job.status, job.payload = "failed", None
            if job.error_code not in ENROLLMENT_SENT | WITHDRAWAL_SENT:  # keep sent markers
                job.error_code = "retry_exhausted"
            return {"id": str(job.id), "status": job.status}
        previous = job.status
        job.attempts = min(8, job.attempts + 1)
        job.status, job.lease_id, job.lease_until = (
            "processing",
            uuid4(),
            at + timedelta(seconds=60),
        )
        job_id, lease, contact_id = job.id, job.lease_id, contact.id
        operation, email = job.operation, contact.email
        allowed = contact.allowed and contact.proven_at is not None
        previous_error = job.error_code
        try:
            body = json.loads(cipher(settings).decrypt(job.payload.encode()))
        except (InvalidToken, ValueError, UnicodeError):
            job.status, job.payload = "failed", None
            job.error_code = (
                previous_error
                if previous_error in ENROLLMENT_SENT | WITHDRAWAL_SENT
                else "withdrawal_enrollment_unresolved"
                if watch
                else "payload_unreadable"
            )
            job.lease_id = job.lease_until = None
            return {"id": str(job.id), "status": job.status, "error": job.error_code}
    with ExitStack() as held:  # the email lock, once taken, lasts through completion
        status, error, provider_ref, provider_state = "done", None, None, None
        delay, marked = 0, None
        try:
            if operation in {"profile", "purchase"} and not fenced(
                held, engine, job_id, lease, contact_id, email, operation
            ):
                # Erased, superseded or reclaimed since the claim: the body is never sent.
                status, error = "superseded", "stale_lease"
            elif operation == "profile":
                response = request(client, "POST", "/api/profile-import", body)
                provider_ref = response.json()["data"]["id"]
                if not isinstance(provider_ref, str) or not provider_ref or len(provider_ref) > 100:
                    raise Permanent("provider_invalid_id")
            elif operation == "purchase":
                request(client, "POST", "/api/events", body)
                status = "accepted"  # Accepted for processing, not proof of event completion.
            elif operation == "subscribe":
                list_id = settings.marketing_list_id
                sent = previous_error in ENROLLMENT_SENT
                marked = previous_error if sent else None  # set before any read can raise
                provider_ref, provider_state = read_state(client, email)
                member = (
                    membership(client, provider_ref, list_id)
                    if list_id and provider_state == "subscribed"
                    else None
                )
                if not allowed:
                    status, error = "superseded", "grant_unproven"
                elif provider_state in {"suppressed", "unsubscribed"}:
                    # Any suppression or unsubscribe, including one after our own 202, wins.
                    status, error = "blocked", "provider_permission_block"
                elif not list_id:
                    status, error = "blocked", "destination_list_missing"
                elif member == "member":
                    status, error = "done", None
                elif sent:
                    # Accepted (or ambiguous) write: read back only, never a second subscribe/DOI.
                    status, error, delay = "uncertain", "enrollment_unconfirmed", 300
                elif member == "unknown":
                    status, error = "blocked", "destination_membership_unknown"
                elif not settings.marketing_subscribe_enabled:
                    status, error = (
                        "blocked",
                        (
                            "list_enrollment_unavailable"
                            if member == "nonmember"
                            else "subscription_disabled"
                        ),
                    )
                else:
                    held.enter_context(email_held(engine, email))
                    status, error, delay, marked = enroll(
                        engine,
                        client,
                        job_id,
                        lease,
                        contact_id,
                        email,
                        list_id,
                        member,
                        provider_ref,
                    )
            elif operation == "unsubscribe":
                list_id = settings.marketing_list_id
                # Only a committed marker (or an earlier acceptance) means maybe sent: a lease
                # that ran out before the fence never sent, so its reclaim may send once.
                sent = previous_error in WITHDRAWAL_SENT or previous in {"accepted", "uncertain"}
                marked = (
                    "withdrawal_rejected_unresolved"
                    if previous_error == "withdrawal_rejected_unresolved"
                    else "withdrawal_unconfirmed"
                    if sent
                    else None
                )
                provider_ref, provider_state = read_state(client, email, list_id)
                member = (
                    membership(client, provider_ref, list_id)
                    if list_id and provider_ref
                    else "unknown"
                )
                if not list_id:
                    status, error = "blocked", "destination_list_missing"
                elif sent and provider_state in {"unsubscribed", "suppressed"}:
                    # List unsubscribe can remove membership; scoped suppression proves acceptance.
                    status = "done"
                elif enrolled and (member == "nonmember" or provider_state == "missing"):
                    # Missing membership does not cancel an already-sent async/DOI enrollment.
                    status, error, delay = "pending", "withdrawal_awaiting_enrollment", 3600
                elif member != "member":
                    status, error = "blocked", "destination_membership_" + member
                elif provider_state in {"unsubscribed", "suppressed"}:
                    status = "done"
                elif sent:
                    # Possibly accepted earlier: status readback only, never a blind repeat.
                    status, error, delay = "uncertain", marked, 300
                else:
                    held.enter_context(email_held(engine, email))
                    status, error, delay, marked = withdraw(
                        engine, client, job_id, lease, contact_id, email, list_id
                    )
        except Retry as exc:
            status, error, delay = "pending", exc.code, exc.delay
        except httpx.TransportError:
            status, error = "pending", "transport_uncertain"
        except (Permanent, KeyError, ValueError, TypeError):
            status, error = "failed", "provider_rejected_or_invalid"
        if operation == "subscribe" and marked and status in {"pending", "failed"}:
            # A possibly accepted enrollment keeps its marker: readback only, never a repost.
            status, error = ("uncertain" if status == "pending" else status), marked
        if operation == "unsubscribe" and marked and status in {"pending", "failed"}:
            # Same for a possibly accepted withdrawal: its marker survives a reclaim.
            status, error = ("uncertain" if status == "pending" else status), marked
        if watch and status in {"pending", "uncertain", "accepted", "failed", "blocked"}:
            # Even a rejected/unknown read is not evidence that pending DOI cannot land.
            # Preserve maybe-sent markers through every error; observation never re-sends.
            if status in {"failed", "blocked"} or (
                status == "pending" and error != "withdrawal_awaiting_enrollment"
            ):
                status, error = (
                    ("uncertain", marked)
                    if marked
                    else ("pending", "withdrawal_enrollment_unresolved")
                )
            delay = max(delay, 3600)
        with Session(engine) as db, db.begin():
            # Contact before job: same order as erasure and choice_for, so no deadlock.
            contact = db.scalar(
                select(MarketingContact).where(MarketingContact.id == contact_id).with_for_update()
            )
            job = db.scalar(select(MarketingJob).where(MarketingJob.id == job_id).with_for_update())
            if job.lease_id != lease or job.status != "processing" or contact is None:
                return {"id": str(job_id), "status": job.status}
            if (operation == "subscribe" and job.revision != contact.revision) or (
                operation == "unsubscribe" and contact.allowed
            ):
                status, error = "superseded", "stale_revision"
            if operation == "subscribe" and marked and status == "superseded":
                error = marked  # keep the sent marker visible to the withdrawal job
            if provider_ref and len(provider_ref) <= 100:
                contact.provider_id = provider_ref
                job.provider_ref = provider_ref
            if provider_state:
                contact.provider_state, contact.observed_at = provider_state, now()
            if status in {"pending", "uncertain", "accepted"}:
                if status == "accepted" and operation == "purchase":
                    # Durable acceptance receipt; no resend after 202, retention eventually clears body.
                    job.payload = None
                    job.next_attempt_at = job.expires_at
                else:
                    job.next_attempt_at = min(
                        job.expires_at,
                        now()
                        + timedelta(
                            seconds=max(
                                delay, min(3600, 2**job.attempts * 5) + random.uniform(0, 5)
                            )
                        ),
                    )
            if status in FINAL:
                job.payload = None
            job.status, job.error_code = status, error
            job.lease_id = job.lease_until = None
            return {"id": str(job_id), "status": status, "error": error}
