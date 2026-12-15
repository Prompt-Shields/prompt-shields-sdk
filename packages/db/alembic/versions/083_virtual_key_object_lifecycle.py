"""Keep provider object ownership after a virtual key is deleted (#343)

081 made ``virtual_key_objects.virtual_key_id`` a foreign key to
``virtual_keys`` with ON DELETE CASCADE, so deleting a key forgot its
objects: they became objects of unknown owner, which an admin could then
assign to any key without ``reassign`` and which could no longer be moved
to the key that replaced it. This drops the foreign key, so a deleted key's
rows stay (its id is never reused: uuid7), every other ``key``-scoped key
keeps getting 404 for them, and an admin can move them in bulk
(POST /api/v1/admin/virtual-keys/{id}/objects/reassign). Rows are removed
by the tenant's erasure, by the opt-in object retention
(``settings["virtual_key_object_retention_days"]``, collector.retention)
or by hand.

Adds ``ix_virtual_key_objects_tenant_created`` (tenant_id, created_at) for
the retention purge.

Downgrade deletes the rows of keys that no longer exist (the foreign key
cannot be restored over them) and restores the cascading foreign key.

Revision ID: 083
Revises: 081
Create Date: 2026-12-15

Chained from main's head (081); re-chain at merge if another migration
lands first.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "083"
down_revision: str | None = "081"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OBJECTS = "virtual_key_objects"
FK = "virtual_key_objects_virtual_key_id_fkey"
INDEX = "ix_virtual_key_objects_tenant_created"


def upgrade() -> None:
    # IF EXISTS: the name is PostgreSQL's default for 081's inline key.
    op.execute(f"ALTER TABLE {OBJECTS} DROP CONSTRAINT IF EXISTS {FK}")
    op.create_index(INDEX, OBJECTS, ["tenant_id", "created_at"])


def downgrade() -> None:
    op.drop_index(INDEX, table_name=OBJECTS)
    # Runs under the migration role; with RLS forced the bypass setting lets
    # the delete see every tenant's rows.
    op.execute("SELECT set_config('app.rls_bypass', 'migration-083', true)")
    op.execute(
        f"DELETE FROM {OBJECTS} o WHERE NOT EXISTS "
        "(SELECT 1 FROM virtual_keys k WHERE k.id = o.virtual_key_id)"
    )
    op.execute("SELECT set_config('app.rls_bypass', '', true)")
    op.create_foreign_key(
        FK, OBJECTS, "virtual_keys", ["virtual_key_id"], ["id"], ondelete="CASCADE"
    )
