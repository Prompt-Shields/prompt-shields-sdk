"""shared-cost allocation rules (#347)

Adds ``cost_allocation_rules``: a tenant's rules for splitting shared
spend (a team, a project, the unallocated spend, a calling service or a
cost tag) across teams or projects, by fixed percentages or in proportion
to their own usage. The collector applies them when the monthly showback
and the FOCUS export are read (collector/cost_allocation.py); events and
rollups are not changed. Ids, names and percentages only.

The new table gets the tenant_isolation policy (same SQL as 015) and, if
RLS is already enforced on ai_assets, enforcement too (same as 020).

Revision ID: 078
Revises: 072
Create Date: 2026-12-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "078"
down_revision: str | None = "072"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

POLICY = "tenant_isolation"
TABLE = "cost_allocation_rules"


def _expr(column: str) -> str:
    return (
        "(coalesce(current_setting('app.rls_bypass', true), '') <> '' "
        f"OR {column} = nullif(current_setting('app.tenant_id', true), '')::uuid)"
    )


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id"),
            nullable=False,
        ),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("description", sa.Text),
        sa.Column("position", sa.Integer, nullable=False, server_default="0"),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("source", postgresql.JSONB, nullable=False),
        sa.Column("method", sa.Text, nullable=False),
        sa.Column("basis", sa.Text),
        sa.Column("target_type", sa.Text, nullable=False),
        sa.Column("targets", postgresql.JSONB, nullable=False, server_default="[]"),
        sa.Column("starts", sa.Text),
        sa.Column("ends", sa.Text),
        sa.Column("created_by", sa.Text),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True)),
        sa.UniqueConstraint("tenant_id", "name", name="uq_cost_allocation_rules_tenant_name"),
        sa.CheckConstraint(
            "method IN ('fixed', 'proportional')", name="ck_cost_allocation_rules_method"
        ),
        sa.CheckConstraint(
            "basis IS NULL OR basis IN ('cost', 'requests', 'tokens')",
            name="ck_cost_allocation_rules_basis",
        ),
        sa.CheckConstraint(
            "target_type IN ('team', 'project')", name="ck_cost_allocation_rules_target_type"
        ),
    )
    op.create_index(
        "ix_cost_allocation_rules_tenant_position", TABLE, ["tenant_id", "position"]
    )

    op.execute(
        f"CREATE POLICY {POLICY} ON {TABLE} FOR ALL "
        f"USING {_expr('tenant_id')} WITH CHECK {_expr('tenant_id')}"
    )
    # Match the enforcement state of the existing tenant tables.
    op.execute(
        "DO $$ BEGIN "
        "IF (SELECT relrowsecurity FROM pg_class "
        "WHERE oid = to_regclass('ai_assets')) THEN "
        f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY; "
        f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY; "
        "END IF; END $$"
    )


def downgrade() -> None:
    op.drop_index("ix_cost_allocation_rules_tenant_position", table_name=TABLE)
    op.drop_table(TABLE)
