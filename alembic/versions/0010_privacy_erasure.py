"""Operator privacy erasure: person tombstone marker and append-only erasure ledger."""

import sqlalchemy as sa

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("people", sa.Column("erased_at", sa.DateTime(timezone=True)))
    op.create_table(
        "privacy_erasures",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("subject_hash", sa.String(64), nullable=False),
        sa.Column("person_id", sa.Uuid(), sa.ForeignKey("people.id", ondelete="SET NULL")),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("refusal_reason", sa.String(60)),
        sa.Column("operator", sa.String(100), nullable=False),
        sa.Column("reference", sa.String(200), nullable=False, unique=True),
        sa.Column("counts", sa.Text(), nullable=False),
        sa.Column("provider_followup", sa.String(60)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "mode in ('deleted','anonymized','refused')", name="ck_privacy_erasure_mode"
        ),
        sa.CheckConstraint(
            "(mode = 'refused') = (completed_at IS NULL AND refusal_reason IS NOT NULL)",
            name="ck_privacy_erasure_outcome",
        ),
    )
    op.create_index("ix_privacy_erasures_subject_hash", "privacy_erasures", ["subject_hash"])


def downgrade():
    connection = op.get_bind()
    if connection.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM privacy_erasures)")) or (
        connection.scalar(
            sa.text("SELECT EXISTS (SELECT 1 FROM people WHERE erased_at IS NOT NULL)")
        )
    ):
        raise RuntimeError(
            "0010 downgrade refused: erasure ledger or tombstones exist; "
            "export/archive explicitly before rollback"
        )
    op.drop_index("ix_privacy_erasures_subject_hash", table_name="privacy_erasures")
    op.drop_table("privacy_erasures")
    op.drop_column("people", "erased_at")
