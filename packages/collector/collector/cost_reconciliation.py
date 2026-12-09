"""Monthly cost reconciliation against provider usage and cost reports (#348).

Compares, per calendar month (UTC), provider and model, the usage the SDK
and gateway reported (``ai_usage_events`` from every source but the
provider pull) with the usage the provider's own organisation usage API
reports (the ``platform_signal`` events of collector/provider_usage.py:
OpenAI and Anthropic), and the cost the SDK and gateway reported with what
the provider's cost report bills (``provider_costs``, collector/
provider_costs.py). Each (month, provider, model) becomes a
``cost_reconciliations`` row; a gap over the tenant's threshold
(default 5%) on either comparison is ``flagged``: the alert.

Two comparisons, two kinds of gap:

* usage (``variance_pct``): metered usage against metered usage, both
  priced at the same rates. It finds usage gaps (calls nobody reported, or
  reported calls the provider did not meter), whatever the prices.
* invoice (``invoiced_cost``, ``invoice_variance_pct``, ``invoice_flagged``):
  the cost the events reported (``estimated_cost``: negotiated, or list
  without a ``prices`` section; cache discounts and tiers included) against
  the cost report's token line items for the model. A gap here with no
  usage gap is a price gap: the provider billing other prices than the ones
  you track (a contract not in ``prices``, or not honoured).

Valuing
    Both sides are valued at the same prices, day by day: the tenant's
    negotiated price in force that day (collector/prices.py; per-1k rates,
    or the list price times its multiplier), else the catalog list price
    (list_prices.json, generated from the model catalog). Standard input
    and output rates only, on both sides: the provider usage pull folds
    cache reads and writes into input tokens, so pricing cache and service
    tiers on one side only would show as a gap that is not one. The
    variance is therefore the metered-usage gap weighted by price
    (``basis`` ``price``). A model with no price on some day of the month
    is compared in tokens instead (``basis`` ``tokens``: input + output).
    ``estimated_cost`` is the cost the events reported (negotiated or list,
    cache discounts included); it is the side compared with the invoice.

    ``variance_pct`` = (estimated - provider) / provider x 100: positive
    when the SDK and gateway reported more than the provider metered (e.g.
    calls through another organisation's key), negative when the provider
    metered usage nobody reported (uninstrumented callers, a leaked key). It
    is NULL when the provider side is 0; such a row is flagged when its
    estimated side is over the minimum.

Models are matched by vendor (``openai``, ``anthropic``; other vendors,
Azure OpenAI included, are not in these usage pulls) and model id without a
``-latest``, ``-YYYY-MM-DD`` or ``-YYYYMMDD`` suffix, so ``gpt-4o`` and
``gpt-4o-2024-08-06`` are one row. A provider with no pulled usage in the
month (no admin key, or the pull did not run) is reported as
``no_provider_data`` and gets no rows, rather than flagging every model.

Invoice side
    ``invoiced_cost`` is the sum, over the month's days, of the provider's
    cost report lines whose model matches the row's (same suffix rule;
    OpenAI ``"<model>, <token type>"`` line items, Anthropic ``tokens``
    rows), in USD. ``invoice_variance_pct`` = (estimated_cost -
    invoiced_cost) / invoiced_cost x 100, NULL when nothing was invoiced
    (then a row whose estimated cost is over ``min_usd`` is flagged). A model
    only the cost report has gets a row too (no usage on either side, an
    invoice gap of -100%: flagged when material).
    ``invoices`` in the run result gives, per provider, ``status``
    (``ok``; ``no_cost_data`` when no cost report was pulled for the month,
    so the row's invoice fields are NULL and never flag; ``non_usd`` when
    the report is in another currency, which is not converted, so it is not
    compared either), the month's total ``invoiced_usd`` and the
    ``unattributed_usd`` part no model carries (tool calls, storage,
    fine-tuning training; reported, never flagged).

Settings
    ``tenants.settings["cost_reconciliation"]`` (operator tenant API)
    overrides any of `DEFAULTS`: ``threshold_pct`` (5.0), ``min_usd`` (1.0;
    rows valued below it on both sides are never flagged), ``min_tokens``
    (100000, the same for ``tokens`` rows) and ``enabled`` (true).

Running it (run the provider usage pull, which also pulls the cost
reports, for the month first)::

    python -m collector.cost_reconciliation --all-tenants            # last month
    python -m collector.cost_reconciliation --tenant <uuid> --month 2026-10

Re-running a month replaces its rows: rows of a (provider, model) that is
still there are updated in place (same id), the others are deleted. It reads
raw events, so run it before the month falls out of the tenant's raw
retention. The Helm chart runs it monthly (``costReconciliation`` CronJob,
off by default because it needs the provider usage pull).

Alerts and acknowledgement
    A row that becomes flagged (new, or not flagged on the previous run)
    gets ``flagged_at`` and is sent as a signed ``cost.reconciliation_gap``
    webhook event (collector.webhooks; the partner needs ``usage:read``),
    queued in the run's transaction. The event id is derived from the row
    id and ``flagged_at`` (`gap_event_id`), so a row that stays flagged
    across re-runs is sent once. A person acknowledges a flagged row through
    the Partner API (``usage:reconcile``) or the admin API
    (``admin:costs``); the acknowledgement is kept while the row stays
    flagged, and cleared when a re-run unflags it (a later gap is new).

Partner API
    GET  /partner/v1/cost-reconciliations                    usage:read
    POST /partner/v1/cost-reconciliations/run                usage:reconcile
    POST /partner/v1/cost-reconciliations/{id}/acknowledge   usage:reconcile

Tenant admin API (admin token; GET also admin:read)
    GET  /api/v1/admin/cost-reconciliations                  admin:costs
    POST /api/v1/admin/cost-reconciliations/run              admin:costs
    POST /api/v1/admin/cost-reconciliations/{id}/acknowledge admin:costs
    Runs and acknowledgements are written to the audit trail.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

from db.models import AIAsset, AIUsageEvent, CostReconciliation, ProviderCost, Tenant
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from collector import prices, rls, webhooks
from collector.admin_auth import AdminPrincipal, add_audit, require_admin
from collector.partner_auth import PartnerPrincipal, require_scope
from collector.partner_registry import _audit, _enforce_rate_limit
from collector.provider_usage import SOURCE as PROVIDER_SOURCE
from collector.provider_usage import SUPPORTED_PROVIDERS
from collector.sanitize import BoundedJsonRoute

logger = logging.getLogger(__name__)

SETTINGS_KEY = "cost_reconciliation"
READ_SCOPE = "usage:read"
RUN_SCOPE = "usage:reconcile"
ADMIN_SCOPE = "admin:costs"
RUN_ACTION = "cost_reconciliation.run"
ACK_ACTION = "cost_reconciliation.acknowledge"
# Namespace of gap_event_id (any fixed UUID; this one is uuid5(NAMESPACE_URL,
# "prompt-shields:cost.reconciliation_gap")).
_GAP_EVENT_NAMESPACE = UUID("5f0f3c1e-7d43-5c55-9c2e-3b0a4d1f6a21")
LIST_BYPASS_REASON = "cost-reconciliation-job"
LIST_PRICES = Path(__file__).with_name("list_prices.json")
MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"
_MODEL_SUFFIX = re.compile(r"(-latest|-\d{4}-\d{2}-\d{2}|-\d{8})$")


@dataclass(frozen=True)
class ReconciliationConfig:
    enabled: bool = True
    threshold_pct: float = 5.0
    min_usd: float = 1.0
    min_tokens: int = 100_000


DEFAULTS = ReconciliationConfig()
_BOUNDS: dict[str, tuple[type, float, float]] = {
    "threshold_pct": (float, 0.1, 100.0),
    "min_usd": (float, 0.0, 1_000_000_000.0),
    "min_tokens": (int, 0, 10**15),
}


def config_for(tenant_settings: Mapping[str, Any] | None) -> ReconciliationConfig:
    """The tenant's config; a missing or invalid value is the default."""
    raw = (tenant_settings or {}).get(SETTINGS_KEY)
    if not isinstance(raw, Mapping):
        return DEFAULTS
    values: dict[str, Any] = {}
    for f in fields(ReconciliationConfig):
        if f.name not in raw:
            continue
        v = raw[f.name]
        if f.name == "enabled":
            if isinstance(v, bool):
                values["enabled"] = v
            continue
        typ, lo, hi = _BOUNDS[f.name]
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        if typ is int and not isinstance(v, int):
            continue
        if lo <= v <= hi:
            values[f.name] = typ(v)
    return ReconciliationConfig(**{**asdict(DEFAULTS), **values})


