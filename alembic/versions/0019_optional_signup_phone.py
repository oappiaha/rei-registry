"""Optional international phone on verified accounts and pending signup links."""

import sqlalchemy as sa

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("people", sa.Column("phone", sa.String(16), nullable=True))
    op.add_column("magic_links", sa.Column("pending_phone", sa.String(16), nullable=True))


def downgrade():
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS(SELECT 1 FROM people WHERE phone IS NOT NULL) "
            "OR EXISTS(SELECT 1 FROM magic_links WHERE pending_phone IS NOT NULL)"
        )
    ):
        raise RuntimeError("Cannot discard collected phone numbers")
    op.drop_column("magic_links", "pending_phone")
    op.drop_column("people", "phone")
