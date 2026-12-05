"""Operator privacy erasure: tombstones, refusals, replay guards and races with every writer.

The first group runs inside one rolled-back transaction like the rest of the suite. The race
group commits for real on the disposable test database (separate connections are the point),
truncating every application table before and after, with deterministic barriers: a writer is
paused at a known point and the other side is only released once PostgreSQL reports it waiting.
"""

import copy
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.orm import Session
from test_checkout import ingest, process
from test_commerce import SECRET, SHOP, headers
from test_connected import online, snapshot
from test_identity import confirm, csrf, request_invite
from test_marketing import drain, signup

from app import marketing_worker
from app.checkout import process_next
from app.commerce import WEBHOOK_PATH
from app.config import Settings
from app.db import Base, make_engine
from app.identity import COOKIE, digest, now
from app.mailer import cipher, deliver, dispatch_one
from app.main import create_app
from app.marketing import paid
from app.marketing_mock import mock_client
from app.models import (
    RSVP,
    Colorway,
    Consent,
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
    RateBucket,
    ShopifyReceipt,
    Vessel,
)
from app.packing import pack
from app.privacy import FOLLOWUP, ErasureRejected, erase, erased_since, report, subject_hash
from scripts.seed import seed

pytest_plugins = ["test_identity", "test_connected", "test_marketing"]

EMAIL = "amara@example.com"  # also the checkout fixture's signed-in person
COMMERCE = ("ownerships", "purchases", "online_orders", "online_slots", "vessels", "packing_audits")


def fingerprints(conn, skip=("privacy_erasures",)):
    out = {}
    for table in Base.metadata.sorted_tables:
        if table.name not in skip:
            out[table.name] = conn.scalar(
                text(
                    f"SELECT md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), '')) "
                    f"FROM {table.name} t"
                )
            )
    return out


def one(conn, statement):
    return Session(bind=conn).scalars(statement).one()


def pending_to(conn, settings, email):
    rows = conn.scalars(
        select(MailJob.payload).where(MailJob.status == "pending", MailJob.payload.is_not(None))
    ).all()
    return [
        body
        for body in (json.loads(cipher(settings).decrypt(row.encode())) for row in rows)
        if body["to"] == [email]
    ]


def token_of(body):
    return parse_qs(urlsplit(body["text"].split("\n\n")[1]).fragment)["token"][0]


def run_erase(factory, settings, email=EMAIL, reference="case-1", operator="staff"):
    with factory() as db, db.begin():
        return erase(db, settings, email, operator, reference)


def dry_run(factory, settings, email=EMAIL, reference="case-dry"):
    with factory() as db:
        transaction = db.begin()
        result = erase(db, settings, email, "staff", reference)
        transaction.rollback()
    return result


