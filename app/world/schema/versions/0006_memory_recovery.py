"""Store grounded summary sources and durable retries for reflection."""

from alembic import op
import sqlalchemy as sa


revision = "0006_memory_recovery"
down_revision = "0005_forge_orders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("memories", sa.Column("summary_sources", sa.JSON(none_as_null=True), nullable=True))
    op.create_table(
        "reflection_retries",
        sa.Column("source_event_id", sa.Integer(), sa.ForeignKey("memory_events.id"), primary_key=True),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("semantic_investigation", sa.Boolean(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(), nullable=False),
        sa.Column("lease_token", sa.String(32)),
        sa.Column("last_error", sa.String(128)),
    )
    op.create_index("ix_reflection_retries_due", "reflection_retries", ["state", "available_at"])
    op.execute("""
        UPDATE memory_index SET state = 'obsolete', lease_token = NULL, embedding = NULL
        WHERE memory_id IN (SELECT id FROM memories WHERE kind = 'summary')
    """)


def downgrade() -> None:
    op.drop_index("ix_reflection_retries_due", table_name="reflection_retries")
    op.drop_table("reflection_retries")
    op.drop_column("memories", "summary_sources")
