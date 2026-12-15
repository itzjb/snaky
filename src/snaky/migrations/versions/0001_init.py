"""초기 스키마."""

from __future__ import annotations

from alembic import op

from snaky.core import tables

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    tables.metadata.create_all(bind=op.get_bind())


def downgrade() -> None:
    tables.metadata.drop_all(bind=op.get_bind())
    op.execute("DROP EXTENSION IF EXISTS pg_trgm")
    op.execute("DROP EXTENSION IF EXISTS vector")
