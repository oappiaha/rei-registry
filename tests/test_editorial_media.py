import hashlib
import io
import json
import os
import shutil
import subprocess
from uuid import uuid4

import pytest
from PIL import Image
from sqlalchemy import select
from test_admin import login
from test_editorial import desk, fields, token  # noqa: F401
from test_identity import identity  # noqa: F401

from app.editorial_content import content_for
from app.editorial_media import directory, process_one
from app.models import EditorialEntry, MailJob, Ownership


@pytest.fixture
def media_desk(desk, monkeypatch):  # noqa: F811
    client, factory, media, conn = desk
    monkeypatch.setattr("app.editorial_media.Session", factory)
    login(client, factory, "reibyrei@gmail.com")
    headers = {"x-csrf-token": token(client)}
    return client, factory, media, conn, headers


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    ffmpeg = os.environ.get("CONTENT_FFMPEG") or shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is required for the real media integration check")
    path = tmp_path_factory.mktemp("video") / "source.mov"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=1080x1920:rate=12",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100",
            "-t",
            "3",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-threads",
            "1",
            str(path),
        ],
        check=True,
    )
    return path.read_bytes()


def start(ctx, raw, **changes):
    client, _, _, _, headers = ctx
    data = {
        "filename": "film.mov",
        "size": len(raw),
        "fingerprint": hashlib.sha256(raw).hexdigest(),
        **changes,
    }
    return client.post("/admin/content/uploads", json=data, headers=headers)


def send(ctx, mid, raw, offset=0):
    return ctx[0].post(
        f"/admin/content/uploads/{mid}/chunk",
        content=raw,
        headers={**ctx[4], "upload-offset": str(offset)},
    )


def act(ctx, mid, command):
    return ctx[0].post(f"/admin/content/uploads/{mid}/{command}", headers=ctx[4])


def settings(ctx):
    from app.config import Settings

    return Settings(
        content_media_dir=str(ctx[2]),
        content_ffmpeg=os.environ.get("CONTENT_FFMPEG") or shutil.which("ffmpeg") or "ffmpeg",
        content_ffprobe=os.environ.get("CONTENT_FFPROBE") or shutil.which("ffprobe") or "ffprobe",
    )


def prepare(ctx, raw):
    result = start(ctx, raw)
    assert result.status_code == 201, result.text
    mid = result.json()["id"]
    assert send(ctx, mid, raw).status_code == 200
    assert act(ctx, mid, "complete").json()["status"] == "queued"
    assert process_one(None, settings(ctx)) == "ready"
    return ctx[0].get(f"/admin/content/uploads/{mid}").json()


def test_original_resume_replay_and_offset_rejection(media_desk, clip):
    c = media_desk
    r = start(c, clip)
    mid = r.json()["id"]
    assert r.status_code == 201
    assert send(c, mid, clip[:1000]).json()["bytesReceived"] == 1000
    assert send(c, mid, clip[:1000]).json()["bytesReceived"] == 1000
    assert send(c, mid, b"x" * 1000).status_code == 409
    assert send(c, mid, clip[1000:], 999).status_code == 409
    assert act(c, mid, "complete").status_code == 409
    resumed = start(c, clip)
    assert resumed.status_code == 200 and resumed.json()["bytesReceived"] == 1000
    # Simulated write/DB-checkpoint crash: uncommitted file tail must be discarded.
    with (directory(settings(c), mid) / "original").open("ab") as f:
        f.write(b"crash-tail")
    assert send(c, mid, clip[1000:], 1000).json()["bytesReceived"] == len(clip)
    assert (directory(settings(c), mid) / "original").read_bytes() == clip
    assert act(c, mid, "complete").json()["status"] == "queued"
    assert act(c, mid, "complete").json()["status"] == "queued"


