"""Run an explicit bounded batch. Schedule this command periodically in production."""

import argparse

from app.config import Settings
from app.db import make_engine
from app.mailer import dispatch_one


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()
    settings = Settings()
    engine = make_engine(settings)
    processed = 0
    try:
        for _ in range(max(0, min(args.limit, 100))):
            if not dispatch_one(engine, settings):
                break
            processed += 1
        print(f"Processed {processed} mail jobs ({settings.mail_backend}).")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
