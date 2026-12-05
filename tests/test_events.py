"""Operator event operations: validation, atomic audit, exact-retry replay, lock-safe mutation."""

import json
import os
import subprocess
import sys
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update
from test_garden import GARDEN, joined, save
from test_identity import confirm, last_token, request_invite

from app.events import OperationRejected, list_events, local_start, operate, render_night, show_event
from app.identity import now
from app.models import RSVP, Colorway, Event, EventColorway, EventOperation, Pull, PullChange

pytest_plugins = ["test_identity"]

OPERATOR = "local-staff"
FUTURE = (now() + timedelta(days=40)).replace(microsecond=0)


def iso(moment, zone):
    from zoneinfo import ZoneInfo

    return moment.astimezone(ZoneInfo(zone)).isoformat()


def run(db, action, reference, params, operator=OPERATOR):
    return operate(db, action, reference, operator, params)


def rejected(db, action, reference, params, reason, operator=OPERATOR):
    with pytest.raises(OperationRejected) as info:
        run(db, action, reference, params, operator)
    assert info.value.reason == reason


def create_params(**extra):
    values = {
        "slug": "la-night",
        "name": "The Garden · Los Angeles",
        "city": "Los Angeles",
        "starts_at": iso(FUTURE, "America/Los_Angeles"),
        "timezone": "America/Los_Angeles",
    }
    values.update(extra)
    return values


def audits(conn):
    return conn.scalar(select(func.count()).select_from(EventOperation))


def fetch(factory, statement):
    with factory() as db:
        return db.scalar(statement)


def test_create_defaults_timezone_and_audit(identity):
    factory = identity[4]
    with factory() as db, db.begin():
        result = run(db, "create", "op-create-1", create_params())
    assert result["status"] == "applied"
    event = result["event"]
    assert event["state"] == "announced" and event["accepting_rsvps"] is False
    assert event["timezone"] == "America/Los_Angeles" and event["catalog"] == []
    assert event["local"].endswith(("PDT", "PST"))
    row = fetch(factory, select(Event).where(Event.slug == "la-night"))
    assert row.timezone == "America/Los_Angeles" and row.starts_at == FUTURE
    audit = fetch(factory, select(EventOperation))
    assert audit.action == "create" and audit.result == "applied" and audit.operator == OPERATOR
    assert json.loads(audit.before) is None and json.loads(audit.after) == event
    # Existing fixtures keep the New York default and intake-on default.
    sample = fetch(factory, select(Event).where(Event.slug == "sample-night-01"))
    assert sample.timezone == "America/New_York" and sample.accepting_rsvps is True


@pytest.mark.parametrize(
    "params, reason",
    [
        ({"timezone": "Mars/Olympus"}, "unknown_timezone"),
        ({"timezone": "../../etc/passwd"}, "unknown_timezone"),
        ({"timezone": ""}, "unknown_timezone"),
        ({"starts_at": "2027-05-01T19:00:00"}, "naive_starts_at"),
        ({"starts_at": "next friday"}, "invalid_starts_at"),
        ({"starts_at": "2027-05-01T19:00:00-05:00"}, "offset_mismatch"),  # LA is never -05:00
        (
            {"timezone": "America/New_York", "starts_at": "2027-03-14T02:30:00-05:00"},
            "offset_mismatch",
        ),  # nonexistent DST-gap wall time
        (
            {"timezone": "America/New_York", "starts_at": "2027-03-14T02:30:00-04:00"},
            "offset_mismatch",
        ),
        ({"starts_at": "2020-05-01T19:00:00-07:00"}, "starts_in_past"),
        ({"starts_at": "0001-01-01T00:00:00+14:00"}, "invalid_starts_at"),  # unrepresentable
        ({"starts_at": "9999-12-31T23:59:59-12:00"}, "invalid_starts_at"),
        ({"starts_at": "9999-12-31T23:00:00+00:00"}, "offset_mismatch"),  # representable, LA ≠ +00
        ({"slug": "La Night"}, "invalid_slug"),
        ({"slug": "x" * 101}, "invalid_slug"),
        ({"name": ""}, "invalid_name"),
        ({"city": "c" * 101}, "invalid_city"),
        ({"slug": "sample-night-01"}, "slug_exists"),
    ],
)
def test_create_rejects_invalid_input_without_rows(identity, params, reason):
    _, conn, _, _, factory = identity
    with factory() as db, db.begin():
        rejected(db, "create", "op-bad", create_params(**params), reason)
    assert audits(conn) == 0
    assert conn.scalar(select(func.count()).select_from(Event)) == 1