def test_real_transcode_private_range_publish_and_unpublish(media_desk, clip):
    c = media_desk
    client, factory, _, conn, _ = c
    untouched = {m.__tablename__: conn.execute(select(m)).all() for m in [MailJob, Ownership]}
    asset = prepare(c, clip)
    assert 2.9 < asset["duration"] < 3.2 and asset["poster"]
    import json

    output = directory(settings(c), asset["id"]) / "film.mp4"
    metadata = json.loads(
        subprocess.check_output(
            [
                settings(c).content_ffprobe,
                "-v",
                "error",
                "-show_streams",
                "-of",
                "json",
                str(output),
            ]
        )
    )
    picture = next(s for s in metadata["streams"] if s["codec_type"] == "video")
    audio = next(s for s in metadata["streams"] if s["codec_type"] == "audio")
    assert picture["codec_name"] == "h264" and picture["pix_fmt"] == "yuv420p"
    assert picture["width"] < picture["height"] <= 720
    assert audio["codec_name"] == "aac" and audio["channels"] == 2
    raw = output.read_bytes()
    assert raw.index(b"moov") < raw.index(b"mdat")  # playable before the download finishes

    assert client.get(asset["src"], headers={"Range": "bytes=0-99"}).status_code == 206
    assert len(client.get(asset["src"], headers={"Range": "bytes=0-99"}).content) == 100
    assert client.get(asset["src"].replace("film.mp4", "original")).status_code == 404
    cookies = dict(client.cookies)
    client.cookies.clear()
    assert client.get(asset["src"]).status_code == 404
    assert client.get("/api/editorial/content").json()["films"] == []
    client.cookies.update(cookies)
    post = fields(
        client,
        kind="tv",
        title="Native film",
        slug="native-film",
        channel="vignettes",
        media_id=asset["id"],
        action="publish",
    )
    response = client.post("/admin/content/new", data=post, follow_redirects=False)
    assert response.status_code == 303, response.text
    with factory() as db:
        entry = db.scalar(select(EditorialEntry))
        eid = str(entry.id)
        version = entry.version
    client.cookies.clear()
    content = client.get("/api/editorial/content").json()
    assert len(content["films"]) == 1 and content["films"][0]["duration"] == asset["duration"]
    assert client.get(asset["src"], headers={"Range": "bytes=-50"}).status_code == 206
    assert client.get(asset["src"], headers={"Range": "bytes=999999999-"}).status_code == 416
    client.cookies.update(cookies)
    options = client.get("/admin/content/new?kind=world").text
    assert '<option value="native-film">Native film</option>' in options
    assert act(c, asset["id"], "cancel").status_code == 409
    post.update(csrf=token(client), version=version, action="unpublish")
    assert (
        client.post("/admin/content/" + eid, data=post, follow_redirects=False).status_code == 303
    )
    client.cookies.clear()
    assert client.get(asset["src"]).status_code == 404
    assert client.get("/api/editorial/content").json()["films"] == []
    assert all(
        conn.execute(select(m)).all() == untouched[m.__tablename__] for m in [MailJob, Ownership]
    )


def test_fail_retry_and_unpublishable_file(media_desk):
    c = media_desk
    raw = b"not-a-video"
    mid = start(c, raw).json()["id"]
    send(c, mid, raw)
    act(c, mid, "complete")
    assert process_one(None, settings(c)) == "failed"
    failed = c[0].get(f"/admin/content/uploads/{mid}").json()
    assert failed["status"] == "failed" and failed["error"] and not failed["src"]
    assert "/" not in failed["error"]
    assert act(c, mid, "retry").json()["status"] == "queued"
    result = c[0].post(
        "/admin/content/new",
        data=fields(c[0], kind="tv", channel="vignettes", media_id=mid, action="publish"),
    )
    assert result.status_code == 422 and "finish preparing" in result.text


def test_auth_csrf_size_traversal_and_cancel(media_desk):
    c = media_desk
    client = c[0]
    assert client.post("/admin/content/uploads", json={}).status_code == 403
    assert (
        client.post(
            "/admin/content/uploads", json={}, headers={**c[4], "Origin": "https://evil.test"}
        ).status_code
        == 403
    )
    for edits in [
        {"size": 0},
        {"size": 2**30 + 1},
        {"filename": "../../secret.mov"},
        {"filename": "a.svg"},
        {"size": True},
        {"fingerprint": "foo"},
    ]:
        assert start(c, b"123", **edits).status_code == 422
    mid = start(c, b"123").json()["id"]
    send(c, mid, b"123")
    assert act(c, mid, "cancel").json()["status"] == "cancelled"
    assert not directory(settings(c), mid).exists()
    assert act(c, mid, "complete").status_code == 409
    assert start(c, b"123").json()["bytesReceived"] == 0
    assert send(c, mid, b"1234").status_code == 409
    cookies = dict(client.cookies)
    client.cookies.clear()
    for route in ["/admin/content/uploads", f"/admin/content/uploads/{mid}/chunk"]:
        assert client.post(route, content=b"a").status_code == 401
    assert client.get(f"/admin/content/uploads/{mid}").status_code == 401
    client.cookies.update(cookies)
    assert client.get("/media/editorial-video/" + str(uuid4()) + "/film.mp4").status_code == 404


def test_season_metadata_and_duplicate_publication(media_desk):
    c = media_desk
    client, factory = c[:2]
    photo = io.BytesIO()
    Image.new("RGB", (100, 100), "white").save(photo, format="PNG")
    post = fields(
        client,
        title="The White Room",
        slug="white-room",
        world_role="season",
        action="publish",
        doorway_channel="vignettes",
        teletext_100="Welcome",
        gallery_meta=json.dumps(
            [{"caption": "Studio", "alt": "A studio", "aspect": "1/1", "showQuote": True}]
        ),
    )
    result = client.post(
        "/admin/content/new",
        data=post,
        files=[
            ("cover", ("cover.png", photo.getvalue(), "image/png")),
            ("gallery", ("photo.png", photo.getvalue(), "image/png")),
        ],
        follow_redirects=False,
    )
    assert result.status_code == 303, result.text
    with factory() as db:
        data = content_for(db)
    assert data["season"]["title"] == "The White Room"
    assert data["season"]["campaign"][0]["caption"] == "Studio"
    assert data["teletext"]["pages"]["100"] == "Welcome"
    post.update(slug="another-room", csrf=token(client))
    result = client.post(
        "/admin/content/new", data=post, files={"cover": ("c.png", photo.getvalue(), "image/png")}
    )
    assert result.status_code == 409 and "Unpublish the current season" in result.text
    post.update(slug="draft-room", action="save", story_date="2026-02-31", csrf=token(client))
    assert client.post("/admin/content/new", data=post).status_code == 422
