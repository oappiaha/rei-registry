"""Reminder timing, exclusion, stable retry IDs and real confirmation semantics; no live mail."""

import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import func, select, update
from test_identity import confirm, last_token, request_invite

pytest_plugins = ["test_identity"]

from app.invitation_reminders import dispatch, job_id, reserve, run
from app.mailer import DeliveryFailure, cipher, dispatch_one
from app.models import RSVP, Consent, Event, MagicLink, MailJob, Person, PrivacyErasure
from app.privacy import subject_hash
from app.reminder_tokens import resolve

MOMENT = datetime(2026, 11, 10, 15, tzinfo=UTC)
DAY = datetime(2026, 11, 13, 15, tzinfo=UTC)
OWNER = "reibyrei@gmail.com"
OTHER = "ooappiahagyeman@gmail.com"


def setup(identity, monkeypatch, email=OWNER):
    client, conn, settings, engine, factory = identity
    monkeypatch.setattr("app.invitation_reminders.Session", factory)
    # These scenarios deliberately exercise November 10–13. Email confirmation
    # must use that same clock after the real event date has passed.
    monkeypatch.setattr("app.identity.now", lambda: MOMENT)
    assert request_invite(client, email=email).status_code == 200
    original = last_token(conn, settings)
    with factory() as db, db.begin():
        db.execute(
            update(Event).values(
                starts_at=DAY + timedelta(hours=8), timezone="America/New_York", ends_at=None
            )
        )
        db.execute(
            update(MagicLink).values(
                created_at=MOMENT - timedelta(hours=24), expires_at=DAY - timedelta(days=1)
            )
        )
        db.execute(update(MailJob).values(status="sent", payload=None))
        event = db.scalar(select(Event.id))
    return client, conn, settings, engine, factory, event, original


def key(settings, event, email=OWNER, stage="24h"):
    return job_id(settings, event, email, stage)


def payload(conn, settings, key):
    return json.loads(
        cipher(settings).decrypt(
            conn.scalar(select(MailJob.payload).where(MailJob.id == key)).encode()
        )
    )


def token(body):
    return parse_qs(urlsplit(body["text"].split("\n\n")[1]).fragment)["token"][0]


def test_two_stages_only_and_preview_readonly(identity, monkeypatch):
    _, conn, s, e, _, event, _ = setup(identity, monkeypatch)
    before = conn.scalar(select(MagicLink.expires_at))
    assert reserve(e, s, "sample-night-01", OWNER, at=MOMENT)["status"] == "eligible"
    assert conn.scalar(select(MagicLink.expires_at)) == before
    assert reserve(e, s, "sample-night-01", OWNER, at=MOMENT, apply=True)["status"] == "reserved"
    calls = []

    def sender(_s, k, p):
        calls.append((k, p))
        assert "_reminder" not in p
        assert p["to"] == [OWNER]
        assert "Confirm before the event opens" in p["text"]
        assert "Confirm before the event opens" in p["html"]
        assert "Expires in 7 days" not in p["text"]
        return "test-id"

    assert dispatch(e, s, key(s, event), at=MOMENT, sender=sender) == "sent"
    for _ in range(5):
        assert (
            reserve(e, s, "sample-night-01", OWNER, at=MOMENT + timedelta(hours=1), apply=True)[
                "reason"
            ]
            == "already_reserved"
        )
        assert dispatch(e, s, key(s, event), at=MOMENT, sender=sender) == "not_pending"
    assert reserve(e, s, "sample-night-01", OWNER, at=DAY, apply=True)["stage"] == "event_day"
    assert dispatch(e, s, key(s, event, stage="event_day"), at=DAY, sender=sender) == "sent"
    assert (
        reserve(e, s, "sample-night-01", OWNER, at=DAY + timedelta(hours=1), apply=True)["reason"]
        == "already_reserved"
    )
    assert len(calls) == 2 and len({x[0] for x in calls}) == 2