def member(identity, **invite):
    """Verified member with an RSVP, a saved pull, an unused second link and a pending login mail."""
    client, conn, settings, _, _ = identity
    assert request_invite(client, **invite).status_code == 200
    first = pending_to(conn, settings, EMAIL)[-1]
    assert confirm(client, token_of(first)).status_code == 303
    color = conn.scalar(select(Colorway.slug).order_by(Colorway.slug))
    saved = client.post(
        f"/garden/sample-night-01/pulls/{color}",
        data={"csrf": csrf(client, "/you"), "selected": "yes"},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    cookie = client.cookies.get(COOKIE)
    client.cookies.clear()
    assert request_invite(client, name="Amara Again", city="Queens").status_code == 200
    unused = token_of(pending_to(conn, settings, EMAIL)[-1])
    assert (
        client.post("/login", data={"csrf": csrf(client, "/login"), "email": EMAIL}).status_code
        == 200
    )
    client.cookies.set(COOKIE, cookie)
    return cookie, unused


def test_erasure_revokes_session_and_unused_link_cannot_recreate(identity):
    client, conn, settings, _, factory = identity
    assert conn.scalar(select(func.count()).select_from(Person)) == 0
    cookie, unused = member(identity)
    assert '<h1 class="t">hi, <span class="you-name">Amara</span>.</h1>' in client.get("/you").text
    assert len(pending_to(conn, settings, EMAIL)) == 3
    result = run_erase(factory, settings)
    assert result["status"] == "erased" and result["mode"] == "deleted"
    assert result["counts"] == {
        "login_sessions": 1,
        "magic_links": 3,
        "mail_jobs": 3,
        "people": 1,
        "pull_changes": 1,
        "pulls": 1,
        "rsvps": 1,
        "claim_proofs": 0,
    }
    for model in (Person, RSVP, Pull, PullChange, LoginSession, Consent, MagicLink):
        assert conn.scalar(select(func.count()).select_from(model)) == 0, model
    assert pending_to(conn, settings, EMAIL) == []
    # Old session: signed out. Unused RSVP link with the old name/city: unavailable, no person.
    client.cookies.set(COOKIE, cookie)
    assert client.get("/you", follow_redirects=False).headers["location"] == "/login"
    client.cookies.clear()
    replay = confirm(client, unused)
    assert replay.status_code == 400 and "unavailable" in replay.text
    assert conn.scalar(select(func.count()).select_from(Person)) == 0
    # /login for the erased address queues nothing (and still reveals nothing). The hourly
    # per-address limit (3) is already used by this fixture; rate buckets are a sweep concern.
    with factory() as db, db.begin():
        db.execute(delete(RateBucket))
    assert (
        client.post("/login", data={"csrf": csrf(client, "/login"), "email": EMAIL}).status_code
        == 200
    )
    assert (
        conn.scalar(select(func.count()).select_from(MailJob).where(MailJob.status == "pending"))
        == 0
    )
    # The ledger holds a keyed hash and counts only.
    row = one(conn, select(PrivacyErasure))
    stored = json.dumps([row.subject_hash, row.counts, row.reference, row.operator])
    assert "amara" not in stored.lower() and "queens" not in stored.lower()
    assert row.subject_hash == subject_hash(settings, EMAIL) and row.person_id is None
    assert report(Session(bind=conn)) == {
        "erasures": {"deleted": 1, "anonymized": 0, "refused": 0},
        "tombstones": 0,
        "provider_followups": 0,
    }


def test_fresh_signup_after_erasure_but_restored_old_link_barred(identity):
    client, conn, settings, _, factory = identity
    member(identity)
    with factory() as db, db.begin():
        old = db.scalar(select(MagicLink).order_by(MagicLink.created_at)).created_at
    run_erase(factory, settings)
    # A link row restored from before the erasure (same shape, older timestamp) never revives it.
    restored = "R" * 43
    with factory() as db, db.begin():
        db.add(
            MagicLink(
                token_hash=digest(restored),
                email=EMAIL,
                purpose="rsvp",
                event_id=conn.scalar(text("SELECT id FROM events LIMIT 1")),
                pending_name="Amara",
                pending_city="Brooklyn",
                created_at=old,
                expires_at=now() + timedelta(days=7),
            )
        )
        assert erased_since(db, settings, EMAIL, old)
    client.cookies.clear()
    assert confirm(client, restored).status_code == 400
    assert conn.scalar(select(func.count()).select_from(Person)) == 0
    # A new invitation after the erasure is a new, separately verified sign-up.
    with factory() as db, db.begin():
        db.execute(delete(RateBucket))  # hourly per-address limit used up by the fixture
    assert request_invite(client, name="New Amara", city="Oakland").status_code == 200
    fresh = confirm(client, token_of(pending_to(conn, settings, EMAIL)[-1]))
    assert fresh.status_code == 303
    person = one(conn, select(Person))
    assert (person.name, person.city, person.source) == ("New Amara", "Oakland", "invitation")
    assert person.erased_at is None and person.email_proven_at is not None


def test_queued_mail_is_cancelled_and_other_mail_still_delivered(identity, tmp_path):
    client, _, settings, _, factory = identity
    member(identity)
    client.cookies.clear()
    assert request_invite(client, email="Other@example.com", name="Ola").status_code == 200
    run_erase(factory, settings)
    sent = []

    def sender(settings, job_id, payload):
        sent.append(payload["to"])
        return deliver(settings, job_id, payload)

    while dispatch_one(None, settings, sender):
        pass
    assert sent == [["other@example.com"]]
    outbox = [json.loads(p.read_text()) for p in tmp_path.glob("*.json")]
    assert [body["to"] for body in outbox] == [["other@example.com"]]


def test_dry_run_counts_and_changes_nothing(identity):
    _, conn, settings, _, factory = identity
    member(identity)
    before = fingerprints(conn, skip=())
    preview = dry_run(factory, settings)
    assert fingerprints(conn, skip=()) == before
    assert conn.scalar(select(func.count()).select_from(PrivacyErasure)) == 0
    real = run_erase(factory, settings)
    assert preview["counts"] == real["counts"] and preview["mode"] == real["mode"]


def test_reference_replay_conflict_and_validation(identity):
    _, conn, settings, _, factory = identity
    member(identity)
    first = run_erase(factory, settings)
    after = fingerprints(conn, skip=())
    again = run_erase(factory, settings)
    assert again["status"] == "replayed" and again["counts"] == first["counts"]
    assert fingerprints(conn, skip=()) == after
    with pytest.raises(ErasureRejected) as conflict:
        run_erase(factory, settings, email="someone@example.com")
    assert conflict.value.reason == "reference_conflict"
    for kwargs, reason in [
        ({"email": "not-an-address"}, "invalid_email"),
        ({"email": "x@erased.invalid"}, "invalid_email"),
        ({"operator": " "}, "invalid_operator"),
        ({"reference": "r" * 201}, "invalid_reference"),
    ]:
        with pytest.raises(ErasureRejected) as rejected:
            run_erase(factory, settings, **{"reference": "case-2", **kwargs})
        assert rejected.value.reason == reason
    # A second, independent erasure of the same address with nothing left is a recorded no-op.
    nothing = run_erase(factory, settings, reference="case-3")
    assert nothing["mode"] == "deleted" and nothing["counts"] == {"magic_links": 0, "mail_jobs": 0}
    assert fingerprints(conn, skip=()) != after  # only the ledger grew
    assert fingerprints(conn) == {k: v for k, v in after.items() if k != "privacy_erasures"}


@pytest.fixture
def owner(checkout, monkeypatch):
    """Online buyer whose one unit is packed; claimed later by the individual tests."""
    client, conn, settings, factory = checkout
    monkeypatch.setattr("app.main.Session", factory)
    monkeypatch.setattr("app.mailer.Session", factory)
    order = online(client, quantity=1)
    order["line_items"] = order["line_items"][:1]
    order["email"] = "Owner@example.com"
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    snap = snapshot(order)
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: copy.deepcopy(snap))
    monkeypatch.setattr("app.ownership.fetch_order", lambda *a: copy.deepcopy(snap))
    return client, conn, settings, factory, order


