"""Optional public designer notes for colorways and individual pieces."""

import sqlalchemy as sa

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("colorways", "vessels"):
        op.add_column(
            table, sa.Column("designer_notes", sa.Text(), nullable=False, server_default="")
        )


def downgrade():
    conn = op.get_bind()
    for table in ("colorways", "vessels"):
        if conn.scalar(
            sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE designer_notes <> '')")
        ):
            raise RuntimeError("Cannot discard designer notes")
    for table in ("vessels", "colorways"):
        op.drop_column(table, "designer_notes")
