from sqlalchemy import select
from test_identity import confirm, last_token, request_invite

from app.edition_sizes import EDITION_SIZES
from app.models import Colorway

pytest_plugins = ["test_identity"]


def test_confirmed_edition_size_before_units_imported(identity, monkeypatch):
    client, conn, settings, _, factory = identity
    monkeypatch.setattr("app.main.Session", factory)
    with factory() as db, db.begin():
        color = db.scalar(select(Colorway))
        color.slug = "rei-venom-bellypack"
    assert request_invite(client).status_code == 200
    assert confirm(client, last_token(conn, settings)).status_code == 303
    response = client.get("/v/rei-venom-bellypack")
    assert response.status_code == 200
    assert "<dt>in the world</dt><dd>5 born</dd>" in response.text
    assert "<dt>website</dt>" not in response.text
    assert "Prices will be higher" not in response.text
    assert len(EDITION_SIZES) == 28 and sum(EDITION_SIZES.values()) == 171
    client.cookies.clear()
    assert "<dt>in the world</dt>" not in client.get("/v/rei-venom-bellypack").text