def claim(owner_fixture):
    client, conn, settings, factory, _ = owner_fixture
    slot = conn.scalar(select(OnlineSlot.id))
    with factory() as db, db.begin():
        purchase_id = pack(db, settings, slot, "abcdef2345", "staff", "pack-1")["purchase_id"]
    client.cookies.clear()
    landed = confirm(client, token_of(pending_to(conn, settings, "owner@example.com")[-1]))
    assert landed.status_code == 303 and landed.headers["location"] == "/you"
    start = client.post(
        f"/purchases/{purchase_id}/claim",
        data={"csrf": csrf(client, "/you")},
        follow_redirects=False,
    )
    raw = parse_qs(urlsplit(start.headers["location"]).fragment)["token"][0]
    done = client.post(
        f"/claim/{purchase_id}",
        data={"csrf": csrf(client, "/you"), "token": raw},
        follow_redirects=False,
    )
    assert done.status_code == 303 and done.headers["location"] == "/abcdef2345"
    return purchase_id


def test_active_commerce_is_refused_without_changing_it(owner):
    client, conn, settings, factory, order = owner
    # Pending receipt for another order of the same buyer, then an unpacked order, then unclaimed.
    second = copy.deepcopy(order)
    second["id"] += 1
    ingest(client, second)
    before = fingerprints(conn)
    refused = run_erase(factory, settings, email="owner@example.com", reference="case-r")
    assert (refused["status"], refused["refusal_reason"]) == ("refused", "pending_receipt")
    assert fingerprints(conn) == before
    row = one(conn, select(PrivacyErasure))
    assert (row.mode, row.completed_at, row.counts) == ("refused", None, "{}")
    with factory() as db, db.begin():
        db.execute(
            update(ShopifyReceipt)
            .where(ShopifyReceipt.order_id == second["id"])
            .values(status="expired", payload=None, reason="retention_expired")
        )
    assert (
        run_erase(factory, settings, email="owner@example.com", reference="case-r")[
            "refusal_reason"
        ]
        == "unpacked_order"
    )
    slot = conn.scalar(select(OnlineSlot.id))
    with factory() as db, db.begin():
        pack(db, settings, slot, "abcdef2345", "staff", "pack-1")
    retry = run_erase(factory, settings, email="owner@example.com", reference="case-r")
    assert retry["refusal_reason"] == "unclaimed_purchase"
    assert conn.scalar(select(func.count()).select_from(PrivacyErasure)) == 1  # same request
    assert conn.scalar(select(Vessel.state).where(Vessel.chip_id == "abcdef2345")) == "sold"


def test_claimed_owner_is_anonymized_and_public_record_is_unchanged(owner):
    client, conn, settings, factory, _ = owner
    claim(owner)
    owner_cookie = client.cookies.get(COOKIE)
    person = one(conn, select(Person).where(Person.email == "owner@example.com"))
    public = TestClient(client.app)
    page_before = public.get("/abcdef2345").text
    with factory() as db, db.begin():
        db.get(Person, person.id).phone = "+442083661177"
    commerce = {k: v for k, v in fingerprints(conn).items() if k in COMMERCE}
    result = run_erase(factory, settings, email="owner@example.com", reference="case-o")
    assert result["mode"] == "anonymized" and result["counts"]["people"] == 1
    tomb = one(conn, select(Person).where(Person.id == person.id))
    assert tomb.erased_at is not None and (tomb.name, tomb.city) == ("", "")
    assert tomb.phone is None
    assert tomb.email == f"erased+{person.id.hex}@erased.invalid" and tomb.email_proven_at is None
    assert {k: v for k, v in fingerprints(conn).items() if k in COMMERCE} == commerce
    assert conn.scalar(select(Ownership.person_id)) == person.id
    assert conn.scalar(select(Vessel.state).where(Vessel.chip_id == "abcdef2345")) == "claimed"
    assert public.get("/abcdef2345").text == page_before
    client.cookies.set(COOKIE, owner_cookie)
    assert client.get("/you", follow_redirects=False).headers["location"] == "/login"
    # The tombstone cannot be addressed: login for the old address queues nothing.
    client.cookies.clear()
    client.post("/login", data={"csrf": csrf(client, "/login"), "email": "owner@example.com"})
    assert pending_to(conn, settings, "owner@example.com") == []
    assert report(Session(bind=conn))["tombstones"] == 1


