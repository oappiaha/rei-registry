"""Purchase access: authenticated receipts notify the bound buyer, mail copy is purpose-specific,
the public sold page only offers a generic account/recovery entry, and claim stays explicit."""

import json
import re
import secrets
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import func, select, update
from test_checkout import ingest, intent, process
from test_connected import guest, online, snapshot
from test_identity import csrf
from test_ownership import order_snapshot

from app.identity import COOKIE, digest, now
from app.mailer import FOOTER, cipher, compose, queue_mail
from app.models import (
    CheckoutIntent,
    LoginSession,
    MagicLink,
    MailJob,
    OnlineSlot,
    Ownership,
    Person,
    Purchase,
    PurchaseEffect,
    ShopifyReceipt,
    Vessel,
)
from app.packing import pack

pytest_plugins = ["test_connected"]

LINK = re.compile(r"^http://[^\s]+/session#token=([A-Za-z0-9_-]{43})$")


def mails(conn, settings):
    rows = conn.execute(select(MailJob.payload).order_by(MailJob.created_at)).all()
    return [json.loads(cipher(settings).decrypt(row[0].encode())) for row in rows]


def link_token(mail):
    """The private link is always the second paragraph; the token is only ever hashed in the DB."""
    paragraphs = mail["text"].split("\n\n")
    assert len(paragraphs) == 3 and paragraphs[2] == FOOTER
    match = LINK.match(paragraphs[1])
    assert match, "second paragraph must be exactly the private session link"
    return match[1]


def confirm(client, token):
    return client.post(
        "/session", data={"csrf": csrf(client, "/session"), "token": token}, follow_redirects=False
    )


def counts(conn):
    return {
        "mail": conn.scalar(select(func.count()).select_from(MailJob)),
        "links": conn.scalar(select(func.count()).select_from(MagicLink)),
        "people": conn.scalar(select(func.count()).select_from(Person)),
        "purchases": conn.scalar(select(func.count()).select_from(Purchase)),
        "effects": conn.scalar(select(func.count()).select_from(PurchaseEffect)),
        "ownerships": conn.scalar(select(func.count()).select_from(Ownership)),
    }


def test_authenticated_receipt_queues_one_purchase_mail_in_the_sale_transaction(checkout):
    client, conn, settings, _ = checkout
    order = intent(client)
    bound = conn.execute(select(CheckoutIntent.person_id, CheckoutIntent.buyer_hash)).one()
    assert bound.person_id is not None and bound.buyer_hash is not None
    assert counts(conn) == {
        "mail": 0,
        "links": 0,
        "people": 1,
        "purchases": 0,
        "effects": 0,
        "ownerships": 0,
    }
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    assert counts(conn) == {
        "mail": 1,
        "links": 1,
        "people": 1,
        "purchases": 1,
        "effects": 1,
        "ownerships": 0,
    }
    # Binding untouched: same person, same buyer hash, no account creation or verification.
    assert conn.execute(select(CheckoutIntent.person_id, CheckoutIntent.buyer_hash)).one() == bound
    person = conn.execute(
        select(Person.email, Person.name, Person.email_proven_at, Person.source)
    ).one()
    assert person == ("amara@example.com", "Amara", None, "test")
    (mail,) = mails(conn, settings)
    assert mail["to"] == ["amara@example.com"]
    assert mail["subject"] == "your Rei is waiting"
    intro = mail["text"].split("\n\n")[0]
    assert "paid Rei is waiting in your rei account to claim" in intro
    assert "Order reference: 10412." in intro
    assert "Your Rei: Haru · orange · № 007." in intro
    assert "final purchase check happens when you claim" in intro
    assert "shipped" not in mail["text"]
    token = link_token(mail)
    link = conn.execute(
        select(MagicLink.email, MagicLink.purpose, MagicLink.used_at, MagicLink.expires_at)
    ).one()
    assert link.email == "amara@example.com" and link.purpose == "session"
    assert link.used_at is None and link.expires_at > now() + timedelta(days=6)
    assert conn.scalar(select(MagicLink.token_hash)) == digest(token)
    assert token not in conn.scalar(select(MailJob.payload))
    # Business replay under a new delivery id adds no purchase, mail or link.
    ingest(client, order)
    assert process(checkout)["status"] == "duplicate"
    assert counts(conn)["mail"] == 1 and counts(conn)["links"] == 1
    # Conflicting order content for the same order is reviewed, never notified.
    order["line_items"][0]["id"] += 1
    ingest(client, order)
    assert process(checkout)["reason"] == "order_content_conflict"
    assert counts(conn)["mail"] == 1 and counts(conn)["links"] == 1


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("email", "other@example.com", "buyer_mismatch"),
        ("email", "", "missing_buyer_email"),
        ("financial_status", "pending", "payment_requires_review"),
        ("test", False, "live_order_requires_reconciliation"),
    ],
)
def test_authenticated_rejections_queue_no_notification(checkout, field, value, reason):
    client, conn, _, _ = checkout
    order = intent(client)
    order[field] = value
    ingest(client, order)
    process(checkout)
    assert conn.scalar(select(ShopifyReceipt.reason)) == reason
    assert conn.scalar(select(ShopifyReceipt.status)) == "review"
    assert counts(conn) == {
        "mail": 0,
        "links": 0,
        "people": 1,
        "purchases": 0,
        "effects": 0,
        "ownerships": 0,
    }
    assert conn.scalar(select(Vessel.state)) == "unclaimed"


