"""Data retention and tenant erasure (#85).

Retention
    Each tenant keeps raw ``ai_usage_events`` for ``retention_days`` days,
    read from ``tenants.settings["retention_days"]`` and falling back to
    ``PS_RETENTION_DAYS_DEFAULT`` (365). Assets and their aggregates are kept.
    ``mcp_tool_usage`` rows (MCP tool-call aggregates) not seen within the
    same period are purged with the events: such a row only summarises calls
    older than the cutoff. So are ``mcp_tool_usage_daily`` rows (MCP
    metering, #77) for days before the cutoff's day, ``call_feedback`` rows
    (explicit feedback on a call, #43) last updated before the cutoff,
    ``spend_alerts`` (spend anomaly alerts, #30) for days before the cutoff,
    and ``trace_spans`` (agent traces, #385) that started or arrived before
    it. Logged payloads (``call_payloads``, #352) have their own period,
    ``payload_logging.retention_days`` (default 30 days); a payload kept in
    object storage (collector.payload_storage) has its object deleted
    before its row, and if the store refuses, the row stays for the next
    run (the purge finishes and is audited, then raises). A tenant on legal
    hold (``settings["legal_hold"]``, collector.payload_policy) is skipped
    by every purge until the hold is lifted.
    Virtual key object ownership (``virtual_key_objects``, #343) is kept
    forever unless the tenant sets
    ``settings["virtual_key_object_retention_days"]`` (or the operator sets
    ``PS_VIRTUAL_KEY_OBJECT_RETENTION_DAYS_DEFAULT``; 0, the default, keeps
    them): records made more than that many days ago are then purged with
    the rest. A purged record makes its object one of unknown owner, which
    only ``pool``-scoped keys reach (its owner gets 404 too), so pick a
    period longer than the provider keeps the objects. The gateway does not
    report objects deleted at the provider, so records are not purged on
    deletion.
    :func:`purge_expired_events` deletes older events in batches, committing
    after each batch so no lock is held for long. Running it twice deletes
    nothing the second time.

Erasure
    :func:`erase_tenant` removes every row that belongs to one tenant, then
    the tenant itself (GDPR right to erasure). It is batched and can be rerun
    after a partial failure. Erasing one end user of a tenant is
    collector.user_erasure.

Every statement is filtered on ``tenant_id``; nothing here can reach another
tenant's rows. Every purge that deletes rows, and every erasure, writes a
``retention_audit_log`` row with counts only, and the same record to the
tenant's hash-chained audit trail (``audit_events``, collector.audit_trail),
which erasure keeps.

Read paths can call :func:`retention_cutoff` (or :func:`get_retention_cutoff`)
to clamp a time window to what is still retained.

There is no scheduler in the collector. Run the purge from cron or a
Kubernetes CronJob::

    python -m collector.retention purge [--tenant UUID] [--dry-run]

or call ``POST /api/v1/operator/retention/purge`` (see ``operator_admin``).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from db.models import (
    ATTESTATION_ERASE_SETTING,
    AdminToken,
    AIAsset,
    AIUsageEvent,
    AssetAttestation,
    AuditEvent,
    BudgetNotification,
    CallFeedback,
    CallPayload,
    CostAllocationRule,
    CostReconciliation,
    CredentialCreator,
    DataFlow,
    GatewaySecurityEvent,
    IdpGroupRole,
    InferenceCredential,
    LearnerRecommendation,
    LearnerSnapshot,
    McpToolUsage,
    McpToolUsageDaily,
    Membership,
    OidcLoginState,
    PartnerAuditLog,
    PartnerCredential,
    PayloadDataKey,
    Policy,
    PolicyVersion,
    Principal,
    Project,
    ProviderCost,
    ProviderCredential,
    ProviderKeyFingerprint,
    RetentionAuditLog,
    RiskMapping,
    RiskMappingReview,
    ScimToken,
    SpendAlert,
    Team,
    TelemetryClientStats,
    Tenant,
    TenantApiKey,
    TenantOidcConfig,
    TenantSecret,
    TraceSpan,
    UsageRollupDaily,
    UsageRollupHourly,
    UsageRollupState,
    VirtualKey,
    VirtualKeyCredential,
    VirtualKeyObject,
    WebhookDelivery,
    WebhookSubscription,
)
from sqlalchemy import Table, delete, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from collector import audit_trail, payload_policy, payload_storage
from collector.config import settings

logger = logging.getLogger(__name__)

RETENTION_SETTING_KEY = "retention_days"
MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 36500
# Virtual key object ownership records (#343): days kept; absent falls back
# to PS_VIRTUAL_KEY_OBJECT_RETENTION_DAYS_DEFAULT; 0 keeps them forever.
OBJECT_RETENTION_SETTING_KEY = "virtual_key_object_retention_days"

# retention_audit_log action -> audit trail action (collector.audit_trail).
TRAIL_ACTIONS: dict[str, str] = {
    "purge": "retention.purge",
    "erase": "tenant.erase",
    "set_retention": "tenant.retention.set",
}

# Tenant-owned tables, children before parents so foreign keys never block a
# delete. The tenants row itself is removed last. A test checks that every
# model with a tenant_id column is listed here, so a new table can't be
# silently left behind by an erasure.
ERASE_ORDER: tuple[type, ...] = (
    AIUsageEvent,
    # Logged request/response payloads (#352): their objects (object
    # storage) go with the rows, then the tenant's payload data keys.
    CallPayload,
    PayloadDataKey,
    DataFlow,
    RiskMapping,
    AssetAttestation,
    RiskMappingReview,
    LearnerRecommendation,
    LearnerSnapshot,
    PartnerAuditLog,
    WebhookDelivery,
    WebhookSubscription,
    PartnerCredential,
    AIAsset,
    TelemetryClientStats,
    ProviderKeyFingerprint,
    ProviderCredential,
    # Virtual keys (#343): the pool before the credentials it names, the
    # keys before the teams, projects and principals they are bound to.
    VirtualKeyCredential,
    VirtualKeyObject,
    VirtualKey,
    InferenceCredential,
    McpToolUsage,
    McpToolUsageDaily,
    CallFeedback,
    SpendAlert,
    BudgetNotification,
    # Before the teams and projects a rule names (#347).
    CostAllocationRule,
    CostReconciliation,
    ProviderCost,
    GatewaySecurityEvent,
    TraceSpan,
    TenantApiKey,
    CredentialCreator,
    AdminToken,
    TenantSecret,
    UsageRollupHourly,
    UsageRollupDaily,
    UsageRollupState,
    # SSO and SCIM (#339); group roles before the teams they name.
    OidcLoginState,
    TenantOidcConfig,
    ScimToken,
    IdpGroupRole,
    # Before the teams and projects a policy may be bound to (#340).
    PolicyVersion,
    Policy,
    # After the credentials that may name a principal (#338).
    Membership,
    Project,
    Team,
    Principal,
)

# Tables with a tenant_id that erasure keeps on purpose. Both hold ids and
# counts only and have no foreign key to the tenant, so the erasure itself
# stays provable. audit_events is the hash-chained admin audit trail
# (collector.audit_trail); erasing it would break the chain, and its own
# purge keeps the chain verifiable with a checkpoint row instead.
ERASE_EXEMPT: frozenset[str] = frozenset(
    {RetentionAuditLog.__tablename__, AuditEvent.__tablename__}
)


@dataclass
class PurgeResult:
    tenant_id: str
    retention_days: int
    cutoff: str
    events_deleted: int
    dry_run: bool = False
    mcp_tool_usage_deleted: int = 0
    call_feedback_deleted: int = 0
    spend_alerts_deleted: int = 0
    security_events_deleted: int = 0
    usage_rollups_deleted: int = 0
    payloads_deleted: int = 0
    payload_retention_days: int | None = None
    # A tenant on legal hold (#352) is skipped: nothing is deleted.
    legal_hold: bool = False
    trace_spans_deleted: int = 0
    # None: the tenant keeps virtual key object records forever (default).
    virtual_key_object_retention_days: int | None = None
    virtual_key_objects_deleted: int = 0


@dataclass
class EraseResult:
    tenant_id: str
    tenant_existed: bool
    rows_deleted: dict[str, int] = field(default_factory=dict)


# ──────────────────────────────────────────────────────────────────────
# Retention period helpers
# ──────────────────────────────────────────────────────────────────────


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _valid_days(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        days = value
    elif isinstance(value, str) and value.strip().isdigit():
        days = int(value)
    else:
        return None  # None, floats, junk
    if not MIN_RETENTION_DAYS <= days <= MAX_RETENTION_DAYS:
        return None
    return days


def default_retention_days() -> int:
    days = _valid_days(settings.retention_days_default)
    if days is None:
        raise ValueError(
            f"PS_RETENTION_DAYS_DEFAULT must be between {MIN_RETENTION_DAYS} "
            f"and {MAX_RETENTION_DAYS}, got {settings.retention_days_default!r}"
        )
    return days


def retention_days_for(tenant: Tenant | Mapping[str, Any] | None) -> int:
    """Retention period in days for a tenant (or its settings dict).

    An absent or invalid ``retention_days`` falls back to the default rather
    than raising, so a bad setting can never widen what gets deleted.
    """
    tenant_settings = tenant.settings if isinstance(tenant, Tenant) else tenant
    if isinstance(tenant_settings, Mapping):
        days = _valid_days(tenant_settings.get(RETENTION_SETTING_KEY))
        if days is not None:
            return days
    return default_retention_days()


def retention_cutoff(
    tenant: Tenant | Mapping[str, Any] | None,
    now: datetime | None = None,
) -> datetime:
    """Oldest timestamp still retained for this tenant (UTC, tz-aware).

    Events strictly older than this are eligible for purge; read paths can
    clamp their window start to ``max(start, retention_cutoff(tenant))``.
    """
    now = now or _utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now - timedelta(days=retention_days_for(tenant))


def valid_object_retention_days(value: Any) -> int | None:
    """0 (keep forever) or MIN_RETENTION_DAYS..MAX_RETENTION_DAYS; None
    when ``value`` is neither."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value == 0 or MIN_RETENTION_DAYS <= value <= MAX_RETENTION_DAYS else None


