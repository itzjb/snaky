"""Discord를 메시지 한 건씩이 아니라 정리본으로 검색하고 위키에 쓰게 바꾼다."""

from __future__ import annotations

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 새 DB에서는 0001의 create_all이 이미 만들었을 수 있다
    op.execute("ALTER TABLE items ADD COLUMN IF NOT EXISTS digested boolean NOT NULL DEFAULT false")
    op.execute(
        "DELETE FROM chunks WHERE owner_type = 'item' AND owner_ref IN"
        " (SELECT 's' || id FROM items WHERE source = 'discord' AND kind = 'message')"
    )
    op.execute(
        "DELETE FROM jobs WHERE status <> 'done' AND (payload->>'episode_id')::int IN"
        " (SELECT id FROM episodes WHERE source = 'discord')"
    )
    # 남겨 두면 위키를 다시 만들 때 메시지를 그대로 읽는다. 원본 메시지는 items에 있다
    op.execute("DELETE FROM episodes WHERE source = 'discord'")


def downgrade() -> None:
    op.drop_column("items", "digested")
