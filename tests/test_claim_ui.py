"""NFC claim actions use the current viewer's paid capacity, not the card number."""

import pytest
from sqlalchemy import func, select, update
from test_checkout import ingest, process
from test_commerce import payload
from test_identity import csrf
from test_pooled_routes import paid_pool

from app.identity import now
from app.models import MailJob, OnlineOrder, OnlineSlot, Ownership, Person, Purchase, Vessel

pytest_plugins = ["test_checkout"]
CHIP = "abcdef2345"
CLAIM = f'action="/claim-card/{CHIP}"'
SIGN_IN = f'href="/login?card={CHIP}">Already purchased? Sign in.</a>'


def configure(checkout, monkeypatch):
    client, conn, settings, factory = checkout
    settings.shopify_pooled_checkout = True
    monkeypatch.setattr("app.main.Session", factory)
    with factory() as db, db.begin():
        db.execute(update(Person).values(email_proven_at=now()))
    return client, conn, settings, factory


def test_signed_out_sees_only_small_sign_in_link(checkout, monkeypatch):
    client, _, _, _ = configure(checkout, monkeypatch)
    client.cookies.clear()
    response = client.get("/" + CHIP)
    assert SIGN_IN in response.text
    assert 'href="/buy/' + CHIP in response.text
    assert "already bought? claim your card" not in response.text
    assert 'href="/claim-card/' not in response.text
    assert response.headers["cache-control"] == "no-store"
    assert client.get("/login").status_code == 200


def test_signed_in_unpaid_and_delayed_receipt(checkout, monkeypatch):
    client, conn, _, _ = configure(checkout, monkeypatch)
    order = payload()
    order["line_items"][0].update(
        properties=[], quantity=1, price="125.00", total_discount="0.00", discount_allocations=[]
    )
    before = client.get("/" + CHIP).text
    assert CLAIM not in before and SIGN_IN not in before
    ingest(client, order)
    pending = client.get("/" + CHIP).text
    assert CLAIM not in pending and SIGN_IN not in pending
    assert process(checkout)["status"] == "processed"
    after = client.get("/" + CHIP).text
    assert CLAIM in after and SIGN_IN not in after
    assert 'href="/buy/' + CHIP not in after
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 0
    assert conn.scalar(select(func.count()).select_from(MailJob)) == 1


@pytest.mark.parametrize(
    "mismatch",
    ["person", "variant", "price", "currency", "shop", "hold", "review", "unverified", "excluded"],
)
def test_unmatched_or_unavailable_purchase_does_not_offer_claim(checkout, monkeypatch, mismatch):
    client, conn, _, factory = configure(checkout, monkeypatch)
    paid_pool(checkout, monkeypatch)
    with factory() as db, db.begin():
        if mismatch == "person":
            other = Person(
                email="other@example.com",
                name="Other",
                city="",
                source="test",
                email_proven_at=now(),
            )
            db.add(other)
            db.flush()
            db.execute(update(OnlineOrder).values(person_id=other.id))
        elif mismatch in ("variant", "price"):
            db.execute(
                update(OnlineSlot).values(
                    **({"variant_id": 9999} if mismatch == "variant" else {"price_cents": 1})
                )
            )
        elif mismatch in ("currency", "shop"):
            db.execute(
                update(OnlineOrder).values(
                    **(
                        {"currency": "EUR"}
                        if mismatch == "currency"
                        else {"shop": "another.myshopify.com"}
                    )
                )
            )
        elif mismatch in ("hold", "review"):
            db.execute(
                update(OnlineSlot).values(status="hold" if mismatch == "hold" else "review_price")
            )
        elif mismatch == "unverified":
            db.execute(update(Person).values(email_proven_at=None))
        elif mismatch == "excluded":
            db.execute(update(Vessel).values(sale_eligible=False, sale_exclusion_reason="test"))
    page = client.get("/" + CHIP).text
    assert CLAIM not in page and SIGN_IN not in page
    assert "claim it in your account" not in page
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0


def test_assigned_own_card_recovers_but_cannot_spend_slot_again(checkout, monkeypatch):
    client, conn, settings, factory = configure(checkout, monkeypatch)
    paid_pool(checkout, monkeypatch)
    from app.pool_claims import assign_paid_card

    with factory() as db, db.begin():
        assign_paid_card(db, settings, db.scalar(select(Person)), CHIP)
    assert CLAIM in client.get("/" + CHIP).text  # interrupted before explicit confirmation
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 0
    with factory() as db, db.begin():
        original = db.scalar(select(Vessel).where(Vessel.chip_id == CHIP))
        db.add(
            Vessel(
                chip_id="abcdef2346",
                colorway_id=original.colorway_id,
                edition=8,
                season=original.season,
                birthplace=original.birthplace,
            )
        )
    other_card = client.get("/abcdef2346").text
    assert 'href="/claim-card/' not in other_card  # paid quantity already assigned
    repeat = client.post(
        "/claim-card/" + CHIP,
        data={"csrf": csrf(client, "/you")},
        follow_redirects=False,
    )
    assert repeat.status_code == 303
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 1
    # Switching accounts cannot reveal a claim action for someone else's sold card.
    from test_ui_records import sign_in_other

    sign_in_other(factory, client)
    foreign = client.get("/" + CHIP).text
    assert CLAIM not in foreign and SIGN_IN not in foreign
    assert "claim it in your account" not in foreign
    client.cookies.clear()
    assert SIGN_IN not in client.get("/" + CHIP).text
    settings.shopify_pooled_checkout = False
    legacy = client.get("/" + CHIP).text
    assert 'href="/you">claim it in your account</a>' not in legacy
    assert SIGN_IN not in legacy


@pytest.mark.parametrize("state", ["claimed", "rehomed"])
def test_unavailable_card_never_offers_new_claim(checkout, monkeypatch, state):
    client, _, _, factory = configure(checkout, monkeypatch)
    paid_pool(checkout, monkeypatch)
    with factory() as db, db.begin():
        db.execute(update(Vessel).values(state=state))
    assert CLAIM not in client.get("/" + CHIP).text
    client.cookies.clear()
    assert SIGN_IN not in client.get("/" + CHIP).text