def object_retention_days_for(tenant: Tenant | Mapping[str, Any] | None) -> int | None:
    """Days a tenant keeps virtual key object records, or None to keep them
    forever. An absent or invalid tenant setting falls back to
    PS_VIRTUAL_KEY_OBJECT_RETENTION_DAYS_DEFAULT (0: forever)."""
    tenant_settings = tenant.settings if isinstance(tenant, Tenant) else tenant
    days = valid_object_retention_days((tenant_settings or {}).get(OBJECT_RETENTION_SETTING_KEY))
    if days is None:
        days = valid_object_retention_days(settings.virtual_key_object_retention_days_default)
        if days is None:
            raise ValueError(
                "PS_VIRTUAL_KEY_OBJECT_RETENTION_DAYS_DEFAULT must be 0 or between "
                f"{MIN_RETENTION_DAYS} and {MAX_RETENTION_DAYS}, got "
                f"{settings.virtual_key_object_retention_days_default!r}"
            )
    return days or None


def rollup_retention_days(tenant: Tenant | Mapping[str, Any] | None) -> int:
    """Days usage rollups (#346) are kept: PS_USAGE_ROLLUP_RETENTION_DAYS,
    but never less than the tenant's raw retention, so a rollup is never
    purged before the events it sums."""
    return max(settings.usage_rollup_retention_days, retention_days_for(tenant))


