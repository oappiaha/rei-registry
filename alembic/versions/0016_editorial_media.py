"""Original video uploads and World/TV presentation metadata."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "editorial_media",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "owner_id", sa.Uuid(), sa.ForeignKey("people.id", ondelete="RESTRICT"), nullable=False
        ),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("filename", sa.String(200), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("received", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("duration", sa.Float(), nullable=False),
        sa.Column("error", sa.String(300), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("owner_id", "fingerprint", name="uq_editorial_media_fingerprint"),
        sa.CheckConstraint(
            "size > 0 AND received >= 0 AND received <= size", name="ck_editorial_media_bytes"
        ),
        sa.CheckConstraint(
            "status IN ('uploading','queued','processing','ready','failed','cancelled')",
            name="ck_editorial_media_status",
        ),
    )
    op.create_index("ix_editorial_media_status", "editorial_media", ["status"])
    op.add_column(
        "editorial_entries",
        sa.Column("media_id", sa.Uuid(), sa.ForeignKey("editorial_media.id", ondelete="RESTRICT")),
    )
    op.add_column(
        "editorial_entries", sa.Column("details", JSONB(), server_default="{}", nullable=False)
    )


def downgrade():
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS(SELECT 1 FROM editorial_media) OR EXISTS(SELECT 1 FROM editorial_entries WHERE details != '{}'::jsonb)"
        )
    ):
        raise RuntimeError("Cannot discard saved media or presentation metadata")
    op.drop_column("editorial_entries", "media_id")
    op.drop_column("editorial_entries", "details")
    op.drop_table("editorial_media")