@lru_cache(maxsize=1)
def list_prices() -> dict[str, tuple[Decimal, Decimal]]:
    """``"<provider>/<model>"`` -> (input, output) USD per 1k tokens, as
    Decimal (parsed from the JSON text, so no binary float drift)."""
    data = json.loads(LIST_PRICES.read_text(), parse_float=Decimal, parse_int=Decimal)
    return {k: (v[0], v[1]) for k, v in data["tokenPricing"].items()}


def model_key(model: str | None) -> str:
    return _MODEL_SUFFIX.sub("", (model or "").strip()) or "(unknown)"


def parse_month(value: str) -> date:
    if not re.match(MONTH_PATTERN, value or ""):
        raise ValueError("month must be YYYY-MM")
    return date(int(value[:4]), int(value[5:7]), 1)


def month_bounds(month: date) -> tuple[datetime, datetime]:
    start = datetime(month.year, month.month, 1, tzinfo=UTC)
    nxt = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
    return start, datetime(nxt.year, nxt.month, 1, tzinfo=UTC)


def previous_month(now: datetime) -> date:
    first = now.astimezone(UTC).date().replace(day=1)
    return (first - timedelta(days=1)).replace(day=1)


@dataclass
class _Side:
    tokens_in: int = 0
    tokens_out: int = 0
    cost: Decimal | None = None
    # day -> (tokens_in, tokens_out)
    days: dict[date, tuple[int, int]] = field(default_factory=dict)


