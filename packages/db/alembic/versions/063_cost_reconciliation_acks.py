"""Cost reconciliation acknowledgements, list cost, admin:costs (#348)

- ``cost_reconciliations`` gets ``flagged_at`` (when the row last became
  flagged: the ``cost.reconciliation_gap`` webhook event is keyed on it),
  ``acknowledged_at`` and ``acknowledged_by`` (the credential that
  acknowledged the gap, ``partner:<id>`` or ``admin_token:<id>``, never a
  person). Rows flagged before this migration get ``flagged_at`` =
  ``updated_at``.
- ``ai_usage_events`` gets ``list_cost``: the catalog list price of a call
  whose ``cost`` is a negotiated price (#348), so the FOCUS export can
  report a true ``ListCost``. NULL when ``cost`` is itself the list price,
  or the list price is not known.
- The new admin scope ``admin:costs`` (cost reconciliation over the tenant
  admin API) is granted to every admin token that holds all twelve admin
  scopes that existed before it (as 044 and 059 did): those tokens were
  full admin and stay full admin. Narrower tokens are unchanged.

Downgrade removes the scope from every token and drops the columns.

Revision ID: 063
Revises: 059
Create Date: 2026-12-05

Chained from main's head (059); re-chain at merge if another migration
lands first.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "063"
down_revision: str | None = "059"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "cost_reconciliations"
NEW_SCOPE = "admin:costs"
# Every admin scope before admin:costs (frozen here).
PREVIOUS_SCOPES = (
    "admin:read",
    "admin:keys",
    "admin:tokens",
    "admin:provider-credentials",
    "admin:webhooks",
    "admin:partners",
    "admin:registry",
    "admin:privacy",
    "admin:members",
    "admin:policies",
    "admin:inference-credentials",
    "admin:virtual-keys",
)


def _bypass() -> None:
    # admin_tokens and cost_reconciliations may be under FORCE ROW LEVEL SECURITY.
    op.execute("SELECT set_config('app.rls_bypass', 'migration-063', true)")


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("flagged_at", sa.TIMESTAMP(timezone=True)))
    op.add_column(TABLE, sa.Column("acknowledged_at", sa.TIMESTAMP(timezone=True)))
    op.add_column(TABLE, sa.Column("acknowledged_by", sa.Text))
    op.add_column("ai_usage_events", sa.Column("list_cost", sa.Numeric(10, 6)))
    _bypass()
    op.execute(f"UPDATE {TABLE} SET flagged_at = updated_at WHERE flagged")
    previous = ",".join(PREVIOUS_SCOPES)
    op.execute(
        f"UPDATE admin_tokens SET scopes = array_append(scopes, '{NEW_SCOPE}') "
        f"WHERE scopes @> '{{{previous}}}'::text[] "
        f"AND NOT ('{NEW_SCOPE}' = ANY(scopes))"
    )


def downgrade() -> None:
    _bypass()
    op.execute(
        f"UPDATE admin_tokens SET scopes = array_remove(scopes, '{NEW_SCOPE}') "
        f"WHERE '{NEW_SCOPE}' = ANY(scopes)"
    )
    op.drop_column("ai_usage_events", "list_cost")
    op.drop_column(TABLE, "acknowledged_by")
    op.drop_column(TABLE, "acknowledged_at")
    op.drop_column(TABLE, "flagged_at")
