"""Store typed Afu evidence, courier progress, and decision traces."""

from alembic import op
import sqlalchemy as sa

revision = "0004_afu_evidence"
down_revision = "0003_memory_sources"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("quests", sa.Column("letter_status", sa.String(16), nullable=False, server_default="not_sent"))
    op.create_table(
        "quest_clues",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("save_id", sa.Integer(), sa.ForeignKey("saves.id"), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("subject", sa.String(32), nullable=False),
        sa.Column("direction", sa.String(32)),
        sa.Column("quote", sa.Text(), nullable=False),
        sa.Column("source_event_id", sa.Integer(), sa.ForeignKey("memory_events.id"), nullable=False),
        sa.Column("correction_event_id", sa.Integer(), sa.ForeignKey("memory_events.id")),
        sa.Column("supports_direction", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("save_id", "fingerprint", name="uq_quest_clue_fingerprint"),
    )
    op.add_column("turn_log", sa.Column("request_id", sa.String(64)))
    op.add_column("turn_log", sa.Column("decision", sa.JSON()))


def downgrade() -> None:
    op.drop_column("turn_log", "decision")
    op.drop_column("turn_log", "request_id")
    op.drop_table("quest_clues")
    op.drop_column("quests", "letter_status")
