"""Optional contact, proof-gated consent and encrypted bounded marketing jobs."""

import sqlalchemy as sa

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "marketing_contacts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("email", sa.String(320), nullable=False, unique=True),
        sa.Column("person_id", sa.Uuid(), sa.ForeignKey("people.id", ondelete="RESTRICT")),
        sa.Column("proven_at", sa.DateTime(timezone=True)),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("allowed", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("provider_id", sa.String(100)),
        sa.Column("provider_state", sa.String(40)),
        sa.Column("observed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("email = lower(email)", name="ck_marketing_email"),
    )
    op.create_table(
        "marketing_consents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "contact_id",
            sa.Uuid(),
            sa.ForeignKey("marketing_contacts.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("choice", sa.String(16), nullable=False),
        sa.Column("purpose", sa.String(40), nullable=False),
        sa.Column("text_version", sa.String(40), nullable=False),
        sa.Column("source", sa.String(40), nullable=False),
        sa.Column("proof_hash", sa.String(64), unique=True),
        sa.Column(
            "captured_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("proven_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("contact_id", "revision", name="uq_marketing_revision"),
    )
    op.create_table(
        "marketing_jobs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "contact_id",
            sa.Uuid(),
            sa.ForeignKey("marketing_contacts.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("dedupe_key", sa.String(200), nullable=False, unique=True),
        sa.Column("operation", sa.String(16), nullable=False),
        sa.Column("revision", sa.Integer()),
        sa.Column("payload", sa.Text()),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_id", sa.Uuid()),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("provider_ref", sa.String(100)),
        sa.Column("error_code", sa.String(60)),
        sa.CheckConstraint(
            "operation in ('profile','purchase','subscribe','unsubscribe')",
            name="ck_marketing_operation",
        ),
        sa.CheckConstraint(
            "status in ('pending','processing','accepted','done','uncertain','blocked','superseded','failed','expired')",
            name="ck_marketing_status",
        ),
        sa.CheckConstraint("attempts >= 0 AND attempts <= 8", name="ck_marketing_attempts"),
    )
    op.create_index("ix_marketing_jobs_status", "marketing_jobs", ["status"])
    op.create_index("ix_marketing_jobs_next_attempt_at", "marketing_jobs", ["next_attempt_at"])


def downgrade():
    connection = op.get_bind()
    if any(
        connection.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table})"))
        for table in ("marketing_jobs", "marketing_consents", "marketing_contacts")
    ):
        raise RuntimeError(
            "0008 downgrade refused: marketing evidence exists; export/archive explicitly before rollback"
        )
    op.drop_table("marketing_jobs")
    op.drop_table("marketing_consents")
    op.drop_table("marketing_contacts")
