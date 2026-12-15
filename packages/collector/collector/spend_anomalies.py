"""Spend anomaly alerts (#30).

A tenant's daily spend (``ai_usage_events.cost``, summed per UTC day) is
tracked per use case (the asset's ``use_case_name``, ``(none)`` when it has
none) or per asset. For each day the job compares that day's spend with an
exponentially weighted moving average (EWMA) of the days before it, and the
EWMA standard deviation (σ). A day whose spend is at least ``sigma`` σ above
the baseline, and at least ``min_delta_usd`` above it in dollars, becomes a
``spend_alerts`` row and a signed ``spend.anomaly`` webhook event
(collector.webhooks) to every subscription that names it.

Detector
    Over the history window (the ``baseline_days`` days before the day,
    starting at the group's first day with spend in that window; days
    without spend count as 0)::

        m = x0, v = 0
        for x in later days:  d = x - m;  m += α·d;  v = (1 - α)·(v + α·d²)
        σ = √v

    σ is floored at ``min_sigma_fraction`` · m (and one cent), so a flat
    series still needs a real jump to alert. z = (spend - m) / σ. Only
    spikes alert (z ≥ ``sigma``), never drops, and only a day above every
    day of the history window (a periodic job's usual spend after quiet
    days is not a spike). z ≥ 2·``sigma`` is
    ``critical``, otherwise ``warning``. A group with fewer than
    ``min_history_days`` days of history is not judged. Day-of-week
    seasonality is not modelled.

Teams and projects (#347)
    With ``team_project: true`` the job also judges each team's and each
    project's daily spend (the events' ``team_id`` / ``project_id``,
    stamped at ingest; spend no team or project claims is not grouped),
    each against its own baseline, with the same thresholds. A team or
    project day below ``team_project_min_spend_usd`` is not judged, so a
    small project's noise never alerts. A team alert is not raised when
    the same day's alerts for its projects explain it: their rises above
    their own baselines add up to at least the team's rise. Team and
    project alerts carry ``team_id`` / ``project_id`` (a project alert's
    team is the one its spend was attributed to that day), and their
    ``spend.anomaly`` events also name the team, the project and the team's
    owners (as ``spend.team_digest`` does: principals with the ``owner``
    role on the team), so a receiver can forward each to its owners.

Users (#347)
    With ``per_user: true`` the job also judges each end user's daily
    spend, keyed by the salted user hash stored on the events
    (``user_id_hash``, collector.user_identity; never the id as sent, and
    events without one are not grouped), against its own baseline with the
    same thresholds. A user day below ``per_user_min_spend_usd`` is not
    judged, and only the ``per_user_max_users`` users with the most spend
    that day are (the run reports the others as ``users_not_judged``), so
    a tenant with many users costs a bounded amount per run
    (collector.spend_anomaly_users). Users are judged after teams. A user
    alert carries the user hash (``group_key``, ``user_id_hash``) and the
    team most of the user's spend that day was attributed to (``team_id``,
    whose owners its event names). Suppression rule: a user alert is never
    left out because a team or project alert covers the same rise (it says
    who caused it), and user alerts do not explain away team alerts (a
    team's users are not a partition its owners manage). Erasing the user
    (collector.user_erasure) deletes their alerts.

Thresholds
    ``tenants.settings["spend_anomaly"]`` (set with the operator tenant API)
    overrides any of `DEFAULTS`' fields; a missing or invalid value falls
    back to the default. ``{"enabled": false}`` turns the job off for the
    tenant.

Running it (there is no scheduler in the collector)::

    python -m collector.spend_anomalies --all-tenants          # yesterday (UTC)
    python -m collector.spend_anomalies --all-tenants --days 3 # last 3 days
    python -m collector.spend_anomalies --tenant <uuid> --day 2026-11-05

Run it daily from cron or a Kubernetes CronJob, after the day has ended.
Re-running a day is safe: alerts are unique per (tenant, group, day), and
only a newly created alert sends a webhook. The all-tenants run lists
tenants through a logged RLS bypass, then runs each tenant in its own
session under that tenant's RLS context.

Partner API
    GET  /partner/v1/spend-alerts                         spend-alerts:read
    GET  /partner/v1/spend-alerts/{alert_id}              spend-alerts:read
    POST /partner/v1/spend-alerts/{alert_id}/acknowledge  spend-alerts:acknowledge

Alerts hold numbers only: no prompt content and no personal data, except
that a user alert names its user by the salted hash (pseudonymous, as on
usage events). The
``spend.anomaly`` events of team, project and user alerts also carry team and
project names and the team owners' email addresses and display names
(whom to send them to), as ``spend.team_digest`` does. ``acknowledged_by`` is the credential (``partner:<id>``), never a person.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

from db.models import AIAsset, AIUsageEvent, Project, SpendAlert, Team, Tenant
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import String, cast, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from collector import budget_alerts, rls, spend_anomaly_users, webhooks
from collector.partner_auth import PartnerPrincipal, require_scope
from collector.partner_registry import _audit, _enforce_rate_limit
from collector.sanitize import BoundedJsonRoute

logger = logging.getLogger(__name__)

SETTINGS_KEY = "spend_anomaly"
# What `group_by` (the tenant's primary series) can be.
GROUP_BYS: tuple[str, ...] = ("use_case", "asset")
# Extra groupings with `team_project` (#347). Projects are judged before
# teams, so a team alert their projects explain can be left out.
TEAM_PROJECT_GROUP_BYS: tuple[str, ...] = ("project", "team")
# With `per_user`, judged last.
USER_GROUP_BY = spend_anomaly_users.GROUP_BY
ALL_GROUP_BYS: tuple[str, ...] = (*GROUP_BYS, *TEAM_PROJECT_GROUP_BYS, USER_GROUP_BY)
NO_USE_CASE = "(none)"
STATUSES: tuple[str, ...] = ("open", "acknowledged")
READ_SCOPE = webhooks.SPEND_ALERTS_SCOPE
ACK_SCOPE = "spend-alerts:acknowledge"
LIST_BYPASS_REASON = "spend-anomaly-job"
# Absolute σ floor in USD, so z is always finite.
MIN_SIGMA_USD = 0.01
MAX_BACKFILL_DAYS = 31


@dataclass(frozen=True)
class SpendAnomalyConfig:
    enabled: bool = True
    group_by: str = "use_case"
    # EWMA smoothing factor: weight of the newest day.
    alpha: float = 0.3
    # Alert when spend is at least this many σ above the baseline.
    sigma: float = 3.0
    baseline_days: int = 28
    min_history_days: int = 7
    # ... and at least this many USD above it.
    min_delta_usd: float = 1.0
    # σ is at least this fraction of the baseline.
    min_sigma_fraction: float = 0.1
    # Also judge each team's and each project's spend (#347).
    team_project: bool = False
    # A team or project day below this many USD is not judged.
    team_project_min_spend_usd: float = 10.0
    # Also judge each end user's spend, by user hash (#347).
    per_user: bool = False
    # A user day below this many USD is not judged.
    per_user_min_spend_usd: float = 10.0
    # At most this many users (the day's biggest spenders) per tenant and day.
    per_user_max_users: int = 100


DEFAULTS = SpendAnomalyConfig()

# Field -> (type, min, max) for numeric fields; bounds inclusive.
_BOUNDS: dict[str, tuple[type, float, float]] = {
    "alpha": (float, 0.01, 1.0),
    "sigma": (float, 0.5, 20.0),
    "baseline_days": (int, 3, 90),
    "min_history_days": (int, 2, 90),
    "min_delta_usd": (float, 0.0, 1_000_000.0),
    "min_sigma_fraction": (float, 0.0, 10.0),
    "team_project_min_spend_usd": (float, 0.0, 1_000_000.0),
    "per_user_min_spend_usd": (float, 0.0, 1_000_000.0),
    "per_user_max_users": (int, 1, 1000),
}
_BOOLS = frozenset({"enabled", "team_project", "per_user"})


def _field_error(name: str, value: Any) -> str | None:
    if name in _BOOLS:
        return None if isinstance(value, bool) else "must be true or false"
    if name == "group_by":
        return None if value in GROUP_BYS else f"must be one of {list(GROUP_BYS)}"
    kind, lo, hi = _BOUNDS[name]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "must be a number"
    if kind is int and not isinstance(value, int):
        return "must be an integer"
    if not (lo <= value <= hi) or (isinstance(value, float) and math.isnan(value)):
        return f"must be between {lo:g} and {hi:g}"
    return None


def settings_errors(value: Any) -> list[str]:
    """Problems with a ``settings.spend_anomaly`` value (None clears it)."""
    if value is None:
        return []
    if not isinstance(value, Mapping):
        return [f"settings.{SETTINGS_KEY} must be an object"]
    known = {f.name for f in fields(SpendAnomalyConfig)}
    errors = [f"settings.{SETTINGS_KEY}.{k} is not a known field" for k in value if k not in known]
    for key in sorted(known & set(value)):
        problem = _field_error(key, value[key])
        if problem:
            errors.append(f"settings.{SETTINGS_KEY}.{key} {problem}")
    if not errors:
        window = value.get("baseline_days", DEFAULTS.baseline_days)
        if value.get("min_history_days", DEFAULTS.min_history_days) > window:
            errors.append(
                f"settings.{SETTINGS_KEY}.min_history_days must not exceed baseline_days"
            )
    return errors


def config_for(tenant_settings: Mapping[str, Any] | None) -> SpendAnomalyConfig:
    """The tenant's thresholds: its overrides on top of `DEFAULTS`. An
    invalid field falls back to its default rather than raising."""
    raw = (tenant_settings or {}).get(SETTINGS_KEY) if isinstance(tenant_settings, Mapping) else None
    if not isinstance(raw, Mapping):
        return DEFAULTS
    overrides = {}
    for f in fields(SpendAnomalyConfig):
        if f.name in raw and _field_error(f.name, raw[f.name]) is None:
            value = raw[f.name]
            overrides[f.name] = float(value) if _BOUNDS.get(f.name, (None,))[0] is float else value
    cfg = replace(DEFAULTS, **overrides)
    if cfg.min_history_days > cfg.baseline_days:
        cfg = replace(cfg, min_history_days=min(DEFAULTS.min_history_days, cfg.baseline_days))
    return cfg


# ──────────────────────────────────────────────────────────────────────
# Detector (pure)
# ──────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Baseline:
    mean: float
    sigma: float
    history_days: int


@dataclass(frozen=True)
class Detection:
    observed: float
    baseline: float
    sigma: float
    z_score: float
    history_days: int
    severity: Literal["warning", "critical"]


def ewma_baseline(history: Sequence[float], alpha: float) -> Baseline:
    """EWMA mean and standard deviation of ``history`` (oldest first)."""
    if not history:
        return Baseline(0.0, 0.0, 0)
    mean, var = float(history[0]), 0.0
    for x in history[1:]:
        diff = float(x) - mean
        mean += alpha * diff
        var = (1 - alpha) * (var + alpha * diff * diff)
    return Baseline(mean, math.sqrt(var), len(history))


def trim_leading_zeros(history: Sequence[float]) -> list[float]:
    """Drop the days before the group's first spend (a new use case has no
    history yet, not a history of zero)."""
    for i, x in enumerate(history):
        if x > 0:
            return [float(v) for v in history[i:]]
    return []


def detect(
    history: Sequence[float], observed: float, cfg: SpendAnomalyConfig = DEFAULTS
) -> Detection | None:
    """Judge ``observed`` (one day's spend) against ``history`` (the days
    before it, oldest first, missing days as 0). None means no alert."""
    series = trim_leading_zeros(history)
    if len(series) < cfg.min_history_days:
        return None
    # A day no higher than the window's busiest day is not a spike. Without
    # this, a periodic job (spend once a week, zeros in between) alerts every
    # time: the zero days pull the EWMA mean and σ towards zero.
    if observed <= max(series):
        return None
    base = ewma_baseline(series, cfg.alpha)
    sigma = max(base.sigma, cfg.min_sigma_fraction * base.mean, MIN_SIGMA_USD)
    delta = observed - base.mean
    z = delta / sigma
    if z < cfg.sigma or delta < cfg.min_delta_usd:
        return None
    return Detection(
        observed=observed,
        baseline=base.mean,
        sigma=sigma,
        z_score=z,
        history_days=base.history_days,
        severity="critical" if z >= 2 * cfg.sigma else "warning",
    )


# ──────────────────────────────────────────────────────────────────────
# Job
# ──────────────────────────────────────────────────────────────────────


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _day_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


async def daily_spend(
    db: AsyncSession, tenant_id: UUID, group_by: str, start: date, end: date
) -> dict[str, dict[date, float]]:
    """group key -> {UTC day: summed cost} for days in [start, end].

    For ``team`` and ``project`` the key is the id stamped on the event;
    events without one are left out."""
    claimed = []
    if group_by == "asset":
        key = cast(AIUsageEvent.asset_id, String)
    elif group_by == "team":
        key = cast(AIUsageEvent.team_id, String)
        claimed = [AIUsageEvent.team_id.is_not(None)]
    elif group_by == "project":
        key = cast(AIUsageEvent.project_id, String)
        claimed = [AIUsageEvent.project_id.is_not(None)]
    else:
        key = func.coalesce(AIAsset.use_case_name, NO_USE_CASE)
    day = func.date(func.timezone("UTC", AIUsageEvent.timestamp))
    stmt = (
        select(key.label("k"), day.label("d"), func.sum(AIUsageEvent.cost).label("c"))
        .select_from(AIUsageEvent)
        .join(AIAsset, AIAsset.id == AIUsageEvent.asset_id)
        .where(
            AIUsageEvent.tenant_id == tenant_id,
            AIAsset.tenant_id == tenant_id,
            AIUsageEvent.cost.is_not(None),
            AIUsageEvent.timestamp >= _day_start(start),
            AIUsageEvent.timestamp < _day_start(end + timedelta(days=1)),
            *claimed,
        )
        .group_by("k", "d")
    )
    out: dict[str, dict[date, float]] = {}
    for k, d, c in (await db.execute(stmt)).all():
        out.setdefault(k, {})[d] = float(c or 0)
    return out


async def project_teams(
    db: AsyncSession, tenant_id: UUID, project_ids: Sequence[str], day: date
) -> dict[str, str]:
    """{project id: team id} for the team each project's spend on ``day``
    was attributed to (the one with the most spend, if the project moved
    that day)."""
    if not project_ids:
        return {}
    cost = func.sum(AIUsageEvent.cost)
    rows = (
        await db.execute(
            select(AIUsageEvent.project_id, AIUsageEvent.team_id, cost.label("c"))
            .where(
                AIUsageEvent.tenant_id == tenant_id,
                AIUsageEvent.project_id.in_([UUID(p) for p in project_ids]),
                AIUsageEvent.team_id.is_not(None),
                AIUsageEvent.cost.is_not(None),
                AIUsageEvent.timestamp >= _day_start(day),
                AIUsageEvent.timestamp < _day_start(day + timedelta(days=1)),
            )
            .group_by(AIUsageEvent.project_id, AIUsageEvent.team_id)
            .order_by(AIUsageEvent.project_id, cost.desc(), AIUsageEvent.team_id)
        )
    ).all()
    out: dict[str, str] = {}
    for project_id, team_id, _ in rows:
        out.setdefault(str(project_id), str(team_id))
    return out


async def alert_context(db: AsyncSession, tenant_id: UUID, row: SpendAlert) -> dict:
    """What a ``spend.anomaly`` event carries besides the alert: the team
    and project (id, current name; null when the alert is not about one)
    and the team's owners, as ``spend.team_digest`` names them."""
    team = project = None
    owners: list[dict] = []
    if row.team_id is not None:
        name = (
            await db.execute(
                select(Team.name).where(Team.id == row.team_id, Team.tenant_id == tenant_id)
            )
        ).scalar_one_or_none()
        team = {"id": str(row.team_id), "name": name}
        owners = (await budget_alerts.team_owners(db, tenant_id, [str(row.team_id)])).get(
            str(row.team_id), []
        )
    if row.project_id is not None:
        name = (
            await db.execute(
                select(Project.name).where(
                    Project.id == row.project_id, Project.tenant_id == tenant_id
                )
            )
        ).scalar_one_or_none()
        project = {"id": str(row.project_id), "name": name}
    return {"team": team, "project": project, "owners": owners}


