"""Read-only operational monitor: one sanitized JSON line, exit 0 healthy / 1 attention / 2 unknown.

Evaluates the existing worker report (mail + commerce unless lanes are named; marketing only
when named) against non-negative finite thresholds, and optionally a worker heartbeat file. It
never dispatches, retries, decrypts, locks, writes, calls a provider or sends anything: an exit
code is the only "alert" it produces. Argparse usage errors exit 2 as well.
"""

import argparse
import json
import sys

from pydantic import ValidationError

from app.config import Settings
from app.db import make_engine
from app.monitoring import (
    DEFAULT_MAX_ATTENTION,
    DEFAULT_MAX_DUE_AGE_SECONDS,
    DEFAULT_MAX_DUE_COUNT,
    EXIT,
    run_monitor,
    select_queues,
    unknown,
    validate_thresholds,
)
from app.worker import QUEUES, ConfigurationRejected, now


class SanitizedParser(argparse.ArgumentParser):
    """Usage errors become the same one-line JSON as every other exit 2; the offending argument
    is never echoed (an operator may paste a path or a value they did not mean to publish)."""

    def error(self, message):
        emit(unknown("invalid_arguments", [], now()))
        raise SystemExit(2)


def build_parser():
    parser = SanitizedParser(prog="python -m scripts.monitor", description=__doc__)
    parser.add_argument(
        "--queue",
        action="append",
        dest="queues",
        choices=QUEUES,
        help="Repeatable lane selection; default is mail and commerce (marketing only if named)",
    )
    parser.add_argument(
        "--max-due-age",
        type=float,
        metavar="SECONDS",
        help=f"Flag a lane whose oldest due job has waited longer (default {DEFAULT_MAX_DUE_AGE_SECONDS})",
    )
    parser.add_argument(
        "--max-due-count",
        type=int,
        metavar="N",
        help=f"Flag a lane with more jobs due now (default {DEFAULT_MAX_DUE_COUNT})",
    )
    parser.add_argument(
        "--max-attention",
        type=int,
        metavar="N",
        help="Flag a lane whose failed+review+uncertain+blocked+stale-lease total is higher "
        f"(default {DEFAULT_MAX_ATTENTION})",
    )
    parser.add_argument(
        "--status-file",
        metavar="PATH",
        help="Worker heartbeat to judge read-only; omitted means heartbeat is not checked",
    )
    parser.add_argument(
        "--max-heartbeat-age",
        type=float,
        metavar="SECONDS",
        help="Stale limit for the heartbeat (default: the file's interval + 60 s)",
    )
    return parser


def emit(body):
    print(json.dumps(body, sort_keys=True), flush=True)
    return EXIT[body["status"]]


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        selected = select_queues(args.queues)
        if args.max_heartbeat_age is not None and args.status_file is None:
            raise ConfigurationRejected("heartbeat_limit_without_status_file")
        thresholds = validate_thresholds(
            max_due_age_seconds=args.max_due_age,
            max_due_count=args.max_due_count,
            max_attention=args.max_attention,
            max_heartbeat_age_seconds=args.max_heartbeat_age,
        )
    except ConfigurationRejected as exc:
        return emit(unknown(exc.reason, args.queues or [], now()))
    try:
        settings = Settings()
    except ValidationError:
        return emit(unknown("invalid_settings", selected, now()))
    engine = make_engine(settings)
    try:
        return emit(run_monitor(engine, selected, thresholds, status_path=args.status_file))
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
