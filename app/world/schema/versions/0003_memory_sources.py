"""Store memory evidence, conversation context and durable index jobs."""

from alembic import op
import sqlalchemy as sa

from app.memory.models import Vector1024

revision = "0003_memory_sources"
down_revision = "0002_action_receipts"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.create_table(
        "memory_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("save_id", sa.Integer(), sa.ForeignKey("saves.id"), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("request_key", sa.String(128), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("round_no", sa.Integer()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("save_id", "kind", "request_key", name="uq_memory_event_request"),
    )
    op.create_index("ix_memory_events_save_id", "memory_events", ["save_id"])
    with op.batch_alter_table("memories") as batch:
        batch.add_column(sa.Column("source_event_id", sa.Integer()))
        batch.add_column(sa.Column("source_quote", sa.Text()))
        batch.create_foreign_key("fk_memories_source_event", "memory_events", ["source_event_id"], ["id"])
    op.create_table(
        "memory_index",
        sa.Column("memory_id", sa.Integer(), sa.ForeignKey("memories.id"), primary_key=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(), nullable=False),
        sa.Column("lease_token", sa.String(32)),
        sa.Column("last_error", sa.String(128)),
        sa.Column("embedding", sa.JSON(none_as_null=True).with_variant(Vector1024(), "postgresql")),
    )
    op.create_index("ix_memory_index_due", "memory_index", ["state", "available_at"])
    utc_now = ("CURRENT_TIMESTAMP AT TIME ZONE 'UTC'"
               if op.get_bind().dialect.name == "postgresql" else "CURRENT_TIMESTAMP")
    op.execute(f"""
        INSERT INTO memory_index (memory_id, state, attempts, available_at)
        SELECT id, 'pending', 0, {utc_now} FROM memories WHERE is_active
    """)
    op.add_column("chat_turns", sa.Column("conversation_key", sa.String(64)))
    op.execute("""
        UPDATE chat_turns SET conversation_key = (
            SELECT MIN(token_hash) FROM browser_sessions WHERE browser_sessions.save_id = chat_turns.save_id
        )
    """)


def downgrade():
    op.drop_column("chat_turns", "conversation_key")
    op.drop_index("ix_memory_index_due", table_name="memory_index")
    op.drop_table("memory_index")
    with op.batch_alter_table("memories") as batch:
        batch.drop_constraint("fk_memories_source_event", type_="foreignkey")
        batch.drop_column("source_quote")
        batch.drop_column("source_event_id")
    op.drop_index("ix_memory_events_save_id", table_name="memory_events")
    op.drop_table("memory_events")
