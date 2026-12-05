"""Owner channel edits preserve film links, privacy and broadcast selection."""
# ruff: noqa: F811

import pytest
from sqlalchemy import select
from test_admin import login
from test_editorial import desk, fields, token  # noqa: F401
from test_identity import identity  # noqa: F401

from app.editorial_content import content_for
from app.models import EditorialChannel, EditorialEntry


def submit(client, name="Garden Conversations", key="new", version=0, **changes):
    return client.post(
        "/admin/content/channels/" + key,
        data={
            "csrf": token(client),
            "label": name,
            "tagline": "Three questions. One person.",
            "color": "#9a9c9a",
            "version": str(version),
            **changes,
        },
        follow_redirects=False,
    )


def test_create_rename_catalog_and_existing_film(desk):
    client, factory, _, _ = desk
    login(client, factory, "reibyrei@gmail.com")
    r = submit(client)
    assert r.status_code == 303, r.text
    assert r.headers["location"] == "/admin/content/channels/garden-conversations/edit?saved=1"
    options = client.get("/admin/content/channels/options").json()["channels"]
    assert len(options) == 7 and options[-1]["number"] == 7
    assert options[-1]["version"] == 1
    html = client.get("/admin/content/new?kind=tv").text
    assert 'value="garden-conversations"' in html
    data = fields(
        client,
        kind="tv",
        title="Amara",
        slug="amara",
        channel="garden-conversations",
        doorway_channel="garden-conversations",
    )
    assert client.post("/admin/content/new", data=data, follow_redirects=False).status_code == 303
    with factory() as db:
        entry = db.scalar(select(EditorialEntry))
        assert entry.channel == "garden-conversations"
        assert entry.details["doorway_channel"] == "garden-conversations"
        before = (entry.id, entry.slug, entry.version)
        broadcast = content_for(db)
        assert broadcast["channels"][-1]["films"] == []  # draft stays private
    assert submit(client, "Conversations", "garden-conversations", 1).status_code == 303
    with factory() as db:
        entry = db.scalar(select(EditorialEntry))
        assert before == (entry.id, entry.slug, entry.version)
        channel = content_for(db)["channels"][-1]
        assert (channel["id"], channel["number"], channel["name"]) == (
            "garden-conversations",
            7,
            "Conversations",
        )
    assert "Conversations" in client.get("/admin/content").text
    assert client.get("/tv?channel=garden-conversations").status_code == 200
    assert client.get("/tv?channel=nonexistent").status_code == 404


def test_duplicates_replay_stale_and_stable_keys(desk):
    client, factory, _, _ = desk
    login(client, factory, "reibyrei@gmail.com")
    assert submit(client).status_code == 303
    assert submit(client, "GARDEN   CONVERSATIONS").status_code == 409
    assert submit(client, "Fresh", "garden-conversations", 0).status_code == 409
    assert submit(client, "The Vignettes", "garden-conversations", 1).status_code == 409
    with factory() as db:
        c = db.get(EditorialChannel, "garden-conversations")
        assert (c.label, c.version, c.number) == ("Garden Conversations", 1, 7)
    # Slug collision is disambiguated without renaming an older key.
    assert submit(client, "Garden-Conversations").status_code == 303
    assert (
        client.get("/admin/content/channels/options").json()["channels"][-1]["key"]
        == "garden-conversations-8"
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("label", ""),
        ("label", "a" * 61),
        ("tagline", "x" * 161),
        ("color", "url(https://bad.test)"),
        ("label", "a\nb"),
    ],
)
def test_channel_validation_preserves_form(desk, field, value):
    client, factory, _, _ = desk
    login(client, factory, "reibyrei@gmail.com")
    r = submit(client, **{field: value})
    assert r.status_code == 422
    assert "Check the fields below" in r.text
    assert len(client.get("/admin/content/channels/options").json()["channels"]) == 6


def test_permissions_csrf_origin_and_size(desk):
    client, factory, _, _ = desk
    for path in [
        "/admin/content/channels",
        "/admin/content/channels/options",
        "/admin/content/channels/new",
        "/admin/content/channels/vignettes/edit",
    ]:
        assert client.get(path).status_code == 401
    assert client.post("/admin/content/channels/new", data={}).status_code == 401
    login(client, factory, "guest@example.com")
    assert client.get("/admin/content/channels/options").status_code == 403
    login(client, factory, "reibyrei@gmail.com")
    assert submit(client, csrf="wrong").status_code == 403
    valid = token(client)
    assert (
        client.post(
            "/admin/content/channels/new",
            data={"csrf": valid},
            headers={"origin": "https://attacker.test"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/admin/content/channels/new",
            content=b"x" * 8193,
            headers={"content-type": "application/x-www-form-urlencoded"},
        ).status_code
        == 413
    )
    assert client.post("/admin/content/channels/new", json={}).status_code == 415
    assert client.get("/admin/content/channels/missing/edit").status_code == 404


def test_tenth_channel_and_unicode(desk):
    client, factory, _, _ = desk
    login(client, factory, "reibyrei@gmail.com")
    for label in ["One", "Two", "Three", "日本語"]:
        assert submit(client, label).status_code == 303
    catalog = client.get("/api/editorial/content").json()["channels"]
    assert [c["number"] for c in catalog] == list(range(1, 11))
    assert catalog[-1]["id"] == "channel-10"
    assert catalog[-1]["name"] == "日本語"
    # Case-insensitive duplicate cannot create a second existing channel.
    assert submit(client, "INFOMERCIALS").status_code == 409


def test_channel_limit_and_invalid_film_selection(desk):
    client, factory, _, _ = desk
    login(client, factory, "reibyrei@gmail.com")
    with factory() as db, db.begin():
        db.add(EditorialChannel(key="last", label="Last", name_key="last", number=99))
    assert submit(client).status_code == 422
    r = client.post("/admin/content/new", data=fields(client, kind="tv", channel="made-up"))
    assert r.status_code == 422 and "Choose one of the listed channels" in r.text


def test_channel_saves_while_original_is_uploading(desk):
    from app.editorial import UPLOAD_WORK

    client, factory, _, _ = desk
    login(client, factory, "reibyrei@gmail.com")
    assert UPLOAD_WORK.acquire(blocking=False)
    try:
        assert submit(client).status_code == 303
        assert client.post("/admin/content/uploads", json={}).status_code == 503
    finally:
        UPLOAD_WORK.release()
