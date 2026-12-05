import copy
import io
import re

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select
from test_admin import login
from test_identity import identity  # noqa: F401

from app.editorial import blank_entry, video_source
from app.main import create_app
from app.models import EditorialEntry, MailJob, Ownership, Vessel


@pytest.fixture
def desk(identity, monkeypatch, tmp_path):  # noqa: F811
    _, conn, settings, _, factory = identity
    monkeypatch.setattr("app.editorial.Session", factory)
    config = settings.model_copy(update={"content_media_dir": str(tmp_path / "media")})
    app = create_app(config)
    with TestClient(app) as client:
        yield client, factory, tmp_path / "media", conn


def image_bytes():
    b = io.BytesIO()
    Image.new("RGB", (100, 80), "black").save(b, format="PNG")
    return b.getvalue()


def token(client, url="/admin/content/new"):
    r = client.get(url)
    assert r.status_code == 200, r.text
    return re.search(r'name="csrf" value="([^"]+)"', r.text)[1]


def fields(client, **overrides):
    return {
        "csrf": token(client),
        "version": "0",
        "kind": "world",
        "title": "The night",
        "slug": "the-night",
        "summary": "A night in the Garden.",
        "body": "A story.\n\nAnother paragraph.",
        "season": "Season 1",
        "channel": "",
        "video_url": "",
        "cover_alt": "A photo",
        "sort_order": "0",
        "action": "save",
        **overrides,
    }


def current(factory):
    with factory() as db:
        row = db.scalar(select(EditorialEntry))
        return {
            k: getattr(row, k)
            for k in ["id", "version", "status", "cover_file", "gallery_files", "title"]
        }


def edit_fields(client, row, **overrides):
    return fields(client, version=str(row["version"]), **overrides)


@pytest.mark.parametrize(
    "url,provider,fragment",
    [
        (
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&feature=share",
            "youtube",
            "/embed/dQw4w9WgXcQ",
        ),
        ("https://youtu.be/dQw4w9WgXcQ", "youtube", "/embed/dQw4w9WgXcQ"),
        ("https://youtube.com/shorts/dQw4w9WgXcQ", "youtube", "/embed/dQw4w9WgXcQ"),
        ("https://vimeo.com/123456789/abc123def0", "vimeo", "?h=abc123def0&dnt=1"),
        ("https://player.vimeo.com/video/123456789?h=abc123def0", "vimeo", "?h=abc123def0&dnt=1"),
    ],
)
def test_video_normalization(url, provider, fragment):
    actual, src = video_source(url)
    assert actual == provider and fragment in src


@pytest.mark.parametrize(
    "url",
    [
        "http://youtube.com/watch?v=dQw4w9WgXcQ",
        "javascript:alert(1)",
        "https://youtube.com.evil.test/watch?v=dQw4w9WgXcQ",
        "https://evil.test/123",
        "https://youtube.com@evil.test/watch?v=dQw4w9WgXcQ",
        "https://youtube.com:443/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/wrong",
        "https://vimeo.com/",
        "https://vimeo.com/123/bad%22token",
        "https://127.0.0.1/secret",
        "https://vimeo.com/abc",
        "https://vimeo.com/123/abc123/more",
    ],
)
def test_video_rejects_untrusted_hosts_and_malformed_urls(url):
    with pytest.raises(ValueError):
        video_source(url)


@pytest.mark.parametrize(
    "email,proven,code",
    [
        ("reibyrei@gmail.com", True, 200),
        ("ooappiahagyeman@gmail.com", True, 200),
        ("nanakyeibaffour@gmail.com", True, 200),
        ("guest@example.com", True, 403),
        ("reibyrei+admin@gmail.com", True, 403),
        ("reibyrei@gmail.com", False, 403),
    ],
)
def test_editor_permissions(desk, email, proven, code):
    client, factory, _, _ = desk
    assert client.get("/admin/content").status_code == 401
    assert client.post("/admin/content/new", data={}).status_code == 401
    login(client, factory, email, proven=proven)
    assert client.get("/admin/content").status_code == code
    assert client.get("/admin/content/new").status_code == code
    if code != 200:
        assert client.post("/admin/content/new", data={}).status_code == code


