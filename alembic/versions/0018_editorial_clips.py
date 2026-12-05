"""Ordered answers within an editorial tape."""

import sqlalchemy as sa

from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "editorial_clips",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "entry_id",
            sa.Uuid(),
            sa.ForeignKey("editorial_entries.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "media_id",
            sa.Uuid(),
            sa.ForeignKey("editorial_media.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("label", sa.String(80), nullable=False),
        sa.Column("included", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("entry_id", "media_id", name="uq_editorial_clip_media"),
        sa.CheckConstraint("position >= 0", name="ck_editorial_clip_position"),
    )
    op.create_index("ix_editorial_clips_entry_id", "editorial_clips", ["entry_id"])
    op.create_index("ix_editorial_clips_media_id", "editorial_clips", ["media_id"])


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM editorial_clips)")):
        raise RuntimeError("Cannot discard tape answers")
    op.drop_table("editorial_clips")
