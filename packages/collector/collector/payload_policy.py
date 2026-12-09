"""Payload logging policy (#352): the tenant's setting, payload retention
and legal hold, read from ``tenants.settings``, and a project's own setting
(``projects.payload_logging``), which replaces the tenant's for that
project's calls.

Kept apart from collector.payload_logging (routes, storage) so retention
and erasure can use it without importing the API modules. See that module
for what the settings mean.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from db.models import Project, Tenant
from sqlalchemy import select

from collector.config import settings

SETTINGS_KEY = "payload_logging"
LEGAL_HOLD_KEY = "legal_hold"
MODES = ("off", "metadata", "redacted", "full")
MAX_ROUTES = 50
MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 36500
ROUTE_RE = re.compile(r"[\x21-\x7e]{1,256}")
# What refused a call before it ran (gateway guardrails, budgets, rate
# limits): such calls are logged as metadata only, never with content.
REFUSALS = ("guardrails", "budget", "rate_limit")


@dataclass(frozen=True)
class PayloadLoggingConfig:
    mode: str = "off"
    sample_rate: float = 1.0
    on_error_only: bool = False
    routes: tuple[str, ...] = ()
    retention_days: int | None = None

    def as_dict(self) -> dict:
        return {
            "mode": self.mode,
            "sample_rate": self.sample_rate,
            "on_error_only": self.on_error_only,
            "routes": list(self.routes),
            "retention_days": self.retention_days or default_retention_days(),
        }


OFF = PayloadLoggingConfig()


def _valid_days(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if MIN_RETENTION_DAYS <= value <= MAX_RETENTION_DAYS else None


def default_retention_days() -> int:
    days = _valid_days(settings.payload_retention_days_default)
    if days is None:
        raise ValueError(
            "PS_PAYLOAD_RETENTION_DAYS_DEFAULT must be between "
            f"{MIN_RETENTION_DAYS} and {MAX_RETENTION_DAYS}"
        )
    return days


def config_from_settings(tenant_settings: Any) -> PayloadLoggingConfig:
    """The tenant's payload logging setting. Anything absent or invalid is
    ``off``: a bad setting never turns logging on or widens it."""
    if not isinstance(tenant_settings, dict):
        return OFF
    return parse_config(tenant_settings.get(SETTINGS_KEY))


def project_config(raw: Any) -> PayloadLoggingConfig | None:
    """A project's own setting (``projects.payload_logging``), or None when
    it has none and inherits the tenant's. An invalid one is ``off`` (it
    never widens logging). Retention stays the tenant's: a project setting
    carries none."""
    if raw is None:
        return None
    config = parse_config(raw)
    return PayloadLoggingConfig(
        mode=config.mode,
        sample_rate=config.sample_rate,
        on_error_only=config.on_error_only,
        routes=config.routes,
    )


def parse_config(raw: Any) -> PayloadLoggingConfig:
    """A stored setting object; anything invalid is ``off``."""
    if not isinstance(raw, dict) or raw.get("mode") not in MODES:
        return OFF
    rate = raw.get("sample_rate", 1.0)
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 0 <= rate <= 1:
        return OFF
    on_error_only = raw.get("on_error_only", False)
    routes = raw.get("routes", [])
    if not isinstance(on_error_only, bool) or not isinstance(routes, list):
        return OFF
    if len(routes) > MAX_ROUTES or not all(
        isinstance(r, str) and ROUTE_RE.fullmatch(r) for r in routes
    ):
        return OFF
    return PayloadLoggingConfig(
        mode=raw["mode"],
        sample_rate=float(rate),
        on_error_only=on_error_only,
        routes=tuple(routes),
        retention_days=_valid_days(raw.get("retention_days")),
    )


def retention_days_for(tenant_settings: Any) -> int:
    return config_from_settings(tenant_settings).retention_days or default_retention_days()


def payload_cutoff(tenant_settings: Any, now: datetime | None = None) -> datetime:
    """Oldest ``received_at`` still kept for this tenant's payloads."""
    now = now or datetime.now(UTC)
    return now - timedelta(days=retention_days_for(tenant_settings))


def legal_hold_since(tenant_settings: Any) -> str | None:
    """When the tenant's legal hold started (ISO 8601), or None."""
    if not isinstance(tenant_settings, dict):
        return None
    hold = tenant_settings.get(LEGAL_HOLD_KEY)
    if isinstance(hold, dict) and isinstance(hold.get("since"), str):
        return hold["since"]
    return None


