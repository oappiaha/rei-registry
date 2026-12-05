"""Provider-neutral process entrypoint: `preflight`, `migrate`, `web`, `worker`, `health`.

`web` and `worker` run the fail-closed preflight and then exec the real process (uvicorn or
`scripts.worker run`) in place, so the supervisor's PID and signals reach it directly. Neither
ever migrates; `migrate` is the separate, locked schema step. `health` probes are read-only.
Every line printed is one JSON object; refusals exit 2 with a constant reason code and never
echo a setting value, argument, DSN or exception text.

    python -m scripts.launch preflight web|worker|migrate [-- WORKER-ARGS]
    python -m scripts.launch migrate [--check] [--lock-wait SECONDS]
    python -m scripts.launch web [--host H] [--port P] [--graceful-seconds N]
    python -m scripts.launch worker [WORKER-ARGS]      # default: --queue mail --loop
    python -m scripts.launch health worker --status-file PATH [--max-age S] [--check-pid]
    python -m scripts.launch health web [--url http://127.0.0.1:PORT]
"""

import argparse
import contextlib
import io
import json
import os
import sys

from app.launch import ROOT, Rejected, migrate, preflight, web_readiness, worker_heartbeat
from app.worker import ConfigurationRejected, validate_bounds, validate_selection

DEFAULT_WORKER_ARGS = ["--queue", "mail", "--loop", "--interval", "5", "--max-jobs", "20"]
EXIT = {"healthy": 0, "unhealthy": 1, "unknown": 2}
FAILED_AFTER_START = {"migration_failed", "migration_incomplete"}


def emit(**body):
    print(json.dumps(body, sort_keys=True), flush=True)


class SanitizedParser(argparse.ArgumentParser):
    def error(self, message):
        emit(status="rejected", reason="invalid_arguments")
        raise SystemExit(2)


def build_parser():
    parser = SanitizedParser(prog="python -m scripts.launch", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True, parser_class=SanitizedParser)
    pre = sub.add_parser("preflight", help="Validate a role's configuration and schema; no writes")
    pre.add_argument("role", choices=("web", "worker", "migrate"))
    pre.add_argument("worker_args", nargs=argparse.REMAINDER)
    mig = sub.add_parser("migrate", help="Upgrade the schema to head under an advisory lock")
    mig.add_argument("--check", action="store_true", help="Report pending only; exit 1 if pending")
    mig.add_argument("--lock-wait", type=float, default=60.0, help="Seconds to wait (0-600)")
    web = sub.add_parser("web", help="Preflight, then exec uvicorn")
    web.add_argument("--host", default=os.environ.get("WEB_HOST", "127.0.0.1"))
    web.add_argument("--port", type=int, default=_int_env("PORT", 8000))
    web.add_argument("--graceful-seconds", type=int, default=_int_env("WEB_GRACEFUL_SECONDS", 20))
    worker = sub.add_parser("worker", help="Preflight, then exec scripts.worker run")
    worker.add_argument("worker_args", nargs=argparse.REMAINDER)
    health = sub.add_parser("health", help="Read-only liveness/readiness probe")
    probe = health.add_subparsers(dest="target", required=True, parser_class=SanitizedParser)
    hw = probe.add_parser("worker")
    hw.add_argument("--status-file", default=os.environ.get("WORKER_STATUS_FILE"))
    hw.add_argument("--max-age", type=float, help="Stale limit (default: interval + 60 s)")
    hw.add_argument(
        "--queue", action="append", dest="queues", choices=("mail", "commerce", "marketing")
    )
    hw.add_argument("--check-pid", action="store_true", help="Also require the PID to exist")
    hweb = probe.add_parser("web")
    hweb.add_argument("--url", default=f"http://127.0.0.1:{_int_env('PORT', 8000)}")
    return parser


def _int_env(name, default):
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return -1  # rejected by the range check below, never echoed


def rejected(exc, role=None):
    body = {"status": "rejected", "reason": exc.reason, **getattr(exc, "detail", {})}
    if role:
        body["role"] = role
    emit(**body)
    return 1 if exc.reason in FAILED_AFTER_START else 2


def worker_plan(raw):
    """Normalize worker arguments and return (argv, selection-check) without touching a queue."""
    args = list(raw)
    if args[:1] == ["--"]:
        args = args[1:]
    if not args:
        args = list(DEFAULT_WORKER_ARGS)
    if "--status-file" not in args and os.environ.get("WORKER_STATUS_FILE"):
        args += ["--status-file", os.environ["WORKER_STATUS_FILE"]]
    from scripts.worker import build_parser as worker_parser

    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
        try:
            parsed = worker_parser().parse_args(["run", *args])
        except SystemExit:
            raise Rejected("invalid_worker_arguments") from None
    if parsed.loop and not parsed.status_file:
        raise Rejected("status_file_required")

    def selection(settings):
        validate_selection(
            settings, parsed.queues or ["mail"], live=parsed.live, mock_state=parsed.mock_state
        )
        validate_bounds(parsed.max_jobs, parsed.interval if parsed.loop else None)

    return args, selection


def child_env():
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT), env.get("PYTHONPATH")]))
    return env


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    # Worker arguments pass through verbatim (argparse REMAINDER rejects a leading option).
    split = 1 if argv[:1] == ["worker"] else 2 if argv[:2] == ["preflight", "worker"] else None
    args = build_parser().parse_args(argv if split is None else argv[:split])
    if split is not None:
        args.worker_args = argv[split:]
    if args.command == "health":
        try:
            if args.target == "worker":
                if not args.status_file:
                    raise ConfigurationRejected("status_file_required")
                body = worker_heartbeat(
                    args.status_file,
                    max_age=args.max_age,
                    queues=args.queues,
                    check_pid=args.check_pid,
                )
            else:
                body = web_readiness(args.url)
        except (ConfigurationRejected, Rejected) as exc:
            emit(status="unknown", reason=exc.reason)
            return 2
        emit(probe=args.target, **body)
        return EXIT[body["status"]]
    if args.command == "migrate":
        try:
            body = migrate(check=args.check, lock_wait=args.lock_wait)
        except Rejected as exc:
            return rejected(exc, "migrate")
        if args.check:
            emit(status="pending" if body["pending"] else "current", **body)
            return 1 if body["pending"] else 0
        emit(status="migrated" if body["applied"] else "current", **body)
        return 0
    role = args.role if args.command == "preflight" else args.command
    try:
        if role == "web" and args.command == "web":
            if not 1 <= args.port <= 65535:
                raise Rejected("port_out_of_range")
            if not 1 <= args.graceful_seconds <= 120:
                raise Rejected("graceful_seconds_out_of_range")
            if not args.host or any(c.isspace() for c in args.host):
                raise Rejected("invalid_host")
        selection = None
        worker_argv = None
        if role == "worker":
            worker_argv, selection = worker_plan(args.worker_args)
        elif args.command == "preflight" and args.worker_args:
            raise Rejected("worker_args_without_worker")
        summary, _ = preflight(role, worker_selection=selection)
    except Rejected as exc:
        return rejected(exc, role)
    if args.command == "preflight":
        emit(status="ok", **summary)
        return 0
    if role == "web":
        argv = [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            args.host,
            "--port",
            str(args.port),
            "--timeout-graceful-shutdown",
            str(args.graceful_seconds),
            "--no-server-header",
        ]
    else:
        argv = [sys.executable, "-m", "scripts.worker", "run", *worker_argv]
    emit(status="exec", pid=os.getpid(), **summary)
    os.execve(sys.executable, argv, child_env())


if __name__ == "__main__":
    sys.exit(main())
