"""Multi-rei orders: one grouped assignment mail per packing batch, one order summary on You,
one explicit one-use Claim all that re-checks every purchase and claims all or nothing."""

import copy
import json
import os
import secrets
import subprocess
import sys
from datetime import timedelta
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, update
from test_buyer_access import confirm, counts, link_token, mails
from test_checkout import ingest, process
from test_connected import online, snapshot
from test_identity import csrf

from app.identity import COOKIE, digest, now
from app.mailer import compose
from app.models import (
    ClaimProof,
    LoginSession,
    OnlineOrder,
    OnlineSlot,
    PackingCheck,
    Person,
    Purchase,
    RateBucket,
    Reconciliation,
    Vessel,
)
from app.packing import pack, pack_batch

pytest_plugins = ["test_connected"]

CHIPS = ["abcdef2345", "bbbbbbbbbb", "cccccccccc", "dddddddddd", "eeeeeeeeee"]


class Five(NamedTuple):
    client: object
    conn: object
    settings: object
    factory: object
    order: dict
    slots: list
    snap: dict


@pytest.fixture
def five(checkout, monkeypatch):
    """Ordinary paid order: five units of the mapped variant plus one unmapped review line."""
    client, conn, settings, factory = checkout
    monkeypatch.setattr("app.main.Session", factory)
    order = online(client, quantity=5)
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    with factory() as db, db.begin():
        base = db.scalar(select(Vessel).where(Vessel.chip_id == CHIPS[0]))
        for edition, chip in enumerate(CHIPS[1:], start=8):
            db.add(
                Vessel(
                    colorway_id=base.colorway_id,
                    chip_id=chip,
                    edition=edition,
                    season="Sample season",
                    birthplace="New York",
                )
            )
    snap = snapshot(order)
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: copy.deepcopy(snap))
    monkeypatch.setattr("app.ownership.fetch_order", lambda *a: copy.deepcopy(snap))
    slots = (
        conn.execute(
            select(OnlineSlot.id).where(OnlineSlot.line_id == 701).order_by(OnlineSlot.slot_index)
        )
        .scalars()
        .all()
    )
    return Five(client, conn, settings, factory, order, slots, snap)


def batch(fixture, pairs, reference):
    _, _, settings, factory, *_ = fixture
    with factory() as db, db.begin():
        return pack_batch(db, settings, pairs, "staff", reference)


def refused(fixture, pairs, reference):
    _, _, settings, factory, *_ = fixture
    with pytest.raises(HTTPException) as caught, factory() as db, db.begin():
        pack_batch(db, settings, pairs, "staff", reference)
    return caught.value


def by_status(conn, column):
    return dict(conn.execute(select(column, func.count()).group_by(column)).all())


def order_uuid(conn):
    return conn.scalar(select(OnlineOrder.id).where(OnlineOrder.order_id == 10412))


def sign_in(client, conn, settings, index=-1):
    """One buyer sign-in through the private link of one mail; the token only ever hashed."""
    client.cookies.clear()
    token = link_token(mails(conn, settings)[index])
    landed = confirm(client, token)
    assert landed.status_code == 303 and landed.headers["location"] == "/you"
    return token


