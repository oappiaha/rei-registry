"""Bounded, authenticated intake only. No sale, identity, email or claim side effects."""

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    ValidationError,
)
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import ShopifyReceipt

WEBHOOK_PATH = "/webhooks/shopify/orders-paid"
WEBHOOK_LIMIT = 1024 * 1024
API_VERSION = "2026-07"
PositiveID = Annotated[StrictInt, Field(gt=0, le=9223372036854775807)]
ShortText = Annotated[str, StringConstraints(strict=True, max_length=320)]


class Property(BaseModel):
    name: ShortText
    value: ShortText


class OrderLine(BaseModel):
    id: PositiveID
    variant_id: PositiveID | None = None
    quantity: Annotated[StrictInt, Field(ge=0)]
    price: ShortText | None = None
    total_discount: ShortText | None = None
    discount_allocations: list[dict] = Field(default_factory=list, max_length=250)
    properties: list[Property] = Field(default_factory=list, max_length=250)


class PaidOrder(BaseModel):
    # Ignore addresses, phone, full customer profile and unrelated metadata.
    id: PositiveID
    email: ShortText | None = None
    financial_status: ShortText
    currency: Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Z]{3}$")]
    cancelled_at: ShortText | None = None
    test: StrictBool
    refunds: list[dict] = Field(default_factory=list, max_length=250)
    line_items: list[OrderLine] = Field(min_length=1, max_length=250)


def payment_mode_mismatch(settings, test_flag, test_mode_reason):
    """None when an order's Shopify `test` flag is exactly what the one configured mode accepts.

    A non-boolean flag is never coerced: TypeError, which every caller treats as fail-closed.
    In test mode each gate keeps its historical reason for a live order; in live mode a test
    order is always `test_order_in_live_mode`. Never both modes, never reinterpretation."""
    if type(test_flag) is not bool:
        raise TypeError("order test flag must be boolean")
    if test_flag is settings.accepted_order_test_flag:
        return None
    return (
        test_mode_reason if settings.shopify_payment_mode == "test" else "test_order_in_live_mode"
    )


def receipt_cipher(settings):
    key = hashlib.sha256(
        ("commerce-inbox-v1:" + settings.app_secret.get_secret_value()).encode()
    ).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def allocation_money(allocation):
    amount_set = allocation.get("amount_set")
    shop_money = amount_set.get("shop_money") if isinstance(amount_set, dict) else None
    if not isinstance(shop_money, dict):
        return None
    return {"amount": shop_money.get("amount"), "currency_code": shop_money.get("currency_code")}


def minimized(order):
    lines = []
    for line in order.line_items:
        lines.append(
            {
                "id": line.id,
                "variant_id": line.variant_id,
                "quantity": line.quantity,
                "price": line.price,
                "total_discount": line.total_discount,
                "has_discount_allocations": bool(line.discount_allocations),
                # Only persist bounded money evidence, never discount codes/customer metadata.
                # Omit for old undiscounted business fingerprints to remain stable.
                **(
                    {
                        "allocated_discounts": [
                            {
                                "amount": a.get("amount"),
                                "shop_money": allocation_money(a),
                            }
                            for a in line.discount_allocations
                        ]
                    }
                    if line.discount_allocations
                    else {}
                ),
                # Preserve duplicates for the future validator; never last-value-wins.
                "properties": [
                    p.model_dump() for p in line.properties if p.name in {"_chip", "_rei_intent"}
                ],
            }
        )
    return {
        "id": order.id,
        "email": order.email.strip().lower() if order.email else None,
        "financial_status": order.financial_status,
        "currency": order.currency,
        "cancelled": order.cancelled_at is not None,
        "has_refunds": bool(order.refunds),
        "test": order.test,
        "line_items": lines,
    }


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


