# ruff: noqa: F811
from sqlalchemy import func, select
from test_identity import confirm, csrf, identity, last_token, request_invite  # noqa: F401

from app.models import RSVP, Event, MagicLink, Person, Style
from app.vip_tokens import issue


def test_vip_same_identity_consent_single_use_and_intro(identity):
    client, conn, settings, _, factory = identity
    with factory() as db, db.begin():
        db.scalar(select(Style)).name = "Passport"
    page = client.get('/invite/vip')
    assert 'class="vip-entry"' in page.text and 'VIP invitation' in page.text
    assert 'action="/invite/vip"' in page.text
    assert client.post('/invite/vip', data={'name':'VIP'}).status_code == 403
    result = client.post('/invite/vip', data={'csrf':csrf(client, '/invite/vip'), 'name':'VIP Guest', 'email':'vip@example.com','city':'Paris'})
    assert result.status_code == 200
    assert 'Confirm your invitation' in result.text and '/invite/vip?event=' in result.text
    token = last_token(conn, settings)
    assert token.startswith('v1.')
    assert conn.scalar(select(func.count(RSVP.id))) == 0
    client.cookies.clear()  # opening email on a different device
    # Change a significant signature byte; changing only base64 padding bits can decode identically.
    prefix, signature = token.rsplit('.', 1)
    tampered = prefix + '.' + ('A' if signature[0] != 'A' else 'B') + signature[1:]
    assert confirm(client, tampered).status_code == 400
    result = confirm(client, token)
    assert result.status_code == 303
    garden = client.get(result.headers['location'])
    assert '"vip": true' in garden.text
    assert 'data-garden-intro=' in garden.text
    assert 'data-garden-intro=' not in client.get(result.headers['location']).text
    assert conn.scalar(select(Person.room_emails)) is False
    assert conn.scalar(select(func.count(RSVP.id))) == 1
    assert confirm(client, token).status_code == 400
    assert client.get('/admin', follow_redirects=False).status_code in (401, 403)


def test_vip_alias_must_match_original_event(identity):
    client, conn, settings, _, _ = identity
    request_invite(client)
    token_hash = conn.scalar(select(MagicLink.token_hash))
    from uuid import uuid4
    invalid = issue(settings, MagicLink(token_hash=token_hash, event_id=uuid4()))
    assert confirm(client, invalid).status_code == 400
    assert conn.scalar(select(func.count(RSVP.id))) == 0
    assert confirm(client, last_token(conn, settings)).status_code == 303


def test_regular_invite_not_vip_and_closed_vip(identity):
    client, conn, settings, _, factory = identity
    with factory() as db, db.begin():
        db.scalar(select(Style)).name = "Passport"
    assert 'class="vip-entry"' not in client.get('/invite').text
    request_invite(client)
    result = confirm(client, last_token(conn, settings))
    assert '"vip": false' in client.get(result.headers['location']).text
    client.cookies.clear()
    with factory() as db, db.begin():
        event = db.scalar(select(Event))
        event.accepting_rsvps = False
    assert 'action="/invite/vip"' not in client.get('/invite/vip').text
    assert client.post('/invite/vip', data={'csrf':csrf(client,'/session'),'name':'New','email':'new@example.com','city':'LA'}).status_code == 409
