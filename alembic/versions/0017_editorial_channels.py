"""Editable broadcast channels with stable numbers and links."""

import sqlalchemy as sa

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None
SEEDS = [
    ("infomercials", "Infomercials", "infinity pockets. call now.", "#8fa53a"),
    ("vignettes", "The Vignettes", "do you know where you're going?", "#9a9c9a"),
    ("inside-my-rei", "Inside My Rei", "what carriers carry", "#96683a"),
    ("surveillance", "Surveillance", "people, when no one is watching", "#6f7b9a"),
    ("everywhere-runway", "Everywhere Runway", "the sidewalk is the show", "#e86a2c"),
    ("breaking-news", "Breaking News", "the breakfast club", "#c7271e"),
]


def upgrade():
    table = op.create_table(
        "editorial_channels",
        sa.Column("key", sa.String(40), primary_key=True),
        sa.Column("number", sa.Integer(), nullable=False, unique=True),
        sa.Column("label", sa.String(60), nullable=False),
        sa.Column("name_key", sa.String(120), nullable=False, unique=True),
        sa.Column("tagline", sa.String(160), nullable=False),
        sa.Column("color", sa.String(7), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("updated_by", sa.String(254), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("number BETWEEN 1 AND 99", name="ck_editorial_channel_number"),
        sa.CheckConstraint("version > 0", name="ck_editorial_channel_version"),
    )
    op.bulk_insert(
        table,
        [
            {
                "key": k,
                "number": i + 1,
                "label": n,
                "name_key": n.casefold(),
                "tagline": t,
                "color": c,
                "version": 1,
                "updated_by": "migration",
            }
            for i, (k, n, t, c) in enumerate(SEEDS)
        ],
    )


def downgrade():
    rows = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT key,number,label,tagline,color,version FROM editorial_channels ORDER BY number"
            )
        )
        .all()
    )
    expected = [(k, i + 1, n, t, c, 1) for i, (k, n, t, c) in enumerate(SEEDS)]
    if [tuple(r) for r in rows] != expected:
        raise RuntimeError("Cannot discard added or edited channels")
    op.drop_table("editorial_channels")
