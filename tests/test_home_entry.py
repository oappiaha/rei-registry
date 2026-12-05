from test_identity import confirm, identity, last_token, request_invite  # noqa: F401


def test_home_requires_confirmed_session(identity):  # noqa: F811
    client, conn, settings, _, _ = identity
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/garden"
    assert client.get("/").url.path == "/invite"
    client.cookies.set("rei_session_v1", "invalid-session")
    assert client.get("/").url.path == "/invite"
    client.cookies.clear()
    request_invite(client)
    assert client.get("/").url.path == "/invite"
    confirm(client, last_token(conn, settings))
    assert client.get("/").url.path == "/garden/sample-night-01"
    assert client.get("/").status_code == 200
