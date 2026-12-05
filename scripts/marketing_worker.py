"""Bounded worker: local mocks by default; live requires configuration and --live."""

import argparse
import json

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.klaviyo import live_client
from app.marketing import now
from app.marketing_mock import mock_client
from app.marketing_worker import dispatch_one, purge_expired
from app.models import MarketingJob


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mock-state")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--purge-expired", action="store_true")
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()
    settings = Settings()
    if args.report or args.purge_expired:
        engine = make_engine(settings)
        try:
            with Session(engine) as db, db.begin():
                if args.purge_expired:
                    result = purge_expired(db, now())
                    print(json.dumps({"purged": result.rowcount}))
                if args.report:
                    rows = db.execute(
                        select(
                            MarketingJob.operation,
                            MarketingJob.status,
                            MarketingJob.error_code,
                            func.count(),
                        ).group_by(
                            MarketingJob.operation, MarketingJob.status, MarketingJob.error_code
                        )
                    )
                    for operation, status, code, count in rows:
                        print(
                            json.dumps(
                                {
                                    "operation": operation,
                                    "status": status,
                                    "error": code,
                                    "count": count,
                                }
                            )
                        )
        finally:
            engine.dispose()
        return
    if args.live:
        if args.mock_state or settings.marketing_backend != "klaviyo":
            parser.error("--live requires explicit Klaviyo configuration and no mock state")
        client = live_client(settings)
    else:
        if (
            not args.mock_state
            or settings.app_env == "production"
            or settings.marketing_backend != "local"
        ):
            parser.error(
                "Local verification requires --mock-state and non-production local backend"
            )
        client = mock_client(args.mock_state)
    engine = make_engine(settings)
    try:
        with client:
            for _ in range(max(0, min(args.limit, 100))):
                result = dispatch_one(engine, settings, client)
                if result is None:
                    break
                print(json.dumps(result))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