def rollup_cutoff(
    tenant: Tenant | Mapping[str, Any] | None, now: datetime | None = None
) -> datetime:
    """Oldest rollup bucket start still kept for this tenant (UTC)."""
    now = now or _utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now - timedelta(days=rollup_retention_days(tenant))


async def get_retention_cutoff(
    db: AsyncSession, tenant_id: UUID, now: datetime | None = None
) -> datetime | None:
    """Like :func:`retention_cutoff` but looks the tenant up. None if absent."""
    row = (
        await db.execute(select(Tenant.settings).where(Tenant.id == tenant_id))
    ).one_or_none()
    if row is None:
        return None
    return retention_cutoff(row[0] or {}, now)


# ──────────────────────────────────────────────────────────────────────
# Batched delete
# ──────────────────────────────────────────────────────────────────────


def _batch_size(batch_size: int | None) -> int:
    size = batch_size if batch_size is not None else settings.retention_batch_size
    if size < 1:
        raise ValueError("batch size must be at least 1")
    return size


async def _delete_in_batches(
    db: AsyncSession,
    table: Table,
    conditions: list,
    batch_size: int,
    *,
    erasing_tenant: UUID | None = None,
) -> int:
    """Delete rows matching ``conditions`` in batches, committing each one.

    ``DELETE ... WHERE id IN (SELECT id ... LIMIT n)`` keeps each transaction
    short, so ingest and reads are not blocked behind a long delete. Tables
    without an ``id`` column (small per-tenant counter tables) are deleted in
    one statement.

    ``erasing_tenant`` marks each delete transaction as part of that
    tenant's erasure, which the append-only triggers on
    ``asset_attestations`` and ``risk_mapping_reviews`` require before
    they allow a DELETE.
    """

    async def _mark_erasure() -> None:
        # The trigger only exists on PostgreSQL (unit tests also use SQLite).
        if erasing_tenant is not None and db.get_bind().dialect.name == "postgresql":
            await db.execute(
                text("SELECT set_config(:name, :tenant, true)"),
                {"name": ATTESTATION_ERASE_SETTING, "tenant": str(erasing_tenant)},
            )

    if "id" not in table.c:
        await _mark_erasure()
        result = await db.execute(delete(table).where(*conditions))
        await db.commit()
        return result.rowcount or 0
    total = 0
    while True:
        ids = select(table.c.id).where(*conditions).limit(batch_size)
        await _mark_erasure()
        result = await db.execute(delete(table).where(table.c.id.in_(ids)))
        await db.commit()
        deleted = result.rowcount or 0
        total += deleted
        if deleted < batch_size:
            return total


