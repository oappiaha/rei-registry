"""Owner-only mail previews. Fixed recipients, four stable IDs, private durable receipt file.

Preview buttons open the public invitation; they cannot confirm or change an RSVP.
Actual one-use reminder confirmation is tested against an isolated local database.
"""

import argparse
import fcntl
import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from app.config import Settings
from app.invitation_reminders import TEST_EMAILS
from app.mailer import compose, deliver, render_html


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    if args.send and settings.mail_backend == "resend" and not args.live:
        parser.error("Resend requires --live")
    args.state.parent.mkdir(parents=True, exist_ok=True)
    lock = args.state.with_suffix(".lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    state = json.loads(args.state.read_text()) if args.state.exists() else {}

    def save():
        temp = args.state.with_suffix(".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, args.state)

    results = []
    for email in sorted(TEST_EMAILS):
        for stage in ("24h", "event_day"):
            key = str(uuid5(NAMESPACE_URL, f"rei-reminder-preview-20261107-v1:{email}:{stage}"))
            record = state.get(key)
            if record and record.get("provider_id"):
                results.append(
                    {"stage": stage, "status": "already_sent", "provider_id": record["provider_id"]}
                )
                continue
            if record and datetime.now(UTC) - datetime.fromisoformat(
                record["first_attempt"]
            ) >= timedelta(hours=23):
                results.append({"stage": stage, "status": "expired_no_retry"})
                continue
            if not args.send:
                results.append({"stage": stage, "status": "preview_ready"})
                continue
            subject, intro = compose(
                "reminder_" + stage, {"event": "The Garden", "when": "Nov 13 · 6–10 PM EST"}
            )
            subject = "[TEST] " + subject
            intro = (
                "Preview only — "
                + ("24-hour reminder." if stage == "24h" else "Event-day reminder.")
                + "\n"
                + intro
            )
            link = settings.base_url + "/invite"
            footer = "Test preview only. This email does not change your RSVP or subscription."
            payload = {
                "from": settings.email_from,
                "to": [email],
                "subject": subject,
                "text": intro + "\n\n" + link + "\n\n" + footer,
                "html": render_html(
                    subject, intro, link, settings.base_url, cta="Accept invitation", footer=footer
                ),
            }
            if not record:
                state[key] = {"first_attempt": datetime.now(UTC).isoformat(), "provider_id": None}
                save()
            time.sleep(1)  # Respect provider pacing; stable IDs still guard retries.
            provider_id = deliver(settings, key, payload)
            state[key]["provider_id"] = provider_id
            save()
            results.append({"stage": stage, "status": "accepted", "provider_id": provider_id})
    print(json.dumps({"recipients": len(TEST_EMAILS), "results": results}))


if __name__ == "__main__":
    main()