def test_fold_offset_selects_instant(identity):
    _, conn, _, _, factory = identity
    first = {"timezone": "America/New_York", "starts_at": "2027-11-07T01:30:00-04:00"}
    second = {"timezone": "America/New_York", "starts_at": "2027-11-07T01:30:00-05:00"}
    with factory() as db, db.begin():
        run(db, "create", "op-fold-1", create_params(slug="fold-edt", **first))
        run(db, "create", "op-fold-2", create_params(slug="fold-est", **second))
    rows = dict(conn.execute(select(Event.slug, Event.starts_at)).all())
    assert rows["fold-est"].timestamp() - rows["fold-edt"].timestamp() == 3600
    with factory() as db:
        assert show_event(db, "fold-edt")["local"] == "Nov 07 · 01:30 AM EDT"
        assert show_event(db, "fold-est")["local"] == "Nov 07 · 01:30 AM EST"


@pytest.mark.parametrize(
    "operator, reference, reason",
    [("", "ref", "invalid_operator"), ("   ", "ref", "invalid_operator")]
    + [("o" * 101, "ref", "invalid_operator"), (OPERATOR, "", "invalid_reference")]
    + [(OPERATOR, "r" * 201, "invalid_reference")],
)
def test_blank_or_overlong_labels_rejected(identity, operator, reference, reason):
    _, conn, _, _, factory = identity
    with factory() as db, db.begin():
        rejected(
            db,
            "set_state",
            reference,
            {"slug": "sample-night-01", "state": "open"},
            reason,
            operator,
        )
    assert audits(conn) == 0


def test_exact_retry_replays_and_conflicting_reuse_fails(identity, monkeypatch):
    _, conn, _, _, factory = identity
    params = create_params()  # frozen once; every retry below sends exactly this command
    with factory() as db, db.begin():
        first = run(db, "create", "op-retry", params)
    with factory() as db, db.begin():
        again = run(db, "create", "op-retry", params)
    assert again["status"] == "replayed" and again["result"] == "applied"
    assert again["event"] == first["event"]
    assert audits(conn) == 1
    with factory() as db, db.begin():
        rejected(db, "create", "op-retry", create_params(city="Oakland"), "reference_conflict")
        rejected(db, "create", "op-retry", params, "reference_conflict", operator="other")
        rejected(
            db, "set_state", "op-retry", {"slug": "la-night", "state": "open"}, "reference_conflict"
        )
    assert audits(conn) == 1
    # Replay wins over state checks: enabling intake again after the night opened would be
    # rejected as a new command, but the exact retry replays the stored result.
    intake = {"slug": "la-night", "enabled": True}
    with factory() as db, db.begin():
        run(
            db,
            "set_catalog",
            "op-retry-cat",
            {"slug": "la-night", "colorways": ["sample-haru-orange"]},
        )
        assert run(db, "set_rsvps", "op-retry-rsvp", intake)["status"] == "applied"
        assert (
            run(db, "set_state", "op-retry-open", {"slug": "la-night", "state": "open"})["status"]
            == "applied"
        )
    with factory() as db, db.begin():
        rejected(db, "set_rsvps", "op-retry-rsvp-2", intake, "requires_announced")
        replay = run(db, "set_rsvps", "op-retry-rsvp", intake)
        assert replay["status"] == "replayed" and replay["event"]["accepting_rsvps"] is True
        assert run(db, "create", "op-retry", params)["status"] == "replayed"
    assert audits(conn) == 4
    # Replay wins over the clock: the same create retried after its start time has passed.
    import app.events as module

    monkeypatch.setattr(module, "now", lambda: FUTURE + timedelta(days=1))
    with factory() as db, db.begin():
        rejected(db, "create", "op-retry-late", create_params(slug="late-night"), "starts_in_past")
        assert run(db, "create", "op-retry", params)["status"] == "replayed"
        assert run(db, "create", "op-retry", params)["event"] == first["event"]
    assert audits(conn) == 4


