"""Cloud platform and pseudonymisation fields; MCP usage salted user hash

- ai_usage_events.model_family, cloud_project, cloud_account (#388): where a
  Claude call on Vertex AI or Bedrock ran, as the SDK sends it.
- ai_usage_events.pseudonymised_entities (#350): how many values the
  gateway replaced with placeholders (a count, never the values).
- usage_rollup_hourly / usage_rollup_daily: model_family, cloud_project and
  cloud_account dimensions for the usage series and showback. Existing
  rollup rows were computed from events that had none of them, so null is
  their correct value: no rebuild needed.
- mcp_tool_usage.user_id_hash (#353): the salted hash of user_hash (as
  ai_usage_events.user_id_hash) so erasure by the stored hash reaches MCP
  usage. Rows written before this migration are filled lazily (on their
  next call, or by an erasure), since the salt never leaves the database
  and is not readable from a migration under row-level security.

Columns on tables that already have their tenant_isolation policy and are
in the erasure order. Nullable with no default: existing rows and events
without the fields are unaffected.

Revision ID: 068
Revises: 063
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "068"
down_revision: str | None = "063"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EVENT_COLUMNS = (
    ("model_family", sa.Text()),
    ("cloud_project", sa.Text()),
    ("cloud_account", sa.Text()),
    ("pseudonymised_entities", sa.Integer()),
)
ROLLUP_COLUMNS = ("model_family", "cloud_project", "cloud_account")
ROLLUP_TABLES = ("usage_rollup_hourly", "usage_rollup_daily")


def upgrade() -> None:
    for name, type_ in EVENT_COLUMNS:
        op.add_column("ai_usage_events", sa.Column(name, type_, nullable=True))
    for table in ROLLUP_TABLES:
        for name in ROLLUP_COLUMNS:
            op.add_column(table, sa.Column(name, sa.Text(), nullable=True))
    op.add_column("mcp_tool_usage", sa.Column("user_id_hash", sa.Text(), nullable=True))
    op.create_index(
        "ix_mcp_tool_usage_tenant_user_id_hash",
        "mcp_tool_usage",
        ["tenant_id", "user_id_hash"],
        postgresql_where=sa.text("user_id_hash IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_mcp_tool_usage_tenant_user_id_hash", table_name="mcp_tool_usage")
    op.drop_column("mcp_tool_usage", "user_id_hash")
    for table in ROLLUP_TABLES:
        for name in reversed(ROLLUP_COLUMNS):
            op.drop_column(table, name)
    for name, _ in reversed(EVENT_COLUMNS):
        op.drop_column("ai_usage_events", name)
