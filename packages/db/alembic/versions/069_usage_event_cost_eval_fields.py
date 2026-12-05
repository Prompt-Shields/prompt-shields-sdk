"""Price catalog version, cost breakdown and shadow-eval score on usage events

Adds the last PRD 0001 §7.12 per-call fields (#25) to ai_usage_events as
nullable columns. Until now the collector dropped them (counted in
ignored_fields):

- price_catalog_version: the price catalog version the cost was computed
  from (the SDK's catalog_version, e.g. "2026-11-24"), so a cost can be
  traced to the prices that produced it.
- cost_breakdown: the call's cost split by component, as a JSONB object of
  short snake_case component names (input, output, cache_read, ...) to USD
  amounts. Numbers only.
- shadow_eval_score: the shadow evaluation's quality score for the call, in
  [0, 1], when the call was sampled for one.

The other §7.12 fields already have a home: 017 (cost_source), 025 (route,
sensitivity, served and savings fields), 027 (call_id; explicit feedback
scores live in call_feedback, keyed by call_id), 028 (outcome_signals), 031
(budget_state) and 033 (learner version; "explored" is
route_learner_mode = 'explore').

Metadata only: no prompt or response content. No new table: ai_usage_events
already has its tenant_isolation policy (015) and is in the erasure order.
All columns are nullable with no default, so existing rows and old events
are unaffected.

Revision ID: 069
Revises: 063
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "069"
down_revision: str | None = "063"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COST_EVAL_EVENT_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("price_catalog_version", sa.Text()),
    ("cost_breakdown", JSONB()),
    ("shadow_eval_score", sa.Numeric(7, 6)),
)


def upgrade() -> None:
    for name, type_ in COST_EVAL_EVENT_COLUMNS:
        op.add_column("ai_usage_events", sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    for name, _ in reversed(COST_EVAL_EVENT_COLUMNS):
        op.drop_column("ai_usage_events", name)
