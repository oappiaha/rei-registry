"""Dry-run by default. Test audience is the two explicitly authorized owner mailboxes."""

import argparse
import json

from app.config import Settings
from app.db import make_engine
from app.invitation_reminders import run


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--event", required=True)
    p.add_argument("--day-hour", type=int, default=10)
    p.add_argument("--audience", choices=["test", "all"], default="test")
    p.add_argument("--send", action="store_true")
    p.add_argument("--live", action="store_true")
    p.add_argument("--limit", type=int, default=20)
    a = p.parse_args()
    settings = Settings()
    if a.send and settings.mail_backend == "resend" and not a.live:
        p.error("Resend requires --live as well as --send")
    engine = make_engine(settings)
    try:
        result = run(
            engine,
            settings,
            a.event,
            day_hour=a.day_hour,
            audience=a.audience,
            apply=a.send,
            limit=a.limit,
        )
        print(
            json.dumps(
                {"mode": "send" if a.send else "dry_run", "audience": a.audience, "counts": result}
            )
        )
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