def test_late_old_receipt_never_recreates_or_contacts(owner):
    client, conn, settings, factory, order = owner
    claim(owner)
    received_before = now()
    run_erase(factory, settings, email="owner@example.com", reference="case-late")
    # A receipt received before the erasure but committed/restored after it.
    late = copy.deepcopy(order)
    late["id"] += 5
    ingest(client, late)
    with factory() as db, db.begin():
        db.execute(
            update(ShopifyReceipt)
            .where(ShopifyReceipt.order_id == late["id"])
            .values(created_at=received_before)
        )
    people = conn.scalar(select(func.count()).select_from(Person))
    mail = conn.scalar(select(func.count()).select_from(MailJob))
    assert process(owner[:4])["reason"] == "buyer_erased"
    assert conn.scalar(select(func.count()).select_from(Person)) == people
    assert conn.scalar(select(func.count()).select_from(MailJob)) == mail
    assert (
        conn.scalar(
            select(func.count())
            .select_from(MagicLink)
            .where(MagicLink.email == "owner@example.com")
        )
        == 0
    )
    assert conn.scalar(select(func.count()).select_from(OnlineOrder)) == 1
    # Staff re-drive of a held receipt checks the erasure before any provider read.
    from app.ownership import reconcile_late_receipt

    with factory() as db, db.begin():
        receipt = db.scalar(select(ShopifyReceipt).where(ShopifyReceipt.order_id == late["id"]))
        receipt.reason = "payment_time_requires_reconciliation"
        assert reconcile_late_receipt(db, settings, receipt) == "buyer_erased"
    # A first delivery received after the erasure is a new order and binds a new buyer.
    fresh = copy.deepcopy(order)
    fresh["id"] += 9
    ingest(client, fresh)
    assert process(owner[:4])["status"] == "processed"
    new = one(conn, select(Person).where(Person.email == "owner@example.com"))
    assert new.erased_at is None and new.source == "paid_order"
    # And the erased-receipt review does not block erasing that new buyer later.
    assert (
        run_erase(factory, settings, email="owner@example.com", reference="case-new")[
            "refusal_reason"
        ]
        == "unpacked_order"
    )


def test_marketing_contact_is_anonymized_and_jobs_superseded(identity):
    _, conn, settings, _, factory = identity
    member(identity)
    with factory() as db, db.begin():
        person = db.scalar(select(Person))
        contact = MarketingContact(
            email=EMAIL, person_id=person.id, allowed=True, provider_id="prof-1"
        )
        db.add(contact)
        db.flush()
        for status in ("pending", "accepted", "done"):
            db.add(
                MarketingJob(
                    contact_id=contact.id,
                    dedupe_key=f"k-{status}",
                    operation="profile",
                    payload="cipher" if status != "done" else None,
                    status=status,
                    expires_at=now() + timedelta(days=1),
                    next_attempt_at=now(),
                )
            )
    result = run_erase(factory, settings)
    assert result["mode"] == "deleted"  # marketing rows never force a tombstone
    assert result["provider_followup"] == "klaviyo_profile_deletion_required"
    contact = one(conn, select(MarketingContact))
    assert contact.email.endswith("@erased.invalid") and contact.person_id is None
    assert contact.allowed is False and contact.provider_id == "prof-1"
    jobs = dict(conn.execute(select(MarketingJob.dedupe_key, MarketingJob.status)).all())
    assert jobs == {"k-pending": "superseded", "k-accepted": "superseded", "k-done": "done"}
    assert (
        conn.scalar(
            select(func.count()).select_from(MarketingJob).where(MarketingJob.payload.is_not(None))
        )
        == 0
    )


MARKETED = "marketing@example.com"  # test_marketing.signup address


def provider_requests(state):
    return [(r["method"], r["path"]) for r in json.loads(state.read_text()).get("requests", [])]


