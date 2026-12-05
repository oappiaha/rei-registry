"""A page rendered inside a route must reuse its session, even on refusal paths."""

from contextlib import contextmanager
from uuid import uuid4

import pytest
from sqlalchemy import select
from test_header import invited
from test_identity import csrf

from app.identity import COOKIE, digest, now
from app.models import RateBucket

pytest_plugins = ["test_identity", "test_multi_rei"]


def no_nested_sessions(monkeypatch, factory):
    depth = 0

    @contextmanager
    def guarded(*args, **kwargs):
        nonlocal depth
        assert depth == 0, "render requested a second Session while the route held one"
        depth += 1
        try:
            with factory() as db:
                yield db
        finally:
            depth -= 1

    monkeypatch.setattr("app.identity.Session", guarded)


@pytest.mark.parametrize("path", ["/garden/sample-night-01", "/you"])
def test_signed_in_render_reuses_route_session(identity, monkeypatch, path):
    client, _ = invited(identity)
    no_nested_sessions(monkeypatch, identity[4])
    response = client.get(path)
    assert response.status_code == 200
    assert "site-head" in response.text
    assert response.headers["cache-control"] == "no-store"


def test_rate_limited_garden_render_reuses_transaction(identity, monkeypatch):
    client, _ = invited(identity)
    token = csrf(client, "/login")
    key = digest("pull:" + client.cookies.get(COOKIE))
    window = int(now().timestamp()) // 3600
    with identity[4]() as db, db.begin():
        db.add(RateBucket(key=key, window=window, count=60))
    no_nested_sessions(monkeypatch, identity[4])
    response = client.post(
        "/garden/sample-night-01/pulls/sample-haru-orange", data={"csrf": token, "selected": "yes"}
    )
    assert response.status_code == 429
    assert "A few too many changes" in response.text
    with identity[4]() as db:
        assert db.scalar(select(RateBucket.count).where(RateBucket.key == key)) == 61


def test_standalone_claim_render_can_open_own_session(identity, monkeypatch):
    client, _ = invited(identity)
    no_nested_sessions(monkeypatch, identity[4])
    assert client.get("/claim/" + str(uuid4())).status_code == 200
    client.cookies.clear()
    assert client.get("/garden/sample-night-01", follow_redirects=False).status_code == 303


def test_claim_all_and_refusal_reuse_route_session(five, monkeypatch):
    import copy

    from test_multi_rei import (
        CHIPS,
        batch,
        confirm_claim_all,
        counts,
        order_uuid,
        sign_in,
        start_claim_all,
    )

    assert batch(five, list(zip(five.slots, CHIPS)), "render-pool")["notified"] == 5
    sign_in(five.client, five.conn, five.settings)
    token = start_claim_all(five.client, five.conn)
    no_nested_sessions(monkeypatch, five.factory)
    response = five.client.get("/claim-all/" + str(order_uuid(five.conn)))
    assert response.status_code == 200
    refunded = copy.deepcopy(five.snap)
    refunded["refunds"] = [{"id": "gid://shopify/Refund/1"}]
    monkeypatch.setattr("app.packing.fetch_order", lambda *a: copy.deepcopy(refunded))
    response = confirm_claim_all(five.client, five.conn, token)
    assert response.status_code == 409
    assert "No Rei's were claimed." in response.text
    assert counts(five.conn)["ownerships"] == 0
