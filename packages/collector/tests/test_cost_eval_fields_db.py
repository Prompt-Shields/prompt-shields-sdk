"""The remaining PRD 0001 §7.12 per-call fields (#25, migration 069):
price_catalog_version, cost_breakdown and shadow_eval_score are stored on
ai_usage_events instead of landing in ignored_fields, validated leniently (a
bad value costs that field, never the batch). No client sends them yet."""

import importlib.util
from decimal import Decimal
from pathlib import Path

import pytest
from collector.app import app
from collector.ingest import COST_EVAL_FIELDS, IngestEvent
from db.models import AIUsageEvent
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

HEADERS = {"Authorization": "Bearer ps-test-key-12345"}

FIELDS = {
    "price_catalog_version": "2026-11-24",
    "cost_breakdown": {"input": 0.0001, "output": 0.0003, "cache_read": 0.00002},
    "shadow_eval_score": 0.75,
}


def _event(**extra):
    return {"vendor": "openai", "model": "gpt-4o", "tokens_in": 10, "tokens_out": 4, **extra}


async def _ingest(events):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.post("/ingest/events", headers=HEADERS, json={"events": events})
        loss = (await c.get("/telemetry/loss", headers=HEADERS)).json()
    return resp, loss


async def _events(engine):
    async with async_sessionmaker(engine, class_=AsyncSession)() as s:
        return (await s.execute(select(AIUsageEvent).order_by(AIUsageEvent.tokens_in))).scalars().all()


@pytest.mark.asyncio
async def test_fields_round_trip(seeded_db):
    resp, loss = await _ingest([_event(**FIELDS)])
    assert resp.status_code == 200, resp.text
    (ev,) = await _events(seeded_db)
    assert ev.price_catalog_version == "2026-11-24"
    assert ev.cost_breakdown == {"input": 0.0001, "output": 0.0003, "cache_read": 0.00002}
    assert ev.shadow_eval_score == Decimal("0.75")
    (stats,) = loss["clients"]
    assert not stats["ignored_fields"]


@pytest.mark.asyncio
async def test_old_event_stores_sql_nulls(seeded_db):
    resp, _ = await _ingest([_event()])
    assert resp.status_code == 200, resp.text
    (ev,) = await _events(seeded_db)
    assert all(getattr(ev, f) is None for f in COST_EVAL_FIELDS)
    async with async_sessionmaker(seeded_db, class_=AsyncSession)() as s:
        n = await s.scalar(select(func.count()).where(AIUsageEvent.cost_breakdown.is_(None)))
    assert n == 1


@pytest.mark.asyncio
async def test_malformed_fields_are_dropped_and_counted(seeded_db):
    bad = _event(
        tokens_in=1,
        price_catalog_version="v" * 129,
        # Free text under a component name drops the whole breakdown.
        cost_breakdown={"input": 0.1, "note": "prompt was about ..."},
        shadow_eval_score=1.5,
    )
    good = _event(tokens_in=2, shadow_eval_score=0)
    resp, loss = await _ingest([bad, good])
    assert resp.status_code == 200, resp.text
    (stats,) = loss["clients"]
    invalid = {k for k in stats["ignored_fields"] if k.endswith(":invalid")}
    assert invalid == {f"{f}:invalid" for f in COST_EVAL_FIELDS}
    dropped, kept = await _events(seeded_db)
    assert all(getattr(dropped, f) is None for f in COST_EVAL_FIELDS)
    assert kept.shadow_eval_score == Decimal(0)


@pytest.mark.parametrize("value,expected", [
    ({"input": 1, "output": 0.5}, {"input": 1.0, "output": 0.5}),
    ({}, None),
    ({"Input": 0.1}, None),
    ({"input": -0.1}, None),
    ({"input": True}, None),
    ({"input": "0.1"}, None),
    ({f"c{i}": 0.1 for i in range(33)}, None),
    ([0.1], None),
    ("input=0.1", None),
])
def test_cost_breakdown_validation(value, expected):
    assert IngestEvent(vendor="openai", cost_breakdown=value).cost_breakdown == expected


@pytest.mark.parametrize("value,expected", [
    (0, 0.0), (1, 1.0), (0.333, 0.333), (-0.1, None), (1.01, None), ("0.5", None), (True, None),
])
def test_shadow_eval_score_validation(value, expected):
    assert IngestEvent(vendor="openai", shadow_eval_score=value).shadow_eval_score == expected


def _load_migration():
    pytest.importorskip("alembic")
    versions = Path(__file__).resolve().parents[2] / "db" / "alembic" / "versions"
    (path,) = versions.glob("*_usage_event_cost_eval_fields.py")
    spec = importlib.util.spec_from_file_location("migration_cost_eval_fields", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_adds_the_ingested_fields():
    m = _load_migration()
    assert [name for name, _ in m.COST_EVAL_EVENT_COLUMNS] == list(COST_EVAL_FIELDS)
    assert set(COST_EVAL_FIELDS) <= set(AIUsageEvent.__table__.columns.keys())


def _columns(sync_conn, table):
    return {c["name"]: c for c in inspect(sync_conn).get_columns(table)}


@pytest.mark.asyncio
async def test_migration_downgrade_and_upgrade(seeded_db):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    m = _load_migration()

    def run(sync_conn, step):
        ctx = MigrationContext.configure(sync_conn)
        with Operations.context(ctx):
            step()

    async with seeded_db.begin() as conn:
        await conn.run_sync(run, m.downgrade)
        cols = await conn.run_sync(_columns, "ai_usage_events")
    assert not set(COST_EVAL_FIELDS) & set(cols)
    assert "counterfactual_cost" in cols

    async with seeded_db.begin() as conn:
        await conn.run_sync(run, m.upgrade)
        cols = await conn.run_sync(_columns, "ai_usage_events")
    assert all(cols[f]["nullable"] for f in COST_EVAL_FIELDS)

    resp, _ = await _ingest([_event(**FIELDS)])
    assert resp.status_code == 200, resp.text