def test_lost_profile_acknowledgement_still_records_provider_followup(marketing):
    """The import reached the provider but the reply was lost: provider_id is never written."""
    _, conn, settings, engine, factory, provider, state = marketing
    signup(marketing)
    state.write_text(json.dumps({"faults": {"/api/profile-import": ["timeout_after_accept"]}}))
    assert marketing_worker.dispatch_one(engine, settings, provider)["status"] == "pending"
    assert MARKETED in json.loads(state.read_text())["profiles"]  # the provider holds the profile
    assert conn.scalar(select(MarketingContact.provider_id)) is None
    with factory() as db, db.begin():
        result = erase(db, settings, MARKETED, "staff", "case-lost-ack")
    assert (result["mode"], result["provider_followup"]) == ("deleted", FOLLOWUP)
    assert conn.scalar(select(MarketingJob.status)) == "superseded"
    assert marketing_worker.dispatch_one(engine, settings, provider) is None  # no retry after


def test_accepted_purchase_without_profile_id_still_records_provider_followup(marketing):
    """The event creates the provider profile by email even though the profile job failed."""
    _, conn, settings, _, factory, _, state = marketing
    email = "paid@example.com"
    with factory() as db, db.begin():
        person = Person(email=email, name="pending", city="", source="paid_order")
        db.add(person)
        db.flush()
        order = {
            "id": 4321,
            "currency": "USD",
            "line_items": [{"id": 1, "variant_id": 9001, "quantity": 1, "price": "20.00"}],
        }
        paid(db, settings, person, order, "rei-fixture.myshopify.com")
    state.write_text(json.dumps({"faults": {"/api/profile-import": [400]}}))
    drain(marketing)
    jobs = dict(conn.execute(select(MarketingJob.operation, MarketingJob.status)).all())
    assert jobs == {"profile": "failed", "purchase": "accepted"}
    assert conn.scalar(select(MarketingContact.provider_id)) is None
    assert len(json.loads(state.read_text())["events"]) == 1
    with factory() as db, db.begin():
        result = erase(db, settings, email, "staff", "case-event")
    assert (result["mode"], result["provider_followup"]) == ("deleted", FOLLOWUP)


def test_never_dispatched_contact_needs_no_provider_followup(marketing):
    """Preservation: no attempt and no provider id means the provider never saw the address."""
    _, conn, settings, engine, factory, provider, state = marketing
    signup(marketing)
    assert conn.scalar(select(MarketingJob.attempts)) == 0
    with factory() as db, db.begin():
        result = erase(db, settings, MARKETED, "staff", "case-quiet")
    assert (result["mode"], result["provider_followup"]) == ("deleted", None)
    assert result["counts"]["marketing_jobs"] == 1
    assert marketing_worker.dispatch_one(engine, settings, provider) is None
    assert provider_requests(state) == []
    with factory() as db, db.begin():
        assert report(db)["provider_followups"] == 0


def test_cli_rejects_without_traceback_and_reports_counts():
    env = {
        **os.environ,
        "DATABASE_URL": os.environ["TEST_DATABASE_URL"],
        "APP_ENV": "test",
        "APP_SECRET": "synthetic-cli-secret-0123456789abcdefghijklmnop",
    }
    for argv, code, reason in [
        (["erase", "--email", "nope", "--operator", "s", "--reference", "r"], 1, "invalid_email"),
        (
            ["erase", "--email", "a@example.com", "--operator", "", "--reference", "r"],
            1,
            "invalid_operator",
        ),
    ]:
        done = subprocess.run(
            [sys.executable, "-m", "scripts.privacy", *argv],
            capture_output=True,
            check=False,
            text=True,
            env=env,
        )
        assert done.returncode == code and json.loads(done.stdout) == {
            "status": "rejected",
            "reason": reason,
        }
        assert "Traceback" not in done.stderr and "a@example.com" not in done.stdout
    shown = subprocess.run(
        [sys.executable, "-m", "scripts.privacy", "report"],
        capture_output=True,
        check=False,
        text=True,
        env=env,
    )
    assert shown.returncode == 0 and json.loads(shown.stdout)["status"] == "ok"


# ---------------------------------------------------------------- races (real commits)


def truncate(engine):
    # Channels are migration-seeded reference data, outside privacy subjects.
    names = ", ".join(
        table.name for table in Base.metadata.sorted_tables if table.name != "editorial_channels"
    )
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))


@pytest.fixture
def live(tmp_path):
    settings = Settings(
        database_url=os.environ["TEST_DATABASE_URL"],
        app_env="test",
        mail_backend="local",
        local_mail_dir=str(tmp_path / "mail"),
        shopify_shop_domain=SHOP,
        shopify_webhook_secret=SECRET,
        shopify_checkout_enabled=True,
    )
    app = create_app(settings)
    engine = app.state.engine
    truncate(engine)
    with Session(engine) as db, db.begin():
        seed(db)
        db.execute(update(Colorway).values(shopify_variant_id=9001, price_cents=12500))
    with TestClient(app) as client:
        yield client, settings, engine, tmp_path / "mail"
    truncate(engine)
    engine.dispose()