def serialize_alert(row: SpendAlert) -> dict:
    def ts(value: datetime | None) -> str | None:
        return value.isoformat() if value is not None else None

    return {
        "id": str(row.id),
        "group_by": row.group_by,
        "group_key": row.group_key,
        "team_id": str(row.team_id) if row.team_id is not None else None,
        "project_id": str(row.project_id) if row.project_id is not None else None,
        "user_id_hash": row.group_key if row.group_by == USER_GROUP_BY else None,
        "day": row.day.isoformat(),
        "observed_cost": float(row.observed_cost),
        "baseline_cost": row.baseline_cost,
        "baseline_sigma": row.baseline_sigma,
        "z_score": row.z_score,
        "threshold_sigma": row.threshold_sigma,
        "history_days": row.history_days,
        "severity": row.severity,
        "status": row.status,
        "acknowledged_at": ts(row.acknowledged_at),
        "acknowledged_by": row.acknowledged_by,
        "created_at": ts(row.created_at),
    }


@dataclass
class TenantRun:
    tenant_id: str
    day: str
    group_by: str
    # Every grouping judged: `group_by`, then `project` and `team` with
    # `team_project`.
    group_bys: list[str] = field(default_factory=list)
    groups_checked: int = 0
    alerts_created: int = 0
    # Team alerts left out because the team's projects' alerts explain them.
    alerts_suppressed: int = 0
    # With `per_user`: users over the floor past `per_user_max_users`.
    users_not_judged: int = 0
    webhooks_queued: int = 0
    skipped: str | None = None


