"""Supervised queue worker: bounded `run --once`, polling `run --loop`, read-only `report`.

Transport policy is enforced before any queue is touched. `--live` is the only path to external
Resend/Klaviyo traffic and must match the configured backends; local verification uses the
local mail directory and an explicit marketing mock state file. Nothing prints payloads,
addresses, exception text or connection details.
"""

import argparse
import json
import os
import signal
import sys
from contextlib import nullcontext

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings
from app.db import make_engine
from app.worker import (
    QUEUES,
    ConfigurationRejected,
    Worker,
    acquire_status_lock,
    marketing_adapter,
    report,
    validate_bounds,
    validate_selection,
)


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m scripts.worker", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="Process the selected queues once or in a bounded loop")
    run.add_argument(
        "--queue",
        action="append",
        dest="queues",
        choices=QUEUES,
        help="Repeatable lane selection; default is mail only",
    )
    mode = run.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="One bounded cycle, exit 1 on failure")
    mode.add_argument("--loop", action="store_true", help="Poll until SIGINT/SIGTERM")
    run.add_argument("--interval", type=float, default=5.0, help="Idle seconds between cycles")
    run.add_argument("--max-jobs", type=int, default=20, help="Jobs per queue per cycle (1-100)")
    run.add_argument("--status-file", help="Private JSON heartbeat written atomically (0600)")
    run.add_argument("--mock-state", help="Explicit synthetic marketing provider state file")
    run.add_argument("--live", action="store_true", help="Allow configured external transports")
    rep = sub.add_parser("report", help="Read-only queue counts; no payloads or provider calls")
    rep.add_argument(
        "--queue", action="append", dest="queues", choices=QUEUES, help="Default: all lanes"
    )
    return parser


def emit(**body):
    print(json.dumps(body), flush=True)


def rejected(reason):
    emit(status="rejected", reason=reason)
    return 2


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        settings = Settings()
    except ValidationError:
        return rejected("invalid_settings")
    if args.command == "report":
        engine = make_engine(settings)
        try:
            emit(
                status="ok",
                payment_mode=settings.shopify_payment_mode,
                **report(engine, tuple(args.queues or QUEUES)),
            )
            return 0
        except SQLAlchemyError:
            return rejected("database_unavailable")
        finally:
            engine.dispose()
    try:
        selected = validate_selection(
            settings, args.queues or ["mail"], live=args.live, mock_state=args.mock_state
        )
        validate_bounds(args.max_jobs, args.interval if args.loop else None)
    except ConfigurationRejected as exc:
        return rejected(exc.reason)
    engine = make_engine(settings)
    lock_fd, client, worker = None, nullcontext(), None
    try:
        # Preflight everything that can fail before a single queue row is read or written.
        try:
            if args.status_file:
                lock_fd = acquire_status_lock(args.status_file)
            if "marketing" in selected:
                client = marketing_adapter(settings, live=args.live, mock_state=args.mock_state)
            worker = Worker(
                engine,
                settings,
                selected,
                max_jobs=args.max_jobs,
                interval=args.interval if args.loop else None,
                marketing_client=None if isinstance(client, nullcontext) else client,
                status_path=args.status_file,
            )
            worker.write_status(strict=True)
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except (ConfigurationRejected, SQLAlchemyError) as exc:
            reason = (
                exc.reason if isinstance(exc, ConfigurationRejected) else "database_unavailable"
            )
            if worker is not None:
                worker.finish(
                    "failed", reason
                )  # best effort: a written status never stays "starting"
            return rejected(reason)
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, lambda *_: worker.request_stop("signal"))
        emit(
            status="started",
            mode="loop" if args.loop else "once",
            queues=list(selected),
            max_jobs=args.max_jobs,
            interval=args.interval if args.loop else None,
            live=args.live,
            payment_mode=settings.shopify_payment_mode,
            pid=worker.status()["pid"],
        )
        reported = {"status_failures": 0}

        def heartbeat_health():
            if worker.status_failures > reported["status_failures"]:
                reported["status_failures"] = worker.status_failures
                emit(status="status_write_failed", error=worker.status_error)

        with client:
            if args.once:
                cycle = worker.run_once()
                heartbeat_health()
                emit(status=worker.state, stop_reason=worker.stop_reason, cycle=cycle)
                return 0 if cycle["ok"] and not cycle["interrupted"] else 1

            def on_cycle(cycle):
                heartbeat_health()
                if not cycle["ok"] or any(lane["processed"] for lane in cycle["lanes"].values()):
                    emit(status="cycle", cycle=cycle)

            worker.run_loop(on_cycle)
            heartbeat_health()
            emit(
                status=worker.state,
                stop_reason=worker.stop_reason,
                cycles=worker.cycles,
                totals=worker.totals,
                status_failures=worker.status_failures,
            )
            return 0
    finally:
        engine.dispose()
        if lock_fd is not None:
            os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())