def start_claim_all(client, conn):
    r = client.post(
        f"/orders/{order_uuid(conn)}/claim",
        data={"csrf": csrf(client, "/you")},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    location = urlsplit(r.headers["location"])
    assert location.path == f"/claim-all/{order_uuid(conn)}"
    return parse_qs(location.fragment)["token"][0]


def confirm_claim_all(client, conn, token):
    return client.post(
        f"/claim-all/{order_uuid(conn)}",
        data={"csrf": csrf(client, "/you"), "token": token},
        follow_redirects=False,
    )


def test_batch_packing_groups_one_mail_then_mails_only_new_units(five):
    conn, settings, slots = five.conn, five.settings, five.slots
    assert counts(conn)["mail"] == 1  # the order-received mail
    first = batch(five, list(zip(slots[:3], CHIPS[:3])), "crate-1")
    assert first["status"] == "packed" and first["notified"] == 3
    assert len(first["packed"]) == 3 and first["already_packed"] == []
    assert first["order_id"] == 10412
    assert counts(conn) == {
        "mail": 2,
        "links": 2,
        "people": 2,
        "purchases": 3,
        "effects": 3,
        "ownerships": 0,
    }
    grouped = mails(conn, settings)[1]
    assert grouped["to"] == ["guest@example.com"]
    assert grouped["subject"] == "your Rei's have been assigned"
    text = grouped["text"]
    assert "3 Rei's have been assigned to your order." in text
    assert "Order reference: 10412." in text
    for edition in (7, 8, 9):
        assert f"Your Rei: Haru · orange · № {edition:03d}." in text
    assert "№ 010" not in text and text.count("Your Rei:") == 3
    assert "together or one at a time" in text and "ship" not in text
    assert text.count("http://") == 1 and link_token(grouped)
    # Same batch again: nothing new, no mail, no link.
    again = batch(five, list(zip(slots[:3], CHIPS[:3])), "crate-1-retry")
    assert again["status"] == "already_packed" and again["notified"] == 0
    assert again["packed"] == [] and sorted(again["already_packed"]) == sorted(first["packed"])
    assert counts(conn)["mail"] == 2 and counts(conn)["links"] == 2
    # A later batch mixing one retried pair with two new units mails only the two new ones.
    later = batch(five, list(zip(slots[2:5], CHIPS[2:5])), "crate-2")
    assert later["status"] == "packed" and later["notified"] == 2
    assert later["already_packed"] == [first["packed"][2]]
    assert counts(conn)["mail"] == 3 and counts(conn)["purchases"] == 5
    second = mails(conn, settings)[2]
    assert second["subject"] == "your Rei's have been assigned"
    assert "2 Rei's have been assigned" in second["text"]
    assert "№ 010." in second["text"] and "№ 011." in second["text"]
    assert "№ 007" not in second["text"] and "№ 009" not in second["text"]
    assert by_status(conn, Vessel.state) == {"sold": 5}
    guest = select(Person.verified_at, Person.email_proven_at).where(
        Person.email == "guest@example.com"
    )
    assert conn.execute(guest).one() == (None, None)
    assert counts(conn)["ownerships"] == 0


def test_single_pack_keeps_the_one_unit_copy_and_shape(five):
    conn, settings, factory, slots = five.conn, five.settings, five.factory, five.slots
    with factory() as db, db.begin():
        result = pack(db, settings, slots[0], CHIPS[0], "staff", "bag-1")
    assert set(result) == {"status", "purchase_id"} and result["status"] == "packed"
    with factory() as db, db.begin():
        retry = pack(db, settings, slots[0], CHIPS[0], "staff", "bag-1-retry")
    assert retry == {"status": "already_packed", "purchase_id": result["purchase_id"]}
    single = mails(conn, settings)[1]
    assert single["subject"] == "your Rei has been assigned"
    assert "Your Rei has been assigned to your order." in single["text"]
    assert "Your Rei: Haru · orange · № 007." in single["text"]
    assert counts(conn)["mail"] == 2
    # A batch of one newly packed unit uses exactly the same copy.
    one = batch(five, [(slots[1], CHIPS[1])], "bag-2")
    assert one["notified"] == 1
    assert mails(conn, settings)[2]["subject"] == "your Rei has been assigned"
    assert "№ 008." in mails(conn, settings)[2]["text"]


def test_batch_is_atomic_and_scoped_to_one_order(five):
    client, conn, settings, factory, order, slots = (
        five.client,
        five.conn,
        five.settings,
        five.factory,
        five.order,
        five.slots,
    )
    unassigned = {"awaiting_packing": 5, "review_unmapped": 1}
    before = counts(conn)
    # One missing unit refuses the whole batch: nothing packed, no mail.
    exc = refused(five, [(slots[0], CHIPS[0]), (slots[1], "zzzzzzzzzz")], "crate-x")
    assert exc.status_code == 409 and exc.detail == "Unit unavailable"
    assert counts(conn) == before
    assert by_status(conn, OnlineSlot.status) == unassigned
    # The refusal rolled the whole transaction back, checks included (holds commit theirs).
    assert conn.scalar(select(func.count()).select_from(PackingCheck)) == 0
    assert by_status(conn, Vessel.state) == {"unclaimed": 5}
    # Duplicate slot or unit, empty, oversize and malformed labels are refused before any lock.
    assert refused(five, [(slots[0], CHIPS[0]), (slots[0], CHIPS[1])], "dup").status_code == 422
    assert refused(five, [(slots[0], CHIPS[0]), (slots[1], CHIPS[0])], "dup").status_code == 422
    assert refused(five, [], "empty").status_code == 422
    with pytest.raises(HTTPException) as caught, factory() as db, db.begin():
        pack_batch(db, settings, [(slots[0], CHIPS[0])], " ", "ref")
    assert caught.value.status_code == 422
    # A review line cannot be packed in a batch with eligible slots.
    review = conn.scalar(select(OnlineSlot.id).where(OnlineSlot.line_id == 702))
    assert (
        refused(five, [(slots[0], CHIPS[0]), (review, CHIPS[1])], "mix").detail
        == "Slot requires review"
    )
    # A second order's slot may not join the batch.
    other = copy.deepcopy(order)
    other["id"] = 10413
    other["line_items"] = [dict(other["line_items"][0], id=801, quantity=1)]
    ingest(client, other)
    assert process(five[:4])["status"] == "processed"
    foreign = conn.scalar(select(OnlineSlot.id).where(OnlineSlot.line_id == 801))
    assert refused(five, [(slots[0], CHIPS[0]), (foreign, CHIPS[1])], "cross").detail == (
        "A batch must belong to one order"
    )
    assert counts(conn)["purchases"] == 0 and counts(conn)["mail"] == 2  # two order mails only


def test_batch_hold_packs_nothing_and_mails_nothing(five, monkeypatch):
    conn, slots, snap = five.conn, five.slots, five.snap
    held = copy.deepcopy(snap)
    held["refunds"] = [{"id": "gid://shopify/Refund/1"}]
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: copy.deepcopy(held))
    result = batch(five, list(zip(slots[:3], CHIPS[:3])), "crate-held")
    assert result == {"status": "held", "reason": "Current order hold: payment_requires_review"}
    assert counts(conn)["purchases"] == 0 and counts(conn)["mail"] == 1
    statuses = by_status(conn, OnlineSlot.status)
    assert statuses == {"hold": 3, "awaiting_packing": 2, "review_unmapped": 1}
    checks = conn.execute(
        select(PackingCheck.result, func.count()).group_by(PackingCheck.result)
    ).all()
    assert checks == [("payment_requires_review", 3)]
    assert by_status(conn, Vessel.state) == {"unclaimed": 5}
    # Once the order is current again the held slots pack normally, with one grouped mail.
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: copy.deepcopy(snap))
    assert batch(five, list(zip(slots[:3], CHIPS[:3])), "crate-ok")["notified"] == 3
    assert counts(conn)["mail"] == 2 and counts(conn)["purchases"] == 3


