"""Payload object storage and per-tenant payload data keys (#352)

Adds ``call_payloads.object_key`` (the object holding a payload's sealed
content when the deployment stores payloads in S3, GCS or Azure Blob
Storage; NULL for content in ``ciphertext``) and ``payload_data_keys``:
per-tenant 256-bit data keys that seal logged payloads, stored only
wrapped by the credential vault's key-encryption key (``kek_ref``, as on
``inference_credentials``). At most one active key per tenant (partial
unique index on ``retired_at IS NULL``).

The new table gets the tenant_isolation policy (same SQL as 015) and, if
RLS is already enforced on ai_assets, enforcement too (same as 020).
Existing payloads keep their keyring-sealed content and keep opening;
``python -m collector.payload_keys reseal-legacy`` moves them to data keys.
Downgrade drops the table and the column, so payloads sealed under data
keys or stored as objects no longer open after a downgrade (there is no
reverse of ``reseal-legacy``).

Revision ID: 066
Revises: 061
Create Date: 2026-12-05

Chained from main's head (061); re-chain at merge if another migration
lands first.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "066"
down_revision: str | None = "061"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

POLICY = "tenant_isolation"
TABLE = "payload_data_keys"


def _expr(column: str) -> str:
    return (
        "(coalesce(current_setting('app.rls_bypass', true), '') <> '' "
        f"OR {column} = nullif(current_setting('app.tenant_id', true), '')::uuid)"
    )


def upgrade() -> None:
    op.add_column("call_payloads", sa.Column("object_key", sa.Text))
    op.create_table(
        TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id"),
            nullable=False,
        ),
        sa.Column("wrapped_dek", sa.Text, nullable=False),
        sa.Column("kek_ref", sa.Text, nullable=False),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("rewrapped_at", sa.TIMESTAMP(timezone=True)),
        sa.Column("retired_at", sa.TIMESTAMP(timezone=True)),
    )
    op.create_index(
        "ux_payload_data_keys_active",
        TABLE,
        ["tenant_id"],
        unique=True,
        postgresql_where=sa.text("retired_at IS NULL"),
    )
    op.create_index("ix_payload_data_keys_kek_ref", TABLE, ["kek_ref"])

    op.execute(
        f"CREATE POLICY {POLICY} ON {TABLE} FOR ALL "
        f"USING {_expr('tenant_id')} WITH CHECK {_expr('tenant_id')}"
    )
    op.execute(
        "DO $$ BEGIN "
        "IF (SELECT relrowsecurity FROM pg_class "
        "WHERE oid = to_regclass('ai_assets')) THEN "
        f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY; "
        f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY; "
        "END IF; END $$"
    )


def downgrade() -> None:
    op.drop_index("ix_payload_data_keys_kek_ref", table_name=TABLE)
    op.drop_index("ux_payload_data_keys_active", table_name=TABLE)
    op.drop_table(TABLE)
    op.drop_column("call_payloads", "object_key")
