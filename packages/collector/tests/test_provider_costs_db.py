"""Invoice reconciliation against provider cost reports (#348), against
PostgreSQL (PS_TEST_DATABASE_URL). Cost reports come from the recorded
fixtures of test_provider_costs.py; no live calls.

October 2026, reported usage equal to the provider's usage pull for every
model (no usage gap), so any flag is an invoice gap:

- gpt-4o: reported $3.85, billed $3.50 -> +10%, flagged;
- gpt-4o-mini: reported $2.04, billed $2.00 -> +2%, not flagged;
- claude-sonnet-4: reported $18.00, billed $18.00 -> 0%;
- gpt-4.1: billed $5.00, nothing reported -> its own row, flagged;
- OpenAI web search ($0.25) and Anthropic web search ($1.00) carry no model:
  ``unattributed_usd``, never flagged.

Row-level security on ``provider_costs`` is covered in test_rls_db.py.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest
from collector import cost_reconciliation, provider_costs, rls
from db.models import AIAsset, AIUsageEvent, CostReconciliation, ProviderCost, Tenant
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.test_provider_costs import anthropic_costs_handler, openai_costs_handler
from tests.test_provider_usage import _no_sleep

MONTH = date(2026, 10, 1)
NOW = datetime(2026, 11, 3, tzinfo=UTC)
START = datetime(2026, 10, 1, tzinfo=UTC)
END = datetime(2026, 11, 2, tzinfo=UTC)


def _factory(engine):
    return async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False, info=rls.bypass_info("test")
    )


async def _tenant(factory) -> uuid.UUID:
    async with factory() as s:
        return (await s.execute(select(Tenant.id))).scalar_one()


async def _seed_usage(factory, tid):
    async with factory() as s:
        def asset(vendor, model, source):
            a = AIAsset(tenant_id=tid, vendor=vendor, model=model, discovery_source=[source])
            s.add(a)
            return a

        pairs = [
            # (vendor, model, day, tokens_in, tokens_out, reported cost)
            ("openai", "gpt-4o", 3, 500_000, 50_000, "1.925"),
            ("openai", "gpt-4o", 4, 500_000, 50_000, "1.925"),
            ("openai", "gpt-4o-mini", 5, 10_000_000, 1_000_000, "2.04"),
            ("anthropic", "claude-sonnet-4", 7, 1_000_000, 1_000_000, "18.0"),
        ]
        assets: dict[tuple[str, str, str], AIAsset] = {}
        for vendor, model, _, _, _, _ in pairs:
            for source in ("sdk", "platform_signal"):
                if (vendor, model, source) not in assets:
                    assets[(vendor, model, source)] = asset(vendor, model, source)
        await s.flush()
        for vendor, model, day, tin, tout, cost in pairs:
            ts = datetime(2026, 10, day, 12, tzinfo=UTC)
            s.add(AIUsageEvent(tenant_id=tid, asset_id=assets[(vendor, model, "sdk")].id,
                               source="sdk", timestamp=ts, tokens_in=tin, tokens_out=tout,
                               cost=Decimal(cost)))
            s.add(AIUsageEvent(tenant_id=tid,
                               asset_id=assets[(vendor, model, "platform_signal")].id,
                               source="platform_signal", timestamp=ts, tokens_in=tin,
                               tokens_out=tout))
        await s.commit()


async def _seed_costs(factory, tid, *, anthropic=True):
    openai = await provider_costs.fetch_openai_costs(
        SecretStr("k"), START, END,
        transport=httpx.MockTransport(openai_costs_handler([])), sleep=_no_sleep)
    records = list(openai)
    if anthropic:
        records += await provider_costs.fetch_anthropic_costs(
            SecretStr("k"), START, END,
            transport=httpx.MockTransport(anthropic_costs_handler([])), sleep=_no_sleep)
    async with factory() as s:
        await provider_costs.store_costs(s, tid, records)
        await s.commit()


async def _rows(factory, tid) -> dict[tuple[str, str], CostReconciliation]:
    async with factory() as s:
        rows = (await s.execute(select(CostReconciliation).where(
            CostReconciliation.tenant_id == tid))).scalars().all()
    return {(r.provider, r.model): r for r in rows}


async def test_invoice_reconciliation_flags_10_percent_and_ignores_2_percent(seeded_db):
    factory = _factory(seeded_db)
    tid = await _tenant(factory)
    await _seed_usage(factory, tid)
    await _seed_costs(factory, tid)
    async with factory() as s:
        run = await cost_reconciliation.reconcile_month(s, tid, MONTH, now=NOW)
    assert run.providers == {"openai": "ok", "anthropic": "ok"}
    assert run.invoices == {
        "openai": {"status": "ok", "invoiced_usd": 10.75, "unattributed_usd": 0.25},
        "anthropic": {"status": "ok", "invoiced_usd": 19.0, "unattributed_usd": 1.0},
    }
    rows = await _rows(factory, tid)
    assert set(rows) == {("openai", "gpt-4o"), ("openai", "gpt-4o-mini"),
                         ("openai", "gpt-4.1"), ("anthropic", "claude-sonnet-4")}

    big = rows[("openai", "gpt-4o")]
    assert big.variance_pct == pytest.approx(0.0)  # no usage gap
    assert big.invoiced_cost == Decimal("3.500000")
    assert big.invoice_variance_pct == pytest.approx(10.0)
    assert big.invoice_flagged and big.flagged and big.flagged_at == NOW

    small = rows[("openai", "gpt-4o-mini")]
    assert small.invoiced_cost == Decimal("2.000000")
    assert small.invoice_variance_pct == pytest.approx(2.0)
    assert not small.invoice_flagged and not small.flagged

    claude = rows[("anthropic", "claude-sonnet-4")]
    assert claude.invoiced_cost == Decimal("18.000000")
    assert claude.invoice_variance_pct == pytest.approx(0.0) and not claude.flagged

    # Billed, never reported: a row of its own, no usage on either side.
    only_billed = rows[("openai", "gpt-4.1")]
    assert (only_billed.estimated_tokens_in, only_billed.provider_tokens_in) == (0, 0)
    assert only_billed.estimated_cost is None and only_billed.variance_pct is None
    assert only_billed.invoiced_cost == Decimal("5.000000")
    assert only_billed.invoice_variance_pct == pytest.approx(-100.0)
    assert only_billed.invoice_flagged
    assert run.flagged == 2 and run.newly_flagged == 2

    body = cost_reconciliation.serialize(big)
    assert body["invoiced_cost_usd"] == 3.5 and body["invoice_flagged"] is True
    assert body["invoice_variance_pct"] == pytest.approx(10.0)


async def test_without_cost_reports_rows_have_no_invoice_side(seeded_db):
    factory = _factory(seeded_db)
    tid = await _tenant(factory)
    await _seed_usage(factory, tid)
    await _seed_costs(factory, tid, anthropic=False)
    async with factory() as s:
        run = await cost_reconciliation.reconcile_month(s, tid, MONTH, now=NOW)
    assert run.invoices["anthropic"] == {
        "status": "no_cost_data", "invoiced_usd": None, "unattributed_usd": None}
    claude = (await _rows(factory, tid))[("anthropic", "claude-sonnet-4")]
    assert claude.invoiced_cost is None and claude.invoice_variance_pct is None
    assert not claude.invoice_flagged and not claude.flagged

    # A report in another currency is not converted, so not compared.
    async with factory() as s:
        await s.execute(ProviderCost.__table__.update().where(
            ProviderCost.tenant_id == tid, ProviderCost.provider == "openai",
            ProviderCost.line_item == "web search tool calls").values(currency="eur"))
        await s.commit()
    async with factory() as s:
        run = await cost_reconciliation.reconcile_month(s, tid, MONTH, now=NOW)
    assert run.invoices["openai"]["status"] == "non_usd"
    rows = await _rows(factory, tid)
    assert ("openai", "gpt-4.1") not in rows  # only the cost report had it
    assert rows[("openai", "gpt-4o")].invoiced_cost is None
    assert not rows[("openai", "gpt-4o")].flagged


async def test_rerun_unflags_when_the_invoice_matches(seeded_db):
    factory = _factory(seeded_db)
    tid = await _tenant(factory)
    await _seed_usage(factory, tid)
    await _seed_costs(factory, tid)
    async with factory() as s:
        await cost_reconciliation.reconcile_month(s, tid, MONTH, now=NOW)
    # The provider corrects the bill: gpt-4o now matches what was reported.
    async with factory() as s:
        await s.execute(ProviderCost.__table__.update().where(
            ProviderCost.tenant_id == tid, ProviderCost.day == date(2026, 10, 3),
            ProviderCost.line_item == "gpt-4o-2024-08-06, input").values(amount=Decimal("1.6")))
        await s.commit()
    async with factory() as s:
        run = await cost_reconciliation.reconcile_month(s, tid, MONTH, now=NOW)
    big = (await _rows(factory, tid))[("openai", "gpt-4o")]
    assert big.invoice_variance_pct == pytest.approx(0.0)
    assert not big.flagged and big.flagged_at is None
    assert run.newly_flagged == 0

