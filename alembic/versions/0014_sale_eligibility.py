"""Reversible unit sale exclusion without changing physical identity or lifecycle."""

import sqlalchemy as sa

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "vessels", sa.Column("sale_eligible", sa.Boolean(), nullable=False, server_default="true")
    )
    op.add_column("vessels", sa.Column("sale_exclusion_reason", sa.String(500)))
    op.create_check_constraint(
        "ck_sale_exclusion",
        "vessels",
        "(sale_eligible AND sale_exclusion_reason IS NULL) OR "
        "(NOT sale_eligible AND length(trim(sale_exclusion_reason)) > 0 "
        "AND sale_exclusion_reason IS NOT NULL)",
    )
    op.create_table(
        "sale_eligibility_audits",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("reference", sa.String(200), nullable=False, unique=True),
        sa.Column("operator", sa.String(100), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("changes", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


def downgrade():
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM sale_eligibility_audits) OR EXISTS (SELECT 1 FROM vessels WHERE NOT sale_eligible)"
        )
    ):
        raise RuntimeError("Cannot discard sale exclusions or their audit history")
    op.drop_table("sale_eligibility_audits")
    op.drop_constraint("ck_sale_exclusion", "vessels")
    op.drop_column("vessels", "sale_exclusion_reason")
    op.drop_column("vessels", "sale_eligible")
