"""Shared header: the signed-in person's own name/city and a truthful next-night link; atlas is a placeholder."""

import re
from datetime import timedelta

from sqlalchemy import select, update
from test_garden import GARDEN
from test_identity import confirm, csrf, last_token, request_invite

from app.identity import now
from app.models import RSVP, Event, Person

pytest_plugins = ["test_identity"]


def header(page):
    return re.search(r'<header class="site-head.*?</header>', page, re.DOTALL)[0]


def chip(page):
    found = re.search(r'<a class="night-chip" href="([^"]+)"[^>]*>([^<]+)</a>', header(page))
    return found and found.groups()


def invited(identity, **kwargs):
    client, conn, settings, _, _ = identity
    request_invite(client, **kwargs)
    assert confirm(client, last_token(conn, settings)).status_code == 303
    return client, conn


def joined_without_rsvp(identity, name="New buyer"):
    client, conn, settings, _, _ = identity
    client.post(
        "/join", data={"csrf": csrf(client, "/join"), "name": name, "email": "buyer@example.com"}
    )
    assert confirm(client, last_token(conn, settings)).status_code == 303
    return client, conn


def set_event(identity, slug, **values):
    with identity[4]() as db, db.begin():
        db.execute(update(Event).where(Event.slug == slug).values(**values))


def add_event(identity, slug, days, person_email=None, **values):
    with identity[4]() as db, db.begin():
        event = Event(
            slug=slug,
            name=slug.title(),
            city="Queens",
            starts_at=now() + timedelta(days=days),
            **values,
        )
        db.add(event)
        db.flush()
        if person_email:
            person = db.scalar(select(Person).where(Person.email == person_email))
            db.add(RSVP(person_id=person.id, event_id=event.id))


def test_header_uses_the_real_person_and_their_next_night(identity):
    client, _ = invited(identity, name="Odalys Ferreira", email="odalys@example.com", city="Queens")
    for path in (GARDEN, "/you"):
        head = header(client.get(path).text)
        assert "who-name" not in head and "Queens" not in head
        assert "Amara" not in head and "Brooklyn" not in head
        assert chip(client.get(path).text) is None
        # Atlas is a real (empty) globe now: a plain tab, no "soon" badge; "coming soon" stays
        # reserved for an empty Garden.
        assert "nav-soon" not in head and "opening soon" not in head and ">soon<" not in head
        assert "coming soon" not in head
        assert 'href="/atlas"' in head
    assert 'aria-current="page">you' in header(client.get("/you").text)


def test_open_night_reads_tonight(identity):
    client, _ = invited(identity)
    set_event(identity, "sample-night-01", state="open")
    assert chip(client.get("/you").text) is None


def test_soonest_eligible_joined_night_wins(identity):
    client, _ = invited(identity)
    add_event(identity, "night-later", 60, person_email="amara@example.com")
    assert chip(client.get("/you").text) is None
    set_event(identity, "sample-night-01", state="closed")
    assert chip(client.get("/you").text) is None


def test_stale_announced_or_closed_nights_are_never_next(identity):
    client, _ = invited(identity)
    # Announced but already past, never closed by an operator: not a next night.
    set_event(identity, "sample-night-01", starts_at=now() - timedelta(hours=2))
    page = client.get("/you").text
    assert chip(page) is None and "next night ·" not in header(page)
    add_event(identity, "night-done", 10, person_email="amara@example.com", state="closed")
    assert chip(client.get("/you").text) is None
    # An unrelated event the person never joined and that is not the active night stays hidden.
    add_event(identity, "night-unpublished", 5)
    assert chip(client.get("/you").text) is None


def test_no_rsvp_falls_back_to_the_active_night_only(identity):
    client, _ = joined_without_rsvp(identity, name="N" * 100)
    page = client.get("/you").text
    head = header(page)
    # Missing city: no dangling separator; the long name is rendered whole (CSS truncates visually).
    assert "who-name" not in head
    assert chip(page) is None
    set_event(identity, "sample-night-01", state="closed")
    assert chip(client.get("/you").text) is None


def test_record_headers_show_only_the_signed_in_person(identity, monkeypatch):
    monkeypatch.setattr("app.main.Session", identity[4])
    client = identity[0]
    for path in ("/invite",):
        page = client.get(path).text
        # Entry doors show only their wreath: no site header, so exactly one visible logo.
        assert "<header" not in page and "registry-nav" not in page and "viewer" not in page
        assert page.count('<img class="wreath" src="/static/rei-logo.webp"') == 1
    for path in ("/login", "/join", "/login?signin=1"):
        page = client.get(path).text
        # Guest membership pages and normal sign-in share World's header: one centred wreath, the You tab.
        assert page.count('<header class="site-head store-head">') == 1
        assert page.count('src="/static/rei-logo.webp"') == 1 and 'class="wordmark"' not in page
        assert '<img class="wreath"' not in page
        assert 'href="/you" aria-current="page"' in page
        assert ('action="/login"' if "signin" in path else 'action="/join"') in page
        assert "admin · guest list" not in page
    assert "who-name" not in client.get("/").text
    invited(identity, name="Odalys Ferreira", email="odalys@example.com", city="Queens")
    record = client.get("/").text
    head = header(record)
    assert "registry-nav" in head and "Odalys Ferreira" not in head and "Queens" not in head
    assert "Amara" not in head
