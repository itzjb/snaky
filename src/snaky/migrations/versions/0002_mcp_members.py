"""MCP에 연결한 팀원과 팀 코드."""

from __future__ import annotations

from alembic import op

from snaky.core import tables

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TABLES = (tables.mcp_access, tables.mcp_members)


def upgrade() -> None:
    # 새 DB에서는 0001의 create_all이 이미 만들었을 수 있다
    for table in TABLES:
        table.create(bind=op.get_bind(), checkfirst=True)


def downgrade() -> None:
    for table in reversed(TABLES):
        table.drop(bind=op.get_bind(), checkfirst=True)
