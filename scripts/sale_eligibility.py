"""Atomic unit exclusion/reversal. Dry-run by default; DB access is authorization."""

import argparse
import json
from pathlib import Path

from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.sale_eligibility import EligibilityError, change_eligibility


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--action", choices=["exclude", "restore"], default="exclude")
    parser.add_argument("--operator", required=True)
    parser.add_argument("--reference", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    engine = make_engine(Settings())
    try:
        manifest = json.loads(args.manifest.read_text())
        with Session(engine) as db, db.begin():
            result = change_eligibility(
                db,
                manifest,
                action=args.action,
                operator=args.operator,
                reference=args.reference,
                apply=args.apply,
            )
        print(json.dumps(result, sort_keys=True))
    except (EligibilityError, ValueError, OSError) as exc:
        print(json.dumps({"status": "rejected", "reason": str(exc)}))
        raise SystemExit(1) from None
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