def test_bound_intent_without_buyer_hash_is_reviewed_not_raised(checkout):
    client, conn, _, factory = checkout
    order = intent(client)
    with factory() as db, db.begin():
        db.execute(update(CheckoutIntent).values(buyer_hash=None))
    ingest(client, order)
    assert process(checkout)["reason"] == "buyer_mismatch"
    assert conn.scalar(select(ShopifyReceipt.status)) == "review"
    assert counts(conn)["mail"] == 0 and counts(conn)["purchases"] == 0
    assert conn.scalar(select(Vessel.state)) == "unclaimed"
    assert conn.scalar(select(CheckoutIntent.status)) == "open"
    # The lane continues after the abandoned reservation expires: a fresh intent processes.
    with factory() as db, db.begin():
        db.execute(update(CheckoutIntent).values(expires_at=now() - timedelta(seconds=1)))
    healthy = intent(client)
    healthy["id"] += 1
    ingest(client, healthy)
    assert process(checkout)["status"] == "processed"
    assert counts(conn)["mail"] == 1


def test_authenticated_notification_failure_rolls_back_the_sale(checkout, monkeypatch):
    client, conn, _, _ = checkout
    order = intent(client)
    ingest(client, order)

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic mail rollback")

    with monkeypatch.context() as patch:
        patch.setattr("app.packing.queue_mail", fail)
        with pytest.raises(RuntimeError):
            process(checkout)
    assert counts(conn)["purchases"] == 0 and counts(conn)["mail"] == 0
    assert counts(conn)["links"] == 0
    assert conn.scalar(select(Vessel.state)) == "unclaimed"
    assert conn.scalar(select(CheckoutIntent.status)) == "open"
    assert conn.scalar(select(ShopifyReceipt.status)) == "pending"
    assert process(checkout)["status"] == "processed"
    assert counts(conn)["purchases"] == 1 and counts(conn)["mail"] == 1


