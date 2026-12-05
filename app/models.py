from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


class EditorialMedia(Base):
    __tablename__ = "editorial_media"
    __table_args__ = (
        UniqueConstraint("owner_id", "fingerprint", name="uq_editorial_media_fingerprint"),
        CheckConstraint(
            "size > 0 AND received >= 0 AND received <= size", name="ck_editorial_media_bytes"
        ),
        CheckConstraint(
            "status IN ('uploading','queued','processing','ready','failed','cancelled')",
            name="ck_editorial_media_status",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    owner_id: Mapped[UUID] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"))
    fingerprint: Mapped[str] = mapped_column(String(64))
    filename: Mapped[str] = mapped_column(String(200))
    size: Mapped[int] = mapped_column(BigInteger)
    received: Mapped[int] = mapped_column(BigInteger, default=0)
    status: Mapped[str] = mapped_column(String(12), default="uploading", index=True)
    duration: Mapped[float] = mapped_column(Float, default=0)
    error: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class EditorialChannel(Base):
    __tablename__ = "editorial_channels"
    __table_args__ = (
        CheckConstraint("number BETWEEN 1 AND 99", name="ck_editorial_channel_number"),
        CheckConstraint("version > 0", name="ck_editorial_channel_version"),
    )
    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    number: Mapped[int] = mapped_column(Integer, unique=True)
    label: Mapped[str] = mapped_column(String(60))
    name_key: Mapped[str] = mapped_column(String(120), unique=True)
    tagline: Mapped[str] = mapped_column(String(160), default="")
    color: Mapped[str] = mapped_column(String(7), default="#9a9c9a")
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_by: Mapped[str] = mapped_column(String(254), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class EditorialEntry(Base):
    __tablename__ = "editorial_entries"
    __table_args__ = (
        UniqueConstraint("kind", "slug", name="uq_editorial_kind_slug"),
        CheckConstraint("kind IN ('world','tv')", name="ck_editorial_kind"),
        CheckConstraint("status IN ('draft','published')", name="ck_editorial_status"),
        CheckConstraint("version > 0", name="ck_editorial_version"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    kind: Mapped[str] = mapped_column(String(10))
    slug: Mapped[str] = mapped_column(String(120))
    title: Mapped[str] = mapped_column(String(160))
    summary: Mapped[str] = mapped_column(String(320), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    season: Mapped[str] = mapped_column(String(60), default="Season 1")
    channel: Mapped[str] = mapped_column(String(40), default="")
    video_url: Mapped[str] = mapped_column(String(500), default="")
    media_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("editorial_media.id", ondelete="RESTRICT")
    )
    media: Mapped["EditorialMedia | None"] = relationship()
    clips: Mapped[list["EditorialClip"]] = relationship(
        cascade="all, delete-orphan", order_by="EditorialClip.position", lazy="selectin"
    )
    details: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")
    cover_file: Mapped[str] = mapped_column(String(50), default="")
    cover_alt: Mapped[str] = mapped_column(String(250), default="")
    gallery_files: Mapped[list] = mapped_column(JSONB, default=list)
    status: Mapped[str] = mapped_column(String(12), default="draft", index=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_by: Mapped[str] = mapped_column(String(254))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EditorialClip(Base):
    __tablename__ = "editorial_clips"
    __table_args__ = (
        UniqueConstraint("entry_id", "media_id", name="uq_editorial_clip_media"),
        CheckConstraint("position >= 0", name="ck_editorial_clip_position"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    entry_id: Mapped[UUID] = mapped_column(
        ForeignKey("editorial_entries.id", ondelete="CASCADE"), index=True
    )
    media_id: Mapped[UUID] = mapped_column(
        ForeignKey("editorial_media.id", ondelete="RESTRICT"), index=True
    )
    media: Mapped["EditorialMedia"] = relationship(lazy="selectin")
    position: Mapped[int] = mapped_column(Integer)
    label: Mapped[str] = mapped_column(String(80), default="")
    included: Mapped[bool] = mapped_column(Boolean, default=True)


class Style(Base):
    __tablename__ = "styles"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    shopify_product_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)


class Colorway(Base):
    __tablename__ = "colorways"
    __table_args__ = (
        UniqueConstraint("style_id", "name", name="uq_colorway_style_name"),
        CheckConstraint("price_cents >= 0", name="ck_price_nonnegative"),
        CheckConstraint("hex ~ '^#[0-9a-fA-F]{6}$'", name="ck_colorway_hex"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="ck_currency"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    style_id: Mapped[UUID] = mapped_column(ForeignKey("styles.id", ondelete="RESTRICT"), index=True)
    slug: Mapped[str] = mapped_column(String(120), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    feeling: Mapped[str] = mapped_column(Text, default="")  # Legacy storage only.
    hex: Mapped[str] = mapped_column(String(7))
    price_cents: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3), default="USD", server_default="USD")
    designer_notes: Mapped[str] = mapped_column(Text, default="", server_default="")
    photo_path: Mapped[str] = mapped_column(String(200))
    # Nullable until the verified Shopify catalog sync creates the variant.
    shopify_variant_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    style: Mapped[Style] = relationship(lazy="joined")

    @property
    def public_name(self) -> str:
        # AW26 product handles use the designer's rei- naming convention. Keep legacy
        # registry records readable without rewriting their immutable import metadata.
        if self.style.slug.startswith("rei-"):
            return f'Rei\'s "{self.name}" {self.style.name}'
        return f"{self.style.name} · {self.name}"


class Vessel(Base):
    """Physical unit; always called a rei in public copy."""

    __tablename__ = "vessels"
    __table_args__ = (
        UniqueConstraint("colorway_id", "edition", name="uq_unit_edition"),
        CheckConstraint(
            "(sale_eligible AND sale_exclusion_reason IS NULL) OR "
            "(NOT sale_eligible AND length(trim(sale_exclusion_reason)) > 0 "
            "AND sale_exclusion_reason IS NOT NULL)",
            name="ck_sale_exclusion",
        ),
        CheckConstraint("chip_id ~ '^[a-z2-7]{10}$'", name="ck_chip_format"),
        CheckConstraint("edition > 0", name="ck_edition_positive"),
        CheckConstraint("state in ('unclaimed','sold','claimed','rehomed')", name="ck_unit_state"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    colorway_id: Mapped[UUID] = mapped_column(
        ForeignKey("colorways.id", ondelete="RESTRICT"), index=True
    )
    chip_id: Mapped[str] = mapped_column(String(10), unique=True)
    edition: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(16), default="unclaimed", server_default="unclaimed")
    sale_eligible: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    sale_exclusion_reason: Mapped[str | None] = mapped_column(String(500))
    season: Mapped[str] = mapped_column(String(100))
    birthplace: Mapped[str] = mapped_column(String(100))
    designer_notes: Mapped[str] = mapped_column(Text, default="", server_default="")
    born_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    colorway: Mapped[Colorway] = relationship(lazy="joined")


class Tap(Base):
    __tablename__ = "taps"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    vessel_id: Mapped[UUID] = mapped_column(
        ForeignKey("vessels.id", ondelete="RESTRICT"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        CheckConstraint("state in ('announced','open','closed')", name="ck_event_state"),
        CheckConstraint("ends_at IS NULL OR ends_at > starts_at", name="ck_event_end"),
        CheckConstraint("timezone <> ''", name="ck_event_timezone"),
    )
    state: Mapped[str] = mapped_column(String(16), default="announced", server_default="announced")
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    name: Mapped[str] = mapped_column(String(150))
    city: Mapped[str] = mapped_column(String(100))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    private_venue: Mapped[str] = mapped_column(String(200), default="", server_default="")
    private_location: Mapped[str] = mapped_column(String(300), default="", server_default="")
    venue_announced: Mapped[bool] = mapped_column(default=False, server_default="false")

    @property
    def public_location(self):
        from app.events import public_location

        return public_location(self)

    # IANA zone the night is announced in; validated by the operator CLI, rendered everywhere.
    timezone: Mapped[str] = mapped_column(
        String(64), default="America/New_York", server_default="America/New_York"
    )
    accepting_rsvps: Mapped[bool] = mapped_column(default=True, server_default="true")


class Person(Base):
    __tablename__ = "people"
    __table_args__ = (CheckConstraint("email = lower(email)", name="ck_email_normalized"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    phone: Mapped[str | None] = mapped_column(String(16))
    city: Mapped[str] = mapped_column(String(100))
    source: Mapped[str] = mapped_column(String(30))
    verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    email_proven_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    room_emails: Mapped[bool] = mapped_column(default=False, server_default="false")
    # Separate explicit Atlas permission; never inferred from invitation city/consent.
    atlas_city: Mapped[str | None] = mapped_column(String(40))
    atlas_visible: Mapped[bool] = mapped_column(default=False, server_default="false")
    # Erasure clears the profile; public Atlas reads always exclude this tombstone.
    erased_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RSVP(Base):
    __tablename__ = "rsvps"
    __table_args__ = (UniqueConstraint("person_id", "event_id", name="uq_person_event"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    person_id: Mapped[UUID] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), index=True)
    event_id: Mapped[UUID] = mapped_column(ForeignKey("events.id", ondelete="RESTRICT"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Consent(Base):
    __tablename__ = "consents"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    person_id: Mapped[UUID] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), index=True)
    granted: Mapped[bool]
    purpose: Mapped[str] = mapped_column(String(40), default="future_room_emails")
    text_version: Mapped[str] = mapped_column(String(40))
    source: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MagicLink(Base):
    __tablename__ = "magic_links"
    __table_args__ = (CheckConstraint("purpose in ('rsvp','session')", name="ck_link_purpose"),)
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    purpose: Mapped[str] = mapped_column(String(16))
    event_id: Mapped[UUID | None] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    pending_name: Mapped[str | None] = mapped_column(String(100))
    pending_city: Mapped[str | None] = mapped_column(String(100))
    pending_phone: Mapped[str | None] = mapped_column(String(16))
    pending_consent: Mapped[bool | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LoginSession(Base):
    __tablename__ = "login_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    person_id: Mapped[UUID] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MailJob(Base):
    __tablename__ = "mail_jobs"
    __table_args__ = (
        CheckConstraint("status in ('pending','sent','failed')", name="ck_mail_status"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    payload: Mapped[str | None] = mapped_column(Text)  # encrypted; purged on success/expiry
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    first_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider_id: Mapped[str | None] = mapped_column(String(200))
    error_code: Mapped[str | None] = mapped_column(String(60))


class RateBucket(Base):
    __tablename__ = "rate_buckets"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    window: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    count: Mapped[int] = mapped_column(default=1)


class EventColorway(Base):
    __tablename__ = "event_colorways"
    event_id: Mapped[UUID] = mapped_column(
        ForeignKey("events.id", ondelete="CASCADE"), primary_key=True
    )
    colorway_id: Mapped[UUID] = mapped_column(
        ForeignKey("colorways.id", ondelete="RESTRICT"), primary_key=True
    )


class Pull(Base):
    __tablename__ = "pulls"
    person_id: Mapped[UUID] = mapped_column(
        ForeignKey("people.id", ondelete="CASCADE"), primary_key=True
    )
    event_id: Mapped[UUID] = mapped_column(
        ForeignKey("events.id", ondelete="RESTRICT"), primary_key=True
    )
    colorway_id: Mapped[UUID] = mapped_column(
        ForeignKey("colorways.id", ondelete="RESTRICT"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PullChange(Base):
    """Durable local change journal; future integration must consume in sequence."""

    __tablename__ = "pull_changes"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    person_id: Mapped[UUID] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), index=True)
    event_id: Mapped[UUID] = mapped_column(ForeignKey("events.id", ondelete="RESTRICT"))
    colorway_id: Mapped[UUID] = mapped_column(ForeignKey("colorways.id", ondelete="RESTRICT"))
    selected: Mapped[bool]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ShopifyReceipt(Base):
    """Authenticated delivery, never proof of ownership. Encrypted minimized snapshot."""

    __tablename__ = "shopify_receipts"
    __table_args__ = (
        UniqueConstraint("shop", "delivery_id", name="uq_shopify_delivery"),
        CheckConstraint(
            "status in ('pending','review','expired','processed','duplicate')",
            name="ck_receipt_status",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    shop: Mapped[str] = mapped_column(String(255))
    delivery_id: Mapped[str] = mapped_column(String(36))
    event_id: Mapped[str | None] = mapped_column(String(36))
    topic: Mapped[str] = mapped_column(String(40))
    api_version: Mapped[str] = mapped_column(String(20))
    body_hash: Mapped[str] = mapped_column(String(64))
    order_id: Mapped[int] = mapped_column(BigInteger, index=True)
    payload: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class CheckoutIntent(Base):
    __tablename__ = "checkout_intents"
    __table_args__ = (
        CheckConstraint("status in ('open','consumed')", name="ck_intent_status"),
        CheckConstraint("price_cents > 0", name="ck_intent_price"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    person_id: Mapped[UUID | None] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"))
    buyer_hash: Mapped[str | None] = mapped_column(String(64))
    vessel_id: Mapped[UUID] = mapped_column(ForeignKey("vessels.id", ondelete="RESTRICT"))
    shop: Mapped[str] = mapped_column(String(255))
    variant_id: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    price_cents: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="open", server_default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Purchase(Base):
    __tablename__ = "purchases"
    __table_args__ = (
        CheckConstraint(
            "(intent_id IS NOT NULL AND slot_id IS NULL AND person_id IS NULL) OR "
            "(intent_id IS NULL AND slot_id IS NOT NULL AND person_id IS NOT NULL)",
            name="ck_purchase_source",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    shop: Mapped[str] = mapped_column(String(255))
    order_id: Mapped[int] = mapped_column(BigInteger)
    line_id: Mapped[int] = mapped_column(BigInteger)
    intent_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("checkout_intents.id", ondelete="RESTRICT"), unique=True
    )
    vessel_id: Mapped[UUID] = mapped_column(
        ForeignKey("vessels.id", ondelete="RESTRICT"), unique=True
    )
    receipt_id: Mapped[UUID] = mapped_column(ForeignKey("shopify_receipts.id", ondelete="RESTRICT"))
    slot_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("online_slots.id", ondelete="RESTRICT"), unique=True
    )
    person_id: Mapped[UUID | None] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"))
    business_hash: Mapped[str] = mapped_column(String(64))
    # No fulfillment/claim may rely on an intake snapshot without reconciliation.
    reconciliation_required: Mapped[bool] = mapped_column(default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PurchaseEffect(Base):
    """One durable local purchased event; no email/claim dispatcher in this slice."""

    __tablename__ = "purchase_effects"
    purchase_id: Mapped[UUID] = mapped_column(
        ForeignKey("purchases.id", ondelete="RESTRICT"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Reconciliation(Base):
    __tablename__ = "reconciliations"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    purchase_id: Mapped[UUID] = mapped_column(
        ForeignKey("purchases.id", ondelete="RESTRICT"), index=True
    )
    result: Mapped[str] = mapped_column(String(60))
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ClaimProof(Base):
    __tablename__ = "claim_proofs"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    purchase_id: Mapped[UUID] = mapped_column(
        ForeignKey("purchases.id", ondelete="RESTRICT"), index=True
    )
    person_id: Mapped[UUID] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Ownership(Base):
    """Initial ownership record; append-only. No transfer feature in v1."""

    __tablename__ = "ownerships"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    vessel_id: Mapped[UUID] = mapped_column(
        ForeignKey("vessels.id", ondelete="RESTRICT"), unique=True
    )
    purchase_id: Mapped[UUID] = mapped_column(
        ForeignKey("purchases.id", ondelete="RESTRICT"), unique=True
    )
    person_id: Mapped[UUID] = mapped_column(
        ForeignKey("people.id", ondelete="RESTRICT"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class InventoryBatch(Base):
    __tablename__ = "inventory_batches"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    unit_count: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CommerceNote(Base):
    __tablename__ = "commerce_notes"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    receipt_id: Mapped[UUID] = mapped_column(ForeignKey("shopify_receipts.id", ondelete="RESTRICT"))
    operator: Mapped[str] = mapped_column(String(100))
    reference: Mapped[str] = mapped_column(String(200))
    action: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OnlineOrder(Base):
    __tablename__ = "online_orders"
    __table_args__ = (UniqueConstraint("shop", "order_id", name="uq_online_order"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    shop: Mapped[str] = mapped_column(String(255))
    order_id: Mapped[int] = mapped_column(BigInteger)
    receipt_id: Mapped[UUID] = mapped_column(ForeignKey("shopify_receipts.id", ondelete="RESTRICT"))
    person_id: Mapped[UUID] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"))
    buyer_hash: Mapped[str] = mapped_column(String(64))
    business_hash: Mapped[str] = mapped_column(String(64))
    currency: Mapped[str] = mapped_column(String(3))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OnlineSlot(Base):
    __tablename__ = "online_slots"
    __table_args__ = (
        UniqueConstraint("order_id", "line_id", "slot_index", name="uq_online_slot"),
        CheckConstraint(
            "slot_index >= 0 AND slot_index < quantity AND quantity > 0", name="ck_slot_index"
        ),
        CheckConstraint("price_cents >= 0", name="ck_slot_price"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    order_id: Mapped[UUID] = mapped_column(ForeignKey("online_orders.id", ondelete="RESTRICT"))
    line_id: Mapped[int] = mapped_column(BigInteger)
    slot_index: Mapped[int] = mapped_column(Integer)
    quantity: Mapped[int] = mapped_column(Integer)
    variant_id: Mapped[int] = mapped_column(BigInteger)
    price_cents: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(40))


class PackingAudit(Base):
    __tablename__ = "packing_audits"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    slot_id: Mapped[UUID] = mapped_column(ForeignKey("online_slots.id", ondelete="RESTRICT"))
    vessel_id: Mapped[UUID] = mapped_column(
        ForeignKey("vessels.id", ondelete="RESTRICT"), unique=True
    )
    operator: Mapped[str] = mapped_column(String(100))
    reference: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PackingCheck(Base):
    __tablename__ = "packing_checks"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    slot_id: Mapped[UUID] = mapped_column(ForeignKey("online_slots.id", ondelete="RESTRICT"))
    operator: Mapped[str] = mapped_column(String(100))
    reference: Mapped[str] = mapped_column(String(200))
    result: Mapped[str] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MarketingContact(Base):
    __tablename__ = "marketing_contacts"
    __table_args__ = (CheckConstraint("email = lower(email)", name="ck_marketing_email"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    person_id: Mapped[UUID | None] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"))
    proven_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revision: Mapped[int] = mapped_column(default=0, server_default="0")
    allowed: Mapped[bool] = mapped_column(default=False, server_default="false")
    provider_id: Mapped[str | None] = mapped_column(String(100))
    provider_state: Mapped[str | None] = mapped_column(String(40))
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MarketingConsent(Base):
    __tablename__ = "marketing_consents"
    __table_args__ = (UniqueConstraint("contact_id", "revision", name="uq_marketing_revision"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    contact_id: Mapped[UUID] = mapped_column(
        ForeignKey("marketing_contacts.id", ondelete="RESTRICT")
    )
    revision: Mapped[int]
    choice: Mapped[str] = mapped_column(String(16))
    purpose: Mapped[str] = mapped_column(String(40), default="future_room_emails")
    text_version: Mapped[str] = mapped_column(String(40))
    source: Mapped[str] = mapped_column(String(40))
    proof_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    proven_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MarketingJob(Base):
    __tablename__ = "marketing_jobs"
    __table_args__ = (
        CheckConstraint(
            "operation in ('profile','purchase','subscribe','unsubscribe')",
            name="ck_marketing_operation",
        ),
        CheckConstraint(
            "status in ('pending','processing','accepted','done','uncertain','blocked','superseded','failed','expired')",
            name="ck_marketing_status",
        ),
        CheckConstraint("attempts >= 0 AND attempts <= 8", name="ck_marketing_attempts"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    contact_id: Mapped[UUID] = mapped_column(
        ForeignKey("marketing_contacts.id", ondelete="RESTRICT")
    )
    dedupe_key: Mapped[str] = mapped_column(String(200), unique=True)
    operation: Mapped[str] = mapped_column(String(16))
    revision: Mapped[int | None]
    payload: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String(16), default="pending", server_default="pending", index=True
    )
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    lease_id: Mapped[UUID | None]
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider_ref: Mapped[str | None] = mapped_column(String(100))
    error_code: Mapped[str | None] = mapped_column(String(60))


class EventOperation(Base):
    """Durable operator audit. The reference is globally unique; retries replay, conflicts fail."""

    __tablename__ = "event_operations"
    __table_args__ = (
        CheckConstraint(
            "action in ('create','set_catalog','set_rsvps','set_state','set_details')",
            name="ck_event_operation_action",
        ),
        CheckConstraint("result in ('applied','noop')", name="ck_event_operation_result"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    reference: Mapped[str] = mapped_column(String(200), unique=True)
    event_id: Mapped[UUID] = mapped_column(ForeignKey("events.id", ondelete="RESTRICT"), index=True)
    action: Mapped[str] = mapped_column(String(16))
    operator: Mapped[str] = mapped_column(String(100))
    fingerprint: Mapped[str] = mapped_column(String(64))
    before: Mapped[str] = mapped_column(Text)
    after: Mapped[str] = mapped_column(Text)
    result: Mapped[str] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PrivacyErasure(Base):
    """Append-only operator erasure ledger. Keyed subject hash and row counts only, never values.

    One reference is one request: a completed erasure replays, a refusal may be retried under
    the same reference, and the same reference for another subject is a conflict."""

    __tablename__ = "privacy_erasures"
    __table_args__ = (
        CheckConstraint(
            "mode in ('deleted','anonymized','refused')", name="ck_privacy_erasure_mode"
        ),
        CheckConstraint(
            "(mode = 'refused') = (completed_at IS NULL AND refusal_reason IS NOT NULL)",
            name="ck_privacy_erasure_outcome",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    subject_hash: Mapped[str] = mapped_column(String(64), index=True)
    person_id: Mapped[UUID | None] = mapped_column(ForeignKey("people.id", ondelete="SET NULL"))
    mode: Mapped[str] = mapped_column(String(16))
    refusal_reason: Mapped[str | None] = mapped_column(String(60))
    operator: Mapped[str] = mapped_column(String(100))
    reference: Mapped[str] = mapped_column(String(200), unique=True)
    counts: Mapped[str] = mapped_column(Text)
    provider_followup: Mapped[str | None] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Erasure moment (database clock, end of the transaction); guards compare receipt/link times.
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SaleEligibilityAudit(Base):
    __tablename__ = "sale_eligibility_audits"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    reference: Mapped[str] = mapped_column(String(200), unique=True)
    operator: Mapped[str] = mapped_column(String(100))
    fingerprint: Mapped[str] = mapped_column(String(64))
    changes: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