@dataclass
class _Group:
    provider: str
    model: str
    raw_models: set[str] = field(default_factory=set)
    estimated: _Side = field(default_factory=_Side)
    provider_side: _Side = field(default_factory=_Side)


async def _usage(db: AsyncSession, tenant_id: UUID, start: datetime, end: datetime) -> list:
    vendor = func.lower(AIAsset.vendor)
    model = func.coalesce(AIUsageEvent.served_model, AIAsset.model)
    day = func.date(func.timezone("UTC", AIUsageEvent.timestamp))
    from_provider = AIUsageEvent.source == PROVIDER_SOURCE
    stmt = (
        select(
            vendor.label("vendor"),
            model.label("model"),
            from_provider.label("from_provider"),
            day.label("day"),
            func.coalesce(func.sum(AIUsageEvent.tokens_in), 0).label("tokens_in"),
            func.coalesce(func.sum(AIUsageEvent.tokens_out), 0).label("tokens_out"),
            func.sum(AIUsageEvent.cost).label("cost"),
        )
        .select_from(AIUsageEvent)
        .join(AIAsset, AIAsset.id == AIUsageEvent.asset_id)
        .where(
            AIUsageEvent.tenant_id == tenant_id,
            AIAsset.tenant_id == tenant_id,
            AIUsageEvent.timestamp >= start,
            AIUsageEvent.timestamp < end,
            vendor.in_(SUPPORTED_PROVIDERS),
        )
        .group_by(vendor, model, from_provider, day)
    )
    return (await db.execute(stmt)).all()


def _rates(
    book: prices.PriceBook, provider: str, raw_models: set[str], key: str, at: datetime
) -> tuple[Decimal, Decimal] | None:
    """(input, output) USD per 1k for the model on the day ``at``."""
    candidates = [key, *sorted(raw_models)]
    table = list_prices()
    listed = next(
        (table[f"{provider}/{m}"] for m in candidates if f"{provider}/{m}" in table), None
    )
    o = book.find(provider, candidates, at)
    if o is None:
        return listed
    if o.multiplier is not None:
        return None if listed is None else (listed[0] * o.multiplier, listed[1] * o.multiplier)
    return (o.input_per_1k or Decimal(0), o.output_per_1k or Decimal(0))


@dataclass
class TenantRun:
    tenant_id: str
    month: str
    providers: dict[str, str] = field(default_factory=dict)
    rows: int = 0
    flagged: int = 0
    # Rows that became flagged on this run (each sent as a webhook event).
    newly_flagged: int = 0
    webhooks_queued: int = 0
    skipped: str | None = None
    # provider -> {"status", "invoiced_usd", "unattributed_usd"}
    invoices: dict[str, dict] = field(default_factory=dict)


@dataclass
class _Invoices:
    # (provider, model key) -> USD
    by_model: dict[tuple[str, str], Decimal] = field(default_factory=dict)
    # (provider, model key) -> raw model ids
    raw_models: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    summary: dict[str, dict] = field(default_factory=dict)

    def ok(self, provider: str) -> bool:
        return self.summary.get(provider, {}).get("status") == "ok"