def group_bys_for(cfg: SpendAnomalyConfig) -> list[str]:
    """The groupings a run judges, in order."""
    out = [cfg.group_by]
    if cfg.team_project:
        out += [g for g in TEAM_PROJECT_GROUP_BYS if g not in out]
    if cfg.per_user:
        out.append(USER_GROUP_BY)
    return out


def _floor(cfg: SpendAnomalyConfig, group_by: str) -> float:
    if group_by == USER_GROUP_BY:
        return cfg.per_user_min_spend_usd
    return cfg.team_project_min_spend_usd if group_by in TEAM_PROJECT_GROUP_BYS else 0.0


async def run_tenant(
    db: AsyncSession,
    tenant_id: UUID,
    day: date,
    *,
    cfg: SpendAnomalyConfig | None = None,
    now: datetime | None = None,
) -> TenantRun:
    """Judge one tenant's spend on ``day`` and record new alerts. Commits.

    The session must be scoped to the tenant (rls.set_tenant) or bypass.
    """
    now = now or _utcnow()
    if cfg is None:
        tenant_settings = (
            await db.execute(select(Tenant.settings).where(Tenant.id == tenant_id))
        ).scalar_one_or_none()
        cfg = config_for(tenant_settings)
    result = TenantRun(
        tenant_id=str(tenant_id),
        day=day.isoformat(),
        group_by=cfg.group_by,
        group_bys=group_bys_for(cfg),
    )
    if not cfg.enabled:
        result.skipped = "disabled"
        return result
    start = day - timedelta(days=cfg.baseline_days)
    # team id -> summed rise (observed - baseline) of its projects' alerts.
    project_rise: dict[str, float] = {}
    for group_by in result.group_bys:
        floor = _floor(cfg, group_by)
        if group_by == USER_GROUP_BY:
            spend, result.users_not_judged = await spend_anomaly_users.daily_spend(
                db, tenant_id, start, day, floor=floor, limit=cfg.per_user_max_users
            )
        else:
            spend = await daily_spend(db, tenant_id, group_by, start, day)
        found_by_key: dict[str, Detection] = {}
        for key in sorted(spend):
            by_day = spend[key]
            observed = by_day.get(day, 0.0)
            if observed <= 0 or observed < floor:
                continue
            result.groups_checked += 1
            history = [
                by_day.get(start + timedelta(days=i), 0.0) for i in range(cfg.baseline_days)
            ]
            found = detect(history, observed, cfg)
            if found is not None:
                found_by_key[key] = found
        teams = {}
        if group_by == "project":
            teams = await project_teams(db, tenant_id, sorted(found_by_key), day)
        elif group_by == USER_GROUP_BY:
            teams = await spend_anomaly_users.user_teams(db, tenant_id, sorted(found_by_key), day)
        for key, found in found_by_key.items():
            team_id = project_id = None
            if group_by == "project":
                project_id = UUID(key)
                if key in teams:
                    team_id = UUID(teams[key])
                    rise = found.observed - found.baseline
                    project_rise[teams[key]] = project_rise.get(teams[key], 0.0) + rise
            elif group_by == "team":
                # Explained by its projects' alerts (counted even when those
                # were recorded by an earlier run, so a re-run agrees).
                if project_rise.get(key, 0.0) >= found.observed - found.baseline:
                    result.alerts_suppressed += 1
                    continue
                team_id = UUID(key)
            elif group_by == USER_GROUP_BY and key in teams:
                # Never suppressed (see "Users" above).
                team_id = UUID(teams[key])
            await _record_alert(
                db, tenant_id, day, cfg, group_by, key, found, team_id, project_id, now, result
            )
    await db.commit()
    return result