def test_catalog_is_atomic_and_preserves_pulls(identity):
    client, conn = joined(identity)
    factory = identity[4]
    assert save(client).status_code == 303
    with factory() as db, db.begin():
        color = db.scalar(select(Colorway))
        db.add(
            Colorway(
                style_id=color.style_id,
                slug="sample-haru-pink",
                name="pink",
                feeling="elsewhere",
                hex="#ffc0cb",
                price_cents=1,
                photo_path=color.photo_path,
            )
        )
    slug = {"slug": "sample-night-01"}
    with factory() as db, db.begin():
        rejected(
            db,
            "set_catalog",
            "op-cat-bad",
            {**slug, "colorways": ["sample-haru-pink", "missing"]},
            "unknown_colorway",
        )
        rejected(
            db,
            "set_catalog",
            "op-cat-dup",
            {**slug, "colorways": ["sample-haru-pink", "sample-haru-pink"]},
            "duplicate_colorway",
        )
        rejected(
            db, "set_catalog", "op-cat-form", {**slug, "colorways": ["Pink!"]}, "invalid_colorway"
        )
        rejected(
            db, "set_catalog", "op-cat-empty", {**slug, "colorways": []}, "intake_requires_catalog"
        )
        rejected(
            db, "set_catalog", "op-cat-none", {"slug": "nope", "colorways": []}, "unknown_event"
        )
    assert audits(conn) == 0
    assert conn.scalars(select(Colorway.slug).join(EventColorway)).all() == ["sample-haru-orange"]
    with factory() as db, db.begin():
        noop = run(db, "set_catalog", "op-cat-same", {**slug, "colorways": ["sample-haru-orange"]})
        swapped = run(db, "set_catalog", "op-cat-swap", {**slug, "colorways": ["sample-haru-pink"]})
    assert noop["status"] == "noop" and swapped["status"] == "applied"
    assert swapped["event"]["catalog"] == ["sample-haru-pink"]
    assert audits(conn) == 2
    before = json.loads(
        conn.scalar(select(EventOperation.before).where(EventOperation.reference == "op-cat-swap"))
    )
    assert before["catalog"] == ["sample-haru-orange"]
    # The withdrawn colorway's saved pull survives, stays visible in You, and is removable.
    assert conn.scalar(select(func.count()).select_from(Pull)) == 1
    assert "Haru · orange" in client.get("/you").text
    assert save(client).status_code == 404
    assert save(client, "no", return_to="you").status_code == 303
    assert conn.scalar(select(func.count()).select_from(Pull)) == 0
    assert conn.scalar(select(func.count()).select_from(PullChange)) == 2


