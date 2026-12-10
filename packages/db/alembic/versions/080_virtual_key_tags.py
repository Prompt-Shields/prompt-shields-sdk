"""Cost tags pinned on a virtual key (#347)

Adds ``virtual_keys.tags`` (JSONB ``{key: value}``, at most 20 cost tags
validated like X-PS-Tags: collector/virtual_keys.py ``validate_tags``;
NULL = none) and ``virtual_keys.allow_caller_tags`` (boolean, default
true: the caller's own X-PS-Tags are merged under the key's tags; false:
they are dropped). The gateway stamps the key's tags on every call made
with the key, so a caller cannot change or remove them. The table keeps
its RLS policy from 059. Downgrade drops both columns.

Revision ID: 080
Revises: 072
Create Date: 2026-12-10

Chained from 072 (payload logging per project); ids are not in order.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "080"
down_revision: str | None = "072"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "virtual_keys"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("tags", postgresql.JSONB, nullable=True))
    op.add_column(
        TABLE,
        sa.Column(
            "allow_caller_tags", sa.Boolean, nullable=False, server_default=sa.text("true")
        ),
    )


def downgrade() -> None:
    op.drop_column(TABLE, "allow_caller_tags")
    op.drop_column(TABLE, "tags")
