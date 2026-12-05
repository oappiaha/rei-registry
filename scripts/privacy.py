"""Trusted operator privacy erasure; database access is the authorization boundary.

  erase --email E --operator NAME --reference CASE [--dry-run]
  report

One transaction per erase. Output is JSON with row counts and codes only: never the address,
names, tokens or the subject hash. Exit 0 erased/replayed/dry run, 2 refused (nothing changed
but the refusal record; a refused reference may be retried), 1 rejected input or conflict.
`--dry-run` performs the same locks and checks and rolls everything back, ledger included.
Provisional deployment policy, not a legal determination: see docs/PRIVACY-ERASURE.md.
"""

import argparse
import json

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.privacy import ErasureRejected, erase, report


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m scripts.privacy", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser("erase", help="Erase or anonymize one subject by email")
    command.add_argument("--email", required=True, help="Subject address; never printed")
    command.add_argument("--operator", required=True, help="Audit label (1-100 chars)")
    command.add_argument(
        "--reference",
        required=True,
        help="Case id (1-200 chars, no personal data); identical retry replays",
    )
    command.add_argument("--dry-run", action="store_true", help="Check and count, then roll back")
    sub.add_parser("report", help="Read-only aggregate counts")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    settings = Settings()
    engine = make_engine(settings)
    try:
        with Session(engine) as db:
            if args.command == "report":
                with db.begin():
                    result = {"status": "ok", **report(db)}
            else:
                transaction = db.begin()
                try:
                    result = erase(db, settings, args.email, args.operator, args.reference)
                except BaseException:
                    transaction.rollback()
                    raise
                if args.dry_run:
                    transaction.rollback()
                    result["dry_run"] = True
                    result.pop("ledger_id", None)
                else:
                    transaction.commit()
        print(json.dumps(result, sort_keys=True))
        if result.get("status") == "refused":
            raise SystemExit(2)
    except ErasureRejected as exc:
        print(json.dumps({"status": "rejected", "reason": exc.reason}))
        raise SystemExit(1) from None
    except IntegrityError:
        print(json.dumps({"status": "rejected", "reason": "conflict"}))
        raise SystemExit(1) from None
    except SQLAlchemyError:
        # Never print connection details, parameters or the address.
        print(json.dumps({"status": "rejected", "reason": "database_unavailable"}))
        raise SystemExit(1) from None
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
