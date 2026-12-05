"""Credential-gated transport with a total deadline, including response-body reads."""

import base64
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

from app.marketing_worker import REVISION

REQUEST_DEADLINE = 10.0


class DeadlineClient:
    """One isolated, cancellable process per request, including DNS and body reads.

    No request continues locally after timeout: kill and reap before releasing the caller's
    email lock. The provider may already have accepted a write; durable markers still apply.
    Credentials travel only through private pipes, never command-line arguments or logs.
    """

    def __init__(self, *, deadline=REQUEST_DEADLINE, **options):
        if not math.isfinite(deadline) or deadline <= 0:
            raise ValueError("Request deadline must be positive")
        self.deadline, self.options, self.closed = deadline, options, False

    def request(self, method, url, **kwargs):
        if self.closed:
            raise RuntimeError("Client is closed")
        started = time.monotonic()
        raw = json.dumps(
            {
                "options": self.options,
                "method": method,
                "url": url,
                "kwargs": kwargs,
                "parent_pid": os.getpid(),
                "expires": started + self.deadline,
            }
        ).encode()
        try:
            process = subprocess.Popen(
                [sys.executable, str(Path(__file__).with_name("marketing_http.py"))],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            raise httpx.TransportError("Marketing transport could not start") from None
        try:
            output, _ = process.communicate(
                raw, timeout=max(0, self.deadline - (time.monotonic() - started))
            )
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise httpx.ReadTimeout("Marketing request deadline exceeded") from None
        except BaseException:
            process.kill()
            process.communicate()
            raise
        if process.returncode == 124:
            raise httpx.ReadTimeout("Marketing request deadline exceeded")
        try:
            result = json.loads(output)
            if result.get("error") == "timeout":
                raise httpx.ReadTimeout("Marketing request timed out")
            if process.returncode or result.get("error"):
                raise httpx.TransportError("Marketing transport failed")
            return httpx.Response(
                result["status"],
                headers=result["headers"],
                content=base64.b64decode(result["body"], validate=True),
            )
        except (ValueError, KeyError, TypeError):
            raise httpx.TransportError("Invalid marketing transport response") from None

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def close(self):
        self.closed = True

    def __enter__(self):
        if self.closed:
            raise RuntimeError("Client is closed")
        return self

    def __exit__(self, *args):
        self.close()


def live_client(settings):
    if (
        not settings.marketing_enabled
        or settings.marketing_backend != "klaviyo"
        or not settings.marketing_list_id
        or not settings.marketing_api_key
    ):
        raise ValueError("Live marketing transport is not explicitly configured")
    return DeadlineClient(
        base_url="https://a.klaviyo.com",
        timeout=5,
        follow_redirects=False,
        trust_env=False,
        headers={
            "Authorization": "Klaviyo-API-Key " + settings.marketing_api_key.get_secret_value(),
            "revision": REVISION,
        },
    )
