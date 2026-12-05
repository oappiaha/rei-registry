"""Real loopback sockets: activity must not extend a marketing request indefinitely."""

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from app.klaviyo import DeadlineClient


@pytest.fixture
def provider():
    received = []
    disconnected = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            received.append(self.path)
            try:
                if self.path == "/headers":
                    # Never finish headers, but stay inside the per-read timeout.
                    for byte in b"HTTP/1.1 200 OK\r\nX-Slow: abcdefghijklmnopqrstuvwxyz":
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(0.05)
                elif self.path == "/body":
                    self.send_response(200)
                    self.send_header("Content-Length", "1000")
                    self.end_headers()
                    for _ in range(1000):
                        self.wfile.write(b"x")
                        self.wfile.flush()
                        time.sleep(0.05)
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
            except (BrokenPipeError, ConnectionResetError):
                disconnected.set()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", received, disconnected
    server.shutdown()
    server.server_close()
    thread.join(2)


@pytest.mark.parametrize("path", ["/headers", "/body"])
def test_deadline_cancels_dripping_socket_and_next_request_works(provider, path):
    origin, received, disconnected = provider
    with DeadlineClient(base_url=origin, deadline=0.8, timeout=2, trust_env=False) as client:
        start = time.monotonic()
        with pytest.raises(httpx.ReadTimeout, match="deadline"):
            client.get(path)
        elapsed = time.monotonic() - start
        assert 0.7 <= elapsed < 2.0
        assert disconnected.wait(1), "deadline must close the active socket"
        assert client.get("/healthy").text == "ok"
    assert received == [path, "/healthy"]


def test_closed_client_cannot_send(provider):
    origin, received, _ = provider
    client = DeadlineClient(base_url=origin)
    client.close()
    with pytest.raises(RuntimeError, match="closed"):
        client.get("/healthy")
    assert received == []


# Reuse the isolated PostgreSQL fixture: actual HTTP transport, real dispatch, SQL readback.
pytest_plugins = ["tests.test_marketing"]


def test_accepted_subscription_deadline_is_read_back_not_sent_twice(marketing):
    import json

    from sqlalchemy import select, update

    from app.marketing import now
    from app.marketing_worker import dispatch_one
    from app.models import MarketingJob
    from tests.test_marketing import prove, signup

    m = marketing
    m[2].marketing_subscribe_enabled = True
    prove(m, signup(m, checked=True))
    # Process the profile first; leave subscription due for the real socket client.
    while m[1].scalar(
        select(MarketingJob.id).where(
            MarketingJob.operation == "profile", MarketingJob.status == "pending"
        )
    ):
        dispatch_one(m[3], m[2], m[5])
    writes = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def answer(self, body):
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path.startswith("/api/profiles?"):
                self.answer(
                    {
                        "data": [
                            {
                                "id": "p-socket",
                                "attributes": {
                                    "email": "marketing@example.com",
                                    "subscriptions": {
                                        "email": {
                                            "marketing": {
                                                "consent": "SUBSCRIBED"
                                                if writes
                                                else "NEVER_SUBSCRIBED",
                                                "suppression": [],
                                                "list_suppressions": [],
                                            }
                                        }
                                    },
                                },
                            }
                        ]
                    }
                )
            else:
                self.answer({"data": [{"id": "synthetic-future-rooms"}]})

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            writes.append(self.path)  # accepted, even though caller will not receive the response
            self.send_response(202)
            self.send_header("Content-Length", "100")
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(0.05)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with DeadlineClient(
            base_url=f"http://127.0.0.1:{server.server_port}",
            # Allow cold subprocess startup; the accepted response still drips for 5s.
            deadline=2,
            timeout=2,
            trust_env=False,
        ) as client:
            result = dispatch_one(m[3], m[2], client)
            assert result["status"] == "uncertain"
            assert result["error"] == "enrollment_uncertain"
            m[1].execute(update(MarketingJob).values(next_attempt_at=now()))
            assert dispatch_one(m[3], m[2], client)["status"] == "done"
        assert writes == ["/api/profile-subscription-bulk-create-jobs"]
        assert (
            m[1].scalar(select(MarketingJob.status).where(MarketingJob.operation == "subscribe"))
            == "done"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_deadline_reaps_child_even_when_request_never_returns(monkeypatch):
    import subprocess
    import sys

    original = subprocess.Popen
    children = []

    def stalled(*args, **kwargs):
        child = original([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr("app.klaviyo.subprocess.Popen", stalled)
    started = time.monotonic()
    with DeadlineClient(deadline=0.2) as client, pytest.raises(httpx.ReadTimeout, match="deadline"):
        client.get("http://unused.invalid")
    assert time.monotonic() - started < 1.2
    assert len(children) == 1 and children[0].poll() is not None


@pytest.mark.parametrize("deadline", [0, -1, float("inf"), float("nan")])
def test_invalid_deadline_rejected(deadline):
    with pytest.raises(ValueError):
        DeadlineClient(deadline=deadline)


def test_default_ten_second_deadline_on_real_dripping_response(provider):
    origin, _, disconnected = provider
    with DeadlineClient(base_url=origin, timeout=5, trust_env=False) as client:
        start = time.monotonic()
        with pytest.raises(httpx.ReadTimeout, match="deadline"):
            client.get("/body")
        elapsed = time.monotonic() - start
        assert 9.5 <= elapsed < 12
        assert disconnected.wait(1)
        print(f"default deadline: {elapsed:.3f}s; socket disconnected")


def test_request_socket_closes_when_parent_worker_is_killed(provider):
    import subprocess
    import sys

    origin, received, disconnected = provider
    code = (
        "import sys; from app.klaviyo import DeadlineClient; "
        "DeadlineClient(base_url=sys.argv[1], deadline=30, timeout=5, trust_env=False).get('/body')"
    )
    parent = subprocess.Popen([sys.executable, "-c", code, origin])
    try:
        until = time.monotonic() + 4
        while not received and time.monotonic() < until:
            time.sleep(0.05)
        assert received == ["/body"]
        parent.kill()
        parent.wait(2)
        assert disconnected.wait(2), "orphan helper must close its socket after parent death"
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.wait(2)
