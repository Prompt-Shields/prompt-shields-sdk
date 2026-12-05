"""credential.expiring webhook bookkeeping on inference credentials (#342)

Adds ``inference_credentials.expiry_notice_days`` (the smallest notice, in
days before expiry, already sent) and ``expiry_notice_for`` (the
``expires_at`` it was sent for), so the scheduled
``credential_vault expiry-check`` sends each notice (14 and 3 days ahead
by default) once per expiry. Both nullable; existing rows start with no
notice sent. No RLS change: the table already has its policy.

Numbered 070 by assignment; chained from 059, main's head when written.
Re-chain onto main's real head at merge.

Revision ID: 070
Revises: 059
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "070"
down_revision: str | None = "059"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "inference_credentials"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("expiry_notice_days", sa.SmallInteger(), nullable=True))
    op.add_column(
        TABLE, sa.Column("expiry_notice_for", sa.TIMESTAMP(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column(TABLE, "expiry_notice_for")
    op.drop_column(TABLE, "expiry_notice_days")
