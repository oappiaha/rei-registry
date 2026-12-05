from sqlalchemy import func, select, update
from test_checkout import ingest, process
from test_commerce import payload
from test_connected import snapshot
from test_identity import csrf

from app.identity import now
from app.models import MailJob, OnlineSlot, Ownership, Person, Purchase, Vessel

pytest_plugins = ["test_checkout"]


def paid_pool(checkout, monkeypatch, quantity=1):
    client, _conn, settings, factory = checkout
    settings.shopify_pooled_checkout = True
    monkeypatch.setattr("app.main.Session", factory)
    with factory() as db, db.begin():
        db.execute(update(Person).values(email_proven_at=now()))
    order = payload()
    order["line_items"][0].update(
        properties=[],
        quantity=quantity,
        price="125.00",
        total_discount="0.00",
        discount_allocations=[],
    )
    provider = snapshot(order)
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: provider)
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    return provider


def test_paid_matching_card_routes_and_explicit_claim(checkout, monkeypatch):
    client, conn, _settings, _factory = checkout
    paid_pool(checkout, monkeypatch)
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    assert client.get("/you").status_code == 200
    record = client.get("/abcdef2345")
    assert 'action="/claim-card/abcdef2345"' in record.text
    response = client.post(
        "/claim-card/abcdef2345",
        data={"csrf": csrf(client, "/you")},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 1
    assert response.headers["location"] == "/claim-card/abcdef2345/complete"
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 1
    assert conn.scalar(select(func.count()).select_from(MailJob)) == 1
    repeat = client.post(
        "/claim-card/abcdef2345",
        data={"csrf": csrf(client, "/you")},
        follow_redirects=False,
    )
    assert repeat.status_code == 303 and repeat.headers["location"] == "/abcdef2345"
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 1
    assert conn.scalar(select(func.count()).select_from(MailJob)) == 1


def test_no_payment_yet_and_refund_route_keep_card_available(checkout, monkeypatch):
    client, conn, settings, factory = checkout
    settings.shopify_pooled_checkout = True
    with factory() as db, db.begin():
        db.execute(update(Person).values(email_proven_at=now()))
    response = client.post(
        "/claim-card/abcdef2345", data={"csrf": csrf(client, "/you")}
    )
    assert response.status_code in (404, 409)
    assert "No card was claimed" in response.text
    provider = paid_pool(checkout, monkeypatch)
    provider["refunds"] = [{"id": "gid://shopify/Refund/1"}]
    response = client.post(
        "/claim-card/abcdef2345", data={"csrf": csrf(client, "/you")}
    )
    assert response.status_code == 409
    assert conn.scalar(select(Vessel.state)) == "unclaimed"
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    assert conn.scalar(select(func.count()).select_from(Ownership)) == 0


def test_self_claim_csrf_signin_and_untrusted_link_guards(checkout, monkeypatch):
    client, conn, _settings, _factory = checkout
    paid_pool(checkout, monkeypatch)
    assert client.post("/claim-card/abcdef2345", data={"csrf": "bad"}).status_code == 403
    assert (
        client.post(
            "/claim-card",
            data={"csrf": csrf(client, "/you"), "card": "https://evil.example/abcdef2345"},
        ).status_code
        == 422
    )
    client.cookies.clear()
    assert "Sign in with the email you used at checkout" in client.get("/claim-card/abcdef2345").text
    assert (
        client.post("/claim-card/abcdef2345", data={"csrf": csrf(client, "/login")}).status_code
        == 401
    )
    assert conn.scalar(select(func.count()).select_from(Purchase)) == 0
    assert conn.scalar(select(func.count()).select_from(OnlineSlot)) == 1
