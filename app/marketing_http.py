"""Private one-request subprocess. Input/output are pipes; never log request secrets."""

import base64
import json
import os
import sys
import threading
import time

import httpx

MAX_RESPONSE_BYTES = 1024 * 1024


def check_parent(parent_pid, expires):
    if os.getppid() != parent_pid or time.monotonic() >= expires:
        os._exit(124)


def supervise(parent_pid, expires):
    """Also close sockets if the queue worker itself crashes or is killed."""
    while True:
        check_parent(parent_pid, expires)
        time.sleep(0.05)


def main():
    try:
        args = json.load(sys.stdin)
        check_parent(args["parent_pid"], args["expires"])
        args["options"].setdefault("headers", {})["Accept-Encoding"] = "identity"
        threading.Thread(
            target=supervise, args=(args["parent_pid"], args["expires"]), daemon=True
        ).start()
        check_parent(args["parent_pid"], args["expires"])
        with (
            httpx.Client(**args["options"]) as client,
            client.stream(args["method"], args["url"], **args["kwargs"]) as response,
        ):
            if response.headers.get("content-encoding", "identity") != "identity":
                raise ValueError("unexpected_encoding")
            body = bytearray()
            for chunk in response.iter_raw():
                body.extend(chunk)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise ValueError("response_limit")
            result = {
                "status": response.status_code,
                "headers": {
                    k: v
                    for k, v in response.headers.items()
                    if k.lower() not in {"content-encoding", "content-length"}
                },
                "body": base64.b64encode(body).decode(),
            }
    except httpx.TimeoutException:
        result = {"error": "timeout"}
    except Exception:  # noqa: BLE001 — sanitize every subprocess failure at this boundary
        # URLs, headers, request bodies and exception messages must not reach the log.
        result = {"error": "transport"}
    json.dump(result, sys.stdout)


if __name__ == "__main__":
    main()