async def _record_alert(
    db: AsyncSession,
    tenant_id: UUID,
    day: date,
    cfg: SpendAnomalyConfig,
    group_by: str,
    key: str,
    found: Detection,
    team_id: UUID | None,
    project_id: UUID | None,
    now: datetime,
    result: TenantRun,
) -> None:
    """Insert the alert unless (tenant, group, day) already has one, and
    queue its webhook only if it is new."""
    values = {
        "tenant_id": tenant_id,
        "group_by": group_by,
        "group_key": key,
        "team_id": team_id,
        "project_id": project_id,
        "day": day,
        "observed_cost": Decimal(str(round(found.observed, 6))),
        "baseline_cost": round(found.baseline, 6),
        "baseline_sigma": round(found.sigma, 6),
        "z_score": round(found.z_score, 4),
        "threshold_sigma": cfg.sigma,
        "history_days": found.history_days,
        "severity": found.severity,
        "status": "open",
        "created_at": now,
        "updated_at": now,
    }
    alert_id = (
        await db.execute(
            pg_insert(SpendAlert)
            .values(id=uuid4(), **values)
            .on_conflict_do_nothing(constraint="ux_spend_alerts_group_day")
            .returning(SpendAlert.id)
        )
    ).scalar_one_or_none()
    if alert_id is None:
        return  # already recorded by an earlier run
    result.alerts_created += 1
    row = await db.get(SpendAlert, alert_id)
    context = await alert_context(db, tenant_id, row)
    result.webhooks_queued += await webhooks.enqueue_spend_anomaly_event(
        db, tenant_id, alert_id, serialize_alert(row), now, context=context
    )


