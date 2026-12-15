"""Erasure by end user (#353, part of #85).

A tenant erases what the collector holds about one of its end users (GDPR
right to erasure) through the tenant admin API, scope ``admin:privacy``:

  POST   /api/v1/admin/users/erase               body ``{"user_id": "..."}``,
                                                 the id as the gateway or
                                                 SDK sent it
  DELETE /api/v1/admin/users/{user_id_hash}/data the stored hash
                                                 (``ai_usage_events.user_id_hash``)

The raw id goes in a POST body, never in a URL, so it is not written to
access logs. The collector hashes it with the tenant's salt
(collector.user_identity) to find the user's events; the salt never leaves
the database.

What is erased, in the caller's tenant only:

* ``ai_usage_events`` of the user (by hash; an event with ``user_id_raw``
  always has the hash too): ``user_id_hash``, ``user_id_raw``,
  ``session_id``, ``prompt_hash`` (a SHA-256 of the prompt text) and the
  free-form cost ``tags`` (#347, which may name the user) are set to NULL.
  The rest of the row (model, tokens, cost, team, project, routing
  metadata) is kept, so spend and usage totals do not change; the row no longer says
  whose it was.
* ``usage_rollup_hourly`` / ``usage_rollup_daily`` rows (#346) with the
  user's hash: ``user_id_hash`` and ``tags`` are set to NULL (counted together as
  ``usage_rollups``), under the rollup job's tenant lock so a concurrent
  rollup run cannot write the hash back.
* ``call_feedback`` rows with ``user_id`` equal to the id as sent, or on
  a call of one of the user's usage events (by ``call_id``, looked up
  before those events lose the user's hash): ``user_id`` is set to NULL
  (score and reason are kept). The call ids let the hash form reach them.
* ``mcp_tool_usage`` rows with ``user_hash`` equal to the id as sent, or
  with its salted hash (``user_id_hash``, stored at ingest) equal to the
  user's: merged into the row for the same tool with no user
  (``user_hash = ''``), so the counts stay and the user's key is gone. Both
  forms reach them. Rows written before the salted hash was stored
  (migration 068) get it first, from the tenant's salt.
* ``gateway_security_events`` rows with ``user_hash`` equal to the id as
  sent (the gateway's OIDC subject hash on policy denials), or with its
  salted hash (``user_id_hash``, stored at ingest) equal to the user's:
  both are set to NULL (the event is kept). Both forms reach them.
* ``trace_spans`` (agent traces, #385) with the user's salted hash
  (``user_id_hash``): ``user_id_hash`` and ``session_id`` are set to NULL
  (the span, its timings and its token counts are kept).

* ``spend_alerts`` about the user (spend anomalies per user, #347, keyed
  by the salted hash): deleted, with their ``spend.anomaly`` rows in the
  webhook outbox (``webhook_deliveries``, pending or delivered, which
  hold the hash too), so a pending one is never sent. Team, project and
  use case alerts are kept.

* ``call_payloads`` (logged request/response payloads, #352) of the user:
  deleted, found by the stored hash and by the call ids of the user's
  usage events (looked up before those events lose the user's hash). A
  payload kept in object storage has its object deleted first; if the
  store refuses, the request fails (503) and can be repeated.

Feedback is reached by both forms through the user's call ids; feedback
whose call has no usage event in the collector (and whose ``user_id`` is
not given) is not.

Both routes share a per-tenant rate limit
(``PS_USER_ERASURE_RATE_LIMIT_PER_MINUTE``, default 30 requests/minute;
429 with ``Retry-After`` past it, before anything is erased or audited).

Every request writes a ``user.erase`` row to the tenant's hash-chained audit
trail (collector.audit_trail), with the user's salted hash as the target
and per-table row counts; it is in the audit export (``audit.user.erase``
webhook events, ``/partner/v1/audit``, ``/partner/v1/siem/audit``) and the
retention audit log. It is idempotent: erasing again changes nothing and
reports zero rows (the request is still audited). Events ingested after the
erasure are stored as usual; stop sending the id first.

Tenant isolation: every statement is filtered on the caller's tenant and
runs in its row-level security context, the hash uses the tenant's own
salt, and the response only counts the tenant's rows, so the result says
nothing about whether another tenant knows the same id. A tenant that has
never ingested a ``user_id`` has no salt; the erasure then creates none
and matches ``user_id_raw`` against the id as sent.

Data already sent elsewhere (webhook receivers, Microsoft Sentinel, a SIEM)
is outside the collector and must be erased there.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from db.models import (
    AIUsageEvent,
    CallFeedback,
    CallPayload,
    GatewaySecurityEvent,
    McpToolUsage,
    RetentionAuditLog,
    SpendAlert,
    TraceSpan,
    WebhookDelivery,
)
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from collector import audit_trail, payload_storage, usage_rollups, user_identity
from collector.admin_auth import AdminPrincipal, admin_actor, require_admin
from collector.config import settings
from collector.ingest import _enforce_rate_limit
from collector.partner_rate_limit import RateLimiter, get_user_erasure_rate_limiter
from collector.sanitize import BoundedJsonRoute

logger = logging.getLogger(__name__)

ACTION = "user.erase"
RETENTION_ACTION = "erase_user"
SCOPE = "admin:privacy"
USER_ID_HASH_RE = re.compile(r"[0-9a-f]{64}")
MAX_USER_ID_LENGTH = 512

# Columns set to NULL on the user's usage events.
EVENT_COLUMNS = ("user_id_hash", "user_id_raw", "session_id", "prompt_hash", "tags")

Input = Literal["user_id", "user_id_hash"]


@dataclass
class UserEraseResult:
    user_id_hash: str | None
    input: Input
    rows_erased: dict[str, int] = field(default_factory=dict)
    audit_event_id: str | None = None

    def as_dict(self) -> dict:
        return {
            "user_id_hash": self.user_id_hash,
            "input": self.input,
            "rows_erased": self.rows_erased,
            "audit_event_id": self.audit_event_id,
        }


def _batch_size(batch_size: int | None) -> int:
    size = batch_size if batch_size is not None else settings.retention_batch_size
    if size < 1:
        raise ValueError("batch size must be at least 1")
    return size


async def _null_in_batches(db: AsyncSession, model, conditions: list, values: dict, size: int) -> int:
    """``UPDATE ... SET <values> WHERE id IN (SELECT id ... LIMIT n)`` until
    nothing matches, committing each batch. ``values`` must make a row stop
    matching ``conditions``, or this would not end."""
    table = model.__table__
    total = 0
    while True:
        ids = select(table.c.id).where(*conditions).limit(size)
        result = await db.execute(
            update(table).where(table.c.id.in_(ids)).values(**values)
        )
        await db.commit()
        changed = result.rowcount or 0
        total += changed
        if changed < size:
            return total


async def _delete_in_batches(db: AsyncSession, model, conditions: list, size: int) -> int:
    """``DELETE ... WHERE id IN (SELECT id ... LIMIT n)`` until nothing
    matches, committing each batch."""
    table = model.__table__
    total = 0
    while True:
        ids = select(table.c.id).where(*conditions).limit(size)
        result = await db.execute(delete(table).where(table.c.id.in_(ids)))
        await db.commit()
        deleted = result.rowcount or 0
        total += deleted
        if deleted < size:
            return total


_MERGE_MCP = text(
    """
    WITH moved AS (
        DELETE FROM mcp_tool_usage
        WHERE tenant_id = :tenant_id
          AND (user_hash = :user_hash OR user_id_hash = :user_id_hash)
        RETURNING tenant_id, source, server_name, tool_name, calling_service,
                  environment, transport, call_count, error_count, blocked_count,
                  user_group, latency_ms_total, latency_count, first_seen, last_seen
    ), summed AS (
        SELECT tenant_id, source, server_name, tool_name, calling_service,
               environment, user_group, max(transport) AS transport,
               sum(call_count) AS call_count, sum(error_count) AS error_count,
               sum(blocked_count) AS blocked_count,
               sum(latency_ms_total) AS latency_ms_total,
               sum(latency_count) AS latency_count,
               min(first_seen) AS first_seen, max(last_seen) AS last_seen
        FROM moved
        GROUP BY tenant_id, source, server_name, tool_name, calling_service,
                 environment, user_group
    ), merged AS (
        INSERT INTO mcp_tool_usage AS u (
            id, tenant_id, source, server_name, tool_name, calling_service,
            environment, transport, call_count, error_count, blocked_count,
            user_hash, user_group, latency_ms_total, latency_count, first_seen,
            last_seen)
        SELECT gen_random_uuid(), tenant_id, source, server_name, tool_name,
               calling_service, environment, transport, call_count, error_count,
               blocked_count, '', user_group, latency_ms_total, latency_count,
               first_seen, last_seen
        FROM summed
        ON CONFLICT (tenant_id, source, server_name, tool_name, calling_service,
                     environment, user_hash, user_group) DO UPDATE SET
            call_count = u.call_count + EXCLUDED.call_count,
            error_count = u.error_count + EXCLUDED.error_count,
            blocked_count = u.blocked_count + EXCLUDED.blocked_count,
            latency_ms_total = u.latency_ms_total + EXCLUDED.latency_ms_total,
            latency_count = u.latency_count + EXCLUDED.latency_count,
            transport = coalesce(u.transport, EXCLUDED.transport),
            first_seen = least(u.first_seen, EXCLUDED.first_seen),
            last_seen = greatest(u.last_seen, EXCLUDED.last_seen)
    )
    SELECT count(*) FROM moved
    """
)


async def _fill_mcp_hashes(db: AsyncSession, tenant_id: UUID, salt: str) -> None:
    """Give the tenant's ``mcp_tool_usage`` rows written before the salted
    hash was stored (migration 068) their ``user_id_hash``, so an erasure
    by the stored hash finds them. One statement per distinct user; none
    once every row has its hash."""
    t = McpToolUsage
    users = (
        await db.execute(
            select(t.user_hash)
            .where(t.tenant_id == tenant_id, t.user_hash != "", t.user_id_hash.is_(None))
            .distinct()
        )
    ).scalars().all()
    for user_hash in users:
        await db.execute(
            update(t)
            .where(
                t.tenant_id == tenant_id,
                t.user_hash == user_hash,
                t.user_id_hash.is_(None),
            )
            .values(user_id_hash=user_identity.hash_user_id(salt, user_hash))
        )
    if users:
        await db.commit()


async def _merge_mcp_rows(
    db: AsyncSession, tenant_id: UUID, user_hash: str | None, user_id_hash: str | None
) -> int:
    """Fold the user's ``mcp_tool_usage`` rows (by the id as sent, or by
    its salted hash) into the no-user rows of the same tools, in one
    transaction. Returns how many user rows there were."""
    if db.get_bind().dialect.name != "postgresql":
        # SQLite unit tests: the same, row by row.
        return await _merge_mcp_rows_portable(db, tenant_id, user_hash, user_id_hash)
    moved = (
        await db.execute(
            _MERGE_MCP,
            {"tenant_id": tenant_id, "user_hash": user_hash, "user_id_hash": user_id_hash},
        )
    ).scalar_one()
    await db.commit()
    return moved or 0


async def _merge_mcp_rows_portable(
    db: AsyncSession, tenant_id: UUID, user_hash: str | None, user_id_hash: str | None
) -> int:
    match = []
    if user_hash is not None:
        match.append(McpToolUsage.user_hash == user_hash)
    if user_id_hash is not None:
        match.append(McpToolUsage.user_id_hash == user_id_hash)
    rows = (
        await db.execute(
            select(McpToolUsage).where(McpToolUsage.tenant_id == tenant_id, or_(*match))
        )
    ).scalars().all()
    for row in rows:
        target = (
            await db.execute(
                select(McpToolUsage).where(
                    McpToolUsage.tenant_id == tenant_id,
                    McpToolUsage.source == row.source,
                    McpToolUsage.server_name == row.server_name,
                    McpToolUsage.tool_name == row.tool_name,
                    McpToolUsage.calling_service == row.calling_service,
                    McpToolUsage.environment == row.environment,
                    McpToolUsage.user_group == row.user_group,
                    McpToolUsage.user_hash == "",
                )
            )
        ).scalar_one_or_none()
        if target is None:
            row.user_hash = ""
            row.user_id_hash = None
            continue
        for name in ("call_count", "error_count", "blocked_count", "latency_ms_total", "latency_count"):
            setattr(target, name, (getattr(target, name) or 0) + (getattr(row, name) or 0))
        target.first_seen = min(target.first_seen, row.first_seen)
        target.last_seen = max(target.last_seen, row.last_seen)
        target.transport = target.transport or row.transport
        await db.delete(row)
    await db.commit()
    return len(rows)


async def erase_user(
    db: AsyncSession,
    tenant_id: UUID,
    *,
    user_id: str | None = None,
    user_id_hash: str | None = None,
    actor: audit_trail.Actor,
    status_code: int = 200,
    batch_size: int | None = None,
) -> UserEraseResult:
    """Erase one end user's identifiers from ``tenant_id``'s data. Give
    exactly one of ``user_id`` (as sent) or ``user_id_hash`` (as stored).

    Runs in the caller's session, which must be in ``tenant_id``'s RLS
    context (or a logged bypass). Batched and committed as it goes, so a
    failure part-way leaves less to do on a rerun; always audited.
    """
    if (user_id is None) == (user_id_hash is None):
        raise ValueError("give exactly one of user_id or user_id_hash")
    size = _batch_size(batch_size)
    input_: Input = "user_id" if user_id is not None else "user_id_hash"

    # Read the salt, never create it: no salt means no hashed rows.
    salt = await user_identity._salt(db, tenant_id)
    if user_id is not None:
        user_id_hash = user_identity.hash_user_id(salt, user_id) if salt else None

    # Ingest stores user_id_raw only next to user_id_hash (same salt), so
    # the hash finds every event of the user, through its partial index.
    # Without a salt (no hashed rows), match user_id_raw as sent instead, so
    # a raw id stored any other way is still erased.
    ev = AIUsageEvent
    rows: dict[str, int] = {}
    if user_id_hash is not None:
        match = ev.user_id_hash == user_id_hash
    else:
        match = ev.user_id_raw == user_id
    # Logged payloads (#352) first, while the user's events still name them:
    # deleted, by the stored hash and by the call ids of the user's events.
    cp = CallPayload
    user_calls = select(ev.call_id).where(
        ev.tenant_id == tenant_id, match, ev.call_id.is_not(None)
    )
    cp_match = [cp.call_id.in_(user_calls)]
    if user_id_hash is not None:
        cp_match.append(cp.user_id_hash == user_id_hash)
    # Objects in object storage (collector.payload_storage) before rows.
    rows[cp.__tablename__] = await payload_storage.delete_rows(
        db, [cp.tenant_id == tenant_id, or_(*cp_match)], size
    )
    # Call feedback, also before the events lose the user's hash: by the id
    # as sent and by the call ids of the user's events, so the hash form
    # reaches it too. The values make a row stop matching (user_id NULL).
    fb = CallFeedback
    fb_match = [fb.call_id.in_(user_calls)]
    if user_id is not None:
        fb_match.append(fb.user_id == user_id)
    rows[fb.__tablename__] = await _null_in_batches(
        db,
        fb,
        [fb.tenant_id == tenant_id, fb.user_id.is_not(None), or_(*fb_match)],
        {"user_id": None},
        size,
    )
    rows[ev.__tablename__] = await _null_in_batches(
        db, ev, [ev.tenant_id == tenant_id, match], dict.fromkeys(EVENT_COLUMNS), size
    )
    if user_id_hash is not None:
        # Usage rollups (#346) group by user_id_hash too.
        rows[usage_rollups.ROWS_KEY] = await usage_rollups.erase_user_hash(
            db, tenant_id, user_id_hash, size
        )
    # MCP usage: by the id as sent (user_hash) and by its salted hash
    # (user_id_hash), so both forms reach it.
    if salt:
        await _fill_mcp_hashes(db, tenant_id, salt)
    rows[McpToolUsage.__tablename__] = await _merge_mcp_rows(
        db, tenant_id, user_id, user_id_hash
    )
    # Security events: by the id as sent (user.hash) and by the salted hash
    # of it (user_id_hash), so both forms reach them.
    se = GatewaySecurityEvent
    se_match = []
    if user_id is not None:
        se_match.append(se.user_hash == user_id)
    if user_id_hash is not None:
        se_match.append(se.user_id_hash == user_id_hash)
    rows[se.__tablename__] = await _null_in_batches(
        db,
        se,
        [se.tenant_id == tenant_id, or_(*se_match)],
        {"user_hash": None, "user_id_hash": None},
        size,
    )

    # Agent trace spans (#385) hold only the salted hash.
    ts = TraceSpan
    rows[ts.__tablename__] = (
        await _null_in_batches(
            db,
            ts,
            [ts.tenant_id == tenant_id, ts.user_id_hash == user_id_hash],
            {"user_id_hash": None, "session_id": None},
            size,
        )
        if user_id_hash is not None
        else 0
    )

    # Spend anomaly alerts about the user (#347) are keyed by the hash;
    # their outbox rows (event id = alert id) hold it too, so go first.
    sa, wd = SpendAlert, WebhookDelivery
    user_alerts = [sa.tenant_id == tenant_id, sa.group_by == "user", sa.group_key == user_id_hash]
    rows[wd.__tablename__] = (
        await _delete_in_batches(
            db,
            wd,
            [
                wd.tenant_id == tenant_id,
                wd.event_type == "spend.anomaly",
                wd.event_id.in_(select(sa.id).where(*user_alerts)),
            ],
            size,
        )
        if user_id_hash is not None
        else 0
    )
    rows[sa.__tablename__] = (
        await _delete_in_batches(db, sa, user_alerts, size) if user_id_hash is not None else 0
    )

    result = UserEraseResult(user_id_hash=user_id_hash, input=input_, rows_erased=rows)
    # The data is committed. If the audit write fails now, report the
    # erasure (it happened) and log the missing audit loudly.
    try:
        db.add(
            RetentionAuditLog(
                tenant_id=tenant_id,
                action=RETENTION_ACTION,
                actor=f"{actor.type}:{actor.id}" if actor.id else actor.type,
                details=dict(rows),
            )
        )
        row = await audit_trail.record(
            db,
            tenant_id=tenant_id,
            action=ACTION,
            actor=actor,
            target_type="user",
            target_id=user_id_hash,
            status_code=status_code,
            details={"input": input_, "rows_erased": dict(rows)},
        )
        audit_event_id = str(row.id) if row is not None else None
        await db.commit()
        result.audit_event_id = audit_event_id
    except Exception:
        logger.exception(
            "user erased but its audit record could not be written tenant=%s "
            "rows_erased=%s; record it by hand",
            tenant_id,
            rows,
        )
        try:
            await db.rollback()
        except Exception:
            logger.debug("rollback after the user erase audit failure also failed", exc_info=True)
    logger.info("user erased tenant=%s rows_erased=%s", tenant_id, rows)
    return result


# ──────────────────────────────────────────────────────────────────────
# Tenant admin routes
# ──────────────────────────────────────────────────────────────────────

router = APIRouter(prefix="/api/v1/admin/users", tags=["Admin"], route_class=BoundedJsonRoute)

_PRIVACY = Depends(require_admin(SCOPE))
_LIMITER = Depends(get_user_erasure_rate_limiter)


async def _rate_limit(limiter: RateLimiter, principal: AdminPrincipal, response: Response) -> None:
    """Per-tenant limit on both erasure routes, checked after the caller is
    authorised (so it counts the tenant's own requests) and before anything
    is erased: 429 with ``Retry-After`` past it."""
    await _enforce_rate_limit(
        limiter, principal.tenant_id, response, settings.user_erasure_rate_limit_per_minute
    )


def _problem(status: int, title: str, detail: str) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"type": "about:blank", "title": title, "status": status, "detail": detail},
    )


async def _erase_or_503(request: Request, principal: AdminPrincipal, **who: str) -> dict:
    try:
        result = await erase_user(
            request.state.db, principal.tenant_id, actor=admin_actor(request, principal), **who
        )
    except (
        payload_storage.PayloadStorageError,
        payload_storage.PayloadStorageNotConfigured,
    ) as exc:
        logger.error("user erasure stopped tenant=%s: %s", principal.tenant_id, exc)
        raise _problem(
            503,
            "Service Unavailable",
            "Logged payload objects could not be deleted, so the erasure stopped; try again",
        ) from None
    return result.as_dict()


class EraseUserBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(..., min_length=1, max_length=MAX_USER_ID_LENGTH)


@router.post("/erase", summary="Erase an end user's data by the user id as sent")
async def erase_by_user_id(
    body: EraseUserBody,
    request: Request,
    response: Response,
    principal: AdminPrincipal = _PRIVACY,
    limiter: RateLimiter = _LIMITER,
) -> dict:
    try:
        body.user_id.encode("utf-8")
    except UnicodeEncodeError:
        raise _problem(400, "Bad Request", "user_id must be valid UTF-8") from None
    if "\x00" in body.user_id:
        raise _problem(400, "Bad Request", "user_id must not contain NUL")
    await _rate_limit(limiter, principal, response)
    return await _erase_or_503(
        request, principal, user_id=body.user_id
    )


@router.delete("/{user_id_hash}/data", summary="Erase an end user's data by the stored user id hash")
async def erase_by_user_id_hash(
    user_id_hash: str,
    request: Request,
    response: Response,
    principal: AdminPrincipal = _PRIVACY,
    limiter: RateLimiter = _LIMITER,
) -> dict:
    if not USER_ID_HASH_RE.fullmatch(user_id_hash):
        raise _problem(400, "Bad Request", "user_id_hash must be 64 lowercase hex characters")
    await _rate_limit(limiter, principal, response)
    return await _erase_or_503(
        request, principal, user_id_hash=user_id_hash
    )

