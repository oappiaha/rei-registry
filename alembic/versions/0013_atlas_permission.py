"""Explicit account-level city sharing, hidden by default."""

import sqlalchemy as sa

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("people", sa.Column("atlas_city", sa.String(40), nullable=True))
    op.add_column(
        "people", sa.Column("atlas_visible", sa.Boolean(), nullable=False, server_default="false")
    )


def downgrade():
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM people WHERE atlas_city IS NOT NULL OR atlas_visible)"
        )
    ):
        raise RuntimeError(
            "Cannot discard Atlas preferences; explicitly archive and clear them first"
        )
    op.drop_column("people", "atlas_visible")
    op.drop_column("people", "atlas_city")