async def _invoices(db: AsyncSession, tenant_id: UUID, month: date) -> _Invoices:
    """The month's cost report lines, summed per provider and model."""
    nxt = month_bounds(month)[1].date()
    stmt = (
        select(
            ProviderCost.provider,
            ProviderCost.model,
            ProviderCost.currency,
            func.sum(ProviderCost.amount).label("amount"),
        )
        .where(
            ProviderCost.tenant_id == tenant_id,
            ProviderCost.day >= month,
            ProviderCost.day < nxt,
        )
        .group_by(ProviderCost.provider, ProviderCost.model, ProviderCost.currency)
    )
    rows = (await db.execute(stmt)).all()
    out = _Invoices()
    for provider in SUPPORTED_PROVIDERS:
        mine = [r for r in rows if r.provider == provider]
        if not mine:
            out.summary[provider] = {
                "status": "no_cost_data", "invoiced_usd": None, "unattributed_usd": None
            }
            continue
        if any((r.currency or "").lower() != "usd" for r in mine):
            out.summary[provider] = {
                "status": "non_usd", "invoiced_usd": None, "unattributed_usd": None
            }
            continue
        total = unattributed = Decimal(0)
        for r in mine:
            amount = Decimal(r.amount)
            total += amount
            if not r.model:
                unattributed += amount
                continue
            key = (provider, model_key(r.model))
            out.by_model[key] = out.by_model.get(key, Decimal(0)) + amount
            out.raw_models.setdefault(key, set()).add(r.model)
        out.summary[provider] = {
            "status": "ok",
            "invoiced_usd": float(round(total, 6)),
            "unattributed_usd": float(round(unattributed, 6)),
        }
    return out


def gap_event_id(row_id: UUID, flagged_at: datetime) -> UUID:
    """The ``cost.reconciliation_gap`` event id of one flagging of a row:
    the same on every retry and re-run while the row stays flagged."""
    return uuid5(_GAP_EVENT_NAMESPACE, f"{row_id}:{flagged_at.astimezone(UTC).isoformat()}")


def _value(side: _Side, day_rates: Mapping[date, tuple[Decimal, Decimal]] | None) -> Decimal:
    if day_rates is None:
        return Decimal(side.tokens_in + side.tokens_out)
    return sum(
        ((tin * day_rates[d][0] + tout * day_rates[d][1]) / 1000 for d, (tin, tout) in side.days.items()),
        Decimal(0),
    )