def test_signed_alias_uses_original_once_and_consent(identity, monkeypatch):
    c, conn, s, e, _, event, original = setup(identity, monkeypatch)
    reserve(e, s, "sample-night-01", OWNER, at=MOMENT, apply=True)
    alias = token(payload(conn, s, key(s, event)))
    assert resolve(s, alias)["h"] == conn.scalar(select(MagicLink.token_hash))
    assert confirm(c, alias).status_code == 303
    assert confirm(c, original).status_code == 400
    assert conn.scalar(select(func.count(RSVP.id))) == 1
    assert conn.scalar(select(Person.room_emails)) is True
    assert (
        dispatch(e, s, key(s, event), at=MOMENT, sender=lambda *_: pytest.fail("confirmed send"))
        == "no_pending_invitation"
    )
    assert reserve(e, s, "sample-night-01", OWNER, at=DAY, apply=True)["status"] == "excluded"
    assert confirm(c, alias).status_code == 400
    assert confirm(c, alias[:-1] + "!").status_code == 400


@pytest.mark.parametrize(
    "reason", ["confirmed", "closed", "intake", "started", "erased", "recent", "superseded"]
)
def test_send_time_exclusions(identity, monkeypatch, reason):
    c, conn, s, e, f, event, original = setup(identity, monkeypatch)
    reserve(e, s, "sample-night-01", OWNER, at=MOMENT, apply=True)
    if reason == "confirmed":
        assert confirm(c, original).status_code == 303
    with f() as db, db.begin():
        if reason == "closed":
            db.execute(update(Event).values(state="closed"))
        if reason == "intake":
            db.execute(update(Event).values(accepting_rsvps=False))
        if reason == "started":
            db.execute(update(Event).values(starts_at=MOMENT))
        if reason == "erased":
            db.add(
                PrivacyErasure(
                    subject_hash=subject_hash(s, OWNER),
                    operator="test",
                    reference="reminder-erasure",
                    mode="deleted",
                    completed_at=MOMENT,
                    counts="{}",
                )
            )
        if reason == "recent":
            db.execute(update(MagicLink).values(created_at=MOMENT))
        if reason == "superseded":
            db.add(
                MagicLink(
                    token_hash="f" * 64,
                    email=OWNER,
                    purpose="rsvp",
                    event_id=event,
                    pending_name="New",
                    pending_city="Brooklyn",
                    created_at=MOMENT - timedelta(hours=24),
                    expires_at=DAY,
                )
            )
            db.execute(
                update(MagicLink)
                .where(MagicLink.token_hash != "f" * 64)
                .values(created_at=MOMENT - timedelta(hours=25))
            )
    assert dispatch(
        e, s, key(s, event), at=MOMENT, sender=lambda *_: pytest.fail("excluded send")
    ) not in ("sent", "retry")
    assert conn.scalar(select(MailJob.status).where(MailJob.id == key(s, event))) == "failed"


def test_owner_allowlist_and_regular_worker_isolation(identity, monkeypatch):
    _, conn, s, e, _, event, _ = setup(identity, monkeypatch, email="stranger@example.com")
    reserve(e, s, "sample-night-01", "stranger@example.com", at=MOMENT, apply=True)
    k = key(s, event, "stranger@example.com")
    assert (
        dispatch(e, s, k, at=MOMENT, sender=lambda *_: pytest.fail("wrong recipient"))
        == "test_recipient_excluded"
    )
    with identity[4]() as db, db.begin():
        db.execute(update(MailJob).values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1)))
    assert not dispatch_one(e, s, sender=lambda *_: pytest.fail("generic worker"))
    assert run(e, s, "sample-night-01", at=DAY, audience="test") == {}
    assert conn.scalar(select(MailJob.status).where(MailJob.id == k)) == "pending"


def test_ambiguous_retry_immutable_and_confirmation_cancels(identity, monkeypatch):
    c, conn, s, e, _, event, original = setup(identity, monkeypatch)
    reserve(e, s, "sample-night-01", OWNER, at=MOMENT, apply=True)
    calls = []

    def sender(_s, k, p):
        calls.append((k, p))
        raise DeliveryFailure("transport")

    k = key(s, event)
    assert dispatch(e, s, k, at=MOMENT, sender=sender) == "retry"
    assert dispatch(e, s, k, at=MOMENT, sender=sender) == "not_due"
    assert dispatch(e, s, k, at=MOMENT + timedelta(minutes=2), sender=sender) == "retry"
    assert calls[0] == calls[1]
    assert conn.scalar(select(MailJob.error_code).where(MailJob.id == k)) == "reminder:transport"
    assert confirm(c, original).status_code == 303
    assert (
        dispatch(e, s, k, at=MOMENT + timedelta(minutes=10), sender=sender)
        == "no_pending_invitation"
    )
    assert len(calls) == 2


