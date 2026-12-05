import json
import re
from pathlib import Path

import pytest
from sqlalchemy import select
from test_admin import login
from test_editorial import (
    desk,  # noqa: F401
    fields,
    image_bytes,
)
from test_identity import identity  # noqa: F401

from app.editorial_content import metadata
from app.identity import now
from app.models import EditorialEntry, MailJob, Ownership, Vessel
from scripts.import_journal import import_packet, load_packet


def boot(response):
    return json.loads(re.search(r'id="world-data">(.*?)</script>', response.text, re.DOTALL)[1])


def test_journal_is_public_archive_not_chip_fallback(desk):  # noqa: F811
    client, _, _, _ = desk
    response = client.get("/journal")
    assert response.status_code == 200
    assert "<title>rei · journal</title>" in response.text
    assert "data-journal" in response.text
    assert '/journal"' in response.text
    assert 'href="/world" aria-current="page"' in response.text
    assert boot(response)["content"]["stories"] == []
    assert "data-journal" not in client.get("/world").text
    assert "rei-tv.js" in client.get("/tv").text
    assert client.get("/admin/content").status_code == 401


def test_journal_shows_only_published_stories_and_preserves_old_links(desk):  # noqa: F811
    client, factory, _, conn = desk
    before = {t.__tablename__: conn.execute(select(t)).all() for t in [MailJob, Ownership, Vessel]}
    with factory() as db, db.begin():
        for slug, status, role in [
            ("published-story", "published", "story"),
            ("private-story", "draft", "story"),
            ("current-season", "published", "season"),
        ]:
            db.add(
                EditorialEntry(
                    kind="world",
                    slug=slug,
                    title=slug,
                    status=status,
                    body="A real story body.",
                    details={"world_role": role},
                    updated_by="journal-test@example.invalid",
                    published_at=now() if status == "published" else None,
                )
            )
    response = client.get("/journal?channel=nonexistent")
    assert response.status_code == 200
    assert [s["id"] for s in boot(response)["content"]["stories"]] == ["published-story"]
    assert "private-story" not in response.text
    assert client.get("/world/published-story").status_code == 200
    assert client.get("/world/private-story").status_code == 404
    with factory() as db, db.begin():
        entry = db.scalar(select(EditorialEntry).where(EditorialEntry.slug == "published-story"))
        entry.status = "draft"
    assert boot(client.get("/journal"))["content"]["stories"] == []
    assert client.get("/world/published-story").status_code == 404
    for t in [MailJob, Ownership, Vessel]:
        assert conn.execute(select(t)).all() == before[t.__tablename__]


def test_journal_only_story_has_real_detail_but_does_not_fill_world(desk):  # noqa: F811
    client, factory, _, _ = desk
    with factory() as db, db.begin():
        db.add(
            EditorialEntry(
                kind="world",
                slug="director-diary",
                title="Director Diary",
                status="published",
                body="Why NOT?",
                season="",
                video_url="https://youtu.be/1YZNPR6RvUg",
                details={"journal_only": True},
                updated_by="test",
                published_at=now(),
            )
        )
    assert boot(client.get("/world"))["content"]["stories"] == []
    assert client.get("/api/editorial/content").json()["stories"] == []
    story = boot(client.get("/journal"))["content"]["stories"][0]
    assert story["url"] == "/journal/director-diary"
    assert story["embedUrl"] == "https://www.youtube-nocookie.com/embed/1YZNPR6RvUg?rel=0"
    assert story["videoProvider"] == "youtube"
    assert story["videoAspect"] == "16/9"
    detail = client.get(story["url"])
    assert detail.status_code == 200
    assert "youtube-nocookie.com/embed/1YZNPR6RvUg" in detail.text
    assert "storefront-header.css" in detail.text
    assert 'href="/journal"' in detail.text
    assert "<script>alert" not in detail.text
    assert (
        client.get("/world/director-diary", follow_redirects=False).headers["location"]
        == story["url"]
    )
    with factory() as db, db.begin():
        db.scalar(select(EditorialEntry)).status = "draft"
    assert client.get(story["url"]).status_code == 404
    assert not boot(client.get("/journal"))["content"]["stories"]


