"""Rate limits and a budget on the virtual key itself (#343)

Adds ``virtual_keys.rate_limits`` (``{rpm?, tpm?, tpd?, concurrency?}``)
and ``virtual_keys.budget`` (a budget.v1 entry without id, scope and
subject: ``{window, limit_usd | limit_tokens, mode, warn_at?}``), both
JSONB and NULL by default (no limits of the key's own). The collector
validates them (collector/virtual_keys.py) and the gateway enforces them on
the key id. The table keeps its RLS policy from 059. Downgrade drops both
columns.

Revision ID: 061
Revises: 063
Create Date: 2026-12-05

Chained from 063 (cost reconciliation, #418); ids are not in order. Was
lands first.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "061"
down_revision: str | None = "063"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "virtual_keys"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("rate_limits", postgresql.JSONB, nullable=True))
    op.add_column(TABLE, sa.Column("budget", postgresql.JSONB, nullable=True))


def downgrade() -> None:
    op.drop_column(TABLE, "budget")
    op.drop_column(TABLE, "rate_limits")
