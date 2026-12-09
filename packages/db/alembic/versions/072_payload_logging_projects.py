"""Per-project payload logging and refused calls in call_payloads (#352)

Adds ``projects.payload_logging`` (a project's own payload logging setting,
which replaces the tenant's for the project's calls; NULL inherits it),
``call_payloads.project_id`` (the call's project, as the gateway took it
from the caller's virtual key) and ``call_payloads.refused_by`` (the
gateway refused the call before it ran: ``guardrails``, ``budget`` or
``rate_limit``), with a check that a refused call's row holds no content.

No new table: ``projects`` and ``call_payloads`` already have row-level
security, tenant teardown and (for payloads) erasure by end user.
Downgrade drops the columns (project settings are lost; refused rows stay
as metadata rows).

Revision ID: 072
Revises: 074
Create Date: 2026-12-09

Chained from main's head (074); re-chain at merge if another migration
lands first.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "072"
down_revision: str | None = "074"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECK = "ck_call_payloads_refused_metadata"


def upgrade() -> None:
    op.add_column("projects", sa.Column("payload_logging", postgresql.JSONB))
    op.add_column("call_payloads", sa.Column("project_id", postgresql.UUID(as_uuid=True)))
    op.add_column("call_payloads", sa.Column("refused_by", sa.Text))
    op.create_check_constraint(
        CHECK,
        "call_payloads",
        "refused_by IS NULL OR (refused_by IN ('guardrails', 'budget', 'rate_limit') "
        "AND mode = 'metadata' AND ciphertext IS NULL AND object_key IS NULL)",
    )


def downgrade() -> None:
    op.drop_constraint(CHECK, "call_payloads", type_="check")
    op.drop_column("call_payloads", "refused_by")
    op.drop_column("call_payloads", "project_id")
    op.drop_column("projects", "payload_logging")
