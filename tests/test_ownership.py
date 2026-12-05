import copy
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import func, select, update
from test_checkout import ingest, intent, process
from test_identity import csrf

from app.identity import now
from app.models import (
    CheckoutIntent,
    ClaimProof,
    Ownership,
    Person,
    Purchase,
    Reconciliation,
    Vessel,
)
from app.shopify_admin import AdminUnavailable, query, validate_order

pytest_plugins = ["test_checkout"]


def order_snapshot(order):
    line = order["line_items"][0]

    def bag(amount):
        return {"shopMoney": {"amount": amount, "currencyCode": "USD"}}

    return {
        "id": f"gid://shopify/Order/{order['id']}",
        "email": order["email"],
        "test": True,
        "cancelledAt": None,
        "refunds": [],
        "edited": False,
        "displayFinancialStatus": "PAID",
        "currencyCode": "USD",
        "totalPriceSet": bag("125.00"),
        "currentTotalPriceSet": bag("125.00"),
        "totalDiscountsSet": bag("0.00"),
        "lineItems": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                {
                    "id": f"gid://shopify/LineItem/{line['id']}",
                    "quantity": 1,
                    "currentQuantity": 1,
                    "variant": {"id": f"gid://shopify/ProductVariant/{line['variant_id']}"},
                    "customAttributes": [
                        {"key": p["name"], "value": p["value"]} for p in line["properties"]
                    ],
                    "originalUnitPriceSet": bag("125.00"),
                    "totalDiscountSet": bag("0.00"),
                }
            ],
        },
        "transactions": [
            {
                "id": "gid://shopify/OrderTransaction/1",
                "kind": "SALE",
                "status": "SUCCESS",
                "test": True,
                "processedAt": now().isoformat(),
                "amountSet": bag("125.00"),
            }
        ],
    }


@pytest.fixture
def paid(checkout, monkeypatch):
    client, conn, _settings, factory = checkout
    order = intent(client)
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    snapshot = order_snapshot(order)
    monkeypatch.setattr("app.ownership.fetch_order", lambda *args: copy.deepcopy(snapshot))
    with factory() as db, db.begin():
        db.execute(update(Person).values(email_proven_at=now()))
    purchase = conn.scalar(select(Purchase.id))
    return checkout, snapshot, purchase


def proof(client, purchase):
    r = client.post(
        f"/purchases/{purchase}/claim",
        data={"csrf": csrf(client, "/login")},
        follow_redirects=False,
    )
    assert r.status_code == 303
    return parse_qs(urlsplit(r.headers["location"]).fragment)["token"][0]


def claim(client, purchase, token):
    return client.post(
        f"/claim/{purchase}",
        data={"csrf": csrf(client, "/login"), "token": token},
        follow_redirects=False,
    )


def test_claim_once_and_private_account(paid):
    (client, conn, _, _), _, purchase = paid
    assert "paid · verification pending" in client.get("/you").text
    token = proof(client, purchase)
    assert client.get(f"/claim/{purchase}").status_code == 200
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 0
    assert claim(client, purchase, token).status_code == 303
    assert conn.scalar(select(Vessel.state)) == "claimed"
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 1
    assert conn.scalar(select(ClaimProof.used_at)) is not None
    assert 'class="bag-image"' in client.get("/you").text
    assert claim(client, purchase, token).status_code == 409
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 1
    client.cookies.clear()
    assert client.get("/you", follow_redirects=False).status_code == 303


@pytest.mark.parametrize(
    "change",
    [
        "refund",
        "cancelled",
        "buyer",
        "token",
        "quantity",
        "price",
        "late",
        "truncated",
        "unpaid",
        "edited",
        "currency",
        "partial_capture",
        "live",
    ],
)
def test_current_order_blocks_claim(paid, change):
    (client, conn, _, _), snap, purchase = paid
    token = proof(client, purchase)
    if change == "refund":
        snap["refunds"] = [{"id": "refund1"}]
    elif change == "cancelled":
        snap["cancelledAt"] = now().isoformat()
    elif change == "buyer":
        snap["email"] = "wrong@example.com"
    elif change == "token":
        snap["lineItems"]["nodes"][0]["customAttributes"][1]["value"] = "tampered"
    elif change == "quantity":
        snap["lineItems"]["nodes"][0]["currentQuantity"] = 0
    elif change == "price":
        snap["lineItems"]["nodes"][0]["originalUnitPriceSet"]["shopMoney"]["amount"] = "1.00"
    elif change == "late":
        snap["transactions"][0]["processedAt"] = (now() + timedelta(days=1)).isoformat()
    elif change == "truncated":
        snap["lineItems"]["pageInfo"]["hasNextPage"] = True
    elif change == "unpaid":
        snap["displayFinancialStatus"] = "AUTHORIZED"
    elif change == "edited":
        snap["edited"] = True
    elif change == "currency":
        snap["currencyCode"] = "EUR"
    elif change == "partial_capture":
        snap["transactions"][0]["amountSet"]["shopMoney"]["amount"] = "1.00"
    elif change == "live":
        snap["test"] = False
    assert claim(client, purchase, token).status_code == 409
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 0
    assert conn.scalar(select(Vessel.state)) == "sold"
    assert conn.scalar(select(Purchase.reconciliation_required)) is True
    assert conn.scalar(select(Reconciliation.result)) != "eligible"