async def reconcile_month(
    db: AsyncSession,
    tenant_id: UUID,
    month: date,
    *,
    cfg: ReconciliationConfig | None = None,
    now: datetime | None = None,
) -> TenantRun:
    """Compute and store the month's rows for one tenant (replacing any
    earlier run's). Commits."""
    now = now or datetime.now(UTC)
    run = TenantRun(tenant_id=str(tenant_id), month=month.strftime("%Y-%m"))
    start, end = month_bounds(month)
    if start > now:
        raise ValueError("month is in the future")
    if cfg is None:
        tenant_settings = (
            await db.execute(select(Tenant.settings).where(Tenant.id == tenant_id))
        ).scalar_one_or_none()
        cfg = config_for(tenant_settings)
    if not cfg.enabled:
        run.skipped = "disabled"
        return run
    book = await prices.load_price_book(db, tenant_id)
    groups: dict[tuple[str, str], _Group] = {}
    pulled: set[str] = set()
    for r in await _usage(db, tenant_id, start, end):
        key = (r.vendor, model_key(r.model))
        g = groups.setdefault(key, _Group(provider=key[0], model=key[1]))
        if r.model:
            g.raw_models.add(r.model)
        side = g.provider_side if r.from_provider else g.estimated
        if r.from_provider:
            pulled.add(r.vendor)
        tin, tout = int(r.tokens_in), int(r.tokens_out)
        side.tokens_in += tin
        side.tokens_out += tout
        prev = side.days.get(r.day, (0, 0))
        side.days[r.day] = (prev[0] + tin, prev[1] + tout)
        if r.cost is not None:
            side.cost = (side.cost or Decimal(0)) + Decimal(r.cost)
    for provider in SUPPORTED_PROVIDERS:
        run.providers[provider] = "ok" if provider in pulled else "no_provider_data"
    invoices = await _invoices(db, tenant_id, month)
    run.invoices = invoices.summary
    for key, raw in invoices.raw_models.items():
        if invoices.ok(key[0]):
            g = groups.setdefault(key, _Group(provider=key[0], model=key[1]))
            g.raw_models |= raw

    existing = {
        (r.provider, r.model): r
        for r in (
            await db.execute(
                select(CostReconciliation).where(
                    CostReconciliation.tenant_id == tenant_id,
                    CostReconciliation.month == month,
                )
            )
        ).scalars()
    }
    month_rows: list[CostReconciliation] = []
    newly: list[CostReconciliation] = []
    for (provider, model), g in sorted(groups.items()):
        if provider not in pulled:
            continue
        day_rates: dict[date, tuple[Decimal, Decimal]] | None = {}
        for d in set(g.estimated.days) | set(g.provider_side.days):
            rates = _rates(
                book, provider, g.raw_models, model, datetime(d.year, d.month, d.day, tzinfo=UTC)
            )
            if rates is None:
                day_rates = None
                break
            day_rates[d] = rates
        basis = "tokens" if day_rates is None else "price"
        est = _value(g.estimated, day_rates)
        prov = _value(g.provider_side, day_rates)
        variance = None if prov == 0 else float((est - prov) / prov * 100)
        minimum = Decimal(str(cfg.min_tokens if basis == "tokens" else cfg.min_usd))
        material = max(est, prov) >= minimum
        usage_flagged = material and (variance is None or abs(variance) > cfg.threshold_pct)
        invoiced: Decimal | None = None
        invoice_variance: float | None = None
        invoice_flagged = False
        if invoices.ok(provider):
            invoiced = invoices.by_model.get((provider, model), Decimal(0))
            est_cost = g.estimated.cost or Decimal(0)
            invoice_variance = (
                None if invoiced == 0 else float((est_cost - invoiced) / invoiced * 100)
            )
            invoice_flagged = max(est_cost, invoiced) >= Decimal(str(cfg.min_usd)) and (
                invoice_variance is None or abs(invoice_variance) > cfg.threshold_pct
            )
        flagged = usage_flagged or invoice_flagged
        row = existing.pop((provider, model), None)
        if row is None:
            row = CostReconciliation(
                tenant_id=tenant_id, month=month, provider=provider, model=model, created_at=now
            )
            db.add(row)
        was_flagged = bool(row.flagged)
        row.estimated_tokens_in = g.estimated.tokens_in
        row.estimated_tokens_out = g.estimated.tokens_out
        row.estimated_cost = None if g.estimated.cost is None else round(g.estimated.cost, 6)
        row.provider_tokens_in = g.provider_side.tokens_in
        row.provider_tokens_out = g.provider_side.tokens_out
        row.basis = basis
        row.estimated_value = round(est, 6)
        row.provider_value = round(prov, 6)
        row.variance_pct = None if variance is None else round(variance, 4)
        row.threshold_pct = cfg.threshold_pct
        row.invoiced_cost = None if invoiced is None else round(invoiced, 6)
        row.invoice_variance_pct = (
            None if invoice_variance is None else round(invoice_variance, 4)
        )
        row.invoice_flagged = invoice_flagged
        row.flagged = flagged
        row.updated_at = now
        if flagged and not was_flagged:
            row.flagged_at = now
            newly.append(row)
        if not flagged:
            # A later gap on this row is a new one: notify and ask again.
            row.flagged_at = None
            row.acknowledged_at = None
            row.acknowledged_by = None
        month_rows.append(row)
    for gone in existing.values():
        await db.delete(gone)
    await db.flush()
    for row in newly:
        run.webhooks_queued += await webhooks.enqueue_cost_reconciliation_gap_event(
            db, tenant_id, gap_event_id(row.id, row.flagged_at), serialize(row), now
        )
    run.rows = len(month_rows)
    gaps = [
        (r.provider, r.model, r.variance_pct, r.basis, r.invoice_variance_pct, r.invoice_flagged)
        for r in month_rows
        if r.flagged
    ]
    run.flagged = len(gaps)
    run.newly_flagged = len(newly)
    await db.commit()
    for provider, model, variance, basis, inv_variance, inv_flagged in gaps:
        logger.warning(
            "cost reconciliation gap: tenant=%s month=%s %s/%s variance=%s%% basis=%s "
            "invoice_variance=%s%% invoice_flagged=%s",
            tenant_id,
            run.month,
            provider,
            model,
            variance,
            basis,
            inv_variance,
            inv_flagged,
        )
    return run