def test_five_units_one_summary_one_sign_in_one_confirmation(five):
    client, conn, settings, slots = five.client, five.conn, five.settings, five.slots
    assert batch(five, list(zip(slots[:3], CHIPS[:3])), "crate-1")["notified"] == 3
    assert batch(five, list(zip(slots[3:], CHIPS[3:])), "crate-2")["notified"] == 2
    assert counts(conn)["mail"] == 3  # received + two grouped assignment mails
    sign_in(client, conn, settings)  # once, through the latest mail
    you = client.get("/you").text
    assert "order 10412 · 6 items" in you
    assert "1 item is still being prepared" in you
    assert you.count("claim all 5") == 1 and you.count("claim this Rei") == 5
    assert you.count("item 1 of") == 0  # one summary, not six rows
    for edition in range(7, 12):
        assert f"Haru · orange · № {edition}" in you  # each unit keeps its own record and claim
    token = start_claim_all(client, conn)
    assert len(token) == 43
    assert conn.scalar(select(func.count()).select_from(ClaimProof)) == 5
    landing = client.get(f"/claim-all/{order_uuid(conn)}")
    assert landing.status_code == 200
    assert "order 10412 · 5 to confirm" in landing.text and "Add these reis" not in landing.text
    assert "1 item is still being prepared and not included here." in landing.text
    assert landing.text.count('class="bag-image"') == 5 and "confirm my Rei&#39;s" in landing.text
    assert token not in landing.text and "guest@" not in landing.text
    assert landing.headers["cache-control"] == "no-store"
    assert counts(conn)["ownerships"] == 0  # the landing page claims nothing
    # Forged origin is refused with nothing owned, then the explicit confirmation claims all five.
    forged = client.post(
        f"/claim-all/{order_uuid(conn)}",
        data={"token": token},
        headers={"origin": "https://evil.invalid"},
    )
    assert forged.status_code == 403 and counts(conn)["ownerships"] == 0
    done = confirm_claim_all(client, conn, token)
    assert done.status_code == 303 and done.headers["location"] == "/you"
    assert counts(conn)["ownerships"] == 5
    assert by_status(conn, Vessel.state) == {"claimed": 5}
    assert conn.scalar(select(func.count()).where(ClaimProof.used_at.is_not(None))) == 5
    # One fresh reconciliation per purchase, and the purchases stay distinct records.
    assert conn.scalar(select(func.count()).select_from(Reconciliation)) == 5
    assert conn.scalar(select(func.count(func.distinct(Reconciliation.purchase_id)))) == 5
    assert conn.scalar(select(func.count()).where(Purchase.reconciliation_required.is_(True))) == 0
    rate = conn.scalar(
        select(RateBucket.count).where(
            RateBucket.key
            == digest(
                "claim:"
                + str(conn.scalar(select(Person.id).where(Person.email == "guest@example.com")))
            )
        )
    )
    assert rate == 2  # start + confirm, not one per unit
    # Replay of the same confirmation changes nothing.
    assert confirm_claim_all(client, conn, token).status_code == 409
    assert (
        client.post(
            f"/orders/{order_uuid(conn)}/claim", data={"csrf": csrf(client, "/you")}
        ).status_code
        == 409
    )  # nothing left to claim
    assert counts(conn)["ownerships"] == 5 and counts(conn)["mail"] == 3
    you = client.get("/you").text
    assert "5 yours · 1 awaiting catalog review" in you and "claim all" not in you
    assert you.count('class="bag-image"') == 5
    client.cookies.clear()
    for chip in CHIPS:
        public = client.get("/" + chip).text
        assert "found its person" in public and "guest" not in public and token not in public