def on_legal_hold(tenant_settings: Any) -> bool:
    return legal_hold_since(tenant_settings) is not None


def sampled(tenant_id: UUID, call_id: str, rate: float) -> bool:
    """Whether ``call_id`` is in the ``rate`` share of the tenant's calls.
    Deterministic, so a resent call gets the same answer."""
    if rate >= 1:
        return True
    if rate <= 0:
        return False
    digest = hashlib.sha256(f"{tenant_id}:{call_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64 < rate


def route_logged(route: str | None, patterns: tuple[str, ...]) -> bool:
    if not patterns:
        return True
    if route is None:
        return False
    for pattern in patterns:
        if pattern.endswith("*"):
            if route.startswith(pattern[:-1]):
                return True
        elif route == pattern:
            return True
    return False


async def held_tenant_ids(db) -> set[UUID]:
    """Tenants on legal hold: every purge skips them."""
    rows = (await db.execute(select(Tenant.id, Tenant.settings))).all()
    return {tid for tid, tenant_settings in rows if on_legal_hold(tenant_settings or {})}


MODE_RANK = {mode: i for i, mode in enumerate(MODES)}


def _route_covered(pattern: str, patterns: tuple[str, ...]) -> bool:
    """Whether every route ``pattern`` matches is matched by ``patterns``."""
    if not patterns:
        return True
    if pattern.endswith("*"):
        prefix = pattern[:-1]
        return any(p.endswith("*") and prefix.startswith(p[:-1]) for p in patterns)
    return route_logged(pattern, patterns)


def narrower_or_equal(project: PayloadLoggingConfig, tenant: PayloadLoggingConfig) -> bool:
    """Whether ``project`` logs nothing ``tenant`` would not: no higher mode,
    no larger sample (the same hash, so a subset), not dropping
    ``on_error_only``, and only routes the tenant logs."""
    if project.mode == "off":
        return True
    if tenant.mode == "off" or MODE_RANK[project.mode] > MODE_RANK[tenant.mode]:
        return False
    if project.sample_rate > tenant.sample_rate:
        return False
    if tenant.on_error_only and not project.on_error_only:
        return False
    if tenant.routes and not project.routes:
        return False
    return all(_route_covered(p, tenant.routes) for p in project.routes)


@dataclass(frozen=True)
class EffectiveConfig:
    """The setting a call is logged under: its project's own, else the
    tenant's. ``project_id`` is the call's project when it is one of the
    tenant's (whether or not it has a setting of its own); ``from_project``
    says whose setting applies; ``widening_refused`` that the project's own
    setting logs more than the tenant's and the sender was not trusted to
    apply it (the tenant's applied instead)."""

    config: PayloadLoggingConfig
    tenant_settings: dict
    project_id: UUID | None = None
    from_project: bool = False
    widening_refused: bool = False


async def effective_config(
    db, tenant_id: UUID, project_id: UUID | None = None, *, trusted: bool = False
) -> EffectiveConfig:
    """Read now (no cache), so a change applies to the next call. A project
    id that is not one of the tenant's is ignored (the tenant's setting
    applies). A project setting that logs more than the tenant's
    (narrower_or_equal) applies only when ``trusted``: the sender's key is
    the gateway's (it holds ``virtual-keys:resolve``, so its project_id
    comes from a virtual key's binding). Any other ingest key can name any
    project, so for it the tenant's setting applies instead."""
    tenant_settings = (
        await db.execute(select(Tenant.settings).where(Tenant.id == tenant_id))
    ).scalar_one_or_none() or {}
    tenant_config = config_from_settings(tenant_settings)
    if project_id is None:
        return EffectiveConfig(tenant_config, tenant_settings)
    row = (
        await db.execute(
            select(Project.id, Project.payload_logging).where(
                Project.tenant_id == tenant_id, Project.id == project_id
            )
        )
    ).one_or_none()
    if row is None:
        return EffectiveConfig(tenant_config, tenant_settings)
    own = project_config(row.payload_logging)
    if own is None:
        return EffectiveConfig(tenant_config, tenant_settings, row.id)
    if not trusted and not narrower_or_equal(own, tenant_config):
        return EffectiveConfig(tenant_config, tenant_settings, row.id, widening_refused=True)
    return EffectiveConfig(own, tenant_settings, row.id, from_project=True)