def list_session_factory(session_factory):
    """Sessions that bypass RLS, used only to list tenants. Logged once."""
    info = rls.bypass_info(LIST_BYPASS_REASON)
    return lambda: session_factory(info=info)


async def run_all_tenants(
    session_factory, *, month: date, list_factory=None, now: datetime | None = None
) -> dict:
    """Run every enabled tenant, each in its own session under its own RLS
    context. A tenant that fails is reported and does not stop the others."""
    list_factory = list_factory or list_session_factory(session_factory)
    async with list_factory() as db:
        tenants = (
            await db.execute(
                select(Tenant.id, Tenant.settings).where(Tenant.disabled_at.is_(None))
            )
        ).all()
    results: dict[str, dict] = {}
    for tenant_id, tenant_settings in sorted(tenants, key=lambda t: str(t[0])):
        try:
            async with session_factory() as db:
                await rls.set_tenant(db, tenant_id)
                results[str(tenant_id)] = asdict(
                    await reconcile_month(
                        db, tenant_id, month, cfg=config_for(tenant_settings), now=now
                    )
                )
        except Exception as exc:  # noqa: BLE001 - one tenant must not stop the rest
            logger.error(
                "cost reconciliation failed for tenant %s: %s", tenant_id, type(exc).__name__
            )
            results[str(tenant_id)] = {"tenant_id": str(tenant_id), "error": type(exc).__name__}
    return {"month": month.strftime("%Y-%m"), "tenants": results}


def serialize(row: CostReconciliation) -> dict:
    return {
        "id": str(row.id),
        "month": row.month.strftime("%Y-%m"),
        "provider": row.provider,
        "model": row.model,
        "estimated_tokens_in": row.estimated_tokens_in,
        "estimated_tokens_out": row.estimated_tokens_out,
        "estimated_cost_usd": None if row.estimated_cost is None else float(row.estimated_cost),
        "provider_tokens_in": row.provider_tokens_in,
        "provider_tokens_out": row.provider_tokens_out,
        "basis": row.basis,
        "estimated_value": float(row.estimated_value),
        "provider_value": float(row.provider_value),
        "variance_pct": row.variance_pct,
        "threshold_pct": row.threshold_pct,
        "invoiced_cost_usd": None if row.invoiced_cost is None else float(row.invoiced_cost),
        "invoice_variance_pct": row.invoice_variance_pct,
        "invoice_flagged": bool(row.invoice_flagged),
        "flagged": row.flagged,
        "flagged_at": _iso(row.flagged_at),
        "acknowledged_at": _iso(row.acknowledged_at),
        "acknowledged_by": row.acknowledged_by,
        "updated_at": row.updated_at.isoformat(),
    }


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


class NotFlagged(Exception):
    """Only a flagged row can be acknowledged."""


async def _load(db: AsyncSession, tenant_id: UUID, row_id: UUID) -> CostReconciliation | None:
    return (
        await db.execute(
            select(CostReconciliation).where(
                CostReconciliation.id == row_id, CostReconciliation.tenant_id == tenant_id
            )
        )
    ).scalar_one_or_none()


async def acknowledge(
    db: AsyncSession, row: CostReconciliation, by: str, now: datetime | None = None
) -> bool:
    """Acknowledge a flagged row (flushes, does not commit). Acknowledging
    it again changes nothing. True if it changed."""
    if not row.flagged:
        raise NotFlagged()
    if row.acknowledged_at is not None:
        return False
    row.acknowledged_at = now or datetime.now(UTC)
    row.acknowledged_by = by
    await db.flush()
    return True


def _filtered(
    tenant_id: UUID,
    month: str | None,
    provider: str | None,
    flagged: bool | None,
    acknowledged: bool | None,
):
    stmt = select(CostReconciliation).where(CostReconciliation.tenant_id == tenant_id)
    if month:
        stmt = stmt.where(CostReconciliation.month == parse_month(month))
    if provider:
        stmt = stmt.where(CostReconciliation.provider == provider)
    if flagged is not None:
        stmt = stmt.where(CostReconciliation.flagged.is_(flagged))
    if acknowledged is not None:
        ack = CostReconciliation.acknowledged_at
        stmt = stmt.where(ack.is_not(None) if acknowledged else ack.is_(None))
    return stmt.order_by(
        CostReconciliation.month.desc(),
        CostReconciliation.provider,
        CostReconciliation.model,
    )