def test_claim_all_excludes_unassigned_and_keeps_individual_claim(five):
    client, conn, settings, factory, slots = (
        five.client,
        five.conn,
        five.settings,
        five.factory,
        five.slots,
    )
    assert batch(five, list(zip(slots[:3], CHIPS[:3])), "crate-1")["notified"] == 3
    sign_in(client, conn, settings)
    you = client.get("/you").text
    assert "3 items are still being prepared" in you
    assert "claim all 3" in you
    token = start_claim_all(client, conn)
    assert (
        "3 items are still being prepared and not included here."
        in client.get(f"/claim-all/{order_uuid(conn)}").text
    )
    # A unit packed after the confirmation was prepared is left for a later claim.
    with factory() as db, db.begin():
        assert pack(db, settings, slots[3], CHIPS[3], "staff", "bag-4")["status"] == "packed"
    assert confirm_claim_all(client, conn, token).status_code == 303
    assert counts(conn)["ownerships"] == 3
    statuses = by_status(conn, OnlineSlot.status)
    assert statuses == {"packed": 4, "awaiting_packing": 1, "review_unmapped": 1}
    you = client.get("/you").text
    assert you.count('class="bag-image"') == 3 and "2 items are still being prepared" in you
    assert "claim all" in you and you.count("claim this Rei") == 1
    # The remaining unit still claims on its own through the unchanged single path.
    purchase = conn.scalar(select(Purchase.id).join(Vessel).where(Vessel.chip_id == CHIPS[3]))
    start = client.post(
        f"/purchases/{purchase}/claim", data={"csrf": csrf(client, "/you")}, follow_redirects=False
    )
    proof = parse_qs(urlsplit(start.headers["location"]).fragment)["token"][0]
    assert client.get(f"/claim/{purchase}").status_code == 200
    single = client.post(
        f"/claim/{purchase}",
        data={"csrf": csrf(client, "/you"), "token": proof},
        follow_redirects=False,
    )
    assert single.status_code == 303 and single.headers["location"] == "/" + CHIPS[3]
    assert counts(conn)["ownerships"] == 4
    # Single-claim proofs never confirm a bulk claim, and a spent bulk secret never confirms a single one.
    assert confirm_claim_all(client, conn, proof).status_code == 409
    assert (
        client.post(
            f"/claim/{purchase}", data={"csrf": csrf(client, "/you"), "token": token}
        ).status_code
        == 409
    )


