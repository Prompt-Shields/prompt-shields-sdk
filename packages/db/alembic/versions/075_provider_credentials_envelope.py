"""Provider admin keys move onto the credential vault's KEK providers (#342)

Adds to ``provider_credentials``:

  - ``wrapped_dek``: the row's own data key, wrapped by the key-encryption
    key of a ``collector.kms`` provider (``PS_CREDENTIAL_KEK_PROVIDER``),
    for envelope-sealed rows (``secret_ciphertext`` ``"e1."``);
  - ``kek_ref``: the KEK that wrapped it;
  - ``rewrapped_at``: when ``provider_credentials rewrap`` last moved the
    data key to another KEK.

All nullable: existing rows stay sealed with the ``PS_WEBHOOK_SECRET_KEYS``
keyring (``"v2."``, both columns NULL) and keep opening until
``python -m collector.provider_credentials migrate`` (or the next usage
pull, once a KEK is configured) moves them. A check constraint keeps
``wrapped_dek`` and ``kek_ref`` set or unset together. No RLS change: the
table already has its policy.

Downgrade refuses while envelope-sealed rows exist (they would no longer
open); delete or re-store those credentials first.

Numbered 075 by assignment; chained from 067 (main's head).
Re-chain onto main's real head at merge.

Revision ID: 075
Revises: 067
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "075"
down_revision: str | None = "067"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "provider_credentials"
CHECK = "ck_provider_credentials_envelope"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("wrapped_dek", sa.Text(), nullable=True))
    op.add_column(TABLE, sa.Column("kek_ref", sa.Text(), nullable=True))
    op.add_column(
        TABLE, sa.Column("rewrapped_at", sa.TIMESTAMP(timezone=True), nullable=True)
    )
    op.create_check_constraint(CHECK, TABLE, "(wrapped_dek IS NULL) = (kek_ref IS NULL)")


def downgrade() -> None:
    bind = op.get_bind()
    sealed = bind.execute(
        sa.text(f"SELECT count(*) FROM {TABLE} WHERE wrapped_dek IS NOT NULL")
    ).scalar_one()
    if sealed:
        raise RuntimeError(
            f"{sealed} provider credential(s) are sealed under a KEK and would no "
            "longer open after this downgrade; delete or re-store them first"
        )
    op.drop_constraint(CHECK, TABLE, type_="check")
    op.drop_column(TABLE, "rewrapped_at")
    op.drop_column(TABLE, "kek_ref")
    op.drop_column(TABLE, "wrapped_dek")
