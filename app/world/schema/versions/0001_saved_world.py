"""Initialize the Mnemosyne v2 save database."""

from alembic import op
import sqlalchemy as sa

revision = "0001_saved_world"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('memories',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('kind', sa.String(length=32), nullable=False),
        sa.Column('key', sa.String(length=128), nullable=False),
        sa.Column('content_raw', sa.Text(), nullable=False),
        sa.Column('entities', sa.JSON(), nullable=False),
        sa.Column('importance', sa.Integer(), nullable=False),
        sa.Column('source_turn', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('is_active', sa.Boolean(), nullable=False),
        sa.Column('superseded_by', sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint('id')
    )
    op.create_table('players',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('name', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    op.create_table('relationships',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('player_id', sa.Integer(), nullable=False),
        sa.Column('trust', sa.Integer(), nullable=False),
        sa.Column('affection', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['player_id'], ['players.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('player_id')
    )
    op.create_table('saves',
        sa.Column('id', sa.Integer(), autoincrement=False, nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['id'], ['players.id']),
        sa.PrimaryKeyConstraint('id')
    )
    op.create_table('turn_log',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('player_id', sa.Integer(), nullable=False),
        sa.Column('turn', sa.Integer(), nullable=False),
        sa.Column('user_message', sa.Text(), nullable=False),
        sa.Column('npc_reply', sa.Text(), nullable=False),
        sa.Column('tool_name', sa.Text(), nullable=True),
        sa.Column('facts', sa.JSON(), nullable=False),
        sa.Column('trust_delta', sa.Integer(), nullable=False),
        sa.Column('reason', sa.String(length=128), nullable=True),
        sa.Column('model', sa.String(length=64), nullable=True),
        sa.Column('latency_ms', sa.Integer(), nullable=True),
        sa.Column('tokens', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['player_id'], ['players.id']),
        sa.PrimaryKeyConstraint('id')
    )
    op.create_table('browser_sessions',
        sa.Column('token_hash', sa.String(length=64), nullable=False),
        sa.Column('save_id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['save_id'], ['saves.id']),
        sa.PrimaryKeyConstraint('token_hash')
    )
    op.create_index(op.f('ix_browser_sessions_save_id'), 'browser_sessions', ['save_id'], unique=False)
    op.create_table('chat_turns',
        sa.Column('run_id', sa.String(length=64), nullable=False),
        sa.Column('save_id', sa.Integer(), nullable=False),
        sa.Column('round_no', sa.Integer(), nullable=False),
        sa.Column('user_message', sa.Text(), nullable=False),
        sa.Column('npc_reply', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['save_id'], ['saves.id']),
        sa.PrimaryKeyConstraint('run_id'),
        sa.UniqueConstraint('save_id', 'round_no')
    )
    op.create_table('inventory',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('save_id', sa.Integer(), nullable=False),
        sa.Column('item_key', sa.String(length=64), nullable=False),
        sa.Column('item_name', sa.String(length=64), nullable=False),
        sa.Column('holder', sa.String(length=64), nullable=False),
        sa.Column('quantity', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['save_id'], ['saves.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('save_id', 'item_key')
    )
    op.create_table('quests',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('save_id', sa.Integer(), nullable=False),
        sa.Column('quest_key', sa.String(length=64), nullable=False),
        sa.Column('title', sa.String(length=128), nullable=False),
        sa.Column('stage', sa.Integer(), nullable=False),
        sa.Column('clues', sa.JSON(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['save_id'], ['saves.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('save_id', 'quest_key')
    )


def downgrade() -> None:
    op.drop_table('quests')
    op.drop_table('inventory')
    op.drop_table('chat_turns')
    op.drop_index(op.f('ix_browser_sessions_save_id'), table_name='browser_sessions')
    op.drop_table('browser_sessions')
    op.drop_table('turn_log')
    op.drop_table('saves')
    op.drop_table('relationships')
    op.drop_table('players')
    op.drop_table('memories')