def test_admin_can_create_journal_only_and_move_it_to_world(desk):  # noqa: F811
    client, factory, _, _ = desk
    login(client, factory, "reibyrei@gmail.com")
    values = fields(
        client, journal_only="1", video_url="https://youtu.be/1YZNPR6RvUg", action="publish"
    )
    response = client.post(
        "/admin/content/new",
        data=values,
        files={"cover": ("photo.png", image_bytes(), "image/png")},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with factory() as db:
        row = db.scalar(select(EditorialEntry))
        row_id, version = row.id, row.version
    assert boot(client.get("/world"))["content"]["stories"] == []
    assert len(boot(client.get("/journal"))["content"]["stories"]) == 1
    edit = client.get(f"/admin/content/{row_id}/edit")
    assert 'name="journal_only" value="1" checked' in edit.text
    values.update(
        csrf=re.search(r'name="csrf" value="([^"]+)"', edit.text)[1],
        version=str(version),
        journal_only="0",
    )
    assert (
        client.post(f"/admin/content/{row_id}", data=values, follow_redirects=False).status_code
        == 303
    )
    assert len(boot(client.get("/world"))["content"]["stories"]) == 1
    assert metadata({"journal_only": "invalid"})[1]["journal_only"]


def test_reviewed_import_dry_run_and_replay_preserve_editorial_work(desk):  # noqa: F811
    _, factory, media, _ = desk
    packet = load_packet(Path(__file__).parents[1] / "content/journal/director-diaries.json")
    with factory() as db, db.begin():
        assert import_packet(db, media, packet)[0]["action"] == "create"
        assert db.scalar(select(EditorialEntry)) is None
        assert not media.exists()
        import_packet(db, media, packet, apply=True, publish=True)
    with factory() as db, db.begin():
        row = db.scalar(select(EditorialEntry))
        assert row.status == "published" and row.details["journal_only"]
        assert (media / row.cover_file).is_file()
        row.title = "Owner edited this"
    with factory() as db, db.begin():
        assert (
            import_packet(db, media, packet, apply=True, publish=True)[0]["action"] == "preserved"
        )
        row = db.scalar(select(EditorialEntry))
        assert row.title == "Owner edited this"
        row.details = {"source_id": "another-source"}
    with factory() as db, pytest.raises(ValueError, match="already belongs"):
        import_packet(db, media, packet, apply=True)


@pytest.mark.parametrize(
    "url,expected,aspect",
    [
        (
            "https://www.youtube.com/shorts/1YZNPR6RvUg",
            "youtube-nocookie.com/embed/1YZNPR6RvUg",
            "9/16",
        ),
        ("https://vimeo.com/12345678", "player.vimeo.com/video/12345678", "16/9"),
        ("https://evil.example/embed", "", "16/9"),
    ],
)
def test_journal_player_uses_provider_allowlist(desk, url, expected, aspect):  # noqa: F811
    client, factory, _, _ = desk
    with factory() as db, db.begin():
        db.add(
            EditorialEntry(
                kind="world",
                slug="player-test",
                title="Player test",
                status="published",
                video_url=url,
                details={"journal_only": True},
                updated_by="test",
                published_at=now(),
            )
        )
    story = boot(client.get("/journal"))["content"]["stories"][0]
    assert expected in story["embedUrl"] if expected else story["embedUrl"] == ""
    assert story["videoAspect"] == aspect
    assert not boot(client.get("/world"))["content"]["stories"]


def test_video_cover_does_not_consume_first_gallery_photo(desk):  # noqa: F811
    client, factory, _, _ = desk
    with factory() as db, db.begin():
        db.add(
            EditorialEntry(
                kind="world",
                slug="video-with-still",
                title="Video and photo",
                status="published",
                video_url="https://youtu.be/1YZNPR6RvUg",
                cover_file="a" * 32 + ".webp",
                gallery_files=["b" * 32 + ".webp"],
                details={"journal_only": True},
                updated_by="test",
                published_at=now(),
            )
        )
    story = boot(client.get("/journal"))["content"]["stories"][0]
    assert story["videoPoster"] == "/media/editorial/" + "a" * 32 + ".webp"
    assert story["photos"][0]["src"] == "/media/editorial/" + "b" * 32 + ".webp"
