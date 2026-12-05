"""Local catalog import/export; default import is a rolled-back dry run."""

import argparse
import base64
import csv
import json
import os
import secrets
import sys
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import make_engine
from app.inventory import CatalogInput, import_batch, verify_variant
from app.models import Colorway, Vessel
from app.shopify_admin import AdminUnavailable, query

CATALOG_QUERY = """query RegistryCatalog($after: String) {
 shop { myshopifyDomain currencyCode }
 productVariants(first: 100, after: $after) {
  pageInfo { hasNextPage endCursor }
  nodes { id title price product { id title status } }
 }
}"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    load = sub.add_parser("import")
    load.add_argument("manifest", type=Path)
    load.add_argument("--apply", action="store_true")
    load.add_argument(
        "--offline-test",
        action="store_true",
        help="Skip provider check; nonproduction fixtures only",
    )
    plan = sub.add_parser("plan")
    plan.add_argument("manifest", type=Path)
    plan.add_argument("--count", type=int, required=True)
    plan.add_argument("--output", type=Path, required=True)
    sub.add_parser("export")
    sub.add_parser("catalog")
    args = parser.parse_args()
    settings = Settings()
    engine = make_engine(settings)
    try:
        if args.action == "catalog":
            after = None
            for _ in range(100):
                data = query(settings, CATALOG_QUERY, {"after": after})
                for variant in data["productVariants"]["nodes"]:
                    print(
                        json.dumps(
                            {
                                "shop": settings.shopify_shop_domain,
                                "currency": data["shop"]["currencyCode"],
                                **variant,
                            }
                        )
                    )
                page = data["productVariants"]["pageInfo"]
                if not page["hasNextPage"]:
                    break
                if not page["endCursor"] or page["endCursor"] == after:
                    raise ValueError("Invalid catalog cursor")
                after = page["endCursor"]
            else:
                raise ValueError("Catalog exceeded page budget; output is incomplete")
        elif args.action == "plan":
            if not 1 <= args.count <= 1000 or args.manifest.stat().st_size > 1048576:
                raise ValueError("Invalid plan size")
            item = CatalogInput.model_validate_json(args.manifest.read_text())
            with Session(engine) as db:
                color = db.scalar(select(Colorway).where(Colorway.slug == item.colorway_slug))
                last = (
                    db.scalar(
                        select(func.max(Vessel.edition)).where(Vessel.colorway_id == color.id)
                    )
                    if color
                    else 0
                )
                used = set(db.scalars(select(Vessel.chip_id)))
            prototype = item.units[0]
            units = []
            for index in range(args.count):
                chip = base64.b32encode(secrets.token_bytes(7)).decode().lower()[:10]
                while chip in used:
                    chip = base64.b32encode(secrets.token_bytes(7)).decode().lower()[:10]
                used.add(chip)
                units.append(
                    {**prototype.model_dump(), "chip_id": chip, "edition": (last or 0) + index + 1}
                )
            document = {**item.model_dump(), "units": units}
            CatalogInput.model_validate(document)
            fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as file:
                json.dump(document, file, indent=2)
                file.write("\n")
            print(json.dumps({"status": "planned", "units": len(units), "database_changed": False}))
        elif args.action == "import":
            if args.manifest.stat().st_size > 1048576:
                raise ValueError("Manifest exceeds1MiB")
            item = CatalogInput.model_validate_json(args.manifest.read_text())
            if args.offline_test:
                if settings.app_env == "production":
                    raise ValueError("Offline import is disabled in production")
            else:
                verify_variant(settings, item)
            with Session(engine) as db:
                result = import_batch(db, settings, item)
                if args.apply:
                    db.commit()
                else:
                    db.rollback()
                    result["status"] = "dry_run"
                print(json.dumps(result))
        else:
            writer = csv.writer(sys.stdout)
            writer.writerow(
                ["chip_id", "edition", "variant_id", "state", "chip_url", "checkout_entry_url"]
            )
            with Session(engine) as db:
                for unit in db.scalars(select(Vessel).order_by(Vessel.chip_id)):
                    writer.writerow(
                        [
                            unit.chip_id,
                            unit.edition,
                            unit.colorway.shopify_variant_id,
                            unit.state,
                            settings.chip_url(unit.chip_id),
                            settings.base_url + "/buy/" + unit.chip_id,
                        ]
                    )
    except (ValueError, ValidationError, IntegrityError, AdminUnavailable, OSError):
        # Don't dump database parameters, credentials or full input documents.
        parser.exit(
            1,
            "Inventory operation rejected; check configuration, manifest and immutable mappings.\n",
        )
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