def test_event_day_no_double_or_late_blast(identity, monkeypatch):
    _, _, s, e, f, event, _ = setup(identity, monkeypatch)
    assert (
        reserve(e, s, "sample-night-01", OWNER, at=DAY - timedelta(minutes=1), apply=True)["reason"]
        == "outside_window"
    )
    assert reserve(e, s, "sample-night-01", OWNER, at=DAY, apply=True)["stage"] == "event_day"
    assert (
        reserve(e, s, "sample-night-01", OWNER, at=DAY, apply=True)["reason"] == "already_reserved"
    )
    assert (
        reserve(e, s, "sample-night-01", OWNER, at=DAY + timedelta(hours=8), apply=True)["reason"]
        == "event_unavailable"
    )
    with f() as db, db.begin():
        db.execute(update(MagicLink).values(created_at=DAY - timedelta(hours=2)))
    assert (
        dispatch(
            e,
            s,
            key(s, event, stage="event_day"),
            at=DAY,
            sender=lambda *_: pytest.fail("fresh signup"),
        )
        == "recent_request"
    )


def test_resend_window_and_gap(identity, monkeypatch):
    _, _, s, e, _, event, _ = setup(identity, monkeypatch)
    yesterday = DAY - timedelta(hours=20)
    reserve(e, s, "sample-night-01", OWNER, at=yesterday, apply=True)
    assert dispatch(e, s, key(s, event), at=yesterday, sender=lambda *_: "test") == "sent"
    assert reserve(e, s, "sample-night-01", OWNER, at=DAY, apply=True)["reason"] == "reminder_gap"
    assert (
        reserve(e, s, "sample-night-01", OWNER, at=DAY + timedelta(hours=4), apply=True)["stage"]
        == "event_day"
    )


def test_second_owner_and_event_scope(identity, monkeypatch):
    _, _, s, e, _, event, _ = setup(identity, monkeypatch, email=OTHER)
    reserve(e, s, "sample-night-01", OTHER, at=MOMENT, apply=True)
    assert (
        dispatch(
            e,
            s,
            key(s, event, OTHER),
            at=MOMENT,
            event_slug="wrong",
            sender=lambda *_: pytest.fail("wrong event"),
        )
        == "event_excluded"
    )
    assert (
        dispatch(
            e,
            s,
            key(s, event, OTHER),
            at=MOMENT,
            event_slug="sample-night-01",
            sender=lambda _s, _k, p: "ok" if p["to"] == [OTHER] else pytest.fail("wrong owner"),
        )
        == "sent"
    )


def test_retry_exhaustion_and_expiry_never_enters_normal_lane(identity, monkeypatch):
    _, conn, s, e, _, event, _ = setup(identity, monkeypatch)
    reserve(e, s, "sample-night-01", OWNER, at=MOMENT, apply=True)
    k = key(s, event)
    calls = []

    def fail(_s, logical, _p):
        calls.append(logical)
        raise DeliveryFailure("transport")

    for n in range(8):
        dispatch(e, s, k, at=MOMENT + timedelta(hours=n), sender=fail)
    assert len(calls) == 8 and len(set(calls)) == 1
    assert conn.scalar(select(MailJob.status).where(MailJob.id == k)) == "failed"
    assert conn.scalar(select(MailJob.payload).where(MailJob.id == k)) is None
    assert dispatch(e, s, k, at=MOMENT + timedelta(hours=10), sender=fail) == "not_pending"


