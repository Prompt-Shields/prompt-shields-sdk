"""Provider cost reports and invoice reconciliation (#348)

- New tenant table ``provider_costs``: one row per (day, project or
  workspace, line item) of a provider's cost report (OpenAI organization
  costs, Anthropic cost report), pulled with the usage by
  ``collector.provider_costs``. Numbers only. It gets the tenant_isolation
  policy (same SQL as 015) and, if RLS is already enforced on ai_assets,
  enforcement too (same as 020).
- ``cost_reconciliations`` gets the invoice side: ``invoiced_cost``,
  ``invoice_variance_pct`` and ``invoice_flagged`` (false for existing rows).

Numbered 076 by assignment; chained from 074, main's head.
Re-chain onto main's real head at merge if other migrations land first.

Revision ID: 076
Revises: 074
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "076"
down_revision: str | None = "074"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

POLICY = "tenant_isolation"
TABLE = "provider_costs"
RECON = "cost_reconciliations"


def _expr(column: str) -> str:
    return (
        "(coalesce(current_setting('app.rls_bypass', true), '') <> '' "
        f"OR {column} = nullif(current_setting('app.tenant_id', true), '')::uuid)"
    )


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "tenant_id", UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False
        ),
        sa.Column("provider", sa.Text, nullable=False),
        sa.Column("day", sa.Date, nullable=False),
        sa.Column("project_id", sa.Text),
        sa.Column("line_item", sa.Text, nullable=False),
        sa.Column("model", sa.Text),
        sa.Column("cost_type", sa.Text, nullable=False),
        sa.Column("amount", sa.Numeric(20, 6), nullable=False),
        sa.Column("currency", sa.Text, nullable=False),
        sa.Column("pulled_at", sa.TIMESTAMP(timezone=True), nullable=False),
    )
    op.create_index("ix_provider_costs_tenant_day", TABLE, ["tenant_id", "day"])
    op.execute(
        f"CREATE POLICY {POLICY} ON {TABLE} FOR ALL "
        f"USING {_expr('tenant_id')} WITH CHECK {_expr('tenant_id')}"
    )
    op.execute(
        "DO $$ BEGIN "
        "IF (SELECT relrowsecurity FROM pg_class "
        "WHERE oid = to_regclass('ai_assets')) THEN "
        f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY; "
        f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY; "
        "END IF; END $$"
    )
    op.add_column(RECON, sa.Column("invoiced_cost", sa.Numeric(20, 6)))
    op.add_column(RECON, sa.Column("invoice_variance_pct", sa.Float))
    op.add_column(
        RECON,
        sa.Column("invoice_flagged", sa.Boolean, nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column(RECON, "invoice_flagged")
    op.drop_column(RECON, "invoice_variance_pct")
    op.drop_column(RECON, "invoiced_cost")
    op.drop_table(TABLE)