def test_unverified_expired_wrong_person_and_rotated_proof(paid):
    (client, conn, _, factory), _, purchase = paid
    with factory() as db, db.begin():
        db.execute(update(Person).values(email_proven_at=None))
    assert (
        client.post(
            f"/purchases/{purchase}/claim", data={"csrf": csrf(client, "/login")}
        ).status_code
        == 403
    )
    with factory() as db, db.begin():
        db.execute(update(Person).values(email_proven_at=now()))
    old = proof(client, purchase)
    new = proof(client, purchase)
    assert claim(client, purchase, old).status_code == 409
    with factory() as db, db.begin():
        db.execute(update(ClaimProof).values(expires_at=now() - timedelta(seconds=1)))
    assert claim(client, purchase, new).status_code == 409
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 0


def test_admin_transport_does_not_accept_partial_error_or_wrong_shop(checkout):
    settings = checkout[2]
    settings.shopify_admin_token = "unused"
    from pydantic import SecretStr

    settings.shopify_admin_token = SecretStr("synthetic")
    for body in [
        {"errors": [{"message": "denied"}], "data": {}},
        {"data": {"shop": {"myshopifyDomain": "other.myshopify.com"}}},
    ]:
        client = httpx.Client(
            transport=httpx.MockTransport(
                lambda req, b=body: httpx.Response(
                    200, json=b, headers={"X-Shopify-API-Version": "2026-07"}
                )
            )
        )
        with pytest.raises(AdminUnavailable):
            query(settings, "query {}", {}, client)


def test_missing_admin_blocks_even_after_successful_worker(paid, monkeypatch):
    (client, conn, _, factory), _, purchase = paid
    with factory() as db, db.begin():
        db.execute(update(Purchase).values(reconciliation_required=False))

    def unavailable(*args):
        raise AdminUnavailable("admin_unavailable")

    monkeypatch.setattr("app.ownership.fetch_order", unavailable)
    token = proof(client, purchase)
    assert claim(client, purchase, token).status_code == 409
    assert conn.scalar(select(Purchase.reconciliation_required)) is True
    assert conn.scalar(select(ClaimProof.used_at)) is None


def test_incomplete_order_data(paid):
    (_, _, settings, factory), snapshot, purchase_id = paid
    with factory() as db:
        purchase = db.get(Purchase, purchase_id)
        bound = db.get(CheckoutIntent, purchase.intent_id)
        del snapshot["lineItems"]["nodes"][0]["currentQuantity"]
        assert (
            validate_order(
                settings, snapshot, bound, purchase.line_id, "abcdef2345", purchase.order_id
            )
            == "incomplete_order_data"
        )


def test_checkout_redirect_csp_is_scoped_to_buy_page(checkout):
    client, _, settings, _ = checkout
    assert (
        "https://" + settings.shopify_shop_domain
        in client.get("/buy/abcdef2345").headers["content-security-policy"]
    )
    assert (
        settings.shopify_shop_domain not in client.get("/login").headers["content-security-policy"]
    )


def test_late_receipt_resolved_only_by_payment_timestamp(checkout, monkeypatch):
    from app.models import CommerceNote, ShopifyReceipt
    from app.ownership import reconcile_late_receipt

    client, conn, settings, factory = checkout
    order = intent(client)
    snapshot = order_snapshot(order)
    ingest(client, order)
    with factory() as db, db.begin():
        db.execute(update(ShopifyReceipt).values(created_at=now() + timedelta(hours=1)))
    assert process(checkout)["reason"] == "payment_time_requires_reconciliation"
    monkeypatch.setattr("app.ownership.fetch_order", lambda *args: snapshot)
    with factory() as db, db.begin():
        receipt = db.scalar(select(ShopifyReceipt).with_for_update())
        assert reconcile_late_receipt(db, settings, receipt) == "test_sale_pending_reconciliation"
    assert conn.scalar(select(Vessel.state)) == "sold"
    assert conn.scalar(select(func.count()).select_from(CommerceNote)) == 1


def test_other_verified_person_cannot_claim(paid):
    import secrets

    from app.identity import COOKIE, digest
    from app.models import LoginSession

    (client, conn, _, factory), _, purchase = paid
    token = proof(client, purchase)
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
    assert claim(client, purchase, token).status_code == 404
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 0


def test_claim_wrong_origin_and_missing_csrf(paid):
    (client, conn, _, _), _, purchase = paid
    token = proof(client, purchase)
    assert client.post(f"/claim/{purchase}", data={"token": token}).status_code == 403
    assert (
        client.post(
            f"/claim/{purchase}",
            data={"token": token, "csrf": csrf(client, "/login")},
            headers={"origin": "https://evil.invalid"},
        ).status_code
        == 403
    )
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 0


def test_client_credentials_exchange_and_cache(checkout):
    from pydantic import SecretStr

    from app.shopify_admin import _token_cache

    settings = checkout[2]
    settings.shopify_admin_token = None
    settings.shopify_client_id = "synthetic-client"
    settings.shopify_client_secret = SecretStr("synthetic-secret")
    _token_cache.clear()
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/access_token"):
            assert b"grant_type=client_credentials" in request.content
            return httpx.Response(
                200, json={"access_token": "synthetic-access", "expires_in": 86400}
            )
        assert request.headers["X-Shopify-Access-Token"] == "synthetic-access"
        return httpx.Response(
            200,
            json={"data": {"shop": {"myshopifyDomain": settings.shopify_shop_domain}}},
            headers={"X-Shopify-API-Version": "2026-07"},
        )

    for _ in range(2):
        query(settings, "query {}", {}, httpx.Client(transport=httpx.MockTransport(handler)))
    assert calls.count("/admin/oauth/access_token") == 1
    _token_cache.clear()
