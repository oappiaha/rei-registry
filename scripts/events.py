"""Trusted local event operations; database access is the authorization boundary.

Operator and reference are audit labels, never authentication. Identical retries of one
reference replay the stored result; reusing a reference for a different command fails.
"""

import argparse
import json

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.events import OperationRejected, list_events, operate, show_event


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m scripts.events", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="Read-only summary of every night; aggregate counts only")
    show = sub.add_parser("show", help="Read-only detail and recent operations for one night")
    show.add_argument("slug")

    def write(name, help_text):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("slug")
        command.add_argument("--operator", required=True, help="Audit label (1-100 chars)")
        command.add_argument(
            "--reference",
            required=True,
            help="Globally unique operation reference (1-200 chars); identical retry replays",
        )
        return command

    create = write("create", "Announce a future night with RSVP intake off")
    create.add_argument("--name", required=True)
    create.add_argument("--city", required=True)
    create.add_argument(
        "--starts-at",
        required=True,
        help="ISO 8601 with explicit offset, e.g. 2026-11-20T19:00:00-05:00",
    )
    create.add_argument("--timezone", required=True, help="IANA zone, e.g. America/New_York")
    details = write("set-details", "Update supplied timing/details; omit fields to preserve them")
    for field in ("name", "city", "starts-at", "timezone"):
        details.add_argument("--" + field, default=argparse.SUPPRESS)
    for command in (create, details):
        end = command.add_mutually_exclusive_group()
        end.add_argument("--ends-at", default=argparse.SUPPRESS)
        end.add_argument(
            "--clear-end",
            dest="ends_at",
            action="store_const",
            const=None,
            default=argparse.SUPPRESS,
        )
        command.add_argument("--private-venue", default=argparse.SUPPRESS)
        command.add_argument("--private-location", default=argparse.SUPPRESS)
        command.add_argument(
            "--venue-announced", choices=["true", "false"], default=argparse.SUPPRESS
        )
    catalog = write("set-catalog", "Replace the night's whole colorway list atomically")
    catalog.add_argument(
        "--colorways", nargs="*", required=True, metavar="SLUG", help="Entire unique slug list"
    )
    rsvps = write("set-rsvps", "Turn RSVP intake on or off for an announced future night")
    rsvps.add_argument("--enabled", required=True, choices=["true", "false"])
    state = write("set-state", "Advance announced -> open -> closed; same state is a no-op")
    state.add_argument("state", choices=["open", "closed"])
    return parser


def request(args):
    if args.command in {"create", "set-details"}:
        values = {
            k: v for k, v in vars(args).items() if k not in {"command", "operator", "reference"}
        }
        if "venue_announced" in values:
            values["venue_announced"] = values["venue_announced"] == "true"
        return args.command.replace("-", "_"), values
    if args.command == "set-catalog":
        return "set_catalog", {"slug": args.slug, "colorways": list(args.colorways)}
    if args.command == "set-rsvps":
        return "set_rsvps", {"slug": args.slug, "enabled": args.enabled == "true"}
    return "set_state", {"slug": args.slug, "state": args.state}


def main(argv=None):
    args = build_parser().parse_args(argv)
    settings = Settings()
    engine = make_engine(settings)
    try:
        with Session(engine) as db, db.begin():
            if args.command == "list":
                result = {"status": "ok", "events": list_events(db)}
            elif args.command == "show":
                result = {"status": "ok", **show_event(db, args.slug)}
            else:
                action, params = request(args)
                result = operate(db, action, args.reference, args.operator, params)
        print(json.dumps(result))
    except OperationRejected as exc:
        print(json.dumps({"status": "rejected", "reason": exc.reason}))
        raise SystemExit(1) from None
    except IntegrityError:
        print(json.dumps({"status": "rejected", "reason": "conflict"}))
        raise SystemExit(1) from None
    except SQLAlchemyError:
        # Never print connection details or parameters.
        print(json.dumps({"status": "rejected", "reason": "database_unavailable"}))
        raise SystemExit(1) from None
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