def days_to_check(now: datetime, days: int = 1, day: date | None = None) -> list[date]:
    """``day`` alone, or the last ``days`` complete UTC days, oldest first."""
    if day is not None:
        return [day]
    if not 1 <= days <= MAX_BACKFILL_DAYS:
        raise ValueError(f"days must be between 1 and {MAX_BACKFILL_DAYS}")
    today = now.astimezone(UTC).date()
    return [today - timedelta(days=i) for i in range(days, 0, -1)]


def list_session_factory(session_factory):
    """Sessions that bypass RLS, used only to list tenants. Logged once."""
    info = rls.bypass_info(LIST_BYPASS_REASON)
    return lambda: session_factory(info=info)


async def run_all_tenants(
    session_factory,
    *,
    days: int = 1,
    day: date | None = None,
    list_factory=None,
    now: datetime | None = None,
) -> dict:
    """Run every enabled tenant, each in its own session under its own RLS
    context. A tenant that fails is reported and does not stop the others."""
    now = now or _utcnow()
    check = days_to_check(now, days, day)
    list_factory = list_factory or list_session_factory(session_factory)
    async with list_factory() as db:
        tenants = (
            await db.execute(
                select(Tenant.id, Tenant.settings).where(Tenant.disabled_at.is_(None))
            )
        ).all()
    results: dict[str, list[dict]] = {}
    for tenant_id, tenant_settings in sorted(tenants, key=lambda t: str(t[0])):
        cfg = config_for(tenant_settings)
        runs: list[dict] = []
        try:
            async with session_factory() as db:
                await rls.set_tenant(db, tenant_id)
                for d in check:
                    runs.append(asdict(await run_tenant(db, tenant_id, d, cfg=cfg, now=now)))
                    if not cfg.enabled:
                        break
        except Exception as exc:  # noqa: BLE001 - one tenant must not stop the rest
            logger.error(
                "spend anomaly run failed for tenant %s: %s", tenant_id, type(exc).__name__
            )
            runs.append({"tenant_id": str(tenant_id), "error": type(exc).__name__})
        results[str(tenant_id)] = runs
    return {"days": [d.isoformat() for d in check], "tenants": results}


