"""Read-only pinned Admin adapter. Never log responses or credentials."""

import hashlib
import time
from datetime import datetime
from threading import Lock

import httpx

from app.checkout import buyer_hash, cents, digest, payment_mode_mismatch

ORDER_QUERY = """query RegistryOrder($id: ID!) {
 shop { myshopifyDomain }
 order(id: $id) {
  id email test cancelledAt displayFinancialStatus edited
  currencyCode refunds { id }
  totalPriceSet { shopMoney { amount currencyCode } }
  currentTotalPriceSet { shopMoney { amount currencyCode } }
  totalDiscountsSet { shopMoney { amount currencyCode } }
  subtotalPriceSet { shopMoney { amount currencyCode } }
  totalTaxSet { shopMoney { amount currencyCode } }
  totalShippingPriceSet { shopMoney { amount currencyCode } }
  taxesIncluded
  lineItems(first: 250) { pageInfo { hasNextPage } nodes {
   id quantity currentQuantity variant { id }
   customAttributes { key value }
   originalUnitPriceSet { shopMoney { amount currencyCode } }
   totalDiscountSet { shopMoney { amount currencyCode } }
   discountAllocations { allocatedAmountSet { shopMoney { amount currencyCode } } }
  } }
  transactions(first: 100) { id kind status test processedAt
   amountSet { shopMoney { amount currencyCode } }
  }
 }
}"""
VARIANT_QUERY = """query RegistryVariant($id: ID!) {
 shop { myshopifyDomain currencyCode }
 productVariant(id: $id) { id price product { id status } }
}"""


class AdminUnavailable(Exception):
    pass


_token_cache = {}
_token_lock = Lock()


def access_token(settings, transport):
    if settings.shopify_admin_token:
        return settings.shopify_admin_token.get_secret_value()
    if not settings.shopify_client_id or not settings.shopify_client_secret:
        raise AdminUnavailable("admin_not_configured")
    secret = settings.shopify_client_secret.get_secret_value()
    key = (
        settings.shopify_shop_domain,
        settings.shopify_client_id,
        hashlib.sha256(secret.encode()).hexdigest(),
    )
    with _token_lock:
        cached = _token_cache.get(key)
        if cached and cached[1] > time.monotonic() + 60:
            return cached[0]
        response = transport.post(
            f"https://{settings.shopify_shop_domain}/admin/oauth/access_token",
            data={
                "grant_type": "client_credentials",
                "client_id": settings.shopify_client_id,
                "client_secret": secret,
            },
        )
        if response.status_code != 200:
            raise AdminUnavailable("admin_token_failed")
        data = response.json()
        token, expiry = data["access_token"], data["expires_in"]
        if not isinstance(token, str) or not token or type(expiry) is not int or expiry <= 60:
            raise AdminUnavailable("admin_token_invalid")
        _token_cache.clear()  # One shop per service; never persist tokens to disk.
        _token_cache[key] = (token, time.monotonic() + expiry)
        return token


def query(settings, document, variables, client=None):
    if not settings.shopify_shop_domain:
        raise AdminUnavailable("admin_not_configured")
    try:
        with httpx.Client(timeout=8) if client is None else client as transport:
            response = transport.post(
                f"https://{settings.shopify_shop_domain}/admin/api/2026-07/graphql.json",
                headers={"X-Shopify-Access-Token": access_token(settings, transport)},
                json={"query": document, "variables": variables},
            )
        if (
            response.status_code != 200
            or response.headers.get("X-Shopify-API-Version") != "2026-07"
        ):
            raise AdminUnavailable("admin_http_or_version")
        body = response.json()
        if body.get("errors") or not body.get("data"):
            raise AdminUnavailable("admin_query_failed")
        data = body["data"]
        if data["shop"]["myshopifyDomain"] != settings.shopify_shop_domain:
            raise AdminUnavailable("admin_shop_mismatch")
        return data
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise AdminUnavailable("admin_unavailable") from None


def fetch_order(settings, order_id):
    return query(settings, ORDER_QUERY, {"id": f"gid://shopify/Order/{order_id}"})["order"]


def money(value, currency):
    if value["shopMoney"]["currencyCode"] != currency:
        return None
    return cents(value["shopMoney"]["amount"])


