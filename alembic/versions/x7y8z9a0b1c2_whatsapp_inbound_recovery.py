"""whatsapp inbound recovery and DLQ fields

Revision ID: x7y8z9a0b1c2
Revises: w6x7y8z9a0b1
Create Date: 2026-11-28 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = "x7y8z9a0b1c2"
down_revision = "w6x7y8z9a0b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "processed_webhook_messages",
        sa.Column("recovery_attempts", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "processed_webhook_messages",
        sa.Column("dead_letter_reason", sa.String(length=256), nullable=True),
    )
    op.add_column(
        "processed_webhook_messages",
        sa.Column("inbound_snapshot", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("processed_webhook_messages", "inbound_snapshot")
    op.drop_column("processed_webhook_messages", "dead_letter_reason")
    op.drop_column("processed_webhook_messages", "recovery_attempts")