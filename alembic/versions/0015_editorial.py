"""World stories and Rei TV publishing, independent of event commerce."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "editorial_entries",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("slug", sa.String(120), nullable=False),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("summary", sa.String(320), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("season", sa.String(60), nullable=False),
        sa.Column("channel", sa.String(40), nullable=False),
        sa.Column("video_url", sa.String(500), nullable=False),
        sa.Column("cover_file", sa.String(50), nullable=False),
        sa.Column("cover_alt", sa.String(250), nullable=False),
        sa.Column("gallery_files", JSONB(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("updated_by", sa.String(254), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("kind", "slug", name="uq_editorial_kind_slug"),
        sa.CheckConstraint("kind IN ('world','tv')", name="ck_editorial_kind"),
        sa.CheckConstraint("status IN ('draft','published')", name="ck_editorial_status"),
        sa.CheckConstraint("version > 0", name="ck_editorial_version"),
    )
    op.create_index("ix_editorial_entries_status", "editorial_entries", ["status"])


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM editorial_entries)")):
        raise RuntimeError("Cannot discard saved editorial content")
    op.drop_table("editorial_entries")
