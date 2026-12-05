"""Trusted local operator command; database access is the authorization boundary.

Single assignment (unchanged):  python -m scripts.packing SLOT CHIP --operator O --reference R
Batch of one order:             python -m scripts.packing batch --operator O --reference R \\
                                    --pair SLOT CHIP [--pair SLOT CHIP ...]
A batch is atomic: every pair is packed in one transaction or none is, and the buyer receives
one assignment email listing only the units this batch packed. Exit 1 when nothing was packed
because of a hold or a refusal; retries of an already packed pair exit 0 without mail."""

import argparse
import json
import sys
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.packing import pack, pack_batch


def build_parser(batch):
    parser = argparse.ArgumentParser(description=__doc__)
    if batch:
        parser.add_argument("batch", choices=["batch"])
        parser.add_argument(
            "--pair",
            action="append",
            nargs=2,
            metavar=("SLOT", "CHIP"),
            required=True,
            help="Repeatable slot/chip pair; all slots must belong to one order",
        )
    else:
        parser.add_argument("slot", type=UUID)
        parser.add_argument("chip")
    parser.add_argument("--operator", required=True)
    parser.add_argument("--reference", required=True)
    return parser


def main():
    batch = len(sys.argv) > 1 and sys.argv[1] == "batch"
    args = build_parser(batch).parse_args()
    if batch:
        try:
            pairs = [(UUID(slot), chip) for slot, chip in args.pair]
        except ValueError:
            print(json.dumps({"status": "rejected", "reason": "Each slot must be a UUID"}))
            raise SystemExit(2) from None
    settings = Settings()
    engine = make_engine(settings)
    try:
        with Session(engine) as db, db.begin():
            if batch:
                result = pack_batch(db, settings, pairs, args.operator, args.reference)
            else:
                result = pack(db, settings, args.slot, args.chip, args.operator, args.reference)
        print(json.dumps(result))
        if result["status"] == "held":
            raise SystemExit(1)
    except HTTPException as exc:
        print(json.dumps({"status": "held", "reason": exc.detail}))
        raise SystemExit(1) from None
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