def test_privacy_removes_reserved_payload(identity, monkeypatch):
    from app.privacy import erase

    _, conn, s, e, f, event, _ = setup(identity, monkeypatch)
    reserve(e, s, "sample-night-01", OWNER, at=MOMENT, apply=True)
    with f() as db, db.begin():
        erase(db, s, OWNER, "test", "reminder-remove")
    assert conn.scalar(select(MailJob.id).where(MailJob.id == key(s, event))) is None
    assert (
        dispatch(e, s, key(s, event), at=MOMENT, sender=lambda *_: pytest.fail("erased"))
        == "not_pending"
    )
    assert (
        reserve(e, s, "sample-night-01", OWNER, at=DAY, apply=True)["reason"]
        == "no_pending_invitation"
    )


def test_alias_does_not_undo_withdrawal(identity, monkeypatch):
    c, conn, s, e, f, event, _ = setup(identity, monkeypatch)
    with f() as db, db.begin():
        person = Person(email=OWNER, name="Owner", city="NYC", source="test", room_emails=False)
        db.add(person)
        db.flush()
        db.add(
            Consent(
                person_id=person.id,
                granted=False,
                source="account",
                text_version="test",
                created_at=MOMENT,
            )
        )
    reserve(e, s, "sample-night-01", OWNER, at=MOMENT, apply=True)
    alias = token(payload(conn, s, key(s, event)))
    assert confirm(c, alias).status_code == 303
    assert conn.scalar(select(Person.room_emails)) is False


def test_timing_boundary_and_local_timezone(identity, monkeypatch):
    from app.invitation_reminders import stage_at

    _, _, s, e, _, _, _ = setup(identity, monkeypatch)
    assert (
        reserve(e, s, "sample-night-01", OWNER, at=MOMENT - timedelta(seconds=1))["reason"]
        == "recent_request"
    )
    assert reserve(e, s, "sample-night-01", OWNER, at=MOMENT)["status"] == "eligible"
    event = Event(starts_at=datetime(2026, 11, 13, 23, tzinfo=UTC), timezone="America/New_York")
    assert stage_at(event, datetime(2026, 11, 13, 4, 59, tzinfo=UTC), 10) == "24h"
    assert stage_at(event, datetime(2026, 11, 13, 5, tzinfo=UTC), 10) is None
    assert stage_at(event, datetime(2026, 11, 13, 15, tzinfo=UTC), 10) == "event_day"
    event.starts_at = datetime(2027, 3, 14, 22, tzinfo=UTC)
    assert stage_at(event, datetime(2027, 3, 14, 14, tzinfo=UTC), 10) == "event_day"


@pytest.mark.parametrize("withdrawn", [False, True])
def test_alias_preserves_marketing_proof_revision(identity, monkeypatch, withdrawn):
    from app import marketing
    from app.models import MarketingContact, MarketingJob

    identity[2].marketing_enabled = True
    c, conn, s, e, f, event, _ = setup(identity, monkeypatch)
    if withdrawn:
        with f() as db, db.begin():
            contact = db.scalar(select(MarketingContact).where(MarketingContact.email == OWNER))
            marketing.choice_for(db, s, contact, "withdraw", "account", "test")
    reserve(e, s, "sample-night-01", OWNER, at=MOMENT, apply=True)
    alias = token(payload(conn, s, key(s, event)))
    assert confirm(c, alias).status_code == 303
    assert conn.scalar(select(Person.room_emails)) is (not withdrawn)
    assert conn.scalar(
        select(func.count()).select_from(MarketingJob).where(MarketingJob.operation == "subscribe")
    ) == (0 if withdrawn else 1)


def test_tampered_recipient_and_stage_fail_closed(identity, monkeypatch):
    _, conn, s, e, f, event, _ = setup(identity, monkeypatch)
    reserve(e, s, "sample-night-01", OWNER, at=MOMENT, apply=True)
    k = key(s, event)
    body = payload(conn, s, k)
    body["to"] = [OTHER]
    with f() as db, db.begin():
        db.get(MailJob, k).payload = cipher(s).encrypt(json.dumps(body).encode()).decode()
    assert (
        dispatch(e, s, k, at=MOMENT, sender=lambda *_: pytest.fail("recipient mismatch"))
        == "invalid_payload"
    )


