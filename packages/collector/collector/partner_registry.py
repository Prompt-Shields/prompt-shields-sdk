"""Partner API router — /partner/v1/*.

Read-only registry surface for EA tool integrations (Ardoq, LeanIX,
ServiceNow). Mirrors `/api/v1/registry/*` but with:

  - OAuth-or-API-key authentication via `partner_auth.resolve_partner`
  - One scope per route (`partner_scopes.SCOPES`), 403 without it
  - Per-partner rate limiting by tier (default 1000 req/min)
  - Audit logging on every request
  - Two new endpoints not in the internal API: /changes and /export

Response envelopes match the internal registry for consistency:
  { "data": [...], "meta": {"total", "has_more", "next_cursor"} }

Errors follow RFC 7807 Problem Details:
  { "type", "title", "status", "detail" }
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Literal
from uuid import UUID

from db.models import (
    AIAsset,
    AIUsageEvent,
    DataFlow,
    PartnerCredential,
    RiskMapping,
    Tenant,
)
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import and_, case, func, select

from collector import (
    aibom,
    attestation,
    cost_allocation,
    cost_attribution,
    focus_export,
    usage_rollups,
)
from collector.attestation import (
    AttestationState,
    add_attestation_summaries,
    attestation_changes_since,
)
from collector.audit import record_read
from collector.ingest import CACHE_HIT_STATUSES, LEARNER_EXPLORE
from collector.lifecycle import LifecycleState, lifecycle_change_for
from collector.loss_accounting import tenant_coverage
from collector.mcp_usage import MAX_PAGE, tools_page, usage_page
from collector.partner_auth import (
    PartnerPrincipal,
    require_scope,
)
from collector.partner_rate_limit import get_rate_limiter
from collector.partner_scopes import DEFAULT_RATE_LIMIT
from collector.retention import get_retention_cutoff, rollup_cutoff
from collector.risk_suggestions import RiskStatus, risk_dict, risk_status_filter
from collector.usage_reports import (
    SavingsGroupBy,
    outcome_signal_columns,
    outcome_signal_counts,
    savings_report,
    sovereign_share,
    sovereign_share_columns,
    sovereign_share_report,
)

router = APIRouter(prefix="/partner/v1", tags=["Partner API"])


# ──────────────────────────────────────────────────────────────────────
# Cross-cutting helpers
# ──────────────────────────────────────────────────────────────────────


async def _audit(
    request: Request,
    principal: PartnerPrincipal,
    endpoint: str,
    method: str,
    status_code: int,
    response_count: int | None = None,
    asset_ids: list[UUID | str] | None = None,
) -> None:
    """Write one row to partner_audit_log. Best-effort — never raises.

    Thin wrapper over `collector.audit.record_read`, the same writer the
    tenant registry uses, so every partner endpoint that calls `_audit`
    also records path asset ids and redacted query params. List-style
    endpoints pass the returned `asset_ids`.
    """
    await record_read(
        request,
        tenant_id=principal.tenant_id,
        partner_id=principal.partner_id,
        endpoint=endpoint,
        method=method,
        status_code=status_code,
        response_count=response_count,
        asset_ids=asset_ids,
    )


async def _enforce_rate_limit(
    request: Request,
    response: Response,
    principal: PartnerPrincipal,
) -> None:
    """Enforce per-partner rate limit. Sets X-RateLimit-* headers on the
    response. Raises 429 on exceed.

    The limit comes from the credential's tier or custom limit, resolved
    with the principal; the lookup is only a fallback for principals built
    without a credential row."""
    limit = principal.rate_limit
    if limit is None:
        db = request.state.db
        stmt = select(PartnerCredential.rate_limit).where(
            PartnerCredential.id == principal.partner_id
        )
        limit = (await db.execute(stmt)).scalar() or DEFAULT_RATE_LIMIT

    result = await get_rate_limiter().acheck(principal.partner_id, limit)
    response.headers["X-RateLimit-Limit"] = str(result.limit)
    response.headers["X-RateLimit-Remaining"] = str(result.remaining)
    response.headers["X-RateLimit-Reset"] = str(result.reset_at)

    if not result.allowed:
        await _audit(
            request,
            principal,
            endpoint=str(request.url.path),
            method=request.method,
            status_code=429,
        )
        raise HTTPException(
            status_code=429,
            detail={
                "type": "about:blank",
                "title": "Too Many Requests",
                "status": 429,
                "detail": f"Rate limit exceeded. Retry after {result.retry_after} seconds.",
            },
            headers={"Retry-After": str(result.retry_after)},
        )


# ──────────────────────────────────────────────────────────────────────
# Serializers
# ──────────────────────────────────────────────────────────────────────


def _asset_dict(a: AIAsset) -> dict:
    return {
        "id": str(a.id),
        "vendor": a.vendor,
        "model": a.model,
        "use_case_name": a.use_case_name,
        "business_unit": a.business_unit,
        "owner_email": a.owner_email,
        "environment": a.environment,
        "region": a.region,
        "modality": a.modality,
        "status": a.status,
        "data_classification": a.data_classification,
        "discovery_source": a.discovery_source,
        "confidence": a.confidence,
        "first_seen": a.first_seen.isoformat() if a.first_seen else None,
        "last_seen": a.last_seen.isoformat() if a.last_seen else None,
        "lifecycle_state": a.lifecycle_state or "active",
        "lifecycle_changed_at": (
            a.lifecycle_changed_at.isoformat() if a.lifecycle_changed_at else None
        ),
        "retired_by": a.retired_by,
        "retired_in_use_at": (
            a.retired_in_use_at.isoformat() if a.retired_in_use_at else None
        ),
    }


def _flow_dict(f: DataFlow) -> dict:
    return {
        "id": str(f.id),
        "source_system": f.source_system,
        "destination_system": f.destination_system,
        "data_classification": f.data_classification,
        "direction": f.direction,
        "detected_pii_types": f.detected_pii_types,
    }


# ──────────────────────────────────────────────────────────────────────
# Health (no auth)
# ──────────────────────────────────────────────────────────────────────


@router.get("/health", summary="Health check (no auth)")
async def health() -> dict:
    return {"status": "ok", "version": "1.0.0"}


# ──────────────────────────────────────────────────────────────────────
# Assets
# ──────────────────────────────────────────────────────────────────────


@router.get("/assets", summary="List AI assets")
async def list_assets(
    request: Request,
    response: Response,
    principal: PartnerPrincipal = Depends(require_scope("assets:read")),  # noqa: B008 - FastAPI dependency marker, by design
    business_unit: str | None = None,
    status: str | None = None,
    lifecycle_state: LifecycleState | None = None,
    discovery_source: str | None = None,
    since: str | None = None,
    after: str | None = None,
    vendor: str | None = None,
    confidence: str | None = None,
    data_classification: str | None = None,
    attestation_field: str | None = Query(
        default=None,
        description="With attestation_state: only assets whose current attestation "
        "of this field (asset, owner, data_classification) is in that state",
    ),
    attestation_state: AttestationState | None = Query(  # noqa: B008 - FastAPI marker
        default=None,
        description="With attestation_field. `unreviewed` includes never-attested fields",
    ),
    limit: int = Query(default=50, le=200, ge=1),
):
    await _enforce_rate_limit(request, response, principal)
    db = request.state.db

    conditions = [AIAsset.tenant_id == principal.tenant_id]
    try:
        review = attestation.list_filter(
            principal.tenant_id, attestation_field, attestation_state
        )
    except ValueError as exc:
        await _audit(request, principal, "/partner/v1/assets", "GET", 400)
        raise HTTPException(
            status_code=400,
            detail={
                "type": "about:blank",
                "title": "Bad Request",
                "status": 400,
                "detail": str(exc),
            },
        ) from exc
    if review is not None:
        conditions.append(review)
    if business_unit:
        conditions.append(AIAsset.business_unit == business_unit)
    if status:
        conditions.append(AIAsset.status == status)
    if lifecycle_state:
        conditions.append(AIAsset.lifecycle_state == lifecycle_state)
    if discovery_source:
        conditions.append(AIAsset.discovery_source.any(discovery_source))
    if since:
        conditions.append(AIAsset.first_seen >= datetime.fromisoformat(since))
    if after:
        conditions.append(AIAsset.id > UUID(after))
    if vendor:
        conditions.append(AIAsset.vendor == vendor)
    if confidence:
        # Filter for assets at or above the requested confidence level.
        order = ["low", "medium", "high", "verified"]
        if confidence in order:
            threshold = order.index(confidence)
            conditions.append(
                AIAsset.confidence.in_(order[threshold:])
            )
    if data_classification:
        conditions.append(AIAsset.data_classification == data_classification)

    total = (await db.execute(
        select(func.count(AIAsset.id)).where(and_(*conditions))
    )).scalar() or 0

    rows = (
        await db.execute(
            select(AIAsset)
            .where(and_(*conditions))
            .order_by(AIAsset.id)
            .limit(limit)
        )
    ).scalars().all()

    data = [_asset_dict(a) for a in rows]
    await add_attestation_summaries(db, principal.tenant_id, rows, data)
    has_more = len(data) == limit and total > limit
    next_cursor = data[-1]["id"] if has_more and data else None

    await _audit(
        request,
        principal,
        endpoint="/partner/v1/assets",
        method="GET",
        status_code=200,
        response_count=len(data),
        asset_ids=[a["id"] for a in data],
    )

    return {
        "data": data,
        "meta": {"total": total, "has_more": has_more, "next_cursor": next_cursor},
    }


@router.get("/assets/{asset_id}", summary="Get one asset")
async def get_asset(
    asset_id: UUID,
    request: Request,
    response: Response,
    principal: PartnerPrincipal = Depends(require_scope("assets:read")),  # noqa: B008 - FastAPI dependency marker, by design
):
    await _enforce_rate_limit(request, response, principal)
    db = request.state.db
    row = (
        await db.execute(
            select(AIAsset).where(
                AIAsset.id == asset_id,
                AIAsset.tenant_id == principal.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        await _audit(request, principal, f"/partner/v1/assets/{asset_id}", "GET", 404)
        raise HTTPException(
            status_code=404,
            detail={
                "type": "about:blank",
                "title": "Not Found",
                "status": 404,
                "detail": "Asset not found",
            },
        )
    body = _asset_dict(row)
    await add_attestation_summaries(db, principal.tenant_id, [row], [body])
    await _audit(request, principal, f"/partner/v1/assets/{asset_id}", "GET", 200, 1)
    return body


@router.get("/assets/{asset_id}/data-flows", summary="Get data flows for an asset")
async def get_data_flows(
    asset_id: UUID,
    request: Request,
    response: Response,
    principal: PartnerPrincipal = Depends(require_scope("data-flows:read")),  # noqa: B008 - FastAPI dependency marker, by design
):
    await _enforce_rate_limit(request, response, principal)
    db = request.state.db
    rows = (
        await db.execute(
            select(DataFlow).where(
                DataFlow.asset_id == asset_id,
                DataFlow.tenant_id == principal.tenant_id,
            )
        )
    ).scalars().all()
    await _audit(
        request, principal, f"/partner/v1/assets/{asset_id}/data-flows", "GET", 200, len(rows)
    )
    return {
        "data": [_flow_dict(f) for f in rows],
        "meta": {"tenant_id": str(principal.tenant_id)},
    }


@router.get("/assets/{asset_id}/risks", summary="Get risk mappings for an asset")
async def get_risks(
    asset_id: UUID,
    request: Request,
    response: Response,
    principal: PartnerPrincipal = Depends(require_scope("risks:read")),  # noqa: B008 - FastAPI dependency marker, by design
    status: RiskStatus | None = Query(  # noqa: B008 - FastAPI query marker, by design
        default=None,
        description="Only mappings with this status. Default: confirmed.",
    ),
):
    await _enforce_rate_limit(request, response, principal)
    db = request.state.db
    rows = (
        await db.execute(
            select(RiskMapping)
            .where(
                RiskMapping.asset_id == asset_id,
                RiskMapping.tenant_id == principal.tenant_id,
                risk_status_filter(status, default="confirmed"),
            )
            .order_by(RiskMapping.framework, RiskMapping.risk_category, RiskMapping.id)
        )
    ).scalars().all()
    await _audit(
        request, principal, f"/partner/v1/assets/{asset_id}/risks", "GET", 200, len(rows)
    )
    return {
        "data": [risk_dict(r) for r in rows],
        "meta": {"tenant_id": str(principal.tenant_id)},
    }


# Supported `period` values for /usage-summary, in days.
USAGE_PERIODS: dict[str, int] = {"7d": 7, "30d": 30, "90d": 90}


async def _usage_since(db, tenant_id: UUID, period: str) -> datetime:
    """Start of the trailing `period` window, clamped to retention.

    Never report events past the tenant's retention period, even if the
    purge has not run yet (#85).
    """
    now = datetime.now(UTC)
    since = now - timedelta(days=USAGE_PERIODS[period])
    cutoff = await get_retention_cutoff(db, tenant_id, now)
    if cutoff is not None and cutoff > since:
        since = cutoff
    return since


@router.get(
    "/assets/{asset_id}/usage-summary", summary="Get usage summary for an asset"
)
async def get_usage_summary(
    asset_id: UUID,
    request: Request,
    response: Response,
    period: Literal["7d", "30d", "90d"] = Query(
        default="30d", description="Time period for aggregation"
    ),
    principal: PartnerPrincipal = Depends(require_scope("usage:read")),  # noqa: B008 - FastAPI dependency marker, by design
):
    """Aggregated usage for one asset over the trailing `period`.

    Aggregates `ai_usage_events` only; never returns individual events or
    prompt content. An asset outside the caller's tenant is a 404, the same
    as an asset that does not exist, so existence does not leak.
    """
    await _enforce_rate_limit(request, response, principal)
    db = request.state.db
    endpoint = f"/partner/v1/assets/{asset_id}/usage-summary"

    owned = (
        await db.execute(
            select(AIAsset.id).where(
                AIAsset.id == asset_id,
                AIAsset.tenant_id == principal.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if owned is None:
        await _audit(request, principal, endpoint, "GET", 404)
        raise HTTPException(
            status_code=404,
            detail={
                "type": "about:blank",
                "title": "Not Found",
                "status": 404,
                "detail": "Asset not found",
            },
        )

    since = await _usage_since(db, principal.tenant_id, period)
    row = (
        (
            await db.execute(
                select(
                    func.count(AIUsageEvent.id).label("total_requests"),
                    func.sum(AIUsageEvent.tokens_in).label("total_tokens_in"),
                    func.sum(AIUsageEvent.tokens_out).label("total_tokens_out"),
                    func.sum(AIUsageEvent.tokens_cached).label("total_tokens_cached"),
                    func.sum(AIUsageEvent.tokens_cache_write).label(
                        "total_tokens_cache_write"
                    ),
                    func.sum(AIUsageEvent.tokens_reasoning).label(
                        "total_tokens_reasoning"
                    ),
                    func.sum(AIUsageEvent.cost).label("estimated_cost_usd"),
                    func.count(func.distinct(AIUsageEvent.session_id)).label(
                        "unique_sessions"
                    ),
                    func.avg(AIUsageEvent.latency_ms).label("avg_latency_ms"),
                    # NULL unless both costs were reported, so sum() skips it.
                    func.sum(AIUsageEvent.counterfactual_cost - AIUsageEvent.cost).label(
                        "savings_usd"
                    ),
                    func.count(AIUsageEvent.fallback_chain).label("fallback_reported"),
                    func.count(
                        case(
                            (func.jsonb_array_length(AIUsageEvent.fallback_chain) > 0, 1)
                        )
                    ).label("fallback_requests"),
                    *sovereign_share_columns(),
                    *budget_cache_columns(),
                    *learner_columns(),
                    *outcome_signal_columns(),
                ).where(
                    AIUsageEvent.asset_id == asset_id,
                    AIUsageEvent.tenant_id == principal.tenant_id,
                    AIUsageEvent.timestamp >= since,
                )
            )
        )
        .mappings()
        .one()
    )

    await _audit(request, principal, endpoint, "GET", 200, 1)
    return _usage_summary_dict(row, period)


def _usage_summary_dict(row, period: str) -> dict:
    """Shape an aggregate row into the documented `UsageSummary` schema.

    Counts and token totals are 0 when there were no events. Cost, latency,
    savings, fallback rate and sovereign share are null when no event in the
    window reported what they need, because 0 would claim a measurement
    never taken. savings_usd sums counterfactual_cost - cost over events
    reporting both; fallback_rate is the share of events reporting a
    fallback_chain whose chain is not empty; sovereign_share is the share of
    events reporting a served_jurisdiction that was in the EEA;
    outcome_signal_counts counts, per class, the events reporting
    outcome_signals that carried it (null when none reported any).
    """
    cost = row["estimated_cost_usd"]
    latency = row["avg_latency_ms"]
    savings = row["savings_usd"]
    fallback_reported = int(row["fallback_reported"] or 0)
    return {
        "total_requests": int(row["total_requests"] or 0),
        "total_tokens_in": int(row["total_tokens_in"] or 0),
        "total_tokens_out": int(row["total_tokens_out"] or 0),
        "total_tokens_cached": int(row["total_tokens_cached"] or 0),
        "total_tokens_cache_write": int(row["total_tokens_cache_write"] or 0),
        "total_tokens_reasoning": int(row["total_tokens_reasoning"] or 0),
        "estimated_cost_usd": round(float(cost), 6) if cost is not None else None,
        "unique_sessions": int(row["unique_sessions"] or 0),
        "avg_latency_ms": round(float(latency)) if latency is not None else None,
        "savings_usd": round(float(savings), 6) if savings is not None else None,
        "fallback_rate": (
            round(int(row["fallback_requests"] or 0) / fallback_reported, 4)
            if fallback_reported
            else None
        ),
        "sovereign_share": sovereign_share(row),
        **budget_cache_summary(row),
        **learner_summary(row),
        **outcome_signal_counts(row),
        "period": period,
    }


def budget_cache_columns() -> list:
    """Aggregate columns for the budget and cache fields (#28, #29, #33).

    count() skips NULL, so the *_reported counts are the events that sent
    the field at all, and the case() counts only the matching ones.

    The gateway reports each cache lookup once: current gateways as
    cache_status on the call's own event (cost_source "cache" on a hit),
    released gateways up to sdk v0.4.0 as a cache-only event per lookup (no
    cost_source; the call's own event has no cache_status). So every event
    with a cache_status is one lookup, and the hit rate is right for both,
    and for a mix of them during a rollout. Only unreleased main builds
    between #261 and the per-request event sent a hit twice (the cache-only
    event and the call's cost_source "cache" event); taking hits from
    cost_source "cache" events alone would instead count no hit at all for
    the released gateways.
    """
    action = AIUsageEvent.budget_action
    status = AIUsageEvent.cache_status
    return [
        func.count(action).label("budget_reported"),
        func.count(case((action == "downgraded", 1))).label("budget_downgraded"),
        func.count(case((action == "blocked", 1))).label("budget_blocked"),
        func.count(status).label("cache_reported"),
        func.count(case((status.in_(CACHE_HIT_STATUSES), 1))).label("cache_hits"),
        func.sum(AIUsageEvent.cache_saved_cost).label("cache_saved_usd"),
        func.sum(AIUsageEvent.est_tokens_saved).label("cache_tokens_saved"),
    ]


def budget_cache_summary(row) -> dict:
    """Budget and cache fields of `UsageSummary`.

    Each is null when no event in the window reported what it needs: the
    budget counts when none reported a budget_action, cache_hit_rate when
    none reported a cache_status, cache_saved_usd when none reported a
    cache_saved_cost, cache_tokens_saved when none reported an
    est_tokens_saved. cache_hit_rate is the share of the gateway's cache
    lookup events that were hits (exact or semantic); see
    budget_cache_columns.
    """
    budget_reported = int(row["budget_reported"] or 0)
    cache_reported = int(row["cache_reported"] or 0)
    saved = row["cache_saved_usd"]
    tokens_saved = row["cache_tokens_saved"]
    return {
        "budget_downgraded_requests": (
            int(row["budget_downgraded"] or 0) if budget_reported else None
        ),
        "budget_blocked_requests": int(row["budget_blocked"] or 0) if budget_reported else None,
        "cache_hit_rate": (
            round(int(row["cache_hits"] or 0) / cache_reported, 4) if cache_reported else None
        ),
        "cache_saved_usd": round(float(saved), 6) if saved is not None else None,
        "cache_tokens_saved": int(tokens_saved) if tokens_saved is not None else None,
    }


def learner_columns() -> list:
    """Aggregate columns for the routing learner's auto mode (#34).

    count() skips NULL: route_learner_mode is set only on calls the learner
    decided, so learner_requests counts those and learner_explored the
    ones it explored.
    """
    mode = AIUsageEvent.route_learner_mode
    return [
        func.count(mode).label("learner_requests"),
        func.count(case((mode == LEARNER_EXPLORE, 1))).label("learner_explored"),
    ]


def learner_summary(row) -> dict:
    """Routing learner fields of `UsageSummary`.

    learner_routed_share is the share of all events the learner decided
    (exploit, explore or policy); 0 when it decided none, null only when
    there were no events. learner_explore_share is the share of the
    learner-decided events that it explored; null when it decided none.
    """
    total = int(row["total_requests"] or 0)
    learner = int(row["learner_requests"] or 0)
    explored = int(row["learner_explored"] or 0)
    return {
        "learner_requests": learner,
        "learner_routed_share": round(learner / total, 4) if total else None,
        "learner_explore_share": round(explored / learner, 4) if learner else None,
    }


@router.get("/usage/savings", summary="Realised routing savings vs. counterfactual")
async def get_usage_savings(
    request: Request,
    response: Response,
    period: Literal["7d", "30d", "90d"] = Query(
        default="30d", description="Time period for aggregation"
    ),
    group_by: SavingsGroupBy = Query(  # noqa: B008 - FastAPI query marker, by design
        default="none",
        description="Bucket by time (UTC day/week/month), asset, use case or business unit",
    ),
    principal: PartnerPrincipal = Depends(require_scope("usage:read")),  # noqa: B008 - FastAPI dependency marker, by design
):
    """Tenant-wide savings: what routed calls cost against what they would
    have cost on their baseline model, over the trailing `period`.

    Only events reporting both `cost` and `counterfactual_cost` count
    towards savings; see `collector.usage_reports`. Aggregates only.
    """
    await _enforce_rate_limit(request, response, principal)
    db = request.state.db
    since = await _usage_since(db, principal.tenant_id, period)
    body = await savings_report(db, principal.tenant_id, since, period, group_by)
    await _audit(request, principal, "/partner/v1/usage/savings", "GET", 200, len(body["data"]))
    return body


@router.get(
    "/usage/sovereign-share",
    summary="Share of calls and spend served in the EEA, by sensitivity level",
)
async def get_usage_sovereign_share(
    request: Request,
    response: Response,
    period: Literal["7d", "30d", "90d"] = Query(
        default="30d", description="Time period for aggregation"
    ),
    principal: PartnerPrincipal = Depends(require_scope("usage:read")),  # noqa: B008 - FastAPI dependency marker, by design
):
    """Tenant-wide sovereign share over the trailing `period`: calls and
    spend served in an EEA jurisdiction, overall and per sensitivity level.
    Events without a `served_jurisdiction` are left out of both sides of
    each share. Aggregates only."""
    await _enforce_rate_limit(request, response, principal)
    db = request.state.db
    since = await _usage_since(db, principal.tenant_id, period)
    body = await sovereign_share_report(db, principal.tenant_id, since, period)
    await _audit(
        request,
        principal,
        "/partner/v1/usage/sovereign-share",
        "GET",
        200,
        len(body["by_sensitivity_level"]),
    )
    return body


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={
            "type": "about:blank",
            "title": "Bad Request",
            "status": 400,
            "detail": detail,
        },
    )


def _utc(value: datetime) -> datetime:
    """A query datetime in UTC; one without an offset is taken as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


_SERIES_FROM = Query(
    default=None,
    alias="from",
    description="Inclusive start (ISO 8601, UTC if no offset), rounded down to a "
    "whole bucket. Default: 2 days (hour), 30 days (day) or 182 days (week) "
    "before `to`. Clamped to rollup retention",
)
_SERIES_TO = Query(
    default=None,
    alias="to",
    description="Exclusive end (ISO 8601, UTC if no offset), rounded up to a whole "
    "bucket. Default: now",
)
_SERIES_GROUP_BY = Query(
    default="none",
    max_length=80,
    description="Split each bucket by user (user id hash), team, project, use_case "
    "(the asset's use case), service (calling service), model, provider, API "
    "surface, asset, model_family, cloud_project, cloud_account, or tag:<key> for a "
    "key in the tenant's settings.cost_tag_keys",
)
_SERIES_GRANULARITY = Query(
    default="day", description="UTC hour, day or ISO week (Monday)"
)


async def _tenant_settings(request: Request, principal: PartnerPrincipal) -> dict:
    return (
        await request.state.db.execute(
            select(Tenant.settings).where(Tenant.id == principal.tenant_id)
        )
    ).scalar_one_or_none() or {}


def _check_group_by(group_by: str, allowed, tenant_settings: dict) -> tuple[str, str | None]:
    try:
        return cost_attribution.parse_group_by(group_by, allowed, tenant_settings)
    except cost_attribution.GroupByError as exc:
        raise _bad_request(str(exc)) from exc


async def _series_window(
    request: Request, principal: PartnerPrincipal, granularity, start, end, group_by: str
):
    tenant_settings = await _tenant_settings(request, principal)
    _check_group_by(group_by, usage_rollups.GROUP_BY_VALUES, tenant_settings)
    try:
        return usage_rollups.resolve_window(
            granularity,
            _utc(start) if start is not None else None,
            _utc(end) if end is not None else None,
            tenant_settings,
            datetime.now(UTC),
        )
    except ValueError as exc:
        raise _bad_request(str(exc)) from exc


@router.get("/usage/series", summary="Tenant-wide usage time series")
async def get_usage_series(
    request: Request,
    response: Response,
    group_by: str = _SERIES_GROUP_BY,
    granularity: usage_rollups.Granularity = _SERIES_GRANULARITY,
    start: datetime | None = _SERIES_FROM,
    end: datetime | None = _SERIES_TO,
    limit: int = Query(default=1000, ge=1, le=usage_rollups.MAX_PAGE),
    cursor: str | None = None,
    principal: PartnerPrincipal = Depends(require_scope("usage:read")),  # noqa: B008 - FastAPI dependency marker, by design
):
    """Requests, tokens by type, cost, cache savings and error rate per UTC
    hour, day or week, optionally split by one dimension, read from the
    usage rollups (kept about 25 months, beyond raw retention). Aggregates
    only; users appear as their salted hash, never a raw id."""
    try:
        offset = usage_rollups.decode_cursor(cursor)
    except ValueError as exc:
        raise _bad_request("Invalid cursor") from exc
    await _enforce_rate_limit(request, response, principal)
    window = await _series_window(request, principal, granularity, start, end, group_by)
    body = await usage_rollups.series_page(
        request.state.db,
        principal.tenant_id,
        group_by=group_by,
        granularity=granularity,
        window=window,
        limit=limit,
        offset=offset,
    )
    await _audit(request, principal, "/partner/v1/usage/series", "GET", 200, len(body["data"]))
    return body


@router.get("/usage/series/export", summary="Export the usage time series as CSV or JSON Lines")
async def export_usage_series(
    request: Request,
    response: Response,
    group_by: str = _SERIES_GROUP_BY,
    granularity: usage_rollups.Granularity = _SERIES_GRANULARITY,
    start: datetime | None = _SERIES_FROM,
    end: datetime | None = _SERIES_TO,
    format: usage_rollups.ExportFormat = Query(  # noqa: B008 - FastAPI query marker, by design
        default="csv", description="`csv` or `jsonl` (one JSON object per line)"
    ),
    principal: PartnerPrincipal = Depends(require_scope("usage:export")),  # noqa: B008 - FastAPI dependency marker, by design
):
    """Every bucket of `/usage/series` for the window in one file, beside the
    FOCUS export. 400 when the window holds more than 100,000 buckets."""
    await _enforce_rate_limit(request, response, principal)
    window = await _series_window(request, principal, granularity, start, end, group_by)
    rows = await usage_rollups.series_rows(
        request.state.db,
        principal.tenant_id,
        group_by=group_by,
        granularity=granularity,
        window=window,
    )
    if rows is None:
        raise _bad_request(
            f"The window holds more than {usage_rollups.EXPORT_MAX_ROWS} buckets; narrow it"
        )
    await _audit(request, principal, "/partner/v1/usage/series/export", "GET", 200, len(rows))
    stamp = f"{window.start:%Y%m%dT%H%M%SZ}-{window.end:%Y%m%dT%H%M%SZ}"
    headers = {k: v for k, v in response.headers.items() if k.startswith("x-ratelimit-")}
    headers.update(
        {
            "Content-Disposition": (
                f'attachment; filename="usage-{granularity}-{group_by.replace(":", "-")}-{stamp}.{format}"'
            ),
            "Cache-Control": "no-store",
        }
    )
    return Response(
        usage_rollups.serialize(rows, format),
        media_type=focus_export.MEDIA_TYPES[format],
        headers=headers,
    )


@router.get("/cost/showback", summary="Monthly cost showback per team, project, user, service or tag")
async def get_cost_showback(
    request: Request,
    response: Response,
    group_by: str = Query(
        default="team",
        max_length=80,
        description="team, project, user (user id hash), service (calling service), "
        "model_family, cloud_project, cloud_account or tag:<key> for a key in the "
        "tenant's settings.cost_tag_keys",
    ),
    period: str | None = Query(
        default=None,
        max_length=7,
        description="UTC month, YYYY-MM. Default: the current month",
    ),
    allocation: Literal["apply", "none"] = Query(
        default="apply",
        description="`apply`: with group_by team or project, the tenant's shared-cost "
        "allocation rules move cost between the groups. `none`: cost as attributed",
    ),
    principal: PartnerPrincipal = Depends(require_scope("usage:read")),  # noqa: B008 - FastAPI dependency marker, by design
):
    """Cost and usage of one UTC month per group, from the daily usage
    rollups (collector/cost_attribution.py). Spend no group claims is in
    ``unallocated``; ``cost_cents`` are allocated so the groups plus
    unallocated equal ``total.cost_cents``, the tenant's total for the
    month, to the cent. Shared-cost allocation rules
    (collector/cost_allocation.py) move cost, never the total."""
    await _enforce_rate_limit(request, response, principal)
    tenant_settings = await _tenant_settings(request, principal)
    dimension, tag_key = _check_group_by(
        group_by, cost_attribution.SHOWBACK_GROUP_BY, tenant_settings
    )
    now = datetime.now(UTC)
    period = period or f"{now:%Y-%m}"
    try:
        start, end = cost_attribution.month_window(period)
    except ValueError as exc:
        raise _bad_request(str(exc)) from exc
    rules = (
        await cost_allocation.load_rules(request.state.db, principal.tenant_id)
        if allocation == "apply"
        else []
    )
    body = await cost_attribution.showback(
        request.state.db,
        principal.tenant_id,
        dimension=dimension,
        tag_key=tag_key,
        start=start,
        end=end,
        allocation_rules=rules,
        tenant_settings=tenant_settings,
    )
    allocated = body.pop("allocation")
    mark = await usage_rollups.watermark(request.state.db, principal.tenant_id)
    body["meta"] = {
        "group_by": group_by,
        "period": period,
        "from": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "to": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "currency": "USD",
        "rolled_up_at": mark.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if mark else None,
        # The month starts before rollup retention: older days are gone.
        "partial": start < rollup_cutoff(tenant_settings, now),
        "allocation": allocated,
    }
    await _audit(request, principal, "/partner/v1/cost/showback", "GET", 200, len(body["data"]))
    return body


@router.get(
    "/usage/focus-export",
    summary="Export AI usage cost in the FinOps FOCUS format",
)
async def export_usage_focus(
    request: Request,
    response: Response,
    start: datetime | None = Query(  # noqa: B008 - FastAPI query marker, by design
        default=None,
        description="Inclusive start (ISO 8601 date or date-time, UTC if no offset). "
        "Default: 30 days before `end`",
    ),
    end: datetime | None = Query(  # noqa: B008 - FastAPI query marker, by design
        default=None,
        description="Exclusive end (ISO 8601 date or date-time, UTC if no offset). "
        "Default: now",
    ),
    format: focus_export.ExportFormat = Query(  # noqa: B008 - FastAPI query marker, by design
        default="csv", description="`csv` or `jsonl` (one JSON object per line)"
    ),
    granularity: focus_export.Granularity = Query(  # noqa: B008 - FastAPI query marker, by design
        default="day", description="Charge period: one UTC `hour` or `day` per row"
    ),
    cost_mode: focus_export.CostMode = Query(  # noqa: B008 - FastAPI query marker, by design
        default="estimated",
        description="`estimated`: cost columns carry the estimated cost. `merge_safe`: "
        "they are 0 (FOCUS rule for a data generator that is not the invoice "
        "issuer), and the estimate is only in `x_EstimatedCost`",
    ),
    allocation: Literal["apply", "none"] = Query(
        default="apply",
        description="`apply`: rows a shared-cost allocation rule moves are split into "
        "allocated rows (FOCUS `Allocated*` columns). `none`: rows as attributed",
    ),
    principal: PartnerPrincipal = Depends(require_scope("usage:export")),  # noqa: B008 - FastAPI dependency marker, by design
):
    """AI usage cost as FOCUS v1.4 Cost and Usage rows, streamed.

    One row per UTC hour or day, asset, model and provider; see
    `collector.focus_export` for the column mapping. The window is clamped
    to the tenant's retention period. Events without a cost are left out.
    """
    now = datetime.now(UTC)
    end_at = _utc(end) if end is not None else now
    start_at = _utc(start) if start is not None else end_at - timedelta(days=30)
    if start_at >= end_at:
        raise _bad_request("`start` must be before `end`")
    if end_at - start_at > timedelta(days=focus_export.MAX_RANGE_DAYS):
        raise _bad_request(
            f"The window may span at most {focus_export.MAX_RANGE_DAYS} days"
        )

    await _enforce_rate_limit(request, response, principal)
    db = request.state.db
    # Never export events past the tenant's retention period, even if the
    # purge has not run yet.
    cutoff = await get_retention_cutoff(db, principal.tenant_id, now)
    if cutoff is not None and cutoff > start_at:
        start_at = min(cutoff, end_at)
    tenant = (
        await db.execute(
            select(Tenant.name, Tenant.settings).where(Tenant.id == principal.tenant_id)
        )
    ).one_or_none()
    tenant_name = (tenant.name if tenant else None) or str(principal.tenant_id)

    await _audit(request, principal, "/partner/v1/usage/focus-export", "GET", 200)

    stamp = f"{start_at:%Y%m%dT%H%M%SZ}-{end_at:%Y%m%dT%H%M%SZ}"
    headers = {
        k: v for k, v in response.headers.items() if k.startswith("x-ratelimit-")
    }
    headers.update(
        {
            "Content-Disposition": (
                f'attachment; filename="focus-cost-{stamp}.{format}"'
            ),
            "X-Focus-Version": focus_export.FOCUS_VERSION,
            "X-Export-Window-Start": focus_export.focus_datetime(start_at),
            "X-Export-Window-End": focus_export.focus_datetime(end_at),
            "Cache-Control": "no-store",
        }
    )
    return focus_export.StreamExportResponse(
        focus_export.stream_export(
            db.bind,
            tenant_id=principal.tenant_id,
            tenant_name=tenant_name,
            start=start_at,
            end=end_at,
            granularity=granularity,
            cost_mode=cost_mode,
            fmt=format,
            allocation=allocation == "apply",
            tenant_settings=(tenant.settings if tenant else None) or {},
        ),
        media_type=focus_export.MEDIA_TYPES[format],
        headers=headers,
    )


@router.get("/telemetry/coverage", summary="Telemetry coverage per source")
async def get_telemetry_coverage(
    request: Request,
    response: Response,
    principal: PartnerPrincipal = Depends(require_scope("usage:read")),  # noqa: B008 - FastAPI dependency marker, by design
):
    """How complete the tenant's usage telemetry is (#87): events received
    against events the SDK, gateway and OTLP sources report or were seen to
    drop, overall and per source. Counts only; no event data."""
    await _enforce_rate_limit(request, response, principal)
    data = await tenant_coverage(request.state.db, principal.tenant_id)
    await _audit(
        request,
        principal,
        "/partner/v1/telemetry/coverage",
        "GET",
        200,
        len(data["sources"]),
    )
    return data


# ──────────────────────────────────────────────────────────────────────
# MCP (#77)
# ──────────────────────────────────────────────────────────────────────


@router.get("/mcp/tools", summary="Observed MCP servers and tools")
async def list_mcp_tools(
    request: Request,
    response: Response,
    server_name: str | None = None,
    source: str | None = None,
    limit: int = Query(default=200, ge=1, le=MAX_PAGE),
    cursor: str | None = None,
    principal: PartnerPrincipal = Depends(require_scope("mcp:read")),  # noqa: B008 - FastAPI dependency marker, by design
):
    """MCP servers and tools seen in the tenant's telemetry, most recently
    seen first, with each server's registry asset (`asset_id`) and owner.
    Names come from MCP servers and apps: escape them when rendering."""
    await _enforce_rate_limit(request, response, principal)
    body = await tools_page(
        request.state.db,
        principal.tenant_id,
        server_name=server_name,
        source=source,
        limit=limit,
        cursor=cursor,
    )
    await _audit(request, principal, "/partner/v1/mcp/tools", "GET", 200, len(body["data"]))
    return body


@router.get("/mcp/usage", summary="Daily MCP tool-call metering")
async def list_mcp_usage(
    request: Request,
    response: Response,
    since: date | None = None,  # first UTC day; default 30 days ago
    until: date | None = None,  # last UTC day, inclusive
    server_name: str | None = None,
    tool_name: str | None = None,
    source: str | None = None,
    limit: int = Query(default=200, ge=1, le=MAX_PAGE),
    cursor: str | None = None,
    principal: PartnerPrincipal = Depends(require_scope("mcp:read")),  # noqa: B008 - FastAPI dependency marker, by design
):
    """Calls, errors, blocked calls, latency and bytes per MCP tool per
    server per UTC day, newest day first. Counts only; no arguments or
    results are ever stored."""
    await _enforce_rate_limit(request, response, principal)
    body = await usage_page(
        request.state.db,
        principal.tenant_id,
        since=since,
        until=until,
        server_name=server_name,
        tool_name=tool_name,
        source=source,
        limit=limit,
        cursor=cursor,
    )
    await _audit(request, principal, "/partner/v1/mcp/usage", "GET", 200, len(body["data"]))
    return body


# ──────────────────────────────────────────────────────────────────────
# Taxonomy
# ──────────────────────────────────────────────────────────────────────


@router.get("/vendors", summary="List AI vendors in use")
async def list_vendors(
    request: Request,
    response: Response,
    principal: PartnerPrincipal = Depends(require_scope("assets:read")),  # noqa: B008 - FastAPI dependency marker, by design
):
    await _enforce_rate_limit(request, response, principal)
    db = request.state.db
    rows = (
        await db.execute(
            select(AIAsset.vendor)
            .where(AIAsset.tenant_id == principal.tenant_id)
            .distinct()
        )
    ).all()
    data = sorted({row[0] for row in rows if row[0]})
    await _audit(request, principal, "/partner/v1/vendors", "GET", 200, len(data))
    return {"data": data}


@router.get("/models", summary="List AI models in use")
async def list_models(
    request: Request,
    response: Response,
    principal: PartnerPrincipal = Depends(require_scope("assets:read")),  # noqa: B008 - FastAPI dependency marker, by design
):
    await _enforce_rate_limit(request, response, principal)
    db = request.state.db
    rows = (
        await db.execute(
            select(AIAsset.model)
            .where(
                AIAsset.tenant_id == principal.tenant_id,
                AIAsset.model.is_not(None),
            )
            .distinct()
        )
    ).all()
    data = sorted({row[0] for row in rows if row[0]})
    await _audit(request, principal, "/partner/v1/models", "GET", 200, len(data))
    return {"data": data}


@router.get("/business-units", summary="List business units with AI usage")
async def list_business_units(
    request: Request,
    response: Response,
    principal: PartnerPrincipal = Depends(require_scope("assets:read")),  # noqa: B008 - FastAPI dependency marker, by design
):
    await _enforce_rate_limit(request, response, principal)
    db = request.state.db
    rows = (
        await db.execute(
            select(AIAsset.business_unit)
            .where(
                AIAsset.tenant_id == principal.tenant_id,
                AIAsset.business_unit.is_not(None),
            )
            .distinct()
        )
    ).all()
    data = sorted({row[0] for row in rows if row[0]})
    await _audit(
        request, principal, "/partner/v1/business-units", "GET", 200, len(data)
    )
    return {"data": data}


# ──────────────────────────────────────────────────────────────────────
# Sync — changes + export
# ──────────────────────────────────────────────────────────────────────


@router.get("/changes", summary="Delta feed — assets changed since timestamp")
async def get_changes(
    request: Request,
    response: Response,
    since: str = Query(..., description="ISO 8601 timestamp"),
    after: str | None = None,
    limit: int = Query(default=50, le=200, ge=1),
    principal: PartnerPrincipal = Depends(require_scope("changes:read")),  # noqa: B008 - FastAPI dependency marker, by design
):
    await _enforce_rate_limit(request, response, principal)
    db = request.state.db

    try:
        since_dt = datetime.fromisoformat(since)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "type": "about:blank",
                "title": "Bad Request",
                "status": 400,
                "detail": f"Invalid `since` timestamp: {exc}",
            },
        ) from exc

    conditions = [
        AIAsset.tenant_id == principal.tenant_id,
        AIAsset.updated_at >= since_dt,
    ]
    if after:
        conditions.append(AIAsset.id > UUID(after))

    total = (await db.execute(
        select(func.count(AIAsset.id)).where(and_(*conditions))
    )).scalar() or 0

    rows = (
        await db.execute(
            select(AIAsset)
            .where(and_(*conditions))
            .order_by(AIAsset.id)
            .limit(limit)
        )
    ).scalars().all()

    data = []
    latest_change = since_dt
    for a in rows:
        change_type = "created" if a.created_at >= since_dt else "updated"
        if a.status == "deprecated" and a.updated_at >= since_dt:
            change_type = "deactivated"
        if a.last_seen and a.last_seen > latest_change:
            latest_change = a.last_seen
        data.append({
            "change_type": change_type,
            "asset": _asset_dict(a),
            "changed_at": a.updated_at.isoformat() if a.updated_at else None,
            # Lifecycle transition since `since`: stale, retired, reactivated,
            # retired_in_use (owner-retired asset sighted again), or null.
            "lifecycle_change": lifecycle_change_for(a, since_dt),
            # `changed_fields` requires field-level audit; deferred to Phase 2.
            "changed_fields": None,
        })
    await add_attestation_summaries(
        db, principal.tenant_id, rows, [d["asset"] for d in data]
    )
    for d in data:
        # Fields whose attestation changed since `since` (#98).
        d["attestation_changes"] = attestation_changes_since(
            d["asset"]["attestation"], since_dt
        )

    has_more = len(data) == limit and total > limit
    next_cursor = data[-1]["asset"]["id"] if has_more and data else None

    await _audit(
        request,
        principal,
        "/partner/v1/changes",
        "GET",
        200,
        len(data),
        asset_ids=[d["asset"]["id"] for d in data],
    )

    return {
        "data": data,
        "meta": {
            "total": total,
            "has_more": has_more,
            "next_cursor": next_cursor,
            "sync_token": latest_change.isoformat(),
            # The credential's tenant, so a connector can check that the
            # key it was configured with belongs to the tenant it syncs.
            "tenant_id": str(principal.tenant_id),
        },
    }


@router.get("/export", summary="Bulk export of the full registry")
async def export_registry(
    request: Request,
    response: Response,
    format: str = Query(
        default="json",
        description="`json` (registry envelope) or `cyclonedx` (CycloneDX 1.6 AI-BOM)",
    ),
    principal: PartnerPrincipal = Depends(require_scope("export:read")),  # noqa: B008 - FastAPI dependency marker, by design
):
    if format not in ("json", "cyclonedx"):
        raise HTTPException(
            status_code=400,
            detail={
                "type": "about:blank",
                "title": "Bad Request",
                "status": 400,
                "detail": "Supported formats: json, cyclonedx",
            },
        )

    await _enforce_rate_limit(request, response, principal)
    db = request.state.db

    if format == "cyclonedx":
        assets, flows, risks = await aibom.load_registry(db, principal.tenant_id)
        latest = await attestation.latest_attestations(
            db, principal.tenant_id, [a.id for a in assets]
        )
        bom = aibom.build_bom(
            principal.tenant_id, assets, flows, risks, attestations=latest
        )
        await _audit(
            request,
            principal,
            "/partner/v1/export",
            "GET",
            200,
            len(assets),
            asset_ids=[a.id for a in assets],
        )
        # A returned Response does not inherit headers set on `response`, so
        # carry the X-RateLimit-* headers over explicitly.
        rate_headers = {
            k: v for k, v in response.headers.items() if k.startswith("x-ratelimit-")
        }
        return JSONResponse(
            content=bom, media_type=aibom.MEDIA_TYPE, headers=rate_headers
        )

    rows = (
        await db.execute(
            select(AIAsset)
            .where(AIAsset.tenant_id == principal.tenant_id)
            .order_by(AIAsset.id)
        )
    ).scalars().all()

    now = datetime.utcnow()  # noqa: DTZ003 - naive on purpose: isoformat() + "Z" below
    data = [_asset_dict(a) for a in rows]
    await add_attestation_summaries(db, principal.tenant_id, rows, data)
    await _audit(
        request,
        principal,
        "/partner/v1/export",
        "GET",
        200,
        len(rows),
        asset_ids=[a.id for a in rows],
    )

    return {
        "data": data,
        "meta": {
            "total": len(rows),
            "exported_at": now.isoformat() + "Z",
            "sync_token": now.isoformat() + "Z",
            "tenant_id": str(principal.tenant_id),
        },
    }