def test_full_publish_preview_unpublish_lifecycle(desk):
    client, factory, media, conn = desk
    original = {
        table.__tablename__: conn.execute(select(table)).all()
        for table in [MailJob, Ownership, Vessel]
    }
    login(client, factory, "reibyrei@gmail.com")
    data = fields(client)
    response = client.post(
        "/admin/content/new",
        data=data,
        files=[
            ("cover", ("x.png", image_bytes(), "image/png")),
            ("gallery", ("g.png", image_bytes(), "image/png")),
        ],
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    row = current(factory)
    assert row["status"] == "draft" and row["version"] == 1
    assert len(list(media.glob("*.webp"))) == 2
    with Image.open(media / row["cover_file"]) as im:
        assert im.format == "WEBP" and not im.info.get("exif")
    assert client.get(f"/admin/content/{row['id']}/preview").status_code == 200
    assert client.get("/world/the-night").status_code == 404
    assert client.get("/media/editorial/" + row["cover_file"]).status_code == 200
    cookies = [copy.copy(c) for c in client.cookies.jar]
    client.cookies.clear()
    assert client.get("/world/the-night").status_code == 404
    assert client.get("/media/editorial/" + row["cover_file"]).status_code == 404
    assert client.get(f"/admin/content/{row['id']}/preview").status_code == 401
    for cookie in cookies:
        client.cookies.jar.set_cookie(cookie)
    response = client.post(
        f"/admin/content/{row['id']}",
        data=edit_fields(client, row, action="publish"),
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    row = current(factory)
    assert row["version"] == 2 and row["status"] == "published"
    cookies = [copy.copy(c) for c in client.cookies.jar]
    client.cookies.clear()
    page = client.get("/world/the-night")
    assert page.status_code == 200 and "Another paragraph." in page.text
    assert "the-night" in client.get("/world").text
    assert client.get("/media/editorial/" + row["cover_file"]).status_code == 200
    for cookie in cookies:
        client.cookies.jar.set_cookie(cookie)
    assert (
        client.post(
            f"/admin/content/{row['id']}",
            data=edit_fields(client, row, action="unpublish"),
            follow_redirects=False,
        ).status_code
        == 303
    )
    client.cookies.clear()
    assert client.get("/world/the-night").status_code == 404
    assert client.get("/media/editorial/" + row["cover_file"]).status_code == 404
    assert {
        table.__tablename__: conn.execute(select(table)).all()
        for table in [MailJob, Ownership, Vessel]
    } == original


def test_invalid_publication_csrf_origin_and_no_files_written(desk):
    client, factory, media, _ = desk
    login(client, factory, "reibyrei@gmail.com")
    data = fields(client, action="publish", kind="tv")
    assert client.post("/admin/content/new", data={**data, "csrf": "wrong"}).status_code == 403
    assert (
        client.post(
            "/admin/content/new", data=data, headers={"Origin": "https://evil.test"}
        ).status_code
        == 403
    )
    r = client.post("/admin/content/new", data=data)
    assert r.status_code == 422 and "cover photo" in r.text and "YouTube" in r.text
    assert not list(media.glob("*"))
    with factory() as db:
        assert db.scalar(select(EditorialEntry)) is None


def test_fake_image_rejected_and_text_escaped(desk):
    client, factory, media, _ = desk
    login(client, factory, "reibyrei@gmail.com")
    data = fields(client, title='<script>alert("x")</script>')
    r = client.post(
        "/admin/content/new",
        data=data,
        files={"cover": ("fake.png", b"<script>bad</script>", "image/png")},
    )
    assert r.status_code == 422 and "&lt;script&gt;" in r.text
    assert '<script>alert("x")</script>' not in r.text
    assert not list(media.glob("*"))


def test_stale_edit_and_slug_change_refused(desk):
    client, factory, _, _ = desk
    login(client, factory, "reibyrei@gmail.com")
    data = fields(client)
    assert client.post("/admin/content/new", data=data, follow_redirects=False).status_code == 303
    row = current(factory)
    path = f"/admin/content/{row['id']}"
    fresh = edit_fields(client, row, title="Changed")
    assert client.post(path, data=fresh, follow_redirects=False).status_code == 303
    r = client.post(path, data={**fresh, "title": "Stale"})
    assert r.status_code == 409 and "another tab" in r.text
    assert current(factory)["title"] == "Changed"
    assert (
        client.post(
            path, data=edit_fields(client, current(factory), slug="changed-link")
        ).status_code
        == 422
    )


def test_duplicate_draft_and_gallery_replacement(desk):
    client, factory, media, _ = desk
    login(client, factory, "reibyrei@gmail.com")
    data = fields(client)
    assert (
        client.post(
            "/admin/content/new",
            data=data,
            files={"gallery": ("g.png", image_bytes(), "image/png")},
            follow_redirects=False,
        ).status_code
        == 303
    )
    row = current(factory)
    first = list(row["gallery_files"])
    assert client.post("/admin/content/new", data=data).status_code == 409
    path = f"/admin/content/{row['id']}"
    assert (
        client.post(path, data=edit_fields(client, row), follow_redirects=False).status_code == 303
    )
    assert current(factory)["gallery_files"] == first
    assert (
        client.post(
            path,
            data=edit_fields(client, current(factory), replace_gallery="yes"),
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert current(factory)["gallery_files"] == []
    # Keep obsolete files for recoverability, but no public or private orphan route.
    assert len(list(media.glob("*.webp"))) == 1
    assert client.get("/media/editorial/" + first[0]).status_code == 404


def test_tv_channel_and_redirects(desk):
    client, factory, _, _ = desk
    login(client, factory, "reibyrei@gmail.com")
    data = fields(
        client,
        kind="tv",
        channel="vignettes",
        video_url="https://youtu.be/dQw4w9WgXcQ",
        action="publish",
    )
    r = client.post(
        "/admin/content/new",
        data=data,
        files={"cover": ("x.png", image_bytes(), "image/png")},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    client.cookies.clear()
    r = client.get("/tv/the-night")
    assert r.status_code == 200 and "youtube-nocookie.com/embed/" in r.text
    # Legacy external embeds retain their detail links; only prepared originals join the synchronized broadcast.
    assert "the-night" not in client.get("/tv?channel=vignettes").text
    assert client.get("/api/editorial/content").json()["films"] == []
    assert "the-night" not in client.get("/tv?channel=surveillance").text
    assert client.get("/tv?channel=bad").status_code == 404
    assert client.get("/rei-tv", follow_redirects=False).headers["location"] == "/tv"
    assert (
        client.get("/rei-tv/the-night", follow_redirects=False).headers["location"]
        == "/tv/the-night"
    )
    assert client.get("/media/editorial/invalid.webp").status_code == 404


def test_blank_form_contract():
    assert blank_entry()["status"] == "draft"


def test_upload_limits_release_slot_and_reject_invalid_photos(desk, monkeypatch):
    from app.editorial import REQUEST_LIMIT, UPLOAD_WORK

    client, factory, media, _ = desk
    # Unauthorized bodies are refused before allowing the large-upload path.
    assert client.post("/admin/content/new", content=b"x" * (REQUEST_LIMIT + 1)).status_code == 401
    login(client, factory, "reibyrei@gmail.com")
    assert client.post("/admin/content/new", content=b"x" * (REQUEST_LIMIT + 1)).status_code == 413
    assert UPLOAD_WORK.acquire(blocking=False)
    try:
        assert client.post("/admin/content/new", data={}).status_code == 503
    finally:
        UPLOAD_WORK.release()
    data = fields(client)
    r = client.post(
        "/admin/content/new",
        data=data,
        files={"cover": ("x.png", b"x" * (8 * 1024 * 1024 + 1), "image/png")},
    )
    assert r.status_code == 422 and "8 MB" in r.text
    r = client.post(
        "/admin/content/new",
        data=data,
        files=[("gallery", (str(i) + ".png", image_bytes(), "image/png")) for i in range(9)],
    )
    assert r.status_code == 422 and "eight photos" in r.text
    assert not media.exists() or not list(media.iterdir())
    assert client.post("/admin/content/new", data=data, follow_redirects=False).status_code == 303


@pytest.mark.parametrize("path", ["/journal/not-published", "/tv/not-published", "/world/not-published"])
def test_unknown_public_entry_has_html_recovery(desk, path):
    client, _, _, conn = desk
    before = {table: conn.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar()
              for table in ("people", "mail_jobs", "editorial_entries")}
    response = client.get(path)
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")
    assert "Page not found." in response.text
    assert 'href="/world"' in response.text
    assert 'href="https://reibyrei.com/collections/all"' in response.text
    assert response.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert {table: conn.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar()
            for table in before} == before
