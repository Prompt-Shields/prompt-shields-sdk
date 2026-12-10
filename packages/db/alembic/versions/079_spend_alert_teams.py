"""Team and project on spend anomaly alerts (#347)

Adds ``spend_alerts.team_id`` and ``spend_alerts.project_id``: the team and
project an alert is about, for the new ``team`` and ``project`` groupings of
the spend anomaly job (collector/spend_anomalies.py). A ``team`` alert has
its team; a ``project`` alert has its project and the team its spend was
attributed to that day. Both stay NULL for ``use_case`` and ``asset``
alerts, and for every existing row.

No foreign keys, like ``ai_usage_events.team_id``: an alert outlives a
deleted team or project. An index on (tenant_id, team_id) serves the
Partner API's ``team_id`` filter. No new table: ``spend_alerts`` already has
row-level security, retention and tenant teardown.

Revision ID: 079
Revises: 080
Create Date: 2026-12-10

Chained from main's head (080); re-chain at merge if another migration
lands first.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "079"
down_revision: str | None = "080"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "ix_spend_alerts_tenant_team"


def upgrade() -> None:
    op.add_column("spend_alerts", sa.Column("team_id", postgresql.UUID(as_uuid=True)))
    op.add_column("spend_alerts", sa.Column("project_id", postgresql.UUID(as_uuid=True)))
    op.create_index(
        INDEX,
        "spend_alerts",
        ["tenant_id", "team_id"],
        postgresql_where=sa.text("team_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(INDEX, table_name="spend_alerts")
    op.drop_column("spend_alerts", "project_id")
    op.drop_column("spend_alerts", "team_id")