class StoredProperty(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    name: ShortText
    value: ShortText


class StoredMoney(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    amount: ShortText | None
    currency_code: ShortText | None


class StoredAllocation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    amount: ShortText | None
    shop_money: StoredMoney | None


class StoredLine(BaseModel):
    """Shape of one `minimized()` line as persisted: every key present, nullable ones explicit.

    `minimized()` always writes all of them, and the processors index them directly, so a
    missing key is a malformed payload rather than a default to fill in.
    """

    model_config = ConfigDict(strict=True, extra="forbid")
    id: PositiveID
    variant_id: PositiveID | None = Field(...)
    quantity: Annotated[StrictInt, Field(ge=0)]
    price: ShortText | None = Field(...)
    total_discount: ShortText | None = Field(...)
    has_discount_allocations: StrictBool
    allocated_discounts: list[StoredAllocation] = Field(default_factory=list, max_length=250)
    properties: list[StoredProperty] = Field(max_length=250)


class StoredOrder(BaseModel):
    """Structural contract for a decrypted receipt before any business check or effect."""

    model_config = ConfigDict(strict=True, extra="forbid")
    id: PositiveID
    email: ShortText | None = Field(...)
    financial_status: ShortText
    currency: Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Z]{3}$")]
    cancelled: StrictBool
    has_refunds: StrictBool
    test: StrictBool
    line_items: list[StoredLine] = Field(min_length=1, max_length=250)


class ReceiptUnusable(Exception):
    """A persisted receipt payload cannot be decoded or does not match the stored shape.

    `reason` is a stable review code and never carries ciphertext, plaintext or exception text.
    """

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def decode_receipt(settings, ciphertext):
    """Decrypt and structurally validate a stored payload; return the ORIGINAL decoded dict.

    Only decode and shape failures become `ReceiptUnusable`: wrong key/damaged ciphertext or
    non-JSON bytes (`payload_unreadable`), or JSON that is not a `minimized()` object
    (`payload_malformed`). The dict returned is the one `json.loads` produced, not a model
    dump, so business fingerprints of existing receipts are unchanged. Database and
    programming errors are not caught here.
    """
    cipher = receipt_cipher(settings)  # settings/key construction failures propagate unlabeled
    encoded = ciphertext.encode()
    try:
        plaintext = cipher.decrypt(encoded)
    except InvalidToken:
        raise ReceiptUnusable("payload_unreadable") from None
    try:
        payload = json.loads(plaintext, object_pairs_hook=strict_object)
    except (ValueError, RecursionError):
        # JSONDecodeError, UnicodeDecodeError and the duplicate-key ValueError of strict_object.
        raise ReceiptUnusable("payload_unreadable") from None
    try:
        StoredOrder.model_validate(payload)
    except ValidationError:
        raise ReceiptUnusable("payload_malformed") from None
    return payload


def uuid_header(request, name, required=True):
    value = request.headers.get(name)
    if value is None and not required:
        return None
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(400, "Invalid webhook headers") from None


def router_for(engine, settings):
    router = APIRouter()

    @router.post(WEBHOOK_PATH)
    async def paid(request: Request):
        if not settings.shopify_webhook_secret:
            raise HTTPException(503, "Shopify intake is not configured")
        raw = await request.body()
        expected = base64.b64encode(
            hmac.digest(settings.shopify_webhook_secret.get_secret_value().encode(), raw, "sha256")
        ).decode()
        supplied = request.headers.get("x-shopify-hmac-sha256", "")
        if not hmac.compare_digest(expected.encode(), supplied.encode()):
            raise HTTPException(401, "Invalid webhook signature")
        if (
            request.headers.get("x-shopify-shop-domain") != settings.shopify_shop_domain
            or request.headers.get("x-shopify-topic") != "orders/paid"
        ):
            raise HTTPException(400, "Unexpected shop or topic")
        delivery = uuid_header(request, "x-shopify-webhook-id")
        event = uuid_header(request, "x-shopify-event-id", required=False)
        if request.headers.get("x-shopify-api-version") != API_VERSION:
            raise HTTPException(400, "Unsupported webhook API version")
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise HTTPException(415, "Expected application/json")
        try:
            obj = json.loads(raw, object_pairs_hook=strict_object)
            order = PaidOrder.model_validate(obj)
        except (ValueError, ValidationError, RecursionError):
            raise HTTPException(400, "Invalid order payload") from None
        payload = minimized(order)
        reason = "awaiting_intent_validation"
        status = "pending"
        # `test` is a required StrictBool; a cross-mode order is held at intake, never pending.
        mismatch = payment_mode_mismatch(settings, order.test, "live_order_requires_reconciliation")
        if mismatch:
            status, reason = "review", mismatch
        elif order.financial_status != "paid" or payload["cancelled"] or payload["has_refunds"]:
            status, reason = "review", "payment_requires_review"
        elif not payload["email"]:
            status, reason = "review", "missing_buyer_email"
        elif any(line.variant_id is None for line in order.line_items):
            status, reason = "review", "missing_variant"
        elif all(not line["properties"] for line in payload["line_items"]):
            reason = "awaiting_online_validation"
        elif len(order.line_items) != 1 or order.line_items[0].quantity != 1:
            status, reason = "review", "unsupported_line_quantity"
        else:
            props = payload["line_items"][0]["properties"]
            if (
                any(
                    sum(p["name"] == name and bool(p["value"]) for p in props) != 1
                    for name in ("_chip", "_rei_intent")
                )
                or len(props) != 2
            ):
                status, reason = "review", "missing_or_ambiguous_metadata"
        body_hash = hashlib.sha256(raw).hexdigest()
        with Session(engine) as db, db.begin():
            added = db.scalar(
                insert(ShopifyReceipt)
                .values(
                    created_at=datetime.now(UTC),
                    shop=settings.shopify_shop_domain,
                    delivery_id=delivery,
                    event_id=event,
                    topic="orders/paid",
                    api_version=API_VERSION,
                    body_hash=body_hash,
                    order_id=order.id,
                    status=status,
                    reason=reason,
                    payload=receipt_cipher(settings).encrypt(json.dumps(payload).encode()).decode(),
                    expires_at=datetime.now(UTC) + timedelta(days=30),
                )
                .on_conflict_do_nothing(constraint="uq_shopify_delivery")
                .returning(ShopifyReceipt.id)
            )
            if added is None:
                existing = db.scalar(
                    select(ShopifyReceipt).where(
                        ShopifyReceipt.shop == settings.shopify_shop_domain,
                        ShopifyReceipt.delivery_id == delivery,
                    )
                )
                if existing.body_hash != body_hash:
                    raise HTTPException(409, "Delivery ID reused with different content")
        # Commit occurs before acknowledgment; no provider requests in this path.
        return JSONResponse({"status": "received"}, headers={"Cache-Control": "no-store"})

    return router
