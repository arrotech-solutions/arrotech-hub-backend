"""commerce working memory and episodic event tables

Revision ID: z9a0b1c2d3e4
Revises: y8z9a0b1c2d3
Create Date: 2026-11-28 14:40:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "z9a0b1c2d3e4"
down_revision = "y8z9a0b1c2d3"
branch_labels = None
depends_on = None

MEMORY_TABLES = (
    "commerce_working_memory_snapshots",
    "commerce_episodic_events",
)


def _enable_tenant_rls(table: str) -> None:
    op.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY;')
    op.execute(f"""
        CREATE POLICY tenant_isolation ON "{table}"
            USING (
                current_setting('app.bypass_rls', true) = 'true'
                OR user_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
            )
            WITH CHECK (
                current_setting('app.bypass_rls', true) = 'true'
                OR user_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
            );
    """)


def upgrade() -> None:
    op.create_table(
        "commerce_working_memory_snapshots",
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id"),
            primary_key=True,
        ),
        sa.Column("conversation_id", sa.String(length=255), primary_key=True),
        sa.Column("sequence", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("snapshot", sa.JSON(), server_default="{}", nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_commerce_wm_user_conv",
        "commerce_working_memory_snapshots",
        ["user_id", "conversation_id"],
    )

    op.create_table(
        "commerce_episodic_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id"),
            nullable=False,
        ),
        sa.Column("conversation_id", sa.String(length=255), nullable=False),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("provider_message_id", sa.String(length=128), nullable=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=True,
        ),
        sa.UniqueConstraint(
            "user_id",
            "conversation_id",
            "sequence",
            name="uq_commerce_episode_conv_sequence",
        ),
        sa.UniqueConstraint(
            "user_id",
            "provider_message_id",
            name="uq_commerce_episode_inbound_wamid",
        ),
    )
    op.create_index("ix_commerce_episodic_events_user_id", "commerce_episodic_events", ["user_id"])
    op.create_index(
        "ix_commerce_episode_conv_seq",
        "commerce_episodic_events",
        ["user_id", "conversation_id", "sequence"],
    )
    op.create_index(
        "ix_commerce_episodic_events_conversation_id",
        "commerce_episodic_events",
        ["conversation_id"],
    )

    for table in MEMORY_TABLES:
        _enable_tenant_rls(table)


def downgrade() -> None:
    for table in MEMORY_TABLES:
        op.execute(f'DROP POLICY IF EXISTS tenant_isolation ON "{table}";')
        op.execute(f'ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY;')

    op.drop_index("ix_commerce_episodic_events_conversation_id", table_name="commerce_episodic_events")
    op.drop_index("ix_commerce_episode_conv_seq", table_name="commerce_episodic_events")
    op.drop_index("ix_commerce_episodic_events_user_id", table_name="commerce_episodic_events")
    op.drop_table("commerce_episodic_events")

    op.drop_index("ix_commerce_wm_user_conv", table_name="commerce_working_memory_snapshots")
    op.drop_table("commerce_working_memory_snapshots")