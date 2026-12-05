# ruff: noqa: F811
import json
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from test_editorial import (
    desk,  # noqa: F401
    fields,
    token,
)
from test_editorial_media import media_desk  # noqa: F401
from test_identity import identity  # noqa: F401

from app.editorial_content import content_for
from app.editorial_media import expire_uploads
from app.identity import now
from app.models import EditorialClip, EditorialEntry, EditorialMedia, Person


def assets(ctx, statuses=("ready", "ready", "ready")):
    _client, factory, root, _, _ = ctx
    out = []
    with factory() as db:
        owner = db.scalar(select(Person).where(Person.email == "reibyrei@gmail.com"))
        for i, status in enumerate(statuses):
            mid = uuid4()
            m = EditorialMedia(
                id=mid,
                owner_id=owner.id,
                fingerprint=uuid4().hex * 2,
                filename=f"answer-{i}.mp4",
                size=10,
                received=10,
                status=status,
                duration=12 + i,
                updated_at=now() - timedelta(days=8),
            )
            db.add(m)
            folder = root / "videos" / mid.hex
            folder.mkdir(parents=True)
            (folder / "film.mp4").write_bytes(b"0123456789")
            out.append({"media_id": str(mid), "label": "", "included": True})
        db.commit()
    return out


def make_tape(ctx, clips, **kw):
    c = ctx[0]
    return c.post(
        "/admin/content/new",
        data=fields(
            c,
            kind="tv",
            slug="season-question",
            title="What season are you in your life?",
            channel="vignettes",
            series="The Garden · Season 1",
            clips=json.dumps(clips),
            **kw,
        ),
        follow_redirects=False,
    )


def entry(ctx):
    with ctx[1]() as db:
        return db.scalar(select(EditorialEntry).where(EditorialEntry.slug == "season-question"))


def test_draft_preview_included_order_publish_and_private_exclusion(media_desk):
    ctx = media_desk
    c = ctx[0]
    clips = assets(ctx)
    clips[1]["included"] = False
    clips[2]["label"] = "Guest name"
    assert make_tape(ctx, [clips[2], clips[1], clips[0]]).status_code == 303
    row = entry(ctx)
    with ctx[1]() as db:
        assert content_for(db)["tapes"] == []
        p = content_for(db, preview=db.get(EditorialEntry, row.id))
        assert len(p["tapes"]) == 1 and len(p["films"]) == 2
        assert p["films"][0]["participant"] == "Guest name"
        assert p["tapes"][0]["duration"] == 26
        assert [f["src"].split("/")[3] for f in p["films"]] == [
            clips[2]["media_id"],
            clips[0]["media_id"],
        ]
    url = f"/admin/content/{row.id}"
    assert c.get(url + "/preview").status_code == 200
    assert c.get("/admin/content/tv-preview").status_code == 200
    assert (
        c.post(
            "/admin/content/uploads/" + clips[1]["media_id"] + "/cancel",
            headers={"x-csrf-token": token(c)},
        ).status_code
        == 409
    )
    payload = fields(
        c,
        version=str(row.version),
        kind="tv",
        slug=row.slug,
        title=row.title,
        channel="vignettes",
        clips=json.dumps([clips[2], clips[1], clips[0]]),
        action="publish",
    )
    assert c.post(url, data=payload, follow_redirects=False).status_code == 303
    with ctx[1]() as db:
        p = content_for(db)
        assert len(p["tapes"]) == 1 and len(p["films"]) == 2
    saved_cookies = dict(c.cookies)
    c.cookies.clear()
    assert c.get("/admin/content/tv-preview").status_code == 401
    assert c.get("/media/editorial-video/" + clips[1]["media_id"] + "/film.mp4").status_code == 404
    assert (
        c.get(
            "/media/editorial-video/" + clips[2]["media_id"] + "/film.mp4",
            headers={"Range": "bytes=0-3"},
        ).status_code
        == 206
    )
    c.cookies.update(saved_cookies)
    payload.update(csrf=token(c), version="2", action="unpublish")
    assert c.post(url, data=payload, follow_redirects=False).status_code == 303
    c.cookies.clear()
    assert c.get("/media/editorial-video/" + clips[2]["media_id"] + "/film.mp4").status_code == 404