async def _count(db: AsyncSession, table: Table, conditions: list) -> int:
    return (
        await db.execute(select(func.count()).select_from(table).where(*conditions))
    ).scalar_one()


async def _audit(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    action: str,
    actor: str,
    details: dict[str, int] | None = None,
    cutoff: datetime | None = None,
) -> None:
    db.add(
        RetentionAuditLog(
            tenant_id=tenant_id,
            action=action,
            actor=actor,
            cutoff=cutoff,
            details=details or {},
        )
    )
    # The same record in the tenant's hash-chained audit trail (kept after
    # an erasure, so `tenant.erase` is the erased tenant's last row).
    trail_details = dict(details or {})
    if cutoff is not None:
        trail_details["cutoff"] = cutoff
    await audit_trail.record(
        db,
        tenant_id=tenant_id,
        action=TRAIL_ACTIONS[action],
        actor=audit_trail.actor_from_name(actor),
        target_type="tenant",
        target_id=tenant_id,
        details=trail_details,
    )
    await db.commit()


# ──────────────────────────────────────────────────────────────────────
# Purge
# ──────────────────────────────────────────────────────────────────────


async def purge_tenant_events(
    db: AsyncSession,
    tenant: Tenant | UUID,
    *,
    now: datetime | None = None,
    batch_size: int | None = None,
    dry_run: bool = False,
    actor: str = "system",
) -> PurgeResult | None:
    """Delete one tenant's usage events older than its retention cutoff,
    its MCP tool usage rows last seen before it, its call feedback last
    updated before it, its spend alerts for days before it, its gateway
    security events that happened or arrived before it and its agent trace
    spans that started or arrived before it.

    Returns None if the tenant does not exist. With ``dry_run`` the matching
    rows are counted, not deleted, and nothing is audited.
    """
    size = _batch_size(batch_size)
    if isinstance(tenant, Tenant):
        tenant_id, tenant_settings = tenant.id, tenant.settings or {}
    else:
        row = (
            await db.execute(
                select(Tenant.id, Tenant.settings).where(Tenant.id == tenant)
            )
        ).one_or_none()
        if row is None:
            return None
        tenant_id, tenant_settings = row[0], row[1] or {}

    days = retention_days_for(tenant_settings)
    cutoff = retention_cutoff(tenant_settings, now)
    payload_days = payload_policy.retention_days_for(tenant_settings)
    object_days = object_retention_days_for(tenant_settings)
    if payload_policy.on_legal_hold(tenant_settings):
        # Legal hold (#352) pauses every purge for the tenant.
        logger.info("retention purge skipped: tenant=%s is on legal hold", tenant_id)
        return PurgeResult(
            tenant_id=str(tenant_id),
            retention_days=days,
            cutoff=cutoff.isoformat(),
            events_deleted=0,
            dry_run=dry_run,
            payload_retention_days=payload_days,
            legal_hold=True,
            virtual_key_object_retention_days=object_days,
        )
    table = AIUsageEvent.__table__
    conditions = [table.c.tenant_id == tenant_id, table.c.timestamp < cutoff]

    mcp = McpToolUsage.__table__
    mcp_conditions = [mcp.c.tenant_id == tenant_id, mcp.c.last_seen < cutoff]

    daily = McpToolUsageDaily.__table__
    daily_conditions = [daily.c.tenant_id == tenant_id, daily.c.day < cutoff.date()]

    fb = CallFeedback.__table__
    fb_conditions = [fb.c.tenant_id == tenant_id, fb.c.updated_at < cutoff]

    sa = SpendAlert.__table__
    sa_conditions = [sa.c.tenant_id == tenant_id, sa.c.day < cutoff.date()]

    se = GatewaySecurityEvent.__table__
    # occurred_at is the sender's time (clamped at ingest to receipt + a few
    # minutes); received_at also catches rows stored before that clamp.
    se_conditions = [
        se.c.tenant_id == tenant_id,
        or_(se.c.occurred_at < cutoff, se.c.received_at < cutoff),
    ]
    ts = TraceSpan.__table__
    # Agent trace spans (#385) follow the usage events. start_time is the
    # sender's clock; received_at also catches spans sent with an old one.
    # Pending spans whose trace never gained a GenAI span go too.
    ts_conditions = [
        ts.c.tenant_id == tenant_id,
        or_(
            ts.c.start_time < cutoff,
            ts.c.received_at < cutoff,
            ts.c.pending_until < (now or _utcnow()),
        ),
    ]
    # Usage rollups (#346) have their own, longer retention.
    r_cutoff = rollup_cutoff(tenant_settings, now)
    rollups = [
        (m.__table__, [m.__table__.c.tenant_id == tenant_id, m.__table__.c.bucket_start < r_cutoff])
        for m in (UsageRollupHourly, UsageRollupDaily)
    ]
    # Logged payloads (#352) have their own, shorter retention.
    cp = CallPayload.__table__
    cp_conditions = [
        cp.c.tenant_id == tenant_id,
        cp.c.received_at < payload_policy.payload_cutoff(tenant_settings, now or _utcnow()),
    ]

    # Virtual key object records (#343): only when the tenant opted in.
    vko = VirtualKeyObject.__table__
    vko_conditions = None
    if object_days is not None:
        vko_conditions = [
            vko.c.tenant_id == tenant_id,
            vko.c.created_at < (now or _utcnow()) - timedelta(days=object_days),
        ]

    vko_deleted = 0
    if dry_run:
        deleted = await _count(db, table, conditions)
        mcp_deleted = await _count(db, mcp, mcp_conditions)
        daily_deleted = await _count(db, daily, daily_conditions)
        fb_deleted = await _count(db, fb, fb_conditions)
        sa_deleted = await _count(db, sa, sa_conditions)
        se_deleted = await _count(db, se, se_conditions)
        ts_deleted = await _count(db, ts, ts_conditions)
        rollups_deleted = sum([await _count(db, t, c) for t, c in rollups])
        payloads_deleted = await _count(db, cp, cp_conditions)
        if vko_conditions is not None:
            vko_deleted = await _count(db, vko, vko_conditions)
    else:
        deleted = await _delete_in_batches(db, table, conditions, size)
        mcp_deleted = await _delete_in_batches(db, mcp, mcp_conditions, size)
        daily_deleted = await _delete_in_batches(db, daily, daily_conditions, size)
        fb_deleted = await _delete_in_batches(db, fb, fb_conditions, size)
        sa_deleted = await _delete_in_batches(db, sa, sa_conditions, size)
        se_deleted = await _delete_in_batches(db, se, se_conditions, size)
        ts_deleted = await _delete_in_batches(db, ts, ts_conditions, size)
        rollups_deleted = sum([await _delete_in_batches(db, t, c, size) for t, c in rollups])
        if vko_conditions is not None:
            vko_deleted = await _delete_in_batches(db, vko, vko_conditions, size)
        storage_error: Exception | None = None
        try:
            payloads_deleted = await payload_storage.delete_rows(db, cp_conditions, size)
        except (
            payload_storage.PayloadStorageError,
            payload_storage.PayloadStorageNotConfigured,
        ) as exc:
            logger.error(
                "retention purge: payload objects not deleted tenant=%s: %s", tenant_id, exc
            )
            payloads_deleted = getattr(exc, "deleted", 0)
            storage_error = exc
        if (
            deleted
            or mcp_deleted
            or daily_deleted
            or fb_deleted
            or sa_deleted
            or se_deleted
            or ts_deleted
            or rollups_deleted
            or payloads_deleted
            or vko_deleted
        ):
            details = {AIUsageEvent.__tablename__: deleted}
            if mcp_deleted:
                details[McpToolUsage.__tablename__] = mcp_deleted
            if daily_deleted:
                details[McpToolUsageDaily.__tablename__] = daily_deleted
            if fb_deleted:
                details[CallFeedback.__tablename__] = fb_deleted
            if sa_deleted:
                details[SpendAlert.__tablename__] = sa_deleted
            if se_deleted:
                details[GatewaySecurityEvent.__tablename__] = se_deleted
            if ts_deleted:
                details[TraceSpan.__tablename__] = ts_deleted
            if rollups_deleted:
                details["usage_rollups"] = rollups_deleted
            if payloads_deleted:
                details[CallPayload.__tablename__] = payloads_deleted
            if vko_deleted:
                details[VirtualKeyObject.__tablename__] = vko_deleted
            await _audit(
                db,
                tenant_id=tenant_id,
                action="purge",
                actor=actor,
                cutoff=cutoff,
                details=details,
            )
            logger.info(
                "retention purge tenant=%s cutoff=%s events_deleted=%d "
                "mcp_tool_usage_deleted=%d virtual_key_objects_deleted=%d",
                tenant_id,
                cutoff.isoformat(),
                deleted,
                mcp_deleted,
                vko_deleted,
            )
        if storage_error is not None:
            raise storage_error

    return PurgeResult(
        tenant_id=str(tenant_id),
        retention_days=days,
        cutoff=cutoff.isoformat(),
        events_deleted=deleted,
        dry_run=dry_run,
        mcp_tool_usage_deleted=mcp_deleted,
        call_feedback_deleted=fb_deleted,
        spend_alerts_deleted=sa_deleted,
        security_events_deleted=se_deleted,
        usage_rollups_deleted=rollups_deleted,
        payloads_deleted=payloads_deleted,
        payload_retention_days=payload_days,
        trace_spans_deleted=ts_deleted,
        virtual_key_object_retention_days=object_days,
        virtual_key_objects_deleted=vko_deleted,
    )


