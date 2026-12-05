"""One explicit claim, with card context surviving verified email sign-in."""

from datetime import timedelta

import pytest
from sqlalchemy import func, select, update
from test_identity import confirm, csrf, last_token
from test_pooled_routes import paid_pool
from test_ui_records import sign_in_other

from app.claim_tokens import issue, resolve
from app.identity import now
from app.models import (
    ClaimProof,
    MagicLink,
    MailJob,
    OnlineSlot,
    Ownership,
    Person,
    Purchase,
    Vessel,
)
from app.shopify_admin import AdminUnavailable

pytest_plugins = ["test_checkout"]
CHIP = "abcdef2345"
CARD = "/claim-card/" + CHIP


def post_claim(client, chip=CHIP):
    return client.post(
        "/claim-card/" + chip,
        data={"csrf": csrf(client, "/you")},
        follow_redirects=False,
    )


def count(conn, model):
    return conn.scalar(select(func.count()).select_from(model))


def test_guest_email_keeps_card_across_browser_and_claims_once(checkout, monkeypatch):
    client, conn, settings, factory = checkout
    paid_pool(checkout, monkeypatch)
    with factory() as db, db.begin():
        db.execute(
            update(Person).values(email_proven_at=None, verified_at=None, city="", atlas_city=None)
        )
    client.cookies.clear()
    assert (
        client.post(
            "/login",
            data={
                "csrf": csrf(client, "/login?card=" + CHIP),
                "email": "amara@example.com",
                "card": CHIP,
            },
        ).status_code
        == 200
    )
    token = last_token(conn, settings)
    assert token.startswith("c1.") and resolve(settings, token)["c"] == CHIP
    client.cookies.clear()  # Email opened in a completely fresh browser.
    assert client.get("/session#token=" + token).status_code == 200
    assert count(conn, Ownership) == count(conn, Purchase) == 0
    result = confirm(client, token)
    assert result.status_code == 303 and result.headers["location"] == CARD
    page = client.get(CARD)
    assert page.status_code == 200 and f'action="{CARD}"' in page.text
    assert count(conn, Ownership) == count(conn, Purchase) == 0
    mails = count(conn, MailJob)
    result = post_claim(client)
    assert result.status_code == 303 and result.headers["location"] == CARD + "/complete"
    assert count(conn, Ownership) == count(conn, Purchase) == 1
    assert conn.scalar(select(Vessel.state)) == "claimed"
    assert conn.scalar(select(ClaimProof.used_at)) is not None
    success = client.get(result.headers["location"])
    assert success.status_code == 200 and 'name="return_card" value="' + CHIP + '"' in success.text
    assert post_claim(client).headers["location"] == "/" + CHIP
    assert count(conn, Ownership) == count(conn, Purchase) == 1
    assert count(conn, MailJob) == mails  # Claiming never sends a second receipt/link.
    assert confirm(client, token).status_code == 400  # The email link stays one-use.


@pytest.mark.parametrize("kind", ["tampered", "expired", "wrong_purpose", "signup", "erased"])
def test_continuation_cannot_bypass_session_proof(checkout, monkeypatch, kind):
    client, conn, settings, factory = checkout
    paid_pool(checkout, monkeypatch)
    client.cookies.clear()
    client.post(
        "/login",
        data={
            "csrf": csrf(client, "/login"),
            "email": "amara@example.com",
            "card": CHIP,
        },
    )
    token = last_token(conn, settings)
    alias = resolve(settings, token)
    with factory() as db, db.begin():
        link = db.get(MagicLink, alias["h"])
        if kind == "expired":
            link.expires_at = now() - timedelta(seconds=1)
        elif kind == "wrong_purpose":
            link.purpose = "rsvp"
        elif kind == "signup":
            link.pending_name = "Forged"
        elif kind == "erased":
            db.execute(update(Person).values(erased_at=now()))
    if kind == "tampered":
        token = token[:-8] + "abcdefgh"
    assert confirm(client, token).status_code == 400
    assert count(conn, Ownership) == count(conn, Purchase) == 0