def test_rsvps_and_state_gates(identity):
    _, conn, _, _, factory = identity
    slug = {"slug": "sample-night-01"}
    with factory() as db, db.begin():
        rejected(db, "set_state", "op-s1", {**slug, "state": "closed"}, "invalid_transition")
        rejected(db, "set_state", "op-s2", {**slug, "state": "announced"}, "invalid_state")
        rejected(db, "set_rsvps", "op-r0", {**slug, "enabled": "true"}, "invalid_enabled")
        assert run(db, "set_rsvps", "op-r1", {**slug, "enabled": True})["status"] == "noop"
        assert run(db, "set_rsvps", "op-r2", {**slug, "enabled": False})["status"] == "applied"
        assert run(db, "set_catalog", "op-c1", {**slug, "colorways": []})["status"] == "applied"
        rejected(db, "set_rsvps", "op-r3", {**slug, "enabled": True}, "intake_requires_catalog")
        rejected(db, "set_state", "op-s3", {**slug, "state": "open"}, "open_requires_catalog")
        assert (
            run(db, "set_catalog", "op-c2", {**slug, "colorways": ["sample-haru-orange"]})["status"]
            == "applied"
        )
        assert run(db, "set_rsvps", "op-r4", {**slug, "enabled": True})["status"] == "applied"
        opened = run(db, "set_state", "op-s4", {**slug, "state": "open"})
        assert opened["status"] == "applied" and opened["event"]["accepting_rsvps"] is False
        rejected(db, "set_rsvps", "op-r5", {**slug, "enabled": True}, "requires_announced")
        rejected(db, "set_catalog", "op-c3", {**slug, "colorways": []}, "open_requires_catalog")
        assert run(db, "set_state", "op-s5", {**slug, "state": "open"})["status"] == "noop"
        assert run(db, "set_state", "op-s6", {**slug, "state": "closed"})["status"] == "applied"
        rejected(db, "set_state", "op-s7", {**slug, "state": "open"}, "invalid_transition")
        rejected(db, "set_catalog", "op-c4", {**slug, "colorways": []}, "event_closed")
        rejected(db, "set_rsvps", "op-r6", {**slug, "enabled": False}, "event_closed")
        assert run(db, "set_state", "op-s8", {**slug, "state": "closed"})["status"] == "noop"
    event = fetch(factory, select(Event).where(Event.slug == "sample-night-01"))
    assert event.state == "closed" and event.accepting_rsvps is False
    assert audits(conn) == 9
    with factory() as db:
        shown = show_event(db, "sample-night-01")
    assert len(shown["operations"]) == 9 and {op["result"] for op in shown["operations"]} == {
        "applied",
        "noop",
    }
    assert shown["counts"] == {"rsvps": 0, "pulls": 0}
    with factory() as db, db.begin():
        db.execute(update(Event).values(state="announced", accepting_rsvps=False))
        db.execute(update(Event).values(starts_at=now() - timedelta(hours=1)))
        rejected(db, "set_rsvps", "op-r7", {**slug, "enabled": True}, "starts_in_past")


def test_lifecycle_reflects_in_garden_and_lists_no_pii(identity):
    client, conn = joined(identity)
    factory = identity[4]
    slug = {"slug": "sample-night-01"}
    with factory() as db, db.begin():
        run(db, "set_state", "op-open", {**slug, "state": "open"})
    garden = client.get(GARDEN)
    assert garden.status_code == 200
    assert 'action="/garden/sample-night-01/pulls/sample-haru-orange"' in garden.text
    assert "night closed" not in garden.text
    assert save(client).status_code == 303
    with factory() as db, db.begin():
        run(db, "set_state", "op-close", {**slug, "state": "closed"})
    assert "the room has emptied" in client.get(GARDEN).text
    assert save(client).status_code == 409  # closed: no new saves, even re-saves
    assert save(client, "no").status_code == 303  # removal still works
    assert save(client).status_code == 409
    assert conn.scalar(select(func.count()).select_from(RSVP)) == 1
    with factory() as db:
        listing = list_events(db)
        text = json.dumps(listing)
    assert listing[0]["counts"] == {"rsvps": 1, "pulls": 0}
    assert "amara@example.com" not in text.lower() and "Amara" not in text


