"""You night cards: a joined night links its invitation and calendar; a passed or closed one does not."""

import re
from datetime import timedelta

from test_header import add_event, invited, joined_without_rsvp, set_event

from app.identity import now

pytest_plugins = ["test_identity"]


def night(page, slug):
    cards = re.findall(r'<section class="night".*?</section>', page, re.DOTALL)
    return next(card for card in cards if f'href="/garden/{slug}"' in card)


def test_joined_night_links_invitation_and_calendar_until_it_has_passed(identity):
    client, _ = invited(identity, email="amara@example.com")
    card = night(client.get("/you").text, "sample-night-01")
    # The night is named once (no repeated "the garden" label) and carries no "you're in" banner.
    assert ">the garden<" not in card and "you're in" not in card and ">The Garden" in card
    assert 'href="/calendar/sample-night-01.ics"' in card
    assert 'href="/invitation/sample-night-01"' in card
    # Announced but already started and never closed: past tense, nothing to add or open.
    set_event(identity, "sample-night-01", starts_at=now() - timedelta(hours=2))
    page = client.get("/you").text
    card = night(page, "sample-night-01")
    assert "this night has passed" in card
    assert "/calendar/" not in card and "/invitation/" not in card and "you're in" not in card
    add_event(identity, "night-done", 3, person_email="amara@example.com", state="closed")
    card = night(client.get("/you").text, "night-done")
    assert "/calendar/" not in card and "/invitation/" not in card


def test_unjoined_active_night_is_a_link_not_an_rsvp(identity):
    client, _ = joined_without_rsvp(identity)
    page = client.get("/you").text
    card = re.search(r'<section class="night".*?</section>', page, re.DOTALL)[0]
    assert 'href="/garden/sample-night-01"' in card and "<form" not in card
    assert "/invitation/" not in page and "/calendar/" not in page
