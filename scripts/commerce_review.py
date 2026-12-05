"""Read-only Shopify reconciliation and append-only staff disposition references."""

import argparse
import json
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.inventory import commerce_readiness
from app.models import CommerceNote, Purchase, ShopifyReceipt
from app.ownership import reconcile, reconcile_late_receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    check = sub.add_parser("reconcile")
    check.add_argument("purchase", type=UUID)
    late = sub.add_parser("reconcile-late")
    late.add_argument("receipt", type=UUID)
    sub.add_parser("report")
    sub.add_parser(
        "readiness",
        help="Read-only event catalog, physical inventory and sale-state blockers",
    )
    note = sub.add_parser("note")
    note.add_argument("receipt", type=UUID)
    note.add_argument("--operator", required=True)
    note.add_argument("--reference", required=True, help="Internal case ID only; no personal data")
    note.add_argument(
        "--disposition",
        required=True,
        choices=["investigating", "refund_confirmed", "buyer_contacted", "escalated"],
    )
    args = parser.parse_args()
    settings = Settings()
    engine = make_engine(settings)
    with Session(engine) as db, db.begin():
        if args.action == "reconcile":
            purchase = db.scalar(
                select(Purchase).where(Purchase.id == args.purchase).with_for_update()
            )
            if not purchase:
                parser.error("Unknown purchase")
            print(
                json.dumps(
                    {"purchase": str(purchase.id), "result": reconcile(db, settings, purchase)}
                )
            )
        elif args.action == "reconcile-late":
            receipt = db.scalar(
                select(ShopifyReceipt).where(ShopifyReceipt.id == args.receipt).with_for_update()
            )
            if not receipt:
                parser.error("Unknown receipt")
            print(
                json.dumps(
                    {
                        "receipt": str(receipt.id),
                        "result": reconcile_late_receipt(db, settings, receipt),
                    }
                )
            )
        elif args.action == "note":
            if not db.get(ShopifyReceipt, args.receipt):
                parser.error("Unknown receipt")
            if not 1 <= len(args.operator) <= 100 or not 1 <= len(args.reference) <= 200:
                parser.error("Invalid operator/reference")
            db.add(
                CommerceNote(
                    receipt_id=args.receipt,
                    operator=args.operator,
                    reference=args.reference,
                    action=args.disposition,
                )
            )
            print(json.dumps({"status": "noted", "ownership_changed": False}))
        elif args.action == "report":
            for receipt in db.scalars(
                select(ShopifyReceipt)
                .where(ShopifyReceipt.status == "review")
                .order_by(ShopifyReceipt.created_at)
                .limit(100)
            ):
                print(
                    json.dumps(
                        {
                            "receipt": str(receipt.id),
                            "order": receipt.order_id,
                            "reason": receipt.reason,
                        }
                    )
                )
            for purchase in db.scalars(
                select(Purchase).where(Purchase.reconciliation_required.is_(True)).limit(100)
            ):
                print(
                    json.dumps(
                        {
                            "purchase": str(purchase.id),
                            "order": purchase.order_id,
                            "reason": "reconciliation_required",
                        }
                    )
                )
        else:
            result = commerce_readiness(db, settings)
            print(json.dumps(result, sort_keys=True))
            if result["status"] != "ready":
                raise SystemExit(1)
    engine.dispose()


if __name__ == "__main__":
    main()
