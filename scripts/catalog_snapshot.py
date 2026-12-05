"""Read-only Shopify catalog snapshot for the inventory form's ID matching.

Fetches every product page, then writes one complete JSON document. Any error,
truncated page or unexpected shape exits 1 without creating the output file.
Never contacts the registry database and never prints credentials or responses.
"""

import argparse
import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from app.config import Settings
from app.shopify_admin import AdminUnavailable, query

KIND = "rei-shopify-catalog-snapshot"
SCHEMA_VERSION = 1
API_VERSION = "2026-07"
MAX_PAGES = 2000
STATUSES = {"ACTIVE", "DRAFT", "ARCHIVED"}
PAGE_SIZE = 50

# One flat, paginated variant connection keeps the requested cost far below the
# 1,000-point single-query cap: objects cost 1 and a connection is sized by
# `first`, so 50 x (variant + product + up to 3 options + 3 selected options) +
# shop stays near 400. A products x variants nested query would exceed the cap.
SNAPSHOT_QUERY = """query RegistryCatalogSnapshot($after: String) {
 shop { myshopifyDomain currencyCode }
 productVariants(first: 50, after: $after, sortKey: ID) {
  pageInfo { hasNextPage endCursor }
  nodes {
   id sku price selectedOptions { name value }
   product { id handle title status options { name position } }
  }
 }
}"""

PRODUCT_GID = re.compile(r"^gid://shopify/Product/[1-9][0-9]{0,18}$")
VARIANT_GID = re.compile(r"^gid://shopify/ProductVariant/[1-9][0-9]{0,18}$")
PRICE = re.compile(r"^[0-9]+(?:\.[0-9]{1,2})?$")
CURRENCY = re.compile(r"^[A-Z]{3}$")


class SnapshotIncomplete(ValueError):
    pass


def _text(value, limit=255):
    if not isinstance(value, str) or len(value) > limit:
        raise SnapshotIncomplete("unexpected field")
    return value


def _product(node):
    if not PRODUCT_GID.fullmatch(node["id"]) or node["status"] not in STATUSES:
        raise SnapshotIncomplete("unexpected product")
    # Handles the form can't generate are kept verbatim; they simply never match.
    return {
        "id": node["id"],
        "handle": _text(node["handle"]),
        "title": _text(node["title"]),
        "status": node["status"],
        "options": [
            {"name": _text(o["name"]), "position": o["position"]}
            for o in sorted(node["options"], key=lambda o: o["position"])
        ],
        "variants": [],
    }


def _variant(node):
    if not VARIANT_GID.fullmatch(node["id"]) or not PRICE.fullmatch(_text(node["price"], 20)):
        raise SnapshotIncomplete("unexpected variant")
    return {
        "id": node["id"],
        "sku": _text(node["sku"]) if node["sku"] is not None else "",
        "price": node["price"],
        "selected_options": [
            {"name": _text(o["name"]), "value": _text(o["value"])} for o in node["selectedOptions"]
        ],
    }


def fetch_snapshot(settings, client_factory=lambda: None):
    """Return the whole catalog or raise; never returns a partial document."""
    after = None
    products = {}
    variant_ids = set()
    shop = currency = None
    for _ in range(MAX_PAGES):
        data = query(settings, SNAPSHOT_QUERY, {"after": after}, client=client_factory())
        try:
            page_shop = data["shop"]["myshopifyDomain"]
            page_currency = data["shop"]["currencyCode"]
            if shop is None:
                shop, currency = page_shop, page_currency
            if (page_shop, page_currency) != (shop, currency) or not CURRENCY.fullmatch(currency):
                raise SnapshotIncomplete("shop changed during snapshot")
            nodes = data["productVariants"]["nodes"]
            if not isinstance(nodes, list):
                raise SnapshotIncomplete("missing page nodes")
            for node in nodes:
                variant = _variant(node)
                if variant["id"] in variant_ids:
                    raise SnapshotIncomplete("repeated variant")
                variant_ids.add(variant["id"])
                product = _product(node["product"])
                known = products.setdefault(product["id"], product)
                if {**known, "variants": []} != product:
                    raise SnapshotIncomplete("product changed during snapshot")
                known["variants"].append(variant)
            page = data["productVariants"]["pageInfo"]
            if type(page["hasNextPage"]) is not bool:
                raise SnapshotIncomplete("missing page flag")
            if not page["hasNextPage"]:
                break
            cursor = page["endCursor"]
            if not isinstance(cursor, str) or not cursor or cursor == after:
                raise SnapshotIncomplete("invalid cursor")
            after = cursor
        except (KeyError, TypeError, AttributeError):
            raise SnapshotIncomplete("unexpected response shape") from None
    else:
        raise SnapshotIncomplete("page budget exceeded")
    return {
        "kind": KIND,
        "schema_version": SCHEMA_VERSION,
        "shop": shop,
        "currency": currency,
        "api_version": API_VERSION,
        "fetched_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "complete": True,
        "product_count": len(products),
        "variant_count": len(variant_ids),
        "products": list(products.values()),
    }


def write_new(path, document):
    """Create path exclusively, only after the whole document exists in memory."""
    text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def main(argv=None, settings=None, client_factory=lambda: None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new file; never overwritten")
    args = parser.parse_args(argv)
    try:
        if args.output.exists():
            raise FileExistsError
        settings = settings or Settings()
        document = fetch_snapshot(settings, client_factory)
        write_new(args.output, document)
    except (ValueError, ValidationError, AdminUnavailable, OSError):
        # Generic on purpose: never echo tokens, settings or response bodies.
        parser.exit(1, "Catalog snapshot failed; no snapshot file was written.\n")
    print(
        json.dumps(
            {
                "status": "complete",
                "shop": document["shop"],
                "currency": document["currency"],
                "products": document["product_count"],
                "variants": document["variant_count"],
                "output": str(args.output),
                "shopify_changed": False,
                "database_changed": False,
            }
        )
    )


if __name__ == "__main__":
    main(sys.argv[1:])