def test_alias_event_binding_and_signature_expiry(identity, monkeypatch):
    from app.reminder_tokens import serializer

    c, conn, s, e, _, event, original = setup(identity, monkeypatch)
    reserve(e, s, "sample-night-01", OWNER, at=MOMENT, apply=True)
    alias = token(payload(conn, s, key(s, event)))
    data = resolve(s, alias)
    data["e"] = "00000000-0000-0000-0000-000000000000"
    bad = "r1." + serializer(s).dumps(data)
    assert confirm(c, bad).status_code == 400
    assert conn.scalar(select(MagicLink.used_at)) is None
    with monkeypatch.context() as patch:
        import time

        patch.setattr(
            "itsdangerous.timed.TimestampSigner.get_timestamp",
            lambda _self: int(time.time()) + 8 * 86400,
        )
        assert resolve(s, alias) is None
    assert confirm(c, original).status_code == 303


@pytest.mark.parametrize(
    "extra",
    [{"cc": ["stranger@example.com"]}, {"bcc": ["stranger@example.com"]}, {"_reminder": {}}],
)
def test_malformed_envelopes_are_terminal(identity, monkeypatch, extra):
    _, conn, s, e, f, event, _ = setup(identity, monkeypatch)
    reserve(e, s, "sample-night-01", OWNER, at=MOMENT, apply=True)
    k = key(s, event)
    body = payload(conn, s, k)
    body.update(extra)
    with f() as db, db.begin():
        db.get(MailJob, k).payload = cipher(s).encrypt(json.dumps(body).encode()).decode()
    assert (
        dispatch(e, s, k, at=MOMENT, sender=lambda *_: pytest.fail("malformed send"))
        == "invalid_payload"
    )
    assert conn.scalar(select(MailJob.status).where(MailJob.id == k)) == "failed"


def test_rechecks_clock_after_wait(identity, monkeypatch):
    _, _, s, e, f, event, _ = setup(identity, monkeypatch)
    reserve(e, s, "sample-night-01", OWNER, at=MOMENT, apply=True)
    with f() as db, db.begin():
        db.execute(update(Event).values(starts_at=MOMENT + timedelta(seconds=1)))
    clock = iter([MOMENT, MOMENT + timedelta(seconds=2)])
    monkeypatch.setattr("app.invitation_reminders.now", lambda: next(clock))
    assert (
        dispatch(e, s, key(s, event), sender=lambda *_: pytest.fail("sent after start"))
        == "event_unavailable"
    )


def test_late_ambiguous_attempt_keeps_gap(identity, monkeypatch):
    _, _, s, e, _, event, _ = setup(identity, monkeypatch)
    start = DAY - timedelta(hours=44)
    reserve(e, s, "sample-night-01", OWNER, at=start, apply=True)

    def ambiguous(*_):
        raise DeliveryFailure("transport")

    k = key(s, event)
    assert dispatch(e, s, k, at=start, sender=ambiguous) == "retry"
    assert dispatch(e, s, k, at=start + timedelta(hours=20), sender=ambiguous) == "retry"
    assert dispatch(e, s, k, at=start + timedelta(hours=24), sender=ambiguous) == "expired"
    assert reserve(e, s, "sample-night-01", OWNER, at=DAY, apply=True)["reason"] == "reminder_gap"


def test_run_sends_first_cycle_and_skips_wrong_audience_ahead(identity, monkeypatch):
    _, _, s, e, f, event, _ = setup(identity, monkeypatch)
    with f() as db, db.begin():
        db.add(
            MagicLink(
                token_hash="b" * 64,
                email="stranger@example.com",
                purpose="rsvp",
                event_id=event,
                pending_name="Other",
                pending_city="NYC",
                created_at=MOMENT - timedelta(hours=26),
                expires_at=DAY,
            )
        )
    reserve(
        e,
        s,
        "sample-night-01",
        "stranger@example.com",
        at=MOMENT - timedelta(minutes=1),
        apply=True,
    )
    sent = []

    def sender(_s, k, p):
        sent.append(p["to"])
        return "id"

    result = run(e, s, "sample-night-01", at=MOMENT, apply=True, limit=1, sender=sender)
    assert result["sent"] == 1 and sent == [[OWNER]]
    run(e, s, "sample-night-01", at=MOMENT, apply=True, limit=1, sender=sender)
    assert sent == [[OWNER]]