async def purge_expired_events(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    batch_size: int | None = None,
    dry_run: bool = False,
    actor: str = "system",
) -> list[PurgeResult]:
    """Run :func:`purge_tenant_events` for every tenant. A tenant whose
    payload objects could not be deleted does not stop the others; the
    first such error is raised once every tenant has been purged."""
    now = now or _utcnow()
    tenant_ids = (
        (await db.execute(select(Tenant.id).order_by(Tenant.id))).scalars().all()
    )
    results = []
    storage_error: Exception | None = None
    for tenant_id in tenant_ids:
        try:
            result = await purge_tenant_events(
                db, tenant_id, now=now, batch_size=batch_size, dry_run=dry_run, actor=actor
            )
        except (
            payload_storage.PayloadStorageError,
            payload_storage.PayloadStorageNotConfigured,
        ) as exc:
            storage_error = storage_error or exc
            continue
        if result is not None:
            results.append(result)
    if storage_error is not None:
        raise storage_error
    return results


# ──────────────────────────────────────────────────────────────────────
# Erasure
# ──────────────────────────────────────────────────────────────────────


async def erase_tenant(
    db: AsyncSession,
    tenant_id: UUID,
    *,
    batch_size: int | None = None,
    actor: str = "system",
) -> EraseResult:
    """Delete every row owned by ``tenant_id``, then the tenant.

    Idempotent: erasing a tenant that is already gone deletes any stragglers
    (from a partial earlier run) and reports ``tenant_existed=False``. The
    erasure is always audited.
    """
    size = _batch_size(batch_size)
    existed = (
        await db.execute(select(Tenant.id).where(Tenant.id == tenant_id))
    ).scalar_one_or_none() is not None

    rows_deleted: dict[str, int] = {}
    for model in ERASE_ORDER:
        table = model.__table__
        if model is CallPayload:
            # Objects before rows; then anything left under the tenant's
            # prefix (an upload whose row never committed). Raises if the
            # store refuses: rerun the erasure.
            rows_deleted[model.__tablename__] = await payload_storage.delete_rows(
                db, [table.c.tenant_id == tenant_id], size
            )
            leftovers = await payload_storage.delete_tenant_objects(tenant_id)
            if leftovers:
                rows_deleted["call_payload_objects_unreferenced"] = leftovers
            continue
        rows_deleted[model.__tablename__] = await _delete_in_batches(
            db, table, [table.c.tenant_id == tenant_id], size, erasing_tenant=tenant_id
        )

    result = await db.execute(delete(Tenant).where(Tenant.id == tenant_id))
    await db.commit()
    rows_deleted[Tenant.__tablename__] = result.rowcount or 0

    # The erasure is committed (in batches; it cannot share one transaction
    # with the audit rows). If the audit write fails now, the data is still
    # gone: report the erasure as done and log the missing audit loudly,
    # rather than answer 500 for an erasure that succeeded.
    try:
        await _audit(
            db, tenant_id=tenant_id, action="erase", actor=actor, details=rows_deleted
        )
    except Exception:
        logger.exception(
            "tenant erased but its audit record could not be written tenant=%s "
            "rows_deleted=%s; record it by hand",
            tenant_id,
            rows_deleted,
        )
        try:
            await db.rollback()
        except Exception:
            logger.debug("rollback after the erase audit failure also failed", exc_info=True)
    logger.warning("tenant erased tenant=%s rows_deleted=%s", tenant_id, rows_deleted)
    return EraseResult(
        tenant_id=str(tenant_id), tenant_existed=existed, rows_deleted=rows_deleted
    )


