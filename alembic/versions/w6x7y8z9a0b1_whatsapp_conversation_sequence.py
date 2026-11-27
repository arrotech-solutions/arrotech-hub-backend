"""conversation sequence fields for WhatsApp FIFO

Revision ID: w6x7y8z9a0b1
Revises: v5w6x7y8z9a0
Create Date: 2026-11-28 01:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = "w6x7y8z9a0b1"
down_revision = "v5w6x7y8z9a0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "processed_webhook_messages",
        sa.Column("sender_wa_id", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "processed_webhook_messages",
        sa.Column("conversation_sequence", sa.BigInteger(), nullable=True),
    )
    op.create_index(
        "ix_processed_webhook_conv_seq",
        "processed_webhook_messages",
        ["user_id", "phone_number_id", "sender_wa_id", "conversation_sequence"],
    )


def downgrade() -> None:
    op.drop_index("ix_processed_webhook_conv_seq", table_name="processed_webhook_messages")
    op.drop_column("processed_webhook_messages", "conversation_sequence")
    op.drop_column("processed_webhook_messages", "sender_wa_id")