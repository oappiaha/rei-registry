"""Local operator report/purge. No email, provider calls or claim mutations."""

import argparse
import json
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.models import ShopifyReceipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["report", "purge-expired", "process"])
    args = parser.parse_args()
    settings = Settings()
    engine = make_engine(settings)
    if args.action == "process":
        from app.checkout import process_next

        if not settings.shopify_checkout_enabled:
            parser.error("Processing requires enabled checkout")
        for _ in range(100):
            with Session(engine) as db, db.begin():
                result = process_next(db, settings)
            if result is None:
                break
            print(json.dumps(result))
        engine.dispose()
        return
    with Session(engine) as db, db.begin():
        if args.action == "purge-expired":
            result = db.execute(
                update(ShopifyReceipt)
                .where(
                    ShopifyReceipt.expires_at <= datetime.now(UTC),
                    ShopifyReceipt.payload.is_not(None),
                )
                .values(payload=None, status="expired", reason="retention_expired")
            )
            print(json.dumps({"purged": result.rowcount}))
        else:
            rows = db.scalars(select(ShopifyReceipt).order_by(ShopifyReceipt.created_at).limit(100))
            for row in rows:
                print(
                    json.dumps(
                        {
                            "id": str(row.id),
                            "shop": row.shop,
                            "order_id": row.order_id,
                            "delivery_id": row.delivery_id,
                            "status": row.status,
                            "reason": row.reason,
                            "received_at": row.created_at.isoformat(),
                        }
                    )
                )
    engine.dispose()


if __name__ == "__main__":
    main()
