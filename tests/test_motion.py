"""Garden motion system: data-driven intro, view-transition hooks, rei-page pull label, strip."""

import json
import re
from pathlib import Path

from sqlalchemy import select
from test_garden import GARDEN, joined, save

from app.models import Colorway, Event, EventColorway, Style

pytest_plugins = ["test_identity"]

STATIC = Path(__file__).parents[1] / "app/static"


def add_styles(identity):
    """Four Arched Duffles (one still "coming soon"), two Passports sharing a name, one Bellypack."""
    factory = identity[4]
    rows = [
        ("rei-a-duffle", "Arched Duffle Bag", "A", "/static/aw26/image-12.png"),
        ("rei-b-duffle", "Arched Duffle Bag", "B", "/static/aw26/photo-coming-soon.png"),
        ("rei-c-duffle", "Arched Duffle Bag", "C", "/static/aw26/image-06.png"),
        ("rei-d-duffle", "Arched Duffle Bag", "D", "/static/aw26/image-10.png"),
        ("rei-e-duffle", "Arched Duffle Bag", "E", "/static/aw26/image-11.png"),
        ("rei-f-passport-gold", "Passport Bag (Gold)", "Adeola", "/static/aw26/image-26.png"),
        ("rei-g-passport-silver", "Passport Bag (Silver)", "Adeola", "/static/aw26/image-27.png"),
        ("rei-h-bellypack", "Bellypack Bag", "Avocado", "/static/red.png"),
    ]
    with factory() as db, db.begin():
        event = db.scalar(select(Event).where(Event.slug == "sample-night-01"))
        for slug, style_name, name, photo in rows:
            style = Style(slug=slug, name=style_name)
            db.add(style)
            db.flush()
            color = Colorway(style_id=style.id, slug=slug, name=name, hex="#000000",
                             price_cents=100, photo_path=photo)
            db.add(color)
            db.flush()
            db.add(EventColorway(event_id=event.id, colorway_id=color.id))


def intro_data(html):
    found = re.search(r'<script type="application/json" id="garden-intro-data">(.*?)</script>', html)
    return found and json.loads(found.group(1))


def test_intro_is_data_driven_in_fixed_style_order(identity):
    client, _ = joined(identity)
    # A night without these styles has no intro at all (and no head flag that would hold the page).
    plain = client.get("/invite").text
    assert intro_data(plain) is None and "data-garden-intro" not in plain
    add_styles(identity)
    page = client.get(GARDEN).text
    assert '<html lang="en" data-garden-intro="sample-night-01">' in page
    data = intro_data(page)
    assert [g["style"] for g in data["groups"]] == ["Arched Duffle", "Passport", "Bellypack"]
    assert [g["ms"] for g in data["groups"]] == [140, 120, 100]
    duffle, passport, belly = (g["images"] for g in data["groups"])
    # First three of the night's list; "coming soon" photos never strobe; light derivatives.
    assert duffle == ["/static/aw26/intro/image-12.webp", "/static/aw26/intro/image-06.webp",
                      "/static/aw26/intro/image-10.webp"]
    assert passport == ["/static/aw26/intro/image-26.webp"]  # same colorway name only once
    assert belly == ["/static/red.png"]
    assert data["date"] and data["city"] == "Brooklyn"
    for src in duffle + passport:
        assert (STATIC / src.removeprefix("/static/")).stat().st_size < 120_000
    # The head script loads before the first frame; the guide still waits in entry-garden.js.
    assert page.index("/static/motion.js") < page.index("</head>")
    assert 'id="motion-ready"' in page and "/static/garden-pulls.js" in page


def test_every_catalog_photo_has_an_intro_derivative():
    for png in (STATIC / "aw26").glob("image-*.png"):
        assert (STATIC / "aw26/intro" / (png.stem + ".webp")).exists(), png.name


def test_closed_night_has_no_intro(identity):
    client, _ = joined(identity)
    add_styles(identity)
    with identity[4]() as db, db.begin():
        db.scalar(select(Event).where(Event.slug == "sample-night-01")).state = "closed"
    page = client.get(GARDEN).text
    assert "data-garden-intro" not in page and intro_data(page) is None


def test_rei_page_pull_label_hero_and_strip(identity, monkeypatch):
    monkeypatch.setattr("app.main.Session", identity[4])
    client, _ = joined(identity)
    record = "/v/sample-haru-orange"
    page = client.get(record).text
    assert '<button class="button secondary wide" type="submit" aria-pressed="false">' in page
    assert '<span class="pull-star">✦</span>&nbsp;</span>pull</button>' in page
    assert '<div class="rei-hero-wrap"><img class="product rei-hero"' in page
    assert save(client).status_code == 303
    page = client.get(record).text
    assert '<button class="button wide" type="submit" aria-pressed="true">' in page
    assert "&nbsp;</span>pulled · remove</button>" in page
    # The strip is the whole room, this rei outlined as the current one.
    add_styles(identity)
    page = client.get(record).text
    strip = page[page.index('<ul class="also-list">'):]
    strip = strip[: strip.index("</ul>")]
    assert strip.count("<li>") == 9
    assert '<a href="/v/sample-haru-orange" aria-current="page">' in strip
    assert "/static/records.js" in page and page.index("/static/motion.js") < page.index("</head>")


def test_tap_page_keeps_a_still_photo(identity, monkeypatch):
    monkeypatch.setattr("app.main.Session", identity[4])
    client, _ = joined(identity)
    page = client.get("/abcdef2345")
    if page.status_code == 200 and "record-photo" in page.text:
        assert "rei-hero\"" not in page.text and 'class="product"' in page.text
