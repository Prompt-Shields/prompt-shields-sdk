"""Routing learner cold-start prior field on usage events

Adds a nullable column to ai_usage_events for the field the SDK router sends
when the routing learner's cold-start prior (#34,
prompt_shields.learner_prior) decided a call in auto mode:

- route_learner_prior: the prior's prior_version (lp1-<16 hex>). The call's
  route_learner_mode is "prior" when the prior moved it off the route
  policy's pick, "policy" when it kept the pick, or "explore".

Metadata only: no prompt or response content. No new table: ai_usage_events
already has its tenant_isolation policy (015) and is in the erasure order.
Nullable with no default, so existing rows and old events are unaffected.

Revision ID: 077
Revises: 076
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "077"
down_revision: str | None = "076"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("ai_usage_events", sa.Column("route_learner_prior", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("ai_usage_events", "route_learner_prior")
