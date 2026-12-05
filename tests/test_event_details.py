from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from test_events import create_params, run
from test_identity import confirm, last_token, request_invite

from app.events import OperationRejected, render_night
from app.invitations import calendar
from app.models import Event

pytest_plugins = ["test_identity"]


def test_details_replay_and_private_reversal(identity, monkeypatch):
    client, conn, settings, _, factory = identity
    monkeypatch.setattr("app.invitations.Session", factory)
    request_invite(client)
    confirm(client, last_token(conn, settings))
    params = {
        "slug": "sample-night-01",
        "private_venue": "Secret Studio",
        "private_location": "Hidden Street",
    }
    with factory() as db, db.begin():
        event = db.scalar(select(Event))
        params.update(
            ends_at=(event.starts_at + timedelta(hours=4)).astimezone(UTC).isoformat(),
            timezone="UTC",
        )
        first = run(db, "set_details", "details", params)
    with factory() as db, db.begin():
        assert run(db, "set_details", "details", params)["status"] == "replayed"
        assert run(db, "set_details", "same", params)["status"] == "noop"
        with pytest.raises(OperationRejected, match="reference_conflict"):
            run(db, "set_details", "details", {**params, "private_venue": "Other"})
    for index, announced in enumerate((False, True, False)):
        with factory() as db, db.begin():
            run(
                db,
                "set_details",
                "announce-" + str(index),
                {"slug": params["slug"], "venue_announced": announced},
            )
        for path in (
            "/invite?event=sample-night-01",
            "/garden/sample-night-01",
            "/you",
            "/invitation/sample-night-01",
            "/calendar/sample-night-01.ics",
        ):
            response = client.get(path)
            assert response.status_code == 200
            assert ("Secret Studio" in response.text) is announced
            assert ("Hidden Street" in response.text) is announced
            if not path.endswith('.ics'):
                assert ('https://www.google.com/maps/search/' in response.text) is announced
                if announced:
                    assert 'query=Hidden%20Street' in response.text
            if not announced:
                assert "venue to be announced" in response.text
        assert "DTEND:" in client.get("/calendar/sample-night-01.ics").text
    with factory() as db, db.begin():
        replay = run(db, "set_details", "details", params)
        assert replay["event"] == first["event"]
        run(db, "set_details", "clear", {"slug": params["slug"], "ends_at": None})
    assert "DTEND:" not in client.get("/calendar/sample-night-01.ics").text


@pytest.mark.parametrize(
    "extra,reason",
    [
        ({"ends_at": "2027-01-01T18:00:00"}, "naive_ends_at"),
        ({"ends_at": "2027-03-14T02:30:00-05:00"}, "offset_mismatch"),
        ({"ends_at": "2027-01-01T18:00:00-05:00"}, "ends_not_after_start"),
        ({"ends_at": "2027-01-01T17:00:00-05:00"}, "ends_not_after_start"),
        ({"venue_announced": "false"}, "invalid_venue_announced"),
        ({"private_venue": "x" * 201}, "invalid_private_venue"),
    ],
)
def test_rejected_details(identity, extra, reason):
    with identity[4]() as db, db.begin(), pytest.raises(OperationRejected, match=reason):
        run(
            db,
            "create",
            "bad",
            create_params(
                timezone="America/New_York", starts_at="2027-01-01T18:00:00-05:00", **extra
            ),
        )


def test_db_end_constraint(identity):
    with pytest.raises(IntegrityError), identity[4]() as db, db.begin():
        db.execute(update(Event).values(ends_at=Event.starts_at))


def test_compact_range_and_legacy():
    event = Event(
        id="test",
        name="Garden",
        city="NYC",
        starts_at=datetime(2026, 11, 13, 23, tzinfo=UTC),
        ends_at=datetime(2026, 11, 14, 3, tzinfo=UTC),
        timezone="America/New_York",
        venue_announced=False,
        private_venue="Secret",
        private_location="Address",
    )
    assert render_night(event) == "Nov 13 · 6–10 PM EST"
    assert "DTEND:20261114T030000Z" in calendar(event)
    event.ends_at += timedelta(days=1)
    assert "Nov 14 · 10 PM EST" in render_night(event)
    event.ends_at = None
    assert render_night(event) == "Nov 13 · 06:00 PM EST"
    assert "DTEND" not in calendar(event)


def test_historical_create_fingerprint_unchanged(identity):
    import json

    from app.events import fingerprint_for, normalize
    from app.models import EventOperation

    params = create_params()
    assert normalize("create", params) == params
    old_fingerprint = fingerprint_for("create", "staff", params)
    old_snapshot = {"slug": params["slug"], "old_result": True}
    with identity[4]() as db, db.begin():
        event = db.scalar(select(Event))
        db.add(
            EventOperation(
                reference="historical",
                event_id=event.id,
                action="create",
                operator="staff",
                fingerprint=old_fingerprint,
                before="null",
                after=json.dumps(old_snapshot),
                result="applied",
            )
        )
    with identity[4]() as db, db.begin():
        result = run(db, "create", "historical", params, operator="staff")
        assert result["status"] == "replayed" and result["event"] == old_snapshot
