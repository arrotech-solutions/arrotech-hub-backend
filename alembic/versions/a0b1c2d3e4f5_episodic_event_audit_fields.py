"""episodic event audit fields

Revision ID: a0b1c2d3e4f5
Revises: z9a0b1c2d3e4
Create Date: 2026-11-28 15:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = "a0b1c2d3e4f5"
down_revision = "z9a0b1c2d3e4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "commerce_episodic_events",
        sa.Column("turn_id", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "commerce_episodic_events",
        sa.Column("sender", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "commerce_episodic_events",
        sa.Column("phone_number_id", sa.String(length=32), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("commerce_episodic_events", "phone_number_id")
    op.drop_column("commerce_episodic_events", "sender")
    op.drop_column("commerce_episodic_events", "turn_id")