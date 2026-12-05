import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import AwareDatetime, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    app_secret: SecretStr
    mail_backend: Literal["local", "resend"] = "local"
    resend_api_key: SecretStr | None = None
    email_from: str = "rei <hello@example.com>"
    local_mail_dir: str = ".local/mail"
    # Durable editorial images. Production points outside versioned releases.
    content_media_dir: str = ".local/content-media"
    content_ffmpeg: str = "ffmpeg"
    content_ffprobe: str = "ffprobe"
    shopify_shop_domain: str | None = None
    # Shopify's verified custom checkout origin, when it redirects the store host.
    shopify_checkout_origin: str | None = None
    # Event pickup country, independent of a visitor's saved shipping market.
    # Omit for ordinary stores; never overrides the customer's billing address.
    shopify_pickup_country: str | None = None
    shopify_webhook_secret: SecretStr | None = None
    shopify_admin_token: SecretStr | None = None
    shopify_client_id: str | None = None
    shopify_client_secret: SecretStr | None = None
    # Commerce processing capability. Keep enabled while pausing issuance so paid
    # webhooks, worker recovery, and live payment validation remain operational.
    shopify_checkout_enabled: bool = False
    # New NFC scans buy pooled Shopify variant stock. Existing per-card intents
    # still reconcile through their original path; no historical identity changes.
    shopify_pooled_checkout: bool = False
    # SHOPIFY_SALES_PAUSED=true rejects new checkouts only. Unset defaults to
    # paused in production, unpaused in development/test for legacy fixtures.
    # Production opening requires explicit false AND an open, bounded active event.
    # Apply to every web process (restart/reload); keep workers processing receipts.
    shopify_sales_paused: bool | None = None
    # Optional event-specific sale opening, independent of invitation/calendar time.
    # Bounded by the event end unless an explicit finite extension is supplied.
    # Pause/closed event state always take precedence.
    shopify_sales_event_slug: str | None = None
    shopify_sales_opens_at: AwareDatetime | None = None
    shopify_sales_closes_at: AwareDatetime | None = None
    # The ONE payment mode of this deployment: which Shopify Order.test value is accepted. Live is
    # an explicit opt-in; nothing (APP_ENV included) derives it. Never both.
    shopify_payment_mode: Literal["test", "live"] = "test"
    marketing_backend: Literal["local", "klaviyo"] = "local"
    marketing_list_id: str | None = None
    marketing_api_key: SecretStr | None = None
    marketing_enabled: bool = False
    marketing_subscribe_enabled: bool = False
    active_event: str = "sample-night-01"
    app_env: Literal["development", "test", "production"] = "development"
    database_url: SecretStr
    base_url: str = "http://127.0.0.1:8766"
    chip_url_base: str = "http://127.0.0.1:8766"

    @model_validator(mode="after")
    def validate_config(self):
        if self.shopify_pickup_country is not None and not re.fullmatch(
            r"[A-Z]{2}", self.shopify_pickup_country
        ):
            raise ValueError("SHOPIFY_PICKUP_COUNTRY must be a two-letter uppercase country code")
        if self.shopify_checkout_origin:
            origin = urlsplit(self.shopify_checkout_origin)
            if (
                origin.scheme != "https"
                or not re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*\.[a-z]{2,}", origin.netloc)
                or origin.path
                or origin.query
                or origin.fragment
            ):
                raise ValueError("SHOPIFY_CHECKOUT_ORIGIN must be an exact HTTPS origin")
        if bool(self.shopify_sales_event_slug) != (self.shopify_sales_opens_at is not None):
            raise ValueError("Set both SHOPIFY_SALES_EVENT_SLUG and SHOPIFY_SALES_OPENS_AT")
        if self.shopify_sales_closes_at is not None and (
            not self.shopify_sales_event_slug
            or self.shopify_sales_opens_at is None
            or self.shopify_sales_closes_at <= self.shopify_sales_opens_at
        ):
            raise ValueError(
                "SHOPIFY_SALES_CLOSES_AT requires a named sales window and must follow opening"
            )
        if self.shopify_sales_event_slug and not re.fullmatch(
            r"[a-z0-9]+(?:-[a-z0-9]+)*", self.shopify_sales_event_slug
        ):
            raise ValueError("SHOPIFY_SALES_EVENT_SLUG must be an event slug")
        if self.marketing_backend == "klaviyo" and (
            not self.marketing_enabled
            or not self.marketing_api_key
            or not self.marketing_api_key.get_secret_value().strip()
        ):
            raise ValueError("Klaviyo requires MARKETING_ENABLED and MARKETING_API_KEY")
        if bool(self.shopify_client_id) != bool(self.shopify_client_secret):
            raise ValueError("Set both SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET")
        if bool(self.shopify_shop_domain) != bool(self.shopify_webhook_secret):
            raise ValueError("Set both SHOPIFY_SHOP_DOMAIN and SHOPIFY_WEBHOOK_SECRET, or neither")
        if self.shopify_shop_domain and not re.fullmatch(
            r"[a-z0-9][a-z0-9-]*\.myshopify\.com", self.shopify_shop_domain
        ):
            raise ValueError("SHOPIFY_SHOP_DOMAIN must be the lowercase myshopify.com host")
        if self.shopify_webhook_secret and not self.shopify_webhook_secret.get_secret_value():
            raise ValueError("SHOPIFY_WEBHOOK_SECRET must not be empty")
        if self.shopify_checkout_enabled and not self.shopify_shop_domain:
            raise ValueError("Checkout requires a configured shop")
        if self.shopify_payment_mode == "live" and not self.shopify_checkout_enabled:
            raise ValueError("SHOPIFY_PAYMENT_MODE=live requires SHOPIFY_CHECKOUT_ENABLED=true")
        if self.shopify_payment_mode == "live" and not (
            self.shopify_admin_token or self.shopify_client_id
        ):
            raise ValueError("SHOPIFY_PAYMENT_MODE=live requires Shopify Admin read credentials")
        if (
            self.app_env == "production"
            and self.shopify_checkout_enabled
            and self.shopify_payment_mode != "live"
        ):
            raise ValueError("Production checkout requires SHOPIFY_PAYMENT_MODE=live")
        try:
            db = make_url(self.database_url.get_secret_value())
            if db.drivername != "postgresql+psycopg":
                raise ValueError
        except (ArgumentError, ValueError):
            raise ValueError("DATABASE_URL must use postgresql+psycopg") from None
        if len(self.app_secret.get_secret_value()) < 32:
            raise ValueError("APP_SECRET must contain at least 32 random characters")
        if self.mail_backend == "resend" and not self.resend_api_key:
            raise ValueError("RESEND_API_KEY is required for Resend")
        if self.app_env == "production" and self.mail_backend == "local":
            raise ValueError("Local email delivery is disabled in production")
        for name in ("base_url", "chip_url_base"):
            value = getattr(self, name).rstrip("/")
            url = urlsplit(value)
            if (
                url.scheme not in {"http", "https"}
                or not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
                or url.path
            ):
                raise ValueError(f"{name.upper()} must be an absolute HTTP(S) origin")
            if self.app_env == "production" and url.scheme != "https":
                raise ValueError(f"{name.upper()} requires HTTPS in production")
            setattr(self, name, value)
        return self

    @property
    def accepted_order_test_flag(self) -> bool:
        """The exact Shopify `test` boolean this deployment's payment mode accepts."""
        return self.shopify_payment_mode == "test"

    def chip_url(self, chip_id: str) -> str:
        return f"{self.chip_url_base}/{chip_id}"