def test_event_local_date_renders_without_time_in_invitation_and_garden(identity):
    client, conn, settings, _, factory = identity
    with factory() as db, db.begin():
        run(db, "create", "op-la", create_params())
        run(
            db,
            "set_catalog",
            "op-la-cat",
            {"slug": "la-night", "colorways": ["sample-haru-orange"]},
        )
        run(db, "set_rsvps", "op-la-rsvp", {"slug": "la-night", "enabled": True})
    event = fetch(factory, select(Event).where(Event.slug == "la-night"))
    local = render_night(event)
    assert local.endswith(("PDT", "PST")) and "ET" not in local.split()[-1]
    invite = client.get("/invite?event=la-night")
    assert invite.status_code == 200
    assert local_start(event).strftime("%A, %B %d").replace(" 0", " ") in invite.text
    assert local.split(" · ", 1)[1] in invite.text
    request_invite(client, event="la-night")
    assert confirm(client, last_token(conn, settings)).headers["location"] == "/garden/la-night"
    page = client.get("/garden/la-night")
    assert page.status_code == 200 and local.split(" · ")[0] in page.text
    assert local not in page.text  # UI shows the date; timezone calculation remains intact.
    sample_event = fetch(factory, select(Event).where(Event.slug == "sample-night-01"))
    sample_local = render_night(sample_event)
    assert sample_local.endswith(("EDT", "EST"))
    assert sample_local.split(" · ")[0] in client.get(GARDEN).text
    with factory() as db, db.begin():
        db.execute(update(Event).where(Event.slug == "la-night").values(timezone="Not/AZone"))
    fallback = render_night(fetch(factory, select(Event).where(Event.slug == "la-night")))
    assert fallback.endswith("UTC")  # garbage from manual SQL degrades truthfully
    assert fallback.split(" · ")[0] in client.get("/garden/la-night").text


def test_database_rejects_invalid_audit_rows(identity):
    from sqlalchemy.exc import IntegrityError

    factory = identity[4]
    with pytest.raises(IntegrityError), factory() as db, db.begin():
        db.execute(update(Event).values(timezone=""))
    for values in ({"action": "delete"}, {"result": "maybe"}):
        with pytest.raises(IntegrityError), factory() as db, db.begin():
            event = db.scalar(select(Event))
            db.add(
                EventOperation(
                    **{
                        "reference": "db-" + json.dumps(values),
                        "event_id": event.id,
                        "action": "set_state",
                        "operator": OPERATOR,
                        "fingerprint": "0" * 64,
                        "before": "{}",
                        "after": "{}",
                        "result": "applied",
                        **values,
                    }
                )
            )
            db.flush()


@pytest.mark.parametrize(
    "argv, code, reason",
    [
        (
            [
                "create",
                "x",
                "--name",
                "n",
                "--city",
                "c",
                "--starts-at",
                "2027-05-01T19:00:00-07:00",
                "--timezone",
                "Mars/Olympus",
                "--operator",
                "s",
                "--reference",
                "r",
            ],
            1,
            "unknown_timezone",
        ),
        (
            ["set-state", "x", "closed", "--operator", " ", "--reference", "r"],
            1,
            "invalid_operator",
        ),
        (["set-state", "x", "reopen", "--operator", "s", "--reference", "r"], 2, None),
        (["set-state", "x", "open"], 2, None),
    ],
)
def test_cli_rejects_with_json_and_no_traceback(argv, code, reason):
    env = {**os.environ, "DATABASE_URL": os.environ["TEST_DATABASE_URL"], "APP_ENV": "test"}
    env.setdefault("APP_SECRET", "test-secret-" + "0" * 40)
    env["PYTHONPATH"] = "."
    done = subprocess.run(
        [sys.executable, "-m", "scripts.events", *argv],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert done.returncode == code
    assert "Traceback" not in done.stderr and "postgresql" not in done.stdout + done.stderr
    if reason:
        assert json.loads(done.stdout) == {"status": "rejected", "reason": reason}
