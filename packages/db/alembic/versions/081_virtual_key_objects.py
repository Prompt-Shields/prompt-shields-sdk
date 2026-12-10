"""Provider object ownership for virtual keys (#343)

Adds ``virtual_key_objects``: which virtual key created each provider
object (file, batch, stored response, fine-tuning job, vector store, ...)
through the gateway, by the id the gateway returned. One owner per
(tenant, object id); deleting the key removes its rows. The table gets the
tenant_isolation policy (same SQL as 059) and, if RLS is already enforced
on ai_assets, enforcement too.

Also adds ``virtual_keys.object_scope`` (``key`` by default: the key reaches
only the objects it created; ``pool``: every object its pool credentials
reach, including objects of unknown owner, as before this migration).
Existing keys get ``key``. Downgrade drops both.

Revision ID: 081
Revises: 072
Create Date: 2026-12-10

Chained from main's head (072); re-chain at merge if another migration
lands first.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "081"
down_revision: str | None = "072"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KEYS = "virtual_keys"
OBJECTS = "virtual_key_objects"
POLICY = "tenant_isolation"

_EXPR = (
    "(coalesce(current_setting('app.rls_bypass', true), '') <> '' "
    "OR tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)"
)


def upgrade() -> None:
    op.add_column(
        KEYS, sa.Column("object_scope", sa.Text, nullable=False, server_default="key")
    )
    op.create_check_constraint(
        "ck_virtual_keys_object_scope", KEYS, "object_scope IN ('key', 'pool')"
    )
    op.create_table(
        OBJECTS,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id"),
            nullable=False,
        ),
        sa.Column(
            "virtual_key_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("virtual_keys.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("object_id", sa.Text, nullable=False),
        sa.Column("object_type", sa.Text, nullable=False),
        sa.Column("provider", sa.Text),
        sa.Column("credential_id", postgresql.UUID(as_uuid=True)),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "object_id", name="uq_virtual_key_objects_object"),
    )
    op.create_index(
        "ix_virtual_key_objects_key", OBJECTS, ["virtual_key_id", "created_at"]
    )
    op.execute(
        f"CREATE POLICY {POLICY} ON {OBJECTS} FOR ALL USING {_EXPR} WITH CHECK {_EXPR}"
    )
    op.execute(
        "DO $$ BEGIN "
        "IF (SELECT relrowsecurity FROM pg_class "
        "WHERE oid = to_regclass('ai_assets')) THEN "
        f"ALTER TABLE {OBJECTS} ENABLE ROW LEVEL SECURITY; "
        f"ALTER TABLE {OBJECTS} FORCE ROW LEVEL SECURITY; "
        "END IF; END $$"
    )


def downgrade() -> None:
    op.drop_table(OBJECTS)
    op.drop_constraint("ck_virtual_keys_object_scope", KEYS, type_="check")
    op.drop_column(KEYS, "object_scope")
