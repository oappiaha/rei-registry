"""Run independently from web requests: python -m scripts.editorial_media_worker [--once]."""

import argparse
import signal
import time

from app.config import Settings
from app.db import make_engine
from app.editorial_media import expire_uploads, process_one


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    engine = make_engine(settings)
    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    next_cleanup = 0.0
    while running:
        if time.monotonic() >= next_cleanup:
            expire_uploads(engine, settings)
            next_cleanup = time.monotonic() + 3600
        result = process_one(engine, settings)
        if args.once or result not in {"idle", "busy"}:
            print(result, flush=True)
        if args.once:
            break
        if result in {"idle", "busy", "failed"}:
            time.sleep(2)
    engine.dispose()


if __name__ == "__main__":
    main()
