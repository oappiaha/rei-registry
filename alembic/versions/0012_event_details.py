"""Nullable end time and explicitly announced private venue."""

import sqlalchemy as sa

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def action_check(extra=""):
    op.create_check_constraint(
        "ck_event_operation_action",
        "event_operations",
        "action in ('create','set_catalog','set_rsvps','set_state'" + extra + ")",
    )


def upgrade():
    op.add_column("events", sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "events", sa.Column("private_venue", sa.String(200), nullable=False, server_default="")
    )
    op.add_column(
        "events", sa.Column("private_location", sa.String(300), nullable=False, server_default="")
    )
    op.add_column(
        "events", sa.Column("venue_announced", sa.Boolean(), nullable=False, server_default="false")
    )
    op.create_check_constraint("ck_event_end", "events", "ends_at IS NULL OR ends_at > starts_at")
    op.drop_constraint("ck_event_operation_action", "event_operations")
    action_check(",'set_details'")


def downgrade():
    conn = op.get_bind()
    if conn.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM events WHERE ends_at IS NOT NULL OR private_venue <> '' OR private_location <> '' OR venue_announced) OR EXISTS (SELECT 1 FROM event_operations WHERE action = 'set_details')"
        )
    ):
        raise RuntimeError("Cannot discard event details or their audit history")
    op.drop_constraint("ck_event_operation_action", "event_operations")
    action_check()
    op.drop_constraint("ck_event_end", "events")
    for column in ("venue_announced", "private_location", "private_venue", "ends_at"):
        op.drop_column("events", column)