def test_mail_copy_per_purpose_and_invalid_context_fails_closed(checkout):
    _, conn, settings, factory = checkout
    token = secrets.token_urlsafe(32)
    rei = {"style": "Haru", "colorway": "orange", "edition": 7}
    with factory() as db, db.begin():
        queue_mail(db, settings, "login@example.com", token)
        queue_mail(
            db, settings, "p@example.com", token, purpose="purchase", context={"order_id": 5}
        )
        queue_mail(
            db,
            settings,
            "p2@example.com",
            token,
            purpose="purchase",
            context={"order_id": 6, "rei": rei},
        )
        queue_mail(
            db,
            settings,
            "o@example.com",
            token,
            purpose="online",
            context={"order_id": 7, "items": 3},
        )
        queue_mail(
            db,
            settings,
            "k@example.com",
            token,
            purpose="packing",
            context={"order_id": 8, "rei": rei},
        )
    login, bare, bound, received, assigned = mails(conn, settings)
    # Default callers receive the returning-user sign-in message.
    assert login["subject"] == "Sign In · rei by Rei"
    assert login["text"] == (
        "Welcome back. Sign in to the world of Rei.\n\n"
        f"{settings.base_url}/session#token={token}\n\n"
        "One use. Expires in 7 days. If this wasn't you, ignore this email."
    )
    assert "waiting in your rei account to claim" in bare["text"]
    assert "Order reference: 5." in bare["text"] and "Your Rei:" not in bare["text"]
    assert "Your Rei: Haru · orange · № 007." in bound["text"]
    assert "received and is awaiting assignment" in received["text"]
    assert "Order reference: 7. Items: 3." in received["text"]
    assert "has not been assigned yet" in received["text"]
    assert "Your Rei:" not in received["text"] and "assigned to" not in received["text"]
    assert assigned["subject"] == "your Rei has been assigned"
    assert "has been assigned to your order." in assigned["text"]
    assert "ship" not in assigned["text"] and "deliver" not in assigned["text"]
    assert "Your Rei: Haru · orange · № 007." in assigned["text"]
    for mail in (login, bare, bound, received, assigned):
        assert link_token(mail) == token
        assert mail["text"].count("http") == 1  # exactly the private link, no other URLs
    # Invalid purpose or context raises before any row is added, failing the caller's work.
    before = counts(conn)["mail"]
    for purpose, context in [
        ("newsletter", None),
        ("purchase", None),
        ("purchase", {"order_id": "5"}),
        ("purchase", {"order_id": 0}),
        ("purchase", {"order_id": 5, "rei": {"style": "Haru"}}),
        ("purchase", {"order_id": 5, "rei": {**rei, "style": "Ha\x00ru"}}),
        ("purchase", {"order_id": 5, "rei": {**rei, "style": "x" * 101}}),
        ("purchase", {"order_id": 5, "rei": {**rei, "edition": "7"}}),
        ("purchase", {"order_id": 5, "link": "https://evil.example"}),
        ("online", {"order_id": 5}),
        ("online", {"order_id": 5, "items": 0}),
        ("packing", {"order_id": 5}),
        ("login", {"order_id": 5}),
    ]:
        with pytest.raises((ValueError, TypeError)):
            compose(purpose, context)
        with pytest.raises((ValueError, TypeError)), factory() as db, db.begin():
            queue_mail(db, settings, "x@example.com", token, purpose=purpose, context=context)
    assert counts(conn)["mail"] == before


def test_online_order_and_each_packing_assignment_use_truthful_copy(checkout, monkeypatch):
    client, conn, settings, factory = checkout
    order = online(client)
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    (received,) = mails(conn, settings)
    assert received["to"] == ["guest@example.com"]
    assert received["subject"] == "your Rei order was received"
    assert "awaiting assignment" in received["text"] and "Items: 3." in received["text"]
    assert "Haru" not in received["text"] and "assigned to" not in received["text"]
    guest_row = select(Person.verified_at, Person.email_proven_at).where(
        Person.email == "guest@example.com"
    )
    assert conn.execute(guest_row).one() == (None, None)
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: snapshot(order))
    slots = conn.execute(
        select(OnlineSlot.id, OnlineSlot.slot_index)
        .where(OnlineSlot.line_id == 701)
        .order_by(OnlineSlot.slot_index)
    ).all()
    with factory() as db, db.begin():
        second = db.scalar(select(Vessel).where(Vessel.chip_id == "abcdef2345"))
        db.add(
            Vessel(
                colorway_id=second.colorway_id,
                chip_id="bbbbbbbbbb",
                edition=8,
                season="Sample season",
                birthplace="New York",
            )
        )
    with factory() as db, db.begin():
        assert pack(db, settings, slots[0].id, "abcdef2345", "staff", "bag-1")["status"] == "packed"
    with factory() as db, db.begin():
        assert (
            pack(db, settings, slots[0].id, "abcdef2345", "staff", "retry")["status"]
            == "already_packed"
        )
    with factory() as db, db.begin():
        assert pack(db, settings, slots[1].id, "bbbbbbbbbb", "staff", "bag-2")["status"] == "packed"
    _, first, second_mail = mails(conn, settings)
    assert counts(conn)["mail"] == 3 and counts(conn)["links"] == 3
    assert first["subject"] == "your Rei has been assigned"
    assert "has been assigned to your order." in first["text"]
    assert "ship" not in first["text"] and "deliver" not in first["text"]
    assert "Your Rei: Haru · orange · № 007." in first["text"]
    assert "Your Rei: Haru · orange · № 008." in second_mail["text"]
    assert "Order reference: 10412." in first["text"]
    assert conn.execute(guest_row).one() == (None, None)
    assert counts(conn)["ownerships"] == 0
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 2


