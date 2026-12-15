"""Storage bucket pinning for virtual keys (#343)

Adds ``virtual_keys.storage_buckets`` (JSONB, NULL = not pinned):
``{"bedrock": "<s3 bucket>", "vertex-ai": "<gcs bucket>"}``. When set for a
provider, the gateway refuses a ``key``-scoped key's upload or batch that
names another bucket for that provider, and uses the pinned bucket when the
caller names none. Existing keys get NULL (behaviour unchanged). Downgrade
drops the column.

Revision ID: 082
Revises: 081
Create Date: 2026-12-15

Chained from main's head (081); re-chain at merge if another migration
lands first.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "082"
down_revision: str | None = "081"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "virtual_keys", sa.Column("storage_buckets", postgresql.JSONB, nullable=True)
    )


def downgrade() -> None:
    op.drop_column("virtual_keys", "storage_buckets")
