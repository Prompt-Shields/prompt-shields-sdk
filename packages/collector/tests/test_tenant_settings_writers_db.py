"""Writers of ``tenants.settings`` must not undo each other (PostgreSQL,
PS_TEST_DATABASE_URL).

A connector sync (SIEM, Sentinel, ServiceNow, LeanIX) runs for minutes and
then saves its state; the operator retention override and the admin
settings routes write the settings document too. Each must keep what
another writer committed meanwhile, above all a legal hold.
"""

from __future__ import annotations

import asyncio
import uuid

from collector import connectors, retention, rls
from db.models import Tenant
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

HOLD = {"since": "2026-12-15T00:00:00Z"}
_SET_HOLD = text(
    "UPDATE tenants SET settings = coalesce(settings, '{}'::jsonb) || "
    "jsonb_build_object('legal_hold', CAST(:hold AS jsonb)) WHERE id = :t"
)


def _factory(engine):
    return async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False, info=rls.bypass_info("test")
    )


async def _tenant(f):
    async with f() as s:
        return (await s.execute(select(Tenant).where(Tenant.name == "Test Corp"))).scalar_one()


async def _settings(f, tid) -> dict:
    async with f() as s:
        return (await s.execute(select(Tenant.settings).where(Tenant.id == tid))).scalar_one() or {}


async def test_connector_state_save_keeps_a_hold_set_during_the_sync(seeded_db):
    f = _factory(seeded_db)
    tid = (await _tenant(f)).id
    async with f() as sync_session:
        # The sync reads the tenant at its start; the session keeps the row
        # while something holds it (the identity map is weak)...
        assert await connectors.load_sync_state(sync_session, tid, "siem") == {}
        held = await sync_session.get(Tenant, tid)
        # ...an admin places a legal hold while it runs...
        async with seeded_db.begin() as conn:
            await conn.execute(_SET_HOLD, {"hold": '{"since": "2026-12-15T00:00:00Z"}', "t": tid})
        # ...and the sync saves its state at the end.
        await connectors.save_sync_state(sync_session, tid, "siem", {"cursor": "c1"})
        await connectors.save_sync_state(sync_session, tid, "leanix", {"cursor": "l1"})
        assert await connectors.load_sync_state(sync_session, tid, "siem") == {"cursor": "c1"}
        assert held is not None
    stored = await _settings(f, tid)
    assert stored["legal_hold"] == HOLD
    assert stored["connectors"] == {"siem": {"cursor": "c1"}, "leanix": {"cursor": "l1"}}
    # An absent tenant is a no-op.
    async with f() as s:
        await connectors.save_sync_state(s, uuid.uuid4(), "siem", {"cursor": "x"})


async def test_connector_state_save_waits_for_a_locked_row(seeded_db):
    f = _factory(seeded_db)
    tid = (await _tenant(f)).id
    async with seeded_db.connect() as conn:
        trans = await conn.begin()
        await conn.execute(text("SELECT 1 FROM tenants WHERE id = :t FOR UPDATE"), {"t": tid})

        async def save():
            async with f() as s:
                await connectors.save_sync_state(s, tid, "servicenow", {"cursor": "s1"})

        task = asyncio.create_task(save())
        await asyncio.sleep(0.5)
        assert not task.done()
        await conn.execute(_SET_HOLD, {"hold": '{"since": "2026-12-15T00:00:00Z"}', "t": tid})
        await trans.commit()
        await task
    stored = await _settings(f, tid)
    assert stored["legal_hold"] == HOLD
    assert stored["connectors"]["servicenow"] == {"cursor": "s1"}


async def test_operator_retention_override_keeps_a_concurrent_hold(seeded_db):
    f = _factory(seeded_db)
    tid = (await _tenant(f)).id
    async with f() as op_session:
        # A stale copy of the tenant in the operator's session.
        await op_session.get(Tenant, tid)
        async with seeded_db.connect() as conn:
            trans = await conn.begin()
            await conn.execute(text("SELECT 1 FROM tenants WHERE id = :t FOR UPDATE"), {"t": tid})
            task = asyncio.create_task(retention.set_tenant_retention(op_session, tid, 30))
            await asyncio.sleep(0.5)
            assert not task.done()
            await conn.execute(_SET_HOLD, {"hold": '{"since": "2026-12-15T00:00:00Z"}', "t": tid})
            await trans.commit()
            assert await task == 30
    stored = await _settings(f, tid)
    assert stored["legal_hold"] == HOLD
    assert stored["retention_days"] == 30


async def test_settings_lock_does_not_block_inserts_that_reference_the_tenant(seeded_db):
    """The settings writers take FOR NO KEY UPDATE: a foreign key insert
    (KEY SHARE on the tenant) is not blocked behind them."""
    from collector import payload_logging

    f = _factory(seeded_db)
    tid = (await _tenant(f)).id
    async with f() as s:
        await payload_logging._tenant_for_update(s, tid)
        async with seeded_db.connect() as conn:
            # Would wait (and time out) if the row were locked FOR UPDATE.
            await conn.execute(text("SET lock_timeout = '2s'"))
            await conn.execute(
                text("SELECT 1 FROM tenants WHERE id = :t FOR KEY SHARE"), {"t": tid}
            )
            await conn.rollback()
        await s.rollback()


async def test_connector_state_save_over_null_or_scalar_settings(seeded_db):
    f = _factory(seeded_db)
    tid = (await _tenant(f)).id
    for raw in ("'null'::jsonb", "NULL", "'[1]'::jsonb"):
        async with seeded_db.begin() as conn:
            await conn.execute(text(f"UPDATE tenants SET settings = {raw} WHERE id = :t"), {"t": tid})
        async with f() as s:
            await connectors.save_sync_state(s, tid, "siem", {"cursor": "c"})
        assert await _settings(f, tid) == {"connectors": {"siem": {"cursor": "c"}}}