# ──────────────────────────────────────────────────────────────────────
# Partner API
# ──────────────────────────────────────────────────────────────────────

partner_router = APIRouter(
    prefix="/partner/v1", tags=["Partner API"], route_class=BoundedJsonRoute
)
_READ = Depends(require_scope(READ_SCOPE))
_ACK = Depends(require_scope(ACK_SCOPE))
_SINCE = Query(default=None, description="First day to include (UTC)")
_UNTIL = Query(default=None, description="Last day to include (UTC)")
_TEAM = Query(
    default=None, description="Alerts about this team, one of its projects or one of its users"
)
_PROJECT = Query(default=None, description="Alerts about this project")
_USER = Query(
    default=None,
    pattern="^[0-9a-f]{64}$",
    description="Alerts about this user (the salted hash, as on usage events)",
)


def _problem(status: int, title: str, detail: str) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"type": "about:blank", "title": title, "status": status, "detail": detail},
    )


async def _load(db: AsyncSession, tenant_id: UUID, alert_id: UUID) -> SpendAlert | None:
    return (
        await db.execute(
            select(SpendAlert).where(SpendAlert.id == alert_id, SpendAlert.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()


@partner_router.get("/spend-alerts", summary="List spend anomaly alerts")
async def list_spend_alerts(
    request: Request,
    response: Response,
    status: Literal["open", "acknowledged"] | None = None,
    severity: Literal["warning", "critical"] | None = None,
    since: date | None = _SINCE,
    until: date | None = _UNTIL,
    group_by: Literal["use_case", "asset", "team", "project", "user"] | None = None,
    team_id: UUID | None = _TEAM,
    project_id: UUID | None = _PROJECT,
    user_id_hash: str | None = _USER,
    limit: int = Query(default=100, ge=1, le=500),
    principal: PartnerPrincipal = _READ,
):
    await _enforce_rate_limit(request, response, principal)
    db = request.state.db
    stmt = select(SpendAlert).where(SpendAlert.tenant_id == principal.tenant_id)
    if status:
        stmt = stmt.where(SpendAlert.status == status)
    if severity:
        stmt = stmt.where(SpendAlert.severity == severity)
    if since:
        stmt = stmt.where(SpendAlert.day >= since)
    if until:
        stmt = stmt.where(SpendAlert.day <= until)
    if group_by:
        stmt = stmt.where(SpendAlert.group_by == group_by)
    if team_id:
        stmt = stmt.where(SpendAlert.team_id == team_id)
    if project_id:
        stmt = stmt.where(SpendAlert.project_id == project_id)
    if user_id_hash:
        stmt = stmt.where(
            SpendAlert.group_by == USER_GROUP_BY, SpendAlert.group_key == user_id_hash
        )
    rows = (
        await db.execute(
            stmt.order_by(SpendAlert.day.desc(), SpendAlert.created_at.desc(), SpendAlert.id)
            .limit(limit)
        )
    ).scalars().all()
    body = {"data": [serialize_alert(r) for r in rows], "meta": {"total": len(rows)}}
    await _audit(request, principal, "/partner/v1/spend-alerts", "GET", 200, len(rows))
    return body


@partner_router.get("/spend-alerts/{alert_id}", summary="Get a spend anomaly alert")
async def get_spend_alert(
    alert_id: UUID,
    request: Request,
    response: Response,
    principal: PartnerPrincipal = _READ,
):
    await _enforce_rate_limit(request, response, principal)
    endpoint = f"/partner/v1/spend-alerts/{alert_id}"
    row = await _load(request.state.db, principal.tenant_id, alert_id)
    if row is None:
        await _audit(request, principal, endpoint, "GET", 404)
        raise _problem(404, "Not Found", "Spend alert not found")
    body = {"data": serialize_alert(row)}
    await _audit(request, principal, endpoint, "GET", 200, 1)
    return body


@partner_router.post(
    "/spend-alerts/{alert_id}/acknowledge", summary="Acknowledge a spend anomaly alert"
)
async def acknowledge_spend_alert(
    alert_id: UUID,
    request: Request,
    response: Response,
    principal: PartnerPrincipal = _ACK,
):
    """Mark the alert acknowledged. Acknowledging it again changes nothing
    and returns it as it is."""
    await _enforce_rate_limit(request, response, principal)
    db = request.state.db
    endpoint = f"/partner/v1/spend-alerts/{alert_id}/acknowledge"
    row = await _load(db, principal.tenant_id, alert_id)
    if row is None:
        await _audit(request, principal, endpoint, "POST", 404)
        raise _problem(404, "Not Found", "Spend alert not found")
    if row.status != "acknowledged":
        now = _utcnow()
        row.status = "acknowledged"
        row.acknowledged_at = now
        row.acknowledged_by = f"partner:{principal.partner_id}"
        row.updated_at = now
        await db.flush()
    body = {"data": serialize_alert(row)}
    await db.commit()
    await _audit(request, principal, endpoint, "POST", 200, 1)
    return body


# ──────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────


async def _main(tenant: UUID | None, days: int, day: date | None) -> dict:
    from collector.app import SessionLocal, engine

    try:
        if tenant is None:
            return await run_all_tenants(SessionLocal, days=days, day=day)
        now = _utcnow()
        async with SessionLocal() as db:
            await rls.set_tenant(db, tenant)
            return {
                "days": [d.isoformat() for d in days_to_check(now, days, day)],
                "tenants": {
                    str(tenant): [
                        asdict(await run_tenant(db, tenant, d, now=now))
                        for d in days_to_check(now, days, day)
                    ]
                },
            }
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--tenant", type=UUID)
    target.add_argument("--all-tenants", action="store_true")
    when = parser.add_mutually_exclusive_group()
    when.add_argument(
        "--days",
        type=int,
        default=1,
        help=f"check the last N complete UTC days (1-{MAX_BACKFILL_DAYS}, default 1)",
    )
    when.add_argument("--day", type=date.fromisoformat, help="check one UTC day (YYYY-MM-DD)")
    args = parser.parse_args(argv)
    if args.day is None and not 1 <= args.days <= MAX_BACKFILL_DAYS:
        parser.error(f"--days must be between 1 and {MAX_BACKFILL_DAYS}")
    logging.basicConfig(level=logging.INFO)
    result = asyncio.run(_main(args.tenant, args.days, args.day))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
