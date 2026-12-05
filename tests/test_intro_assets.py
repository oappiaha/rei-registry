"""Deployment asset versioning must not change comparisons with stored catalog URLs."""

import json
import re

from jinja2 import FileSystemLoader
from sqlalchemy import update
from test_identity import confirm, last_token, request_invite

from app.models import Colorway, Style

pytest_plugins = ["test_identity"]


def test_versioned_template_preserves_small_intro_images(identity, monkeypatch):
    client, conn, settings, _, _ = identity
    conn.execute(update(Style).values(name="Passport"))
    conn.execute(update(Colorway).values(photo_path="/static/aw26/image-26.png"))
    source = FileSystemLoader.get_source

    def versioned(self, environment, template):
        text, filename, uptodate = source(self, environment, template)
        return text.replace("/static/", "/assets/test-release/"), filename, uptodate

    monkeypatch.setattr(FileSystemLoader, "get_source", versioned)
    request_invite(client)
    assert confirm(client, last_token(conn, settings)).status_code == 303
    page = client.get("/garden/sample-night-01")
    assert page.status_code == 200
    data = json.loads(re.search(r'id="garden-intro-data">(.*?)</script>', page.text, re.DOTALL)[1])
    assert data["groups"][0]["images"] == ["/assets/test-release/aw26/intro/image-26.webp"]
