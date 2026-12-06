"""whatsapp inbound event fields on processed_webhook_messages

Revision ID: v5w6x7y8z9a0
Revises: u4v5w6x7y8z9
Create Date: 2026-11-28 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = "v5w6x7y8z9a0"
down_revision = "u4v5w6x7y8z9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "processed_webhook_messages",
        sa.Column("phone_number_id", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "processed_webhook_messages",
        sa.Column("payload_ref", sa.String(length=256), nullable=True),
    )
    op.add_column(
        "processed_webhook_messages",
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("processed_webhook_messages", "received_at")
    op.drop_column("processed_webhook_messages", "payload_ref")
    op.drop_column("processed_webhook_messages", "phone_number_id")