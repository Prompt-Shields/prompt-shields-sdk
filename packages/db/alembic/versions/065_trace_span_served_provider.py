"""served provider and model on trace spans

Adds trace_spans.served_provider and trace_spans.served_model (#390): the
provider and model that answered a call, from the GenAI span's
``ps.served.provider`` / ``ps.served.model`` attributes (the gateway and the
SDK's ShieldsRouter set them). After a fallback, or with a load-balanced
gateway config, they differ from ``provider`` (``gen_ai.provider.name``,
which names the request's provider and is left as is).

Metadata only, on a table that already has its tenant_isolation policy and
is in the erasure order. Nullable with no default: existing rows and spans
without the attributes are unaffected.

Revision ID: 065
Revises: 059
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "065"
down_revision: str | None = "059"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("trace_spans", sa.Column("served_provider", sa.Text(), nullable=True))
    op.add_column("trace_spans", sa.Column("served_model", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("trace_spans", "served_model")
    op.drop_column("trace_spans", "served_provider")