def test_claim_all_is_all_or_nothing_with_a_clear_explanation(five, monkeypatch):
    client, conn, settings, factory, slots, snap = (
        five.client,
        five.conn,
        five.settings,
        five.factory,
        five.slots,
        five.snap,
    )
    assert batch(five, list(zip(slots, CHIPS)), "crate-all")["notified"] == 5
    sign_in(client, conn, settings)
    token = start_claim_all(client, conn)
    # Refunded since: every purchase is re-checked, none is claimed, each stays its own record.
    refunded = copy.deepcopy(snap)
    refunded["refunds"] = [{"id": "gid://shopify/Refund/1"}]
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: copy.deepcopy(refunded))
    failed = confirm_claim_all(client, conn, token)
    assert failed.status_code == 409
    assert "No Rei's were claimed." in failed.text
    assert failed.text.count("needs another check · not claimed") == 5
    assert "claim individually" in failed.text and token not in failed.text
    assert counts(conn)["ownerships"] == 0 and counts(conn)["mail"] == 2  # no mail from claims
    assert by_status(conn, Vessel.state) == {"sold": 5}
    assert conn.execute(
        select(Reconciliation.result, func.count()).group_by(Reconciliation.result)
    ).all() == [("payment_requires_review", 5)]
    assert conn.scalar(select(func.count()).where(Purchase.reconciliation_required.is_(True))) == 5
    assert conn.scalar(select(func.count()).where(ClaimProof.used_at.is_not(None))) == 0
    you = client.get("/you").text
    assert "ready for you" in you and "claim all 5" in you
    # One unit no longer claimable (four pass): still nothing is claimed, and the page says which.
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: copy.deepcopy(snap))
    with factory() as db, db.begin():
        db.execute(update(Vessel).where(Vessel.chip_id == CHIPS[4]).values(state="unclaimed"))
    partial = confirm_claim_all(client, conn, token)
    assert partial.status_code == 409
    assert partial.text.count("passed its check · not claimed") == 4
    assert partial.text.count("needs another check · not claimed") == 1
    assert counts(conn)["ownerships"] == 0
    assert by_status(conn, Vessel.state) == {
        "sold": 4,
        "unclaimed": 1,
    }
    # Current again: the same unspent confirmation claims all five, once.
    with factory() as db, db.begin():
        db.execute(update(Vessel).where(Vessel.chip_id == CHIPS[4]).values(state="sold"))
    assert confirm_claim_all(client, conn, token).status_code == 303
    assert counts(conn)["ownerships"] == 5
    assert confirm_claim_all(client, conn, token).status_code == 409


def test_claim_all_rejects_other_people_unproven_sessions_and_bad_tokens(five):
    client, conn, settings, factory, slots = (
        five.client,
        five.conn,
        five.settings,
        five.factory,
        five.slots,
    )
    assert batch(five, list(zip(slots, CHIPS)), "crate-all")["notified"] == 5
    uuid = order_uuid(conn)
    # Anonymous.
    client.cookies.clear()
    assert (
        client.post(f"/orders/{uuid}/claim", data={"csrf": csrf(client, "/login")}).status_code
        == 401
    )
    assert client.get(f"/claim-all/{uuid}", follow_redirects=False).headers["location"] == "/login"
    assert (
        client.post(
            f"/claim-all/{uuid}", data={"csrf": csrf(client, "/login"), "token": "x"}
        ).status_code
        == 401
    )
    # Another proven, signed-in person sees nothing of this order.
    raw = secrets.token_urlsafe(32)
    with factory() as db, db.begin():
        amara = db.scalar(select(Person).where(Person.email == "amara@example.com"))
        amara.email_proven_at = now()
        db.add(
            LoginSession(
                token_hash=digest(raw), person_id=amara.id, expires_at=now() + timedelta(days=1)
            )
        )
    client.cookies.set(COOKIE, raw)
    assert (
        client.post(f"/orders/{uuid}/claim", data={"csrf": csrf(client, "/you")}).status_code == 404
    )
    assert client.get(f"/claim-all/{uuid}").status_code == 404
    assert (
        client.post(
            f"/claim-all/{uuid}", data={"csrf": csrf(client, "/you"), "token": "x" * 43}
        ).status_code
        == 404
    )
    assert "order 10412" not in client.get("/you").text
    # The buyer with a session but no email proof must confirm a fresh link first.
    stale = secrets.token_urlsafe(32)
    with factory() as db, db.begin():
        guest = db.scalar(select(Person).where(Person.email == "guest@example.com"))
        db.add(
            LoginSession(
                token_hash=digest(stale), person_id=guest.id, expires_at=now() + timedelta(days=1)
            )
        )
    client.cookies.set(COOKIE, stale)
    assert (
        client.post(f"/orders/{uuid}/claim", data={"csrf": csrf(client, "/you")}).status_code == 403
    )
    you = client.get("/you").text
    assert "confirm your email to continue" in you and "claim all" not in you
    assert counts(conn)["ownerships"] == 0
    # Proven buyer: a wrong, expired or foreign-order token confirms nothing.
    sign_in(client, conn, settings)
    token = start_claim_all(client, conn)
    assert confirm_claim_all(client, conn, secrets.token_urlsafe(32)).status_code == 409
    assert confirm_claim_all(client, conn, "").status_code == 409
    with factory() as db, db.begin():
        db.execute(update(ClaimProof).values(expires_at=now() - timedelta(seconds=1)))
    assert confirm_claim_all(client, conn, token).status_code == 409
    assert counts(conn)["ownerships"] == 0
    assert client.post(f"/claim-all/{uuid}", data={"token": token}).status_code == 403  # no CSRF
    # Missing CSRF on start and a wrong-id order.
    assert client.post(f"/orders/{uuid}/claim", data={}).status_code == 403
    assert client.post(
        f"/orders/{secrets.token_hex(16)}/claim", data={"csrf": csrf(client, "/you")}
    ).status_code in (404, 422)
    # Starting again rotates the secret: the old one is spent, the new one works.
    fresh = start_claim_all(client, conn)
    assert confirm_claim_all(client, conn, token).status_code == 409
    assert confirm_claim_all(client, conn, fresh).status_code == 303
    assert counts(conn)["ownerships"] == 5


