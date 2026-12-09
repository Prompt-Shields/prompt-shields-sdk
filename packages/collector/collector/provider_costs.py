"""Provider cost reports: what OpenAI and Anthropic bill, per day (#348).

Reads the organisation cost endpoints with the same admin key as the usage
pull (collector/provider_usage.py), and stores one ``provider_costs`` row
per (day, project/workspace, line item):

  - OpenAI    ``GET /v1/organization/costs``, grouped by ``project_id`` and
    ``line_item``. ``amount.value`` is in currency units (USD). A token line
    item reads ``"<model>, <token type>"`` (``gpt-4o-2024-08-06, input``,
    ``gpt-4o-mini, cached input``); anything else (tool calls, storage,
    fine-tuning training) has no model.
  - Anthropic ``GET /v1/organizations/cost_report``, grouped by
    ``workspace_id`` and ``description``. ``amount`` is a decimal string in
    the currency's **cents**; it is divided by 100 here. ``cost_type``
    ``tokens`` rows carry ``model`` (and ``token_type``, ``service_tier``,
    ``context_window``); web search and code execution rows have no model.

Every amount is kept as reported (Decimal, never a float) with its
currency. The monthly reconciliation (collector/cost_reconciliation.py)
sums the rows with a model, per model, against the cost the SDK and gateway
reported, so it catches a provider billing differently from what you
tracked: a price that is not the contract's, or usage nobody reported.

Re-runs are idempotent: row ids are UUIDv5 values of the tenant, provider,
day, project and line item, so pulling an overlapping window replaces each
day's amounts with the provider's latest figures (cost reports settle a
day or two late). Like the usage pull, HTTP clients only call the fixed
vendor hosts, keys are ``SecretStr`` and never logged, and errors name the
HTTP status only.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

import httpx
from db.models import ProviderCost
from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from collector.provider_usage import (
    ANTHROPIC_BASE_URL,
    ANTHROPIC_VERSION,
    DAILY_PAGE_LIMIT,
    OPENAI_BASE_URL,
    ProviderUsageError,
    Sleep,
    _paginate,
    _parse_rfc3339,
    _ts,
)

COST_TYPE_TOKENS = "tokens"
_NAMESPACE = uuid.UUID("0c6c3f8e-5b1d-5f4a-8e2b-7d9a1c3e5f60")
_CENT = Decimal(100)
_MAX_AMOUNT = Decimal("1e14")
# The token-type part of an OpenAI line item: "input", "output",
# "cached input", "audio input", "input (batch)", ...
_OPENAI_TOKEN_SUFFIX = re.compile(
    r"^(?:(?:cached|uncached|audio|text|image|cache[ _-]?(?:read|write))[ _-])*"
    r"(?:input|output)(?:[ _-]tokens)?(?:\s*\([^)]*\))?$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CostRecord:
    provider: str
    day: date
    project_id: str | None
    line_item: str
    model: str | None
    cost_type: str
    amount: Decimal
    currency: str


def _decimal(value: object) -> Decimal:
    """A reported amount as Decimal (str() of a JSON number, so no binary
    float drift); anything unparseable is a provider error."""
    try:
        out = Decimal(str(value if value is not None else 0))
    except InvalidOperation:
        raise ProviderUsageError("cost report has a non-numeric amount") from None
    if not out.is_finite():
        raise ProviderUsageError("cost report has a non-numeric amount")
    if abs(out) >= _MAX_AMOUNT:
        # Numeric(20, 6) holds less than 1e14.
        raise ProviderUsageError("cost report has an out-of-range amount")
    return out


def openai_line_item_model(line_item: str | None) -> str | None:
    """The model of an OpenAI token line item, else None."""
    model, sep, kind = (line_item or "").rpartition(", ")
    if not sep or not model.strip() or not _OPENAI_TOKEN_SUFFIX.match(kind.strip()):
        return None
    return model.strip()


async def fetch_openai_costs(
    admin_key: SecretStr,
    start: datetime,
    end: datetime,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Sleep = asyncio.sleep,
) -> list[CostRecord]:
    headers = {"Authorization": f"Bearer {admin_key.get_secret_value()}"}
    params = [
        ("start_time", str(int(_ts(start).timestamp()))),
        ("end_time", str(int(_ts(end).timestamp()))),
        ("bucket_width", "1d"),
        ("group_by", "project_id"),
        ("group_by", "line_item"),
        ("limit", str(DAILY_PAGE_LIMIT)),
    ]
    records: list[CostRecord] = []
    async with httpx.AsyncClient(
        base_url=OPENAI_BASE_URL, transport=transport, timeout=30.0, follow_redirects=False
    ) as client:
        async for bucket in _paginate(
            client, "/v1/organization/costs", params, headers, "openai", sleep
        ):
            day = datetime.fromtimestamp(int(bucket["start_time"]), tz=UTC).date()
            for r in bucket.get("results") or []:
                amount = r.get("amount") or {}
                line_item = str(r.get("line_item") or "(none)")
                model = openai_line_item_model(line_item)
                records.append(
                    CostRecord(
                        provider="openai",
                        day=day,
                        project_id=r.get("project_id"),
                        line_item=line_item,
                        model=model,
                        cost_type=COST_TYPE_TOKENS if model else "other",
                        amount=_decimal(amount.get("value")),
                        currency=str(amount.get("currency") or "usd").lower(),
                    )
                )
    return records


def _anthropic_line_item(r: dict) -> str:
    """A stable line item for an Anthropic cost row: its description, else
    its breakdown fields."""
    if r.get("description"):
        return str(r["description"])
    parts = [r.get(k) for k in ("cost_type", "model", "token_type", "service_tier", "context_window")]
    return ", ".join(str(p) for p in parts if p) or "(none)"


async def fetch_anthropic_costs(
    admin_key: SecretStr,
    start: datetime,
    end: datetime,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Sleep = asyncio.sleep,
) -> list[CostRecord]:
    headers = {
        "x-api-key": admin_key.get_secret_value(),
        "anthropic-version": ANTHROPIC_VERSION,
    }
    params = [
        ("starting_at", _ts(start).strftime("%Y-%m-%dT%H:%M:%SZ")),
        ("ending_at", _ts(end).strftime("%Y-%m-%dT%H:%M:%SZ")),
        ("bucket_width", "1d"),
        ("group_by[]", "workspace_id"),
        ("group_by[]", "description"),
        ("limit", str(DAILY_PAGE_LIMIT)),
    ]
    records: list[CostRecord] = []
    async with httpx.AsyncClient(
        base_url=ANTHROPIC_BASE_URL, transport=transport, timeout=30.0, follow_redirects=False
    ) as client:
        async for bucket in _paginate(
            client, "/v1/organizations/cost_report", params, headers, "anthropic", sleep
        ):
            day = _parse_rfc3339(bucket["starting_at"]).astimezone(UTC).date()
            for r in bucket.get("results") or []:
                cost_type = str(r.get("cost_type") or "other")
                model = r.get("model") if cost_type == COST_TYPE_TOKENS else None
                records.append(
                    CostRecord(
                        provider="anthropic",
                        day=day,
                        project_id=r.get("workspace_id"),
                        line_item=_anthropic_line_item(r),
                        model=model or None,
                        cost_type=cost_type,
                        amount=_decimal(r.get("amount")) / _CENT,
                        currency=str(r.get("currency") or "usd").lower(),
                    )
                )
    return records


COST_FETCHERS = {"openai": fetch_openai_costs, "anthropic": fetch_anthropic_costs}


def cost_id_for(tenant_id: UUID, r: CostRecord) -> UUID:
    return uuid.uuid5(
        _NAMESPACE,
        "|".join(
            "" if p is None else str(p)
            for p in ("cost", tenant_id, r.provider, r.day.isoformat(), r.project_id,
                      r.line_item, r.currency)
        ),
    )


def aggregate(records: list[CostRecord]) -> list[CostRecord]:
    """Sum records sharing a row identity (one row per day, project and line
    item)."""
    merged: dict[tuple, CostRecord] = {}
    for r in records:
        k = (r.provider, r.day, r.project_id, r.line_item, r.currency)
        prev = merged.get(k)
        merged[k] = r if prev is None else replace(prev, amount=prev.amount + r.amount)
    return list(merged.values())


async def store_costs(db: AsyncSession, tenant_id: UUID, records: list[CostRecord]) -> dict:
    """Upsert the tenant's ``provider_costs`` rows for ``records`` (replacing
    the amount of a row already there). Does not commit."""
    created = updated = 0
    now = datetime.now(UTC)
    work = sorted(
        ((cost_id_for(tenant_id, r), r) for r in aggregate(records)), key=lambda w: w[0]
    )
    for rid, r in work:
        row = await db.get(ProviderCost, rid)
        if row is None:
            db.add(
                ProviderCost(
                    id=rid,
                    tenant_id=tenant_id,
                    provider=r.provider,
                    day=r.day,
                    project_id=r.project_id,
                    line_item=r.line_item,
                    model=r.model,
                    cost_type=r.cost_type,
                    amount=r.amount,
                    currency=r.currency,
                    pulled_at=now,
                )
            )
            created += 1
        else:
            row.amount = r.amount
            row.model = r.model
            row.cost_type = r.cost_type
            row.pulled_at = now
            updated += 1
    return {"cost_rows_created": created, "cost_rows_updated": updated}


async def pull_costs(
    db: AsyncSession,
    tenant_id: UUID,
    provider: str,
    key: SecretStr,
    start: datetime,
    end: datetime,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Sleep = asyncio.sleep,
) -> dict:
    """Fetch and store one provider's cost report for the window (does not
    commit). A failure is returned, never raised, so it never stops the
    usage pull: a malformed response is reported without its content, and a
    failed write is rolled back (the caller committed the usage already)."""
    try:
        records = await COST_FETCHERS[provider](key, start, end, transport=transport, sleep=sleep)
    except ProviderUsageError as exc:
        return {"status": "error", "error": str(exc).replace("usage API", "cost API")}
    except (KeyError, TypeError, ValueError, AttributeError):
        return {"status": "error", "error": f"{provider}: malformed cost report"}
    try:
        counts = await store_costs(db, tenant_id, records)
        await db.flush()
    except SQLAlchemyError:
        await db.rollback()
        return {"status": "error", "error": f"{provider}: cost report could not be stored"}
    return {"status": "ok", "records": len(records), **counts}