async def _month_rows(db: AsyncSession, tenant_id: UUID, month: date) -> list:
    return (
        await db.execute(
            select(CostReconciliation)
            .where(
                CostReconciliation.tenant_id == tenant_id,
                CostReconciliation.month == month,
            )
            .order_by(CostReconciliation.provider, CostReconciliation.model)
        )
    ).scalars().all()


def _run_body(run: TenantRun, rows) -> dict:
    return {
        "month": run.month,
        "providers": run.providers,
        "invoices": run.invoices,
        "skipped": run.skipped,
        "flagged": run.flagged,
        "newly_flagged": run.newly_flagged,
        "data": [serialize(r) for r in rows],
    }


# ──────────────────────────────────────────────────────────────────────
# Partner API
# ──────────────────────────────────────────────────────────────────────

partner_router = APIRouter(
    prefix="/partner/v1", tags=["Partner API"], route_class=BoundedJsonRoute
)
_READ = Depends(require_scope(READ_SCOPE))
_RUN = Depends(require_scope(RUN_SCOPE))


def _problem(status: int, title: str, detail: str) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"type": "about:blank", "title": title, "status": status, "detail": detail},
    )


class RunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    month: str = Field(..., pattern=MONTH_PATTERN, description="YYYY-MM (UTC)")


@partner_router.get("/cost-reconciliations", summary="List monthly cost reconciliations")
async def list_cost_reconciliations(
    request: Request,
    response: Response,
    month: str | None = Query(default=None, pattern=MONTH_PATTERN, description="YYYY-MM"),
    provider: str | None = Query(default=None, max_length=64),
    flagged: bool | None = None,
    acknowledged: bool | None = None,
    limit: int = Query(default=500, ge=1, le=1000),
    principal: PartnerPrincipal = _READ,
):
    await _enforce_rate_limit(request, response, principal)
    stmt = _filtered(principal.tenant_id, month, provider, flagged, acknowledged)
    rows = (await request.state.db.execute(stmt.limit(limit))).scalars().all()
    body = {"data": [serialize(r) for r in rows], "meta": {"total": len(rows)}}
    await _audit(request, principal, "/partner/v1/cost-reconciliations", "GET", 200, len(rows))
    return body


@partner_router.post(
    "/cost-reconciliations/run", summary="Run the cost reconciliation for a month"
)
async def run_cost_reconciliation(
    body: RunBody,
    request: Request,
    response: Response,
    principal: PartnerPrincipal = _RUN,
):
    """Recompute the month (replacing its rows) and return them. Run the
    provider usage pull (which also pulls the cost reports) for the month
    first. The current month can be run
    and is partial until it ends."""
    await _enforce_rate_limit(request, response, principal)
    endpoint = "/partner/v1/cost-reconciliations/run"
    db = request.state.db
    month = parse_month(body.month)
    try:
        run = await reconcile_month(db, principal.tenant_id, month)
    except ValueError as exc:
        await _audit(request, principal, endpoint, "POST", 422)
        raise _problem(422, "Unprocessable Entity", str(exc)) from None
    rows = await _month_rows(db, principal.tenant_id, month)
    out = _run_body(run, rows)
    await _audit(request, principal, endpoint, "POST", 200, len(rows))
    return out


@partner_router.post(
    "/cost-reconciliations/{reconciliation_id}/acknowledge",
    summary="Acknowledge a flagged cost reconciliation row",
)
async def acknowledge_cost_reconciliation(
    reconciliation_id: UUID,
    request: Request,
    response: Response,
    principal: PartnerPrincipal = _RUN,
):
    """Mark a flagged row acknowledged. Acknowledging it again changes
    nothing and returns it as it is; a row that is not flagged is 409."""
    await _enforce_rate_limit(request, response, principal)
    db = request.state.db
    endpoint = f"/partner/v1/cost-reconciliations/{reconciliation_id}/acknowledge"
    row = await _load(db, principal.tenant_id, reconciliation_id)
    if row is None:
        await _audit(request, principal, endpoint, "POST", 404)
        raise _problem(404, "Not Found", "Cost reconciliation not found")
    try:
        await acknowledge(db, row, f"partner:{principal.partner_id}")
    except NotFlagged:
        await _audit(request, principal, endpoint, "POST", 409)
        raise _problem(409, "Conflict", "Only a flagged row can be acknowledged") from None
    body = {"data": serialize(row)}
    await db.commit()
    await _audit(request, principal, endpoint, "POST", 200, 1)
    return body


# ──────────────────────────────────────────────────────────────────────
# Tenant admin API
# ──────────────────────────────────────────────────────────────────────

