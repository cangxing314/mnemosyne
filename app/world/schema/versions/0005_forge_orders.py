"""Add forge stock and work orders."""

from alembic import op
import sqlalchemy as sa

revision = "0005_forge_orders"
down_revision = "0004_afu_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "forge_stock",
        sa.Column("save_id", sa.Integer(), sa.ForeignKey("saves.id"), primary_key=True, autoincrement=False),
        sa.Column("available_iron", sa.Integer(), nullable=False),
        sa.Column("reserved_iron", sa.Integer(), nullable=False),
        sa.Column("pending_quote_id", sa.String(128)),
    )
    op.create_table(
        "forge_orders",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("save_id", sa.Integer(), sa.ForeignKey("saves.id"), nullable=False),
        sa.Column("work_key", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("delivery_day", sa.Integer(), nullable=False),
        sa.Column("price", sa.Integer(), nullable=False),
        sa.Column("quote_id", sa.String(128)),
        sa.UniqueConstraint("save_id", "quote_id", name="uq_forge_order_quote"),
    )
    op.create_index("ix_forge_orders_save_id", "forge_orders", ["save_id"])


def downgrade() -> None:
    op.drop_table("forge_orders")
    op.drop_table("forge_stock")