@pytest.mark.parametrize("card", ["https://evil.example", "../you", "zzzzzzzzzz", "abcdef2345?x=1"])
def test_login_card_is_internal_existing_card_only(checkout, monkeypatch, card):
    client, conn, _, _ = checkout
    paid_pool(checkout, monkeypatch)
    before = count(conn, MailJob)
    result = client.post(
        "/login",
        data={
            "csrf": csrf(client, "/login"),
            "email": "amara@example.com",
            "card": card,
        },
    )
    assert result.status_code in (404, 422)
    assert count(conn, MailJob) == before


def test_manual_entry_only_selects_card_and_wrong_buyer_cannot_claim(checkout, monkeypatch):
    client, conn, _, factory = checkout
    paid_pool(checkout, monkeypatch)
    response = client.post(
        "/claim-card",
        data={
            "csrf": csrf(client, "/claim-card"),
            "card": CHIP,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303 and response.headers["location"] == CARD
    assert count(conn, Ownership) == count(conn, Purchase) == 0
    sign_in_other(factory, client)
    page = client.get(CARD)
    assert f'action="{CARD}"' not in page.text
    assert post_claim(client).status_code == 409
    assert client.get(CARD + "/complete").status_code == 404
    assert count(conn, Ownership) == count(conn, Purchase) == 0


@pytest.mark.parametrize("kind", ["outage", "refund"])
def test_failure_on_second_fresh_payment_check_rolls_back_entire_claim(checkout, monkeypatch, kind):
    client, conn, _, _ = checkout
    snapshot = paid_pool(checkout, monkeypatch)
    calls = []

    def fetch(*args):
        calls.append(1)
        if len(calls) > 1:
            if kind == "outage":
                raise AdminUnavailable("admin_unavailable")
            snapshot["refunds"] = [{"id": "refund-after-assignment"}]
        return snapshot

    monkeypatch.setattr("app.packing.fetch_order", fetch)
    response = post_claim(client)
    assert response.status_code == (503 if kind == "outage" else 409)
    assert len(calls) == 2
    assert count(conn, Ownership) == count(conn, Purchase) == count(conn, ClaimProof) == 0
    assert conn.scalar(select(Vessel.state)) == "unclaimed"
    assert conn.scalar(select(OnlineSlot.status)) == "awaiting_packing"


def test_two_identical_purchases_need_two_distinct_physical_cards(checkout, monkeypatch):
    client, conn, _, factory = checkout
    paid_pool(checkout, monkeypatch, quantity=2)
    with factory() as db, db.begin():
        unit = db.scalar(select(Vessel))
        db.add(
            Vessel(
                colorway_id=unit.colorway_id,
                chip_id="bbbbbbbbbb",
                edition=8,
                season=unit.season,
                birthplace=unit.birthplace,
            )
        )
    assert post_claim(client).status_code == 303
    assert post_claim(client).headers["location"] == "/" + CHIP
    assert count(conn, Ownership) == count(conn, Purchase) == 1
    assert post_claim(client, "bbbbbbbbbb").status_code == 303
    assert count(conn, Ownership) == count(conn, Purchase) == 2
    assert len(set(conn.execute(select(Purchase.slot_id)).scalars())) == 2


def test_success_profile_is_optional_and_owned_only(checkout, monkeypatch):
    client, conn, _, factory = checkout
    paid_pool(checkout, monkeypatch)
    assert post_claim(client).status_code == 303
    owner_id = conn.scalar(select(Ownership.person_id))
    response = client.post(
        "/you/profile",
        data={
            "csrf": csrf(client, CARD + "/complete"),
            "return_card": CHIP,
            "name": "Amara",
            "city": "brooklyn",
            "visible": "yes",
        },
        follow_redirects=False,
    )
    assert (
        response.status_code == 303 and response.headers["location"] == CARD + "/complete?saved=1"
    )
    assert conn.scalar(select(Person.atlas_city).where(Person.id == owner_id)) == "brooklyn"
    assert (
        client.post(
            "/you/profile",
            data={
                "csrf": csrf(client, "/you"),
                "return_card": "https://evil.example",
                "city": "paris",
                "visible": "yes",
            },
        ).status_code
        == 404
    )
    assert count(conn, Ownership) == 1
    sign_in_other(factory, client)
    assert (
        client.post(
            "/you/profile",
            data={
                "csrf": csrf(client, "/you"),
                "return_card": CHIP,
                "city": "paris",
                "visible": "yes",
            },
        ).status_code
        == 404
    )
    assert conn.scalar(select(Person.atlas_city).where(Person.id == owner_id)) == "brooklyn"


def test_alias_schema_and_purpose_do_not_supply_arbitrary_redirect(checkout):
    _, _, settings, _ = checkout
    assert resolve(settings, issue(settings, "a" * 64, "../admin")) is None


def test_claim_success_accepts_custom_city_without_affecting_ownership(checkout, monkeypatch):
    client, conn, _, _ = checkout
    paid_pool(checkout, monkeypatch)
    assert post_claim(client).status_code == 303
    response = client.post(
        "/you/profile",
        data={
            "csrf": csrf(client, CARD + "/complete"),
            "return_card": CHIP,
            "name": "Ama",
            "city": "Kumasi, Ghana",
            "visible": "yes",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == CARD + "/complete?saved=1"
    owner_id = conn.scalar(select(Ownership.person_id))
    assert conn.scalar(select(Person.city).where(Person.id == owner_id)) == "Kumasi, Ashanti, Ghana"
    assert conn.scalar(select(Person.atlas_city).where(Person.id == owner_id)) == "gn:2298890"
    assert count(conn, Ownership) == count(conn, Purchase) == 1
    for path in [CARD + "/complete", "/you"]:
        html = client.get(path).text
        assert 'value="Kumasi, Ashanti, Ghana"' in html
        assert "City saved. Not on the map yet." not in html
    assert post_claim(client).headers["location"] == "/" + CHIP
    assert count(conn, Ownership) == 1


def test_failed_existing_claim_keeps_review_evidence_and_retry_limit(checkout, monkeypatch):
    from app.identity import digest
    from app.models import RateBucket, Reconciliation
    from app.pool_claims import assign_paid_card

    client, conn, settings, factory = checkout
    snapshot = paid_pool(checkout, monkeypatch)
    with factory() as db, db.begin():
        person = db.scalar(select(Person))
        purchase = assign_paid_card(db, settings, person, CHIP)
        purchase_id = purchase.id
        rate_key = digest("claim:" + str(person.id))
        # Keep the proof bounded: only three external attempts remain this hour.
        db.execute(update(RateBucket).where(RateBucket.key == rate_key).values(count=27))
    snapshot["refunds"] = [{"id": "synthetic-refund"}]
    calls = []

    def fetch(*args):
        calls.append(1)
        return snapshot

    monkeypatch.setattr("app.packing.fetch_order", fetch)
    for _ in range(3):
        assert post_claim(client).status_code == 409
    assert post_claim(client).status_code == 429
    assert len(calls) == 3
    assert conn.scalar(select(RateBucket.count).where(RateBucket.key == rate_key)) == 30
    assert conn.scalar(select(Purchase.reconciliation_required).where(Purchase.id == purchase_id))
    assert count(conn, Reconciliation) == 3
    assert count(conn, Ownership) == 0
    assert count(conn, Purchase) == 1  # Staff's original assignment remains.


# This fixture uses committed rows and separate real connections, unlike route
# tests whose transaction is rolled back after each case.
from test_pool_claims import committed_pool  # noqa: F401


@pytest.mark.parametrize("same_card", [True, False])
def test_concurrent_final_posts_claim_only_one_paid_unit(committed_pool, monkeypatch, same_card):  # noqa: F811
    import secrets
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from fastapi.testclient import TestClient
    from sqlalchemy.orm import Session
    from test_checkout import ingest
    from test_pooled_payments import paid_order, paid_snapshot

    from app.checkout import process_next
    from app.identity import COOKIE, digest
    from app.main import create_app
    from app.models import LoginSession

    ctx = committed_pool
    order = paid_order(quantity=1, discount="0.00")
    snapshot = paid_snapshot(order)
    app = create_app(ctx.settings)
    with TestClient(app) as client:
        ingest(client, order)
    raw = secrets.token_urlsafe(32)
    with Session(ctx.engine) as db, db.begin():
        assert process_next(db, ctx.settings)["status"] == "processed"
        person = db.scalar(select(Person))
        person.email_proven_at = now()
        db.add(
            LoginSession(
                token_hash=digest(raw), person_id=person.id, expires_at=now() + timedelta(days=1)
            )
        )
    ready = threading.Barrier(2)
    entered, release = threading.Event(), threading.Event()

    def fetch(*args):
        entered.set()
        assert release.wait(10)
        return snapshot

    monkeypatch.setattr("app.packing.fetch_order", fetch)

    def run(index):
        with TestClient(app) as client:
            client.cookies.set(COOKIE, raw)
            token = csrf(client, "/you")
            ready.wait(10)
            chip = CHIP if same_card or index == 0 else "bbbbbbbbbb"
            result = client.post(
                "/claim-card/" + chip, data={"csrf": token}, follow_redirects=False
            )
            return result.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run, i) for i in range(2)]
        try:
            assert entered.wait(10)
        finally:
            release.set()
        results = [f.result(timeout=20) for f in futures]
    assert sorted(results) == ([303, 303] if same_card else [303, 409])
    with ctx.engine.connect() as conn:
        assert count(conn, Ownership) == count(conn, Purchase) == 1
        assert count(conn, ClaimProof) == 1
        assert count(conn, MailJob) == 1


def test_order_arriving_between_account_reads_waits_for_next_refresh(committed_pool):  # noqa: F811
    import secrets

    from fastapi.testclient import TestClient
    from sqlalchemy import event
    from sqlalchemy.orm import Session
    from test_checkout import ingest
    from test_pooled_payments import paid_order

    from app.checkout import process_next
    from app.identity import COOKIE, digest
    from app.main import create_app
    from app.models import LoginSession

    ctx = committed_pool
    app = create_app(ctx.settings)
    token = secrets.token_urlsafe(32)
    with TestClient(app) as client:
        for number in [10412, 10413]:
            ingest(client, paid_order(order_id=number, quantity=1, discount="0.00"))
        with Session(ctx.engine) as db, db.begin():
            assert process_next(db, ctx.settings)["status"] == "processed"
            person = db.scalar(select(Person))
            person.email_proven_at = now()
            db.add(
                LoginSession(
                    token_hash=digest(token),
                    person_id=person.id,
                    expires_at=now() + timedelta(days=1),
                )
            )
        inserted = []

        def arriving(conn, cursor, statement, parameters, context, many):
            if not inserted and "colorways.shopify_variant_id IN" in statement:
                inserted.append(True)
                # A separate connection commits the next paid order after the web
                # request's slots result, before its design metadata query.
                with Session(ctx.engine) as db, db.begin():
                    assert process_next(db, ctx.settings)["status"] == "processed"

        event.listen(app.state.engine, "before_cursor_execute", arriving)
        try:
            client.cookies.set(COOKIE, token)
            first = client.get("/you")
            assert first.status_code == 200 and inserted == [True]
            assert "Quantity 2" not in first.text
            second = client.get("/you")
            assert second.status_code == 200 and "Quantity 2" in second.text
        finally:
            event.remove(app.state.engine, "before_cursor_execute", arriving)