def test_grouped_mail_copy_fails_closed_on_bad_context():
    unit = {"style": "Haru", "colorway": "orange", "edition": 7}
    other = {"style": "Haru", "colorway": "orange", "edition": 8}
    assert compose("packing", {"order_id": 1, "reis": [unit]}) == compose(
        "packing", {"order_id": 1, "rei": unit}
    )
    subject, intro = compose("packing", {"order_id": 1, "reis": [unit, other]})
    assert subject == "your Rei's have been assigned" and intro.count("\n") == 4
    for bad in (
        {"order_id": 1, "reis": []},
        {"order_id": 1, "reis": [unit, unit]},
        {"order_id": 1, "reis": [unit] * 101},
        {"order_id": 1, "reis": unit},
        {"order_id": 1, "reis": [unit, {"style": "Haru", "colorway": "x\x07", "edition": 9}]},
        {"order_id": 1, "rei": unit, "reis": [other]},
        {"order_id": 1, "reis": [other], "items": 2},
    ):
        with pytest.raises((ValueError, TypeError)):
            compose("packing", bad)
    with pytest.raises(ValueError):
        compose("purchase", {"order_id": 1, "reis": [unit]})


@pytest.mark.parametrize(
    "argv,code,status",
    [
        (
            ["batch", "--operator", "s", "--reference", "r", "--pair", "not-a-uuid", "abcdef2345"],
            2,
            "rejected",
        ),
        (
            [
                "batch",
                "--operator",
                "s",
                "--reference",
                "r",
                "--pair",
                "00000000-0000-4000-8000-000000000000",
                "abcdef2345",
            ],
            1,
            "held",
        ),
        (["batch", "--operator", "s", "--reference", "r"], 2, None),
        (
            [
                "00000000-0000-4000-8000-000000000000",
                "abcdef2345",
                "--operator",
                "s",
                "--reference",
                "r",
            ],
            1,
            "held",
        ),
    ],
)
def test_packing_cli_batch_and_single_reject_with_json_and_no_traceback(argv, code, status):
    env = {**os.environ, "DATABASE_URL": os.environ["TEST_DATABASE_URL"], "APP_ENV": "test"}
    env.setdefault("APP_SECRET", "test-secret-" + "0" * 40)
    env["PYTHONPATH"] = "."
    done = subprocess.run(
        [sys.executable, "-m", "scripts.packing", *argv],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert done.returncode == code, done.stderr[-300:]
    assert "Traceback" not in done.stderr and "postgresql" not in done.stdout + done.stderr
    if status:
        assert json.loads(done.stdout)["status"] == status