class Gate:
    """Pause one side at a known point; release it only once the other side is waiting."""

    def __init__(self):
        self.reached, self.release = threading.Event(), threading.Event()

    def wrap(self, function):
        def paused(*args, **kwargs):
            self.reached.set()
            assert self.release.wait(5)
            return function(*args, **kwargs)

        return paused

    def wrap_after(self, function):
        def paused(*args, **kwargs):
            result = function(*args, **kwargs)
            self.reached.set()
            assert self.release.wait(5)
            return result

        return paused


def background(function, *args):
    out = {}

    def run():
        try:
            out["value"] = function(*args)
        except BaseException as exc:  # noqa: BLE001 - re-raised by finish()
            out["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, out


def finish(job):
    thread, out = job
    thread.join(6)
    assert not thread.is_alive(), "worker still running"
    if "error" in out:
        raise out["error"]
    return out["value"]


def waiting_on_lock(engine, count=1, timeout=2.5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            waiting = conn.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
        if waiting >= count:
            return waiting
        time.sleep(0.02)
    raise AssertionError("no lock wait observed")


def erase_live(engine, settings, email=EMAIL, reference="race-1"):
    with Session(engine) as db, db.begin():
        return erase(db, settings, email, "staff", reference)


def scalar(engine, statement):
    with Session(engine) as db:
        return db.scalar(statement)


def live_token(engine, settings, email=EMAIL):
    with engine.connect() as conn:
        return token_of(pending_to(conn, settings, email)[-1])


def test_race_verification_first_then_erasure_removes_what_it_created(live, monkeypatch):
    client, settings, engine, _ = live
    assert request_invite(client).status_code == 200
    gate = Gate()
    from app import marketing

    monkeypatch.setattr(marketing, "prove", gate.wrap(marketing.prove))
    verifying = background(confirm, client, live_token(engine, settings))
    assert gate.reached.wait(3)  # confirmation holds the email lock and the link row
    erasing = background(erase_live, engine, settings)
    waiting_on_lock(engine)
    gate.release.set()
    assert finish(verifying).status_code == 303
    result = finish(erasing)
    assert result["mode"] == "deleted"
    assert result["counts"]["login_sessions"] == 1 and result["counts"]["people"] == 1
    assert scalar(engine, select(func.count()).select_from(Person)) == 0
    assert client.get("/you", follow_redirects=False).headers["location"] == "/login"


def test_race_erasure_first_blocks_verification_which_then_fails(live, monkeypatch):
    client, settings, engine, _ = live
    assert request_invite(client).status_code == 200
    token = live_token(engine, settings)
    gate = Gate()
    from app import privacy

    monkeypatch.setattr(privacy, "refusal", gate.wrap_after(privacy.refusal))
    erasing = background(erase_live, engine, settings)
    assert gate.reached.wait(3)  # erasure holds the email lock
    verifying = background(confirm, client, token)
    waiting_on_lock(engine)  # confirmation waits for the email lock, holding no link row lock
    gate.release.set()
    result = finish(erasing)
    assert result["counts"]["magic_links"] == 1 and result["counts"]["mail_jobs"] == 1
    response = finish(verifying)
    assert response.status_code == 400 and "unavailable" in response.text
    assert scalar(engine, select(func.count()).select_from(Person)) == 0


def test_race_mail_in_delivery_completes_first_and_the_rest_is_cancelled(live, monkeypatch):
    client, settings, engine, outbox = live
    assert request_invite(client).status_code == 200
    assert confirm(client, live_token(engine, settings)).status_code == 303
    client.post("/login", data={"csrf": csrf(client, "/login"), "email": EMAIL})
    gate = Gate()
    sending = background(dispatch_one, engine, settings, gate.wrap(deliver))
    assert gate.reached.wait(3)  # dispatcher holds the oldest mail row during delivery I/O
    erasing = background(erase_live, engine, settings)
    waiting_on_lock(engine)
    gate.release.set()
    assert finish(sending) is True
    result = finish(erasing)
    assert result["counts"]["mail_jobs"] == 1  # the delivered one was no longer pending
    sent_at = scalar(engine, select(MailJob.sent_at).where(MailJob.status == "sent"))
    completed = scalar(engine, select(PrivacyErasure.completed_at))
    assert sent_at < completed
    assert dispatch_one(engine, settings) is False
    assert len(list(outbox.glob("*.json"))) == 1


def test_race_commerce_binding_first_makes_erasure_refuse(live, monkeypatch):
    client, settings, engine, _ = live
    order = online(client, quantity=1)
    order["line_items"] = order["line_items"][:1]
    order["email"] = EMAIL
    raw = json.dumps(order).encode()
    assert client.post(WEBHOOK_PATH, content=raw, headers=headers(raw)).status_code == 200
    gate = Gate()
    from app import packing

    monkeypatch.setattr(packing, "queue_mail", gate.wrap(packing.queue_mail))

    def lane():
        with Session(engine) as db, db.begin():
            return process_next(db, settings)

    binding = background(lane)
    assert gate.reached.wait(3)  # buyer bound under the email lock, mail not yet queued
    erasing = background(erase_live, engine, settings)
    waiting_on_lock(engine)
    gate.release.set()
    assert finish(binding)["status"] == "processed"
    result = finish(erasing)
    assert (result["status"], result["refusal_reason"]) == ("refused", "unpacked_order")
    assert scalar(engine, select(func.count()).select_from(OnlineOrder)) == 1
    assert scalar(engine, select(Person.email)) == EMAIL


def test_race_receipt_arriving_during_erasure_is_held_not_bound(live, monkeypatch):
    client, settings, engine, _ = live
    assert request_invite(client).status_code == 200
    assert confirm(client, live_token(engine, settings)).status_code == 303
    gate = Gate()
    from app import privacy

    monkeypatch.setattr(privacy, "refusal", gate.wrap_after(privacy.refusal))
    erasing = background(erase_live, engine, settings)
    assert gate.reached.wait(3)  # receipt scan done, email lock held
    order = online(client, quantity=1)
    order["line_items"] = order["line_items"][:1]
    order["email"] = EMAIL
    raw = json.dumps(order).encode()
    assert client.post(WEBHOOK_PATH, content=raw, headers=headers(raw)).status_code == 200

    def lane():
        with Session(engine) as db, db.begin():
            return process_next(db, settings)

    binding = background(lane)
    waiting_on_lock(engine)
    gate.release.set()
    assert finish(erasing)["mode"] == "deleted"
    assert finish(binding)["reason"] == "buyer_erased"
    assert scalar(engine, select(func.count()).select_from(Person)) == 0
    assert scalar(engine, select(func.count()).select_from(OnlineOrder)) == 0
    assert scalar(engine, select(func.count()).select_from(MagicLink)) == 0
    with engine.connect() as conn:
        assert pending_to(conn, settings, EMAIL) == []
    # Terminal review, not a stuck pending item: the lane is empty afterwards.
    with Session(engine) as db, db.begin():
        assert process_next(db, settings) is None


class SlowProvider:
    def __init__(self, gate):
        self.gate = gate

    def request(self, method, path, json=None, headers=None):
        self.gate.reached.set()
        assert self.gate.release.wait(5)
        return httpx.Response(202, json={"data": {"id": "prof-synthetic"}})


def test_race_marketing_lease_in_flight_refuses_then_retry_erases(live):
    """A live lease before the fenced write refuses; the write itself is waited for (below)."""
    client, settings, engine, _ = live
    settings.marketing_enabled = True
    values = {"csrf": csrf(client, "/join"), "email": EMAIL, "name": "Amara"}
    assert client.post("/join", data=values).status_code == 200
    worker_engine, gate, sent = make_engine(settings), Gate(), Gate()
    sent.release.set()

    def claimed(session):
        if session.bind is worker_engine and not gate.reached.is_set():
            gate.reached.set()
            assert gate.release.wait(5)

    event.listen(Session, "after_commit", claimed)
    try:
        dispatching = background(
            marketing_worker.dispatch_one, worker_engine, settings, SlowProvider(sent)
        )
        assert gate.reached.wait(3)  # lease committed, provider request not yet fenced
        first = erase_live(engine, settings, reference="race-m")
        assert (first["status"], first["refusal_reason"]) == ("refused", "marketing_in_flight")
        gate.release.set()
        assert finish(dispatching)["status"] == "done" and sent.reached.is_set()
    finally:
        gate.release.set()
        event.remove(Session, "after_commit", claimed)
        worker_engine.dispose()
    retry = erase_live(engine, settings, reference="race-m")
    assert (
        retry["status"] == "erased"
        and retry["provider_followup"] == "klaviyo_profile_deletion_required"
    )
    with Session(engine) as db:
        contact = db.scalar(select(MarketingContact))
        assert contact.email.endswith("@erased.invalid")
        assert (
            db.scalar(
                select(func.count())
                .select_from(MarketingJob)
                .where(MarketingJob.payload.is_not(None))
            )
            == 0
        )
    assert marketing_worker.dispatch_one(engine, settings, SlowProvider(Gate())) is None
    assert re.fullmatch(r"[0-9a-f]{64}", scalar(engine, select(PrivacyErasure.subject_hash)))


def pause_after_completion_job_lock(worker_engine, gate):
    """Hold the worker's completion transaction right after it has locked the job row.

    The fence locks the same row first, before the provider write; skip that one."""
    seen = []

    @event.listens_for(worker_engine, "after_cursor_execute")
    def held(conn, cursor, statement, *args):
        if (
            "FROM marketing_jobs" in statement
            and "FOR UPDATE" in statement
            and "SKIP LOCKED" not in statement
            and not gate.reached.is_set()
        ):
            seen.append(statement)
            if len(seen) == 2:
                gate.reached.set()
                assert gate.release.wait(5)


def test_race_marketing_completion_holding_job_does_not_deadlock_erasure(live, tmp_path):
    """Completion holds the job row when erasure arrives: no 40P01 and the provider id survives."""
    client, settings, engine, _ = live
    settings.marketing_enabled = True
    values = {"csrf": csrf(client, "/join"), "email": EMAIL, "name": "Amara"}
    assert client.post("/join", data=values).status_code == 200
    state = tmp_path / "provider.json"
    state.write_text("{}")
    worker_engine, gate = make_engine(settings), Gate()
    pause_after_completion_job_lock(worker_engine, gate)
    try:
        with mock_client(state) as provider:
            dispatching = background(
                marketing_worker.dispatch_one, worker_engine, settings, provider
            )
            assert gate.reached.wait(3)  # provider answered; completion holds the job row
            erasing = background(erase_live, engine, settings, EMAIL, "race-p3")
            waiting_on_lock(engine)
            gate.release.set()
            done, erased = finish(dispatching), finish(erasing)
    finally:
        gate.release.set()
        worker_engine.dispose()
    assert done["status"] == "done"
    assert (erased["status"], erased["provider_followup"]) == ("erased", FOLLOWUP)
    contact = scalar(engine, select(MarketingContact))
    assert contact.provider_id == "mock-1" and contact.email.endswith("@erased.invalid")
    assert provider_requests(state) == [("POST", "/api/profile-import")]


def test_race_erasure_waits_for_write_that_outlived_its_lease(live, monkeypatch):
    """The fenced write holds the email lock past its lease: erasure queues, then records it."""
    from app import privacy

    client, settings, engine, _ = live
    settings.marketing_enabled = True
    values = {"csrf": csrf(client, "/join"), "email": EMAIL, "name": "Amara"}
    assert client.post("/join", data=values).status_code == 200
    calling = Gate()
    dispatching = background(marketing_worker.dispatch_one, engine, settings, SlowProvider(calling))
    assert calling.reached.wait(3)  # the provider call is in flight
    with engine.begin() as conn:  # and outlives its lease
        conn.execute(update(MarketingJob).values(lease_until=now() - timedelta(seconds=1)))
    checked = Gate()
    checked.release.set()
    monkeypatch.setattr(privacy, "refusal", checked.wrap(privacy.refusal))
    erasing = background(erase_live, engine, settings, EMAIL, "race-p3-late")
    waiting_on_lock(engine)  # behind the worker's email lock, before any row or refusal check
    assert not checked.reached.is_set()
    calling.release.set()
    done, erased = finish(dispatching), finish(erasing)
    assert done["status"] == "done"  # the write completed first and its id is recorded
    assert (erased["status"], erased["provider_followup"]) == ("erased", FOLLOWUP)
    with Session(engine) as db:
        assert db.scalar(select(MarketingContact.provider_id)) == "prof-synthetic"
        assert db.scalar(select(MarketingJob.status)) == "done"


def test_tombstone_never_receives_purchase_or_packing_mail(owner, monkeypatch):
    """Guards behind the refusals: a restored/raced state where the bound buyer is a tombstone."""
    from fastapi import HTTPException
    from test_checkout import intent

    client, conn, settings, factory, _ = owner
    slot = conn.scalar(select(OnlineSlot.id))
    buyer = conn.scalar(select(OnlineOrder.person_id))
    with factory() as db, db.begin():
        db.execute(update(Person).where(Person.id == buyer).values(erased_at=now()))
    mail = conn.scalar(select(func.count()).select_from(MailJob))
    with pytest.raises(HTTPException) as refused, factory() as db, db.begin():
        pack(db, settings, slot, "abcdef2345", "staff", "pack-erased")
    assert refused.value.status_code == 409
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    assert conn.scalar(select(Vessel.state).where(Vessel.chip_id == "abcdef2345")) == "unclaimed"
    # The fixture's earlier checkout was abandoned; expire its reservation before
    # creating the distinct intent whose buyer becomes erased below.
    from app.models import CheckoutIntent

    with factory() as db, db.begin():
        db.execute(update(CheckoutIntent).values(expires_at=now() - timedelta(seconds=1)))
    # Authenticated intent bound to a person who is a tombstone by the time the receipt runs.
    client.cookies.clear()
    raw = "S" * 43
    amara = conn.scalar(select(Person.id).where(Person.email == EMAIL))
    with factory() as db, db.begin():
        db.add(
            LoginSession(
                token_hash=digest(raw), person_id=amara, expires_at=now() + timedelta(days=1)
            )
        )
    client.cookies.set(COOKIE, raw)
    order = intent(client)
    order["id"] = 20412  # distinct from the fixture's online order
    with factory() as db, db.begin():
        db.execute(update(Person).where(Person.id == amara).values(erased_at=now()))
    ingest(client, order)
    assert process(owner[:4])["reason"] == "buyer_erased"
    assert conn.scalar(select(func.count()).select_from(MailJob)) == mail
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
