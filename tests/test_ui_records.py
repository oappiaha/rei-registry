"""Records: the owner of a claimed rei gets its living page from a real session + Ownership; everyone
else gets the public record with nothing about the owner. The room's collection stays behind sign-in,
and the atlas/world/rei tv destinations are honest coming-soon pages, not features."""

import secrets
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select, update
from test_buyer_access import confirm, link_token, mails
from test_checkout import ingest, intent, process
from test_identity import csrf
from test_ownership import order_snapshot

from app.identity import COOKIE, digest, now
from app.models import LoginSession, Ownership, Person, Purchase, Vessel

pytest_plugins = ["test_connected"]

CHIP = "abcdef2345"


def sign_in_other(factory, client):
    raw = secrets.token_urlsafe(32)
    with factory() as db, db.begin():
        other = Person(
            email="other@example.com",
            name="Ottoline",
            city="",
            source="signup",
            email_proven_at=now(),
        )
        db.add(other)
        db.flush()
        db.add(
            LoginSession(
                token_hash=digest(raw), person_id=other.id, expires_at=now() + timedelta(days=1)
            )
        )
    client.cookies.clear()
    client.cookies.set(COOKIE, raw)


@pytest.fixture
def claimed(checkout, monkeypatch):
    """Amara buys and claims the sample rei through the real routes; returns her session cookie."""
    client, conn, settings, factory = checkout
    monkeypatch.setattr("app.main.Session", factory)
    order = intent(client)
    ingest(client, order)
    assert process(checkout)["status"] == "processed"
    purchase = conn.scalar(select(Purchase.id))
    client.cookies.clear()
    assert confirm(client, link_token(mails(conn, settings)[0])).status_code == 303
    monkeypatch.setattr("app.ownership.fetch_order", lambda *a: order_snapshot(order))
    start = client.post(
        f"/purchases/{purchase}/claim", data={"csrf": csrf(client, "/you")}, follow_redirects=False
    )
    proof = parse_qs(urlsplit(start.headers["location"]).fragment)["token"][0]
    done = client.post(
        f"/claim/{purchase}",
        data={"csrf": csrf(client, "/you"), "token": proof},
        follow_redirects=False,
    )
    assert done.headers["location"] == "/" + CHIP
    assert conn.scalar(select(Ownership.person_id)) is not None
    return client, conn, factory, client.cookies.get(COOKIE)


def test_owner_sees_living_page_others_see_public_record(claimed):
    client, _, factory, amara = claimed
    owner = client.get("/" + CHIP).text
    assert "your Rei" in owner and "yours since" in owner
    assert 'data-share-url="http://' in owner and f'/{CHIP}"' in owner
    assert 'id="share-url"' not in owner and "still to come" not in owner
    assert "explore the colorway" not in owner
    assert 'class="owner-back"' in owner
    assert 'aria-current="page">you' in owner and 'href="/you"' in owner
    assert "bring this Rei home" not in owner and "claim it in your account" not in owner
    # The colorway record says which edition is theirs and links to it.
    color = client.get("/v/sample-haru-orange").text
    assert f'href="/{CHIP}"' in color and "yours · № 007" in color
    for view in ("signed out", "someone else"):
        if view == "signed out":
            client.cookies.clear()
        else:
            sign_in_other(factory, client)
        page = client.get("/" + CHIP).text
        assert "found its person" in page
        for private in ("your Rei", "yours since", "share-url", "Amara", "amara@", "Brooklyn"):
            assert private not in page, (view, private)
        assert f'href="/{CHIP}"' not in client.get("/v/sample-haru-orange").text
    assert "Ottoline" not in page  # header no longer repeats personal identity
    client.cookies.clear()
    client.cookies.set(COOKIE, amara)
    assert "your Rei" in client.get("/" + CHIP).text


def test_room_collection_and_counts_stay_behind_sign_in(claimed):
    client, conn, *_ = claimed
    # The sample season is not Season 1; AW26 stays visible even after its event.
    assert 'class="garden-signature">Season 1' not in client.get("/v/sample-haru-orange").text
    conn.execute(update(Vessel).where(Vessel.chip_id == CHIP).values(season="AW26"))
    signed_in = client.get("/v/sample-haru-orange").text
    assert "<dt>pulls</dt>" in signed_in and "<dt>in the world</dt>" in signed_in
    client.cookies.clear()
    public = client.get("/v/sample-haru-orange").text
    assert "Haru · orange" in public
    assert 'class="garden-signature">Season 1' in public
    assert "<dt>in the room</dt>" not in public
    for gated in ("also in the room", "<dt>pulls</dt>", "<dt>in the world</dt>", "data-pull"):
        assert gated not in public
    assert 'href="/login">sign in to pull</a>' in public


@pytest.mark.parametrize("path,title", [("/world", "the world"), ("/rei-tv", "rei tv")])
def test_destinations_are_honest_empty_publications(checkout, monkeypatch, path, title):
    import json
    import re

    client, _, _, factory = checkout
    monkeypatch.setattr("app.editorial.Session", factory)
    monkeypatch.setattr("app.main.Session", factory)
    page = client.get(path + "?destination=reitv&mode=atlas")
    assert page.status_code == 200 and f"<title>rei · {title}</title>" in page.text
    block = re.search(r'<script type="application/json" id="(?:world|rtv)-data">(.*?)</script>', page.text, re.DOTALL)
    assert block
    payload = json.loads(block.group(1))["content"]
    assert payload["films"] == [] and payload["stories"] == []
    assert not payload["season"]
    assert all(not channel["films"] for channel in payload["channels"])
    assert 'href="/world"' in page.text
    assert 'aria-current="page">atlas' not in page.text


def test_atlas_only_presentation_markers_without_owner_permission(checkout, monkeypatch):
    client, _, _, factory = checkout
    monkeypatch.setattr("app.main.Session", factory)
    page = client.get("/atlas")
    assert page.status_code == 200 and "<title>rei · the atlas</title>" in page.text
    # Presentation-only examples do not claim actual owners or inventory units.
    assert '<canvas class="atlas-globe"' in page.text and "/static/atlas.js" in page.text
    assert "2 Reis alive · 2 cities" in page.text
    assert page.text.count("data-atlas-marker data-lon") == 2
    for label in ("Los Angeles", "Paris", "Avocado", "Clementine"):
        assert label in page.text
    for control in ('data-atlas-zoom="in"', 'data-atlas-zoom="out"', "data-atlas-reset"):
        assert control in page.text
    assert "coming soon" not in page.text and "opening soon" not in page.text
    assert 'aria-current="page">atlas' in page.text
    land = Path(__file__).parents[1] / "app/static/geo"
    assert (land / "land-110m.json").stat().st_size < 120_000
    assert "Natural Earth" in (land / "ATTRIBUTION.txt").read_text()


def test_unknown_record_offers_real_ways_back(checkout, monkeypatch):
    client, _, _, factory = checkout
    monkeypatch.setattr("app.main.Session", factory)
    page = client.get("/zzzzzzzzzz").text
    assert ">Page not found.</h1>" in page and 'href="/world">The World</a>' in page and 'href="/garden"' not in page
    assert 'href="/you">Your Rei’s</a>' in page
    client.cookies.clear()
    assert 'href="https://reibyrei.com/collections/all">Back to shop</a>' in client.get("/zzzzzzzzzz").text