def test_sold_chip_page_offers_generic_recovery_without_buyer_details(checkout, monkeypatch):
    client, conn, _, factory = checkout
    monkeypatch.setattr("app.main.Session", factory)
    unclaimed = client.get("/abcdef2345")
    assert unclaimed.status_code == 200 and "bring this Rei home" in unclaimed.text
    assert "claim it in your account" not in unclaimed.text
    order = guest(client)
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    purchase = conn.scalar(select(Purchase.id))
    client.cookies.clear()
    page = client.get("/abcdef2345")
    assert page.status_code == 200
    assert "waiting to be claimed" in page.text
    assert 'href="/you"' in page.text and "claim it in your account" in page.text
    assert "your checkout email" in page.text
    assert "bring this Rei home" not in page.text and "found its person" not in page.text
    for secret in ("guest@example.com", "10412", str(purchase), "token", "/claim/", "<form"):
        assert secret not in page.text
    assert client.get("/you", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/zzzzzzzzzz").status_code == 200  # unknown page unchanged
    assert "still finding its way" in client.get("/zzzzzzzzzz").text
    # A different verified member sees only their own account and cannot claim this purchase.
    raw = secrets.token_urlsafe(32)
    with factory() as db, db.begin():
        other = Person(
            email="other@example.com", name="Other", city="", source="signup", email_proven_at=now()
        )
        db.add(other)
        db.flush()
        db.add(
            LoginSession(
                token_hash=digest(raw), person_id=other.id, expires_at=now() + timedelta(days=1)
            )
        )
    client.cookies.set(COOKIE, raw)
    you = client.get("/you")
    assert (
        you.status_code == 200
        and '<h1 class="t">hi, <span class="you-name">Other</span>.</h1>' in you.text
    )
    assert "claim this Rei" not in you.text and str(purchase) not in you.text
    assert (
        client.post(f"/purchases/{purchase}/claim", data={"csrf": csrf(client, "/you")}).status_code
        == 404
    )
    assert counts(conn)["ownerships"] == 0
    assert conn.scalar(select(Vessel.state)) == "sold"
    # Claimed page keeps its current copy and drops the recovery entry.
    with factory() as db, db.begin():
        db.execute(update(Vessel).values(state="claimed"))
    client.cookies.clear()
    claimed = client.get("/abcdef2345")
    assert "found its person" in claimed.text and "claim it in your account" not in claimed.text


def test_buyer_recovers_with_a_new_login_link_then_claims_explicitly(checkout, monkeypatch):
    client, conn, settings, factory = checkout
    monkeypatch.setattr("app.main.Session", factory)
    order = intent(client)
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    purchase = conn.scalar(select(Purchase.id))
    original = mails(conn, settings)[0]
    # Session lost; the buyer scans the sold rei, follows the generic entry and requests a link.
    client.cookies.clear()
    sold = client.get("/abcdef2345")
    assert 'href="/you"' in sold.text
    assert client.get("/you", follow_redirects=False).headers["location"] == "/login"
    assert 'href="/login?signin=1"' in client.get("/login").text
    assert "send me the link" in client.get("/login?signin=1").text
    r = client.post("/login", data={"csrf": csrf(client, "/login"), "email": "Amara@example.com"})
    assert r.status_code == 200 and "check your inbox" in r.text
    recovery = mails(conn, settings)[1]
    assert recovery["subject"] == "Sign In · rei by Rei" and recovery["to"] == ["amara@example.com"]
    assert counts(conn)["links"] == 2
    # The original purchase mail is not needed; the new login proof lands in You with the rei.
    token = link_token(recovery)
    landed = confirm(client, token)
    assert landed.status_code == 303 and landed.headers["location"] == "/you"
    you = client.get("/you")
    assert "Haru · orange · № 7" in you.text and "claim this Rei" in you.text
    assert "paid · verification pending" in you.text
    assert "awaiting verification" not in you.text
    assert counts(conn)["ownerships"] == 0  # confirmation alone never claims
    assert confirm(client, token).status_code == 400  # one use
    # The untouched original purchase link still works once, then is spent as well.
    client.cookies.clear()
    first = link_token(original)
    assert confirm(client, first).status_code == 303
    assert confirm(client, first).status_code == 400
    # Explicit claim with a fresh (fixture) Admin read of the matching order.
    snap = order_snapshot(order)
    monkeypatch.setattr("app.ownership.fetch_order", lambda *a: snap)
    start = client.post(
        f"/purchases/{purchase}/claim",
        data={"csrf": csrf(client, "/you")},
        follow_redirects=False,
    )
    assert start.status_code == 303
    proof = parse_qs(urlsplit(start.headers["location"]).fragment)["token"][0]
    assert client.get(f"/claim/{purchase}").status_code == 200
    assert counts(conn)["ownerships"] == 0
    assert (
        client.post(
            f"/claim/{purchase}", data={"token": proof}, headers={"origin": "https://evil.invalid"}
        ).status_code
        == 403
    )
    done = client.post(
        f"/claim/{purchase}",
        data={"csrf": csrf(client, "/you"), "token": proof},
        follow_redirects=False,
    )
    assert done.status_code == 303 and done.headers["location"] == "/abcdef2345"
    assert counts(conn)["ownerships"] == 1
    assert conn.scalar(select(Vessel.state)) == "claimed"
    client.cookies.clear()
    public = client.get("/abcdef2345")
    assert "found its person" in public.text
    for secret in ("amara", "10412", str(purchase), proof, token):
        assert secret not in public.text
    # No further mail was queued by recovery, confirmation or claim.
    assert counts(conn)["mail"] == 2


def test_expired_or_reused_access_link_grants_nothing(checkout, monkeypatch):
    client, conn, settings, factory = checkout
    order = intent(client)
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    token = link_token(mails(conn, settings)[0])
    client.cookies.clear()
    with factory() as db, db.begin():
        db.execute(update(MagicLink).values(expires_at=now() - timedelta(seconds=1)))
    assert confirm(client, token).status_code == 400
    assert client.get("/you", follow_redirects=False).status_code == 303
    assert conn.scalar(select(Person.email_proven_at)) is None
    assert conn.scalar(select(func.count()).select_from(LoginSession)) == 1  # fixture only
    assert counts(conn)["ownerships"] == 0 and counts(conn)["mail"] == 1


def test_repeated_deliveries_notify_once(checkout):
    client, conn, _, _ = checkout
    order = intent(client)
    for _ in range(3):
        ingest(client, order)
    results = [process(checkout) for _ in range(3)]
    assert [r["status"] for r in results] == ["processed", "duplicate", "duplicate"]
    assert counts(conn)["purchases"] == 1 and counts(conn)["mail"] == 1
    assert counts(conn)["links"] == 1
    assert process(checkout) is None


def test_queue_mail_payload_shape_is_unchanged_for_the_dispatcher(checkout, tmp_path):
    from app.mailer import dispatch_one

    client, conn, settings, factory = checkout
    settings.local_mail_dir = str(tmp_path)
    order = intent(client)
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    with factory() as db:
        engine = db.get_bind()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.mailer.Session", factory)
        assert dispatch_one(engine, settings) is True
        assert dispatch_one(engine, settings) is False
    assert conn.scalar(select(MailJob.status)) == "sent"
    assert conn.scalar(select(MailJob.payload)) is None
    (written,) = list(tmp_path.glob("*.json"))
    delivered = json.loads(written.read_text())
    assert delivered["subject"] == "your Rei is waiting" and delivered["to"] == [
        "amara@example.com"
    ]
    assert link_token(delivered)