admin_router = APIRouter(prefix="/api/v1/admin", tags=["Admin"], route_class=BoundedJsonRoute)
_ADMIN = Depends(require_admin(ADMIN_SCOPE))


def _admin_actor_id(principal: AdminPrincipal) -> str:
    if principal.token_id is not None:
        return f"{principal.kind}:{principal.token_id}"
    return principal.kind


@admin_router.get(
    "/cost-reconciliations", summary="List the tenant's monthly cost reconciliations"
)
async def admin_list_cost_reconciliations(
    request: Request,
    month: str | None = Query(default=None, pattern=MONTH_PATTERN, description="YYYY-MM"),
    provider: str | None = Query(default=None, max_length=64),
    flagged: bool | None = None,
    acknowledged: bool | None = None,
    limit: int = Query(default=500, ge=1, le=1000),
    principal: AdminPrincipal = _ADMIN,
) -> dict:
    stmt = _filtered(principal.tenant_id, month, provider, flagged, acknowledged)
    rows = (await request.state.db.execute(stmt.limit(limit))).scalars().all()
    return {"data": [serialize(r) for r in rows], "meta": {"total": len(rows)}}


@admin_router.post(
    "/cost-reconciliations/run", summary="Run the tenant's cost reconciliation for a month"
)
async def admin_run_cost_reconciliation(
    body: RunBody, request: Request, principal: AdminPrincipal = _ADMIN
) -> dict:
    """As the Partner API run: recompute the month (rows of a model still
    there keep their id and acknowledgement) and return its rows. Newly
    flagged rows are sent as `cost.reconciliation_gap` webhook events."""
    db = request.state.db
    month = parse_month(body.month)
    try:
        run = await reconcile_month(db, principal.tenant_id, month)
    except ValueError as exc:
        raise _problem(422, "Unprocessable Entity", str(exc)) from None
    await add_audit(
        request,
        db,
        tenant_id=principal.tenant_id,
        status_code=200,
        action=RUN_ACTION,
        principal=principal,
        target_type="cost_reconciliation_month",
        target_id=run.month,
        rows=run.rows,
        flagged=run.flagged,
        newly_flagged=run.newly_flagged,
        skipped=run.skipped,
    )
    await db.commit()
    return _run_body(run, await _month_rows(db, principal.tenant_id, month))


@admin_router.post(
    "/cost-reconciliations/{reconciliation_id}/acknowledge",
    summary="Acknowledge a flagged cost reconciliation row",
)
async def admin_acknowledge_cost_reconciliation(
    reconciliation_id: UUID, request: Request, principal: AdminPrincipal = _ADMIN
) -> dict:
    """Mark a flagged row acknowledged (audited). Acknowledging it again
    changes nothing; a row that is not flagged is 409."""
    db = request.state.db
    row = await _load(db, principal.tenant_id, reconciliation_id)
    if row is None:
        raise _problem(404, "Not Found", "Cost reconciliation not found")
    try:
        changed = await acknowledge(db, row, _admin_actor_id(principal))
    except NotFlagged:
        raise _problem(409, "Conflict", "Only a flagged row can be acknowledged") from None
    if changed:
        await add_audit(
            request,
            db,
            tenant_id=principal.tenant_id,
            status_code=200,
            action=ACK_ACTION,
            principal=principal,
            target_type="cost_reconciliation",
            target_id=row.id,
            month=row.month.strftime("%Y-%m"),
            provider=row.provider,
            model=row.model,
        )
    body = {"data": serialize(row)}
    await db.commit()
    return body


# ──────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────


async def _main(tenant: UUID | None, month: date) -> dict:
    from collector.app import SessionLocal, engine

    try:
        if tenant is None:
            return await run_all_tenants(SessionLocal, month=month)
        async with SessionLocal() as db:
            await rls.set_tenant(db, tenant)
            return asdict(await reconcile_month(db, tenant, month))
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--tenant", type=UUID)
    target.add_argument("--all-tenants", action="store_true")
    parser.add_argument("--month", help="YYYY-MM (UTC); default: last month")
    args = parser.parse_args(argv)
    try:
        month = parse_month(args.month) if args.month else previous_month(datetime.now(UTC))
    except ValueError as exc:
        parser.error(str(exc))
    logging.basicConfig(level=logging.INFO)
    print(json.dumps(asyncio.run(_main(args.tenant, month)), indent=2))


if __name__ == "__main__":
    main()