def validate_order(
    settings,
    order,
    intent,
    line_id,
    chip_id,
    order_id,
    *,
    expected_discount=None,
    expected_line_discount=None,
):
    """Conservative one-unit, one successful capture policy. No partial data accepted.

    The order and its one successful SALE/CAPTURE must both carry the configured mode's `test`
    value; a missing or non-boolean flag is incomplete data."""
    try:
        if order is None or order["id"] != f"gid://shopify/Order/{order_id}":
            return "order_missing"
        if (
            order["cancelledAt"] is not None
            or order["refunds"]
            or order["edited"]
            or order["displayFinancialStatus"] != "PAID"
        ):
            return "payment_requires_review"
        mismatch = payment_mode_mismatch(settings, order["test"], "live_order_requires_review")
        if mismatch:
            return mismatch
        if not order["email"] or buyer_hash(settings, order["email"]) != intent.buyer_hash:
            return "buyer_mismatch"
        if order["currencyCode"] != intent.currency:
            return "currency_mismatch"
        lines = order["lineItems"]
        if lines["pageInfo"]["hasNextPage"] or len(lines["nodes"]) != 1:
            return "line_count_mismatch"
        line = lines["nodes"][0]
        if (
            line["id"] != f"gid://shopify/LineItem/{line_id}"
            or line["variant"]["id"] != f"gid://shopify/ProductVariant/{intent.variant_id}"
            or line["quantity"] != 1
            or line["currentQuantity"] != 1
        ):
            return "line_mismatch"
        props = [p for p in line["customAttributes"] if p["key"] in {"_chip", "_rei_intent"}]
        if len(props) != 2 or {p["key"] for p in props} != {"_chip", "_rei_intent"}:
            return "metadata_mismatch"
        props = {p["key"]: p["value"] for p in props}
        if props["_chip"] != chip_id or digest(props["_rei_intent"]) != intent.token_hash:
            return "metadata_mismatch"
        if money(line["originalUnitPriceSet"], intent.currency) != intent.price_cents:
            return "price_mismatch"
        line_discount = money(line["totalDiscountSet"], intent.currency)
        order_discount = money(order["totalDiscountsSet"], intent.currency)
        allocations = line.get("discountAllocations", [])
        amounts = [money(a["allocatedAmountSet"], intent.currency) for a in allocations]
        if any(amount is None for amount in amounts):
            return "discount_mismatch"
        allocated = sum(amounts)
        # totalDiscountSet excludes order-level discounts. Allocations include them.
        # For one item, every merchandise discount must reconcile to this one line.
        if (
            line_discount is None
            or order_discount is None
            or not 0 <= line_discount <= allocated <= intent.price_cents
            or order_discount != allocated
            or (expected_discount is not None and allocated != expected_discount)
            or (expected_line_discount is not None and line_discount != expected_line_discount)
        ):
            return "discount_mismatch"
        net = intent.price_cents - allocated
        total = money(order["totalPriceSet"], intent.currency)
        if (
            total is None
            or total < net
            or money(order["currentTotalPriceSet"], intent.currency) != total
        ):
            return "total_mismatch"
        if allocated:
            # Require an exact accounting identity for the newly supported discount path.
            # Unexplained fees/duties and shipping-only discounts remain manual review.
            tax = money(order["totalTaxSet"], intent.currency)
            shipping = money(order["totalShippingPriceSet"], intent.currency)
            if (
                money(order["subtotalPriceSet"], intent.currency) != net
                or tax is None
                or shipping is None
                or type(order["taxesIncluded"]) is not bool
                or total != net + shipping + (0 if order["taxesIncluded"] else tax)
            ):
                return "total_mismatch"
        transactions = order["transactions"]
        if len(transactions) >= 100:
            return "transactions_truncated"
        paid = [
            t for t in transactions if t["kind"] in {"SALE", "CAPTURE"} and t["status"] == "SUCCESS"
        ]
        if len(paid) != 1 or money(paid[0]["amountSet"], intent.currency) != total:
            return "payment_transaction_mismatch"
        mismatch = payment_mode_mismatch(settings, paid[0]["test"], "live_order_requires_review")
        if mismatch:
            return mismatch
        if any(t["kind"] in {"REFUND", "VOID"} and t["status"] != "FAILURE" for t in transactions):
            return "payment_requires_review"
        paid_at = datetime.fromisoformat(paid[0]["processedAt"])
        if paid_at.tzinfo is None or not intent.created_at <= paid_at <= intent.expires_at:
            return "payment_outside_intent"
        return "eligible"
    except (KeyError, TypeError, ValueError, AttributeError):
        return "incomplete_order_data"