async def set_tenant_retention(
    db: AsyncSession,
    tenant_id: UUID,
    retention_days: int | None,
    *,
    actor: str = "system",
) -> int | None:
    """Set (or with None, clear) a tenant's retention override.

    Returns the effective retention in days, or None if the tenant is absent.
    """
    if retention_days is not None and _valid_days(retention_days) is None:
        raise ValueError(
            f"retention_days must be between {MIN_RETENTION_DAYS} and {MAX_RETENTION_DAYS}"
        )
    # Locked, fresh read: the whole settings document is written back, so an
    # unlocked or cached read could undo a concurrent legal hold or payload
    # logging change. FOR NO KEY UPDATE: serializes settings writers without
    # blocking inserts that reference the tenant.
    tenant = (
        await db.execute(
            select(Tenant)
            .where(Tenant.id == tenant_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if tenant is None:
        return None
    new_settings = dict(tenant.settings or {})
    if retention_days is None:
        new_settings.pop(RETENTION_SETTING_KEY, None)
    else:
        new_settings[RETENTION_SETTING_KEY] = retention_days
    tenant.settings = new_settings  # reassign so the JSONB change is flushed
    await db.commit()
    effective = retention_days_for(new_settings)
    await _audit(
        db,
        tenant_id=tenant_id,
        action="set_retention",
        actor=actor,
        details={"retention_days": effective},
    )
    return effective


# ──────────────────────────────────────────────────────────────────────
# CLI: python -m collector.retention purge [--tenant UUID] [--dry-run]
# ──────────────────────────────────────────────────────────────────────


async def _run_cli(args: argparse.Namespace) -> list[dict]:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from collector import rls

    engine = create_async_engine(settings.database_url)
    try:
        session_factory = async_sessionmaker(
            engine, expire_on_commit=False, info=rls.bypass_info("retention-cli")
        )
        async with session_factory() as db:
            if args.tenant:
                result = await purge_tenant_events(
                    db,
                    UUID(args.tenant),
                    batch_size=args.batch_size,
                    dry_run=args.dry_run,
                    actor="cli",
                )
                if result is None:
                    raise SystemExit(f"tenant {args.tenant} not found")
                results = [result]
            else:
                results = await purge_expired_events(
                    db, batch_size=args.batch_size, dry_run=args.dry_run, actor="cli"
                )
        return [asdict(r) for r in results]
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m collector.retention")
    sub = parser.add_subparsers(dest="command", required=True)
    purge = sub.add_parser("purge", help="delete usage events older than retention")
    purge.add_argument("--tenant", help="only this tenant id")
    purge.add_argument("--dry-run", action="store_true", help="count, don't delete")
    purge.add_argument("--batch-size", type=int, default=None)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO)
    results = asyncio.run(_run_cli(args))
    print(json.dumps({"data": results}, indent=2))


if __name__ == "__main__":
    main()
