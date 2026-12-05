from sqlalchemy import update
from test_identity import confirm, csrf, last_token, request_invite

from app.identity import INTRO_COOKIE
from app.models import Colorway, Style

pytest_plugins = ["test_identity"]


def prepare(identity):
    client, conn, settings, *_ = identity
    conn.execute(update(Style).values(name="Passport"))
    conn.execute(update(Colorway).values(photo_path="/static/aw26/image-26.png"))
    request_invite(client)
    assert confirm(client, last_token(conn, settings)).status_code == 303
    return client, conn, settings


def test_first_confirmation_only_not_reload_or_second_invitation(identity):
    client, _, settings = prepare(identity)
    assert "data-garden-intro" in client.get("/garden/sample-night-01").text
    assert "data-garden-intro" not in client.get("/garden/sample-night-01").text
    assert "data-garden-intro" not in client.get("/").text
    # New proof for same accepted event must not grant another intro.
    values = {"csrf": csrf(client, "/login"), "name": "Amara", "email": "amara@example.com", "city": "Brooklyn"}
    client.post("/invite", data=values)
    assert confirm(client, last_token(identity[1], settings)).status_code == 303
    assert "data-garden-intro" not in client.get("/garden/sample-night-01").text


def test_old_account_without_browser_marker_never_gets_intro(identity):
    client, _, _ = prepare(identity)
    client.cookies.delete(INTRO_COOKIE)
    assert "data-garden-intro" not in client.get("/garden/sample-night-01").text


def test_forged_intro_permission_ignored(identity):
    client, _, _ = prepare(identity)
    client.cookies.delete(INTRO_COOKIE)
    client.cookies.set(INTRO_COOKIE, "forged")
    assert "data-garden-intro" not in client.get("/garden/sample-night-01").text