@pytest.mark.parametrize(
    "bad",
    ["duplicate", "missing", "invalid", "bool", "label", "world", "mixed", "excluded", "preparing"],
)
def test_invalid_tape_cannot_publish(media_desk, bad):
    ctx = media_desk
    clips = assets(ctx, ("queued" if bad == "preparing" else "ready",))
    kw = {"action": "publish"}
    if bad == "duplicate":
        clips *= 2
    elif bad == "missing":
        clips[0]["media_id"] = str(uuid4())
    elif bad == "invalid":
        clips[0]["media_id"] = "bad"
    elif bad == "bool":
        clips[0]["included"] = "true"
    elif bad == "label":
        clips[0]["label"] = "x" * 81
    elif bad == "excluded":
        clips[0]["included"] = False
    elif bad == "mixed":
        kw["media_id"] = clips[0]["media_id"]
    if bad == "world":
        r = ctx[0].post(
            "/admin/content/new",
            data=fields(ctx[0], clips=json.dumps(clips), action="publish"),
            follow_redirects=False,
        )
    else:
        r = make_tape(ctx, clips, **kw)
    assert r.status_code == 422
    with ctx[1]() as db:
        assert db.scalar(select(EditorialEntry)) is None


def test_draft_failed_clips_retained_and_stale_write_rejected(media_desk):
    ctx = media_desk
    c = ctx[0]
    clips = assets(ctx, ("failed", "ready"))
    assert make_tape(ctx, clips).status_code == 303
    row = entry(ctx)
    from test_editorial_media import settings

    assert expire_uploads(None, settings(ctx)) == 0
    payload = fields(
        c,
        kind="tv",
        slug=row.slug,
        title=row.title,
        channel="vignettes",
        version="1",
        clips=json.dumps(clips[::-1]),
    )
    assert (
        c.post(f"/admin/content/{row.id}", data=payload, follow_redirects=False).status_code == 303
    )
    assert (
        c.post(f"/admin/content/{row.id}", data=payload, follow_redirects=False).status_code == 409
    )
    with ctx[1]() as db:
        got = db.get(EditorialEntry, row.id)
        assert [str(x.media_id) for x in got.clips] == [x["media_id"] for x in clips[::-1]]
    assert (
        c.post(
            f"/admin/content/{row.id}", data={**payload, "csrf": "bad"}, follow_redirects=False
        ).status_code
        == 403
    )


def test_same_series_preview_filters_other_series_and_empty_tape(media_desk):
    ctx = media_desk
    clips = assets(ctx)
    assert make_tape(ctx, [clips[0]]).status_code == 303
    a = entry(ctx)
    with ctx[1]() as db:
        for slug, series, media in [
            ("spirit-question", "The Garden · Season 1", clips[1]),
            ("private-other", "Other series", clips[2]),
            ("self-question", "The Garden · Season 1", None),
        ]:
            r = EditorialEntry(
                id=uuid4(),
                kind="tv",
                slug=slug,
                title=slug,
                channel="vignettes",
                details={"series": series},
                status="draft",
                updated_by="test",
                gallery_files=[],
                version=1,
            )
            if media:
                r.clips = [
                    EditorialClip(media_id=media["media_id"], position=0, included=True, label="")
                ]
            db.add(r)
        db.commit()
        p = content_for(db, preview=db.get(EditorialEntry, a.id))
        assert {x["id"] for x in p["tapes"]} == {"season-question", "spirit-question"}
        assert content_for(db)["tapes"] == []


def test_empty_clips_field_preserves_single_film_and_migration_guard(media_desk, monkeypatch):
    ctx = media_desk
    clips = assets(ctx, ("ready",))
    c = ctx[0]
    r = c.post(
        "/admin/content/new",
        data=fields(
            c,
            kind="tv",
            channel="vignettes",
            media_id=clips[0]["media_id"],
            clips="",
            action="publish",
        ),
        follow_redirects=False,
    )
    assert r.status_code == 303
    with ctx[1]() as db:
        p = content_for(db)
        assert len(p["tapes"]) == 1 and len(p["tapes"][0]["filmIds"]) == 1
        assert content_for(db, series="Other")["tapes"] == []
    assert make_tape(ctx, clips).status_code == 303
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "m0018", "alembic/versions/0018_editorial_clips.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.op, "get_bind", lambda: ctx[3])
    with pytest.raises(RuntimeError, match="Cannot discard tape answers"):
        module.downgrade()
