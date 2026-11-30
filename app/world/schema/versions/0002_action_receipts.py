"""Persist action receipts and commission state."""

from alembic import op
import sqlalchemy as sa

revision = "0002_action_receipts"
down_revision = "0001_saved_world"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("quests", sa.Column("commission_status", sa.String(16),
                                       nullable=False, server_default="unoffered"))
    with op.batch_alter_table("chat_turns") as batch:
        batch.add_column(sa.Column("request_id", sa.String(64), nullable=True))
        batch.create_unique_constraint("uq_chat_turn_request", ["save_id", "request_id"])

    op.create_table(
        "action_receipts",
        sa.Column("save_id", sa.Integer(), sa.ForeignKey("saves.id"), nullable=False),
        sa.Column("action_id", sa.String(128), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("args_digest", sa.String(64), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("save_id", "action_id"),
    )


def downgrade() -> None:
    op.drop_table("action_receipts")
    with op.batch_alter_table("chat_turns") as batch:
        batch.drop_constraint("uq_chat_turn_request", type_="unique")
        batch.drop_column("request_id")
    op.drop_column("quests", "commission_status")
