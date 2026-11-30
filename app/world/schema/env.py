"""Alembic 使用应用提供的数据库连接。"""

from alembic import context

from app.memory.models import Memory
from app.world.models import Base

connection = context.config.attributes["connection"]
context.configure(connection=connection, target_metadata=Base.metadata)
with context.begin_transaction():
    context.run_migrations()
