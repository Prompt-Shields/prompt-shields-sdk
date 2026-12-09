"""Cloud region and endpoint scope on usage events (#388)

- ai_usage_events.region: the cloud region a Claude call on Vertex AI or
  Bedrock ran in, as the SDK and gateway send it (until now it only fed the
  data-flow graph).
- ai_usage_events.endpoint_scope: "global" or "regional", the pricing input
  for the regional-endpoint premium.

Both arrive on /ingest/events and on OTLP spans (``cloud.region``,
``ps.endpoint_scope``). Columns on a table that already has its
tenant_isolation policy and is in the erasure order; neither holds user
data. Nullable with no default: existing rows are unaffected.

Numbered 074 by assignment; chained from main's head (067).

Revision ID: 074
Revises: 067
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "074"
down_revision: str | None = "067"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = ("region", "endpoint_scope")


def upgrade() -> None:
    for name in COLUMNS:
        op.add_column("ai_usage_events", sa.Column(name, sa.Text(), nullable=True))


def downgrade() -> None:
    for name in reversed(COLUMNS):
        op.drop_column("ai_usage_events", name)
