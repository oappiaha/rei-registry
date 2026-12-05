"""Per-event timezone and durable idempotent operator audit for local event operations."""

import sqlalchemy as sa

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "events",
        sa.Column("timezone", sa.String(64), nullable=False, server_default="America/New_York"),
    )
    op.create_check_constraint("ck_event_timezone", "events", "timezone <> ''")
    op.create_table(
        "event_operations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("reference", sa.String(200), nullable=False, unique=True),
        sa.Column(
            "event_id", sa.Uuid(), sa.ForeignKey("events.id", ondelete="RESTRICT"), nullable=False
        ),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("operator", sa.String(100), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("before", sa.Text(), nullable=False),
        sa.Column("after", sa.Text(), nullable=False),
        sa.Column("result", sa.String(8), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "action in ('create','set_catalog','set_rsvps','set_state')",
            name="ck_event_operation_action",
        ),
        sa.CheckConstraint("result in ('applied','noop')", name="ck_event_operation_result"),
    )
    op.create_index("ix_event_operations_event_id", "event_operations", ["event_id"])


def downgrade():
    connection = op.get_bind()
    if connection.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM event_operations)")):
        raise RuntimeError(
            "0009 downgrade refused: operator audit exists; export/archive explicitly before rollback"
        )
    if connection.scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM events WHERE timezone <> 'America/New_York')")
    ):
        raise RuntimeError(
            "0009 downgrade refused: events outside America/New_York would lose their timezone"
        )
    op.drop_index("ix_event_operations_event_id", table_name="event_operations")
    op.drop_table("event_operations")
    op.drop_constraint("ck_event_timezone", "events", type_="check")
    op.drop_column("events", "timezone")
