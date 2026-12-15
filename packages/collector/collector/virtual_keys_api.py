"""HTTP routes for gateway virtual keys (#343). Logic: collector.virtual_keys.

Tenant admin, under /api/v1/admin, scope ``admin:virtual-keys`` (GET also
with ``admin:read``). Admin tokens only: the scope is not among those a
tenant ingest key reaches while PS_ADMIN_REQUIRE_SCOPED_TOKENS is off.
Through RBAC (#338) the owner and admin roles hold it.

  GET    /virtual-keys                list
  POST   /virtual-keys                issue {name, credential_ids, team_id?,
                                      project_id?, principal_id?,
                                      allowed_models?, strategy?, expires_at?,
                                      rate_limits?, budget?, object_scope?,
                                      tags?, allow_caller_tags?,
                                      storage_buckets?};
                                      the key is in this response only
  GET    /virtual-keys/{id}           read
  PATCH  /virtual-keys/{id}           {name?, credential_ids?, allowed_models?,
                                      strategy?, expires_at?, rate_limits?,
                                      budget?, object_scope?, tags?,
                                      allow_caller_tags?, storage_buckets?}
                                      (the binding is
                                      fixed: issue a new key to change it)
  POST   /virtual-keys/{id}/revoke    revoke (gateways stop accepting it
                                      within their 30 s cache)
  DELETE /virtual-keys/{id}           delete; the key's object records are
                                      kept (fail closed: no other key-scoped
                                      key reaches or claims them), or moved
                                      with ?reassign_objects_to=<key id>
                                      [&match=credential|provider]
  GET    /virtual-keys/{id}/objects   the provider objects the key owns
                                      (newest first, ?limit= up to 500);
                                      also for a deleted key with records
  POST   /virtual-keys/{id}/objects   assign an object to the key
                                      {object_id, object_type, provider?,
                                      reassign?}: for objects created outside
                                      the gateway or before ownership was
                                      recorded; 409 when another key owns it
                                      and reassign is not true
  POST   /virtual-keys/{id}/objects/reassign
                                      {to_virtual_key_id, match?}: move every
                                      object of key {id} (which may be
                                      deleted) to another active key of the
                                      tenant whose pool reaches them; all or
                                      nothing (409 naming how many it cannot
                                      reach)
  GET|PUT /virtual-keys/object-retention
                                      {retention_days: 0 | 1-36500 | null}:
                                      days the retention purge keeps object
                                      records (0: forever; null: the
                                      deployment default, itself forever
                                      unless the operator set one)

Every change, and every refused change, writes an ``audit_events`` row
(virtual_key.create | update | revoke | delete | object_assign |
objects_reassign | object_retention_set) with ids, counts and field names,
never the key.

Gateway, under /api/v1 (tenant ingest key holding ``virtual-keys:resolve``):

  POST   /virtual-keys/resolve        {key} -> {active, ...}: the key's
                                      binding and its pool's credentials,
                                      decrypted (Cache-Control: no-store)
  POST   /virtual-keys/objects        {virtual_key_id, objects: [{object_id,
                                      object_type, provider?, credential_id?}]}
                                      -> {owners: {object_id: key id}}: records
                                      the key as owner of objects that have
                                      none (first writer wins)
  POST   /virtual-keys/objects/lookup {object_ids: [...]} -> {owners: {...}}
                                      (unknown ids left out)

At most 500 objects per call. Ids only, never object content.

A 422 never echoes the submitted key.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Literal
from uuid import UUID

from db.models import Tenant
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from collector import audit_trail, payload_logging, retention, tenant_keys
from collector import virtual_keys as vk
from collector.admin_auth import AdminPrincipal, created_by, require_admin
from collector.audit import record_read
from collector.auth import resolve_tenant
from collector.provider_credentials_api import _SAFE_LOC, _RedactedValidationRoute
from collector.sanitize import BoundedJsonRoute

SCOPE = "admin:virtual-keys"
_ADMIN = Depends(require_admin(SCOPE))

router = APIRouter(prefix="/api/v1/admin", tags=["Admin"], route_class=BoundedJsonRoute)


class _ResolveRoute(_RedactedValidationRoute):
    safe_loc = _SAFE_LOC


gateway_router = APIRouter(prefix="/api/v1", tags=["Virtual keys"], route_class=_ResolveRoute)

class VirtualKeyRateLimitsBody(BaseModel):
    """The key's own limits (at least one), enforced by the gateway."""

    model_config = ConfigDict(extra="forbid")

    rpm: int | None = Field(default=None, ge=1, le=vk.MAX_LIMIT, strict=True)
    tpm: int | None = Field(default=None, ge=1, le=vk.MAX_LIMIT, strict=True)
    tpd: int | None = Field(default=None, ge=1, le=vk.MAX_LIMIT, strict=True)
    concurrency: int | None = Field(default=None, ge=1, le=vk.MAX_LIMIT, strict=True)


class VirtualKeyBudgetBody(BaseModel):
    """The key's own budget: a budget.v1 entry without id, scope, subject."""

    model_config = ConfigDict(extra="forbid")

    window: str = Field(max_length=16)
    limit_usd: float | None = Field(default=None, ge=0, le=vk.MAX_BUDGET_USD, allow_inf_nan=False)
    limit_tokens: int | None = Field(default=None, ge=0, le=vk.MAX_LIMIT, strict=True)
    mode: str = Field(max_length=16)
    warn_at: float | None = Field(default=None, gt=0, le=1, allow_inf_nan=False)


def _limits(body: BaseModel | None) -> dict | None:
    return None if body is None else body.model_dump(exclude_none=True)


class CreateVirtualKeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=200)
    credential_ids: list[UUID] = Field(max_length=vk.MAX_POOL_SIZE * 5)
    team_id: UUID | None = None
    project_id: UUID | None = None
    principal_id: UUID | None = None
    allowed_models: list[str] | None = Field(default=None, max_length=vk.MAX_ALLOWED_MODELS * 5)
    strategy: str = vk.ROUND_ROBIN
    expires_at: datetime | None = None
    rate_limits: VirtualKeyRateLimitsBody | None = None
    budget: VirtualKeyBudgetBody | None = None
    object_scope: str = vk.OBJECT_SCOPE_KEY
    # Cost tags pinned on the key (#347); validated by vk.validate_tags.
    tags: dict[str, str] | None = Field(default=None, max_length=vk.ca.MAX_TAGS * 5)
    allow_caller_tags: bool = Field(default=True, strict=True)
    # {"bedrock": bucket, "vertex-ai": bucket}; vk.validate_storage_buckets.
    storage_buckets: dict[str, str] | None = Field(default=None, max_length=5)


class UpdateVirtualKeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=200)
    credential_ids: list[UUID] | None = Field(default=None, max_length=vk.MAX_POOL_SIZE * 5)
    allowed_models: list[str] | None = Field(default=None, max_length=vk.MAX_ALLOWED_MODELS * 5)
    strategy: str | None = None
    expires_at: datetime | None = None
    rate_limits: VirtualKeyRateLimitsBody | None = None
    budget: VirtualKeyBudgetBody | None = None
    object_scope: str | None = None
    tags: dict[str, str] | None = Field(default=None, max_length=vk.ca.MAX_TAGS * 5)
    allow_caller_tags: bool | None = Field(default=None, strict=True)
    storage_buckets: dict[str, str] | None = Field(default=None, max_length=5)


class ResolveVirtualKeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    key: str = Field(max_length=512)

    def __repr__(self) -> str:  # never print the key
        return "ResolveVirtualKeyBody(key=***)"

    __str__ = __repr__


class ObjectRefBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    object_id: str = Field(max_length=512)
    object_type: str = Field(max_length=64)
    provider: str | None = Field(default=None, max_length=64)
    credential_id: UUID | None = None


class RecordObjectsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    virtual_key_id: UUID
    objects: list[ObjectRefBody] = Field(max_length=vk.MAX_OBJECTS_PER_CALL)


class LookupObjectsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    object_ids: list[str] = Field(max_length=vk.MAX_OBJECTS_PER_CALL)


class AssignObjectBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    object_id: str = Field(max_length=512)
    object_type: str = Field(max_length=64)
    provider: str | None = Field(default=None, max_length=64)
    reassign: bool = False


class ReassignObjectsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to_virtual_key_id: UUID
    match: str = Field(default=vk.MATCH_CREDENTIAL, max_length=16)


class ObjectRetentionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 0: keep forever; None: the deployment default.
    retention_days: int | None = Field(
        default=None, ge=0, le=retention.MAX_RETENTION_DAYS, strict=True
    )


def _problem(status: int, title: str, detail: str) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"type": "about:blank", "title": title, "status": status, "detail": detail},
    )


def _bad(exc: ValueError) -> HTTPException:
    return _problem(400, "Bad Request", str(exc))


def _not_found() -> HTTPException:
    return _problem(404, "Not Found", "No virtual key with this id")


async def _one(db, tenant_id: UUID, key_id: UUID, *, for_update: bool = False):
    row = await vk.find(db, tenant_id, key_id, for_update=for_update)
    if row is None:
        raise _not_found()
    return row


async def _view(db, tenant_id: UUID, row) -> dict:
    return vk.serialize(row, await vk.pool(db, tenant_id, row.id))


def _is_deadlock(exc: DBAPIError) -> bool:
    orig = getattr(exc, "orig", None)
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return code == "40P01" or "deadlock detected" in str(exc)


async def _audited(
    request: Request,
    principal: AdminPrincipal,
    action: str,
    target_id: UUID | None,
    details: dict,
    work,
):
    """Run ``work()`` -> (status, body, target id); audit and commit, or on
    an HTTPException roll back and audit the refusal."""
    db = request.state.db
    tenant_id = principal.tenant_id
    actor = audit_trail.tenant_key_actor(request)
    try:
        try:
            status, body, target_id = await work()
            await audit_trail.record(
                db,
                tenant_id=tenant_id,
                action=action,
                actor=actor,
                target_type=vk.TARGET_TYPE,
                target_id=target_id,
                status_code=status,
                details=details,
            )
            await db.commit()
        except DBAPIError as exc:
            # Key rows are locked in a fixed order, so a deadlock should not
            # happen; if one does (in the work or the audit write), answer
            # and audit a retryable conflict instead of a 500.
            if not _is_deadlock(exc):
                raise
            raise _problem(409, "Conflict", "Concurrent change; try again") from exc
    except HTTPException as exc:
        await db.rollback()
        await audit_trail.record_committed(
            db,
            tenant_id=tenant_id,
            action=action,
            actor=actor,
            outcome=audit_trail.FAILURE,
            target_type=vk.TARGET_TYPE,
            target_id=target_id,
            status_code=exc.status_code,
            details=details,
        )
        await record_read(request, tenant_id=tenant_id, status_code=exc.status_code)
        raise
    await record_read(request, tenant_id=tenant_id, status_code=status)
    return status, body


_BASE = "/virtual-keys"
_ONE = _BASE + "/{key_id}"


@router.get(_BASE, summary="List virtual keys")
async def list_virtual_keys(request: Request, principal: AdminPrincipal = _ADMIN):
    db = request.state.db
    rows = await vk.list_keys(db, principal.tenant_id)
    by_key = await vk.pools(db, principal.tenant_id, [r.id for r in rows])
    out = {"data": [vk.serialize(r, by_key[r.id]) for r in rows]}
    await record_read(request, tenant_id=principal.tenant_id, status_code=200)
    return out


@router.post(_BASE, status_code=201, summary="Issue a virtual key (shown once)")
async def create_virtual_key(
    body: CreateVirtualKeyBody,
    request: Request,
    response: Response,
    principal: AdminPrincipal = _ADMIN,
):
    db = request.state.db
    tenant_id = principal.tenant_id

    async def work():
        try:
            name = vk.validate_name(body.name)
            strategy = vk.validate_strategy(body.strategy)
            allowed = vk.validate_allowed_models(body.allowed_models)
            expires_at = vk.validate_expires_at(body.expires_at)
            rate_limits = vk.validate_rate_limits(_limits(body.rate_limits))
            budget = vk.validate_budget(_limits(body.budget))
            object_scope = vk.validate_object_scope(body.object_scope)
            tags = vk.validate_tags(body.tags)
            storage_buckets = vk.validate_storage_buckets(body.storage_buckets)
            vk.check_storage_buckets_scope(object_scope, storage_buckets)
            binding = await vk.check_binding(
                db, tenant_id, body.team_id, body.project_id, body.principal_id
            )
            cred_ids = await vk.check_credentials(db, tenant_id, body.credential_ids)
        except ValueError as exc:
            raise _bad(exc) from exc
        if await vk.name_taken(db, tenant_id, name):
            raise _problem(409, "Conflict", "A virtual key with this name exists")
        if await vk.count(db, tenant_id) >= vk.MAX_VIRTUAL_KEYS_PER_TENANT:
            raise _problem(
                409, "Conflict", f"At most {vk.MAX_VIRTUAL_KEYS_PER_TENANT} virtual keys"
            )
        row, plaintext = await vk.create(
            db,
            tenant_id,
            name=name,
            binding=binding,
            credential_ids=cred_ids,
            allowed_models=allowed,
            strategy=strategy,
            expires_at=expires_at,
            created_by=created_by(request, principal),
            rate_limits=rate_limits,
            budget=budget,
            object_scope=object_scope,
            tags=tags,
            allow_caller_tags=body.allow_caller_tags,
            storage_buckets=storage_buckets,
        )
        await db.flush()
        out = await _view(db, tenant_id, row)
        out["key"] = plaintext
        out["warning"] = vk.KEY_WARNING
        # The audit row records the tags as stored (a refusal keeps the
        # raw input, to show what was tried).
        details["tags"] = tags
        return 201, out, row.id

    details = {
        "team_id": str(body.team_id) if body.team_id else None,
        "project_id": str(body.project_id) if body.project_id else None,
        "principal_id": str(body.principal_id) if body.principal_id else None,
        "credential_ids": sorted({str(i) for i in body.credential_ids}),
        "rate_limits": _limits(body.rate_limits),
        "budget": _limits(body.budget),
        "object_scope": body.object_scope,
        "tags": body.tags,
        "allow_caller_tags": body.allow_caller_tags,
        "storage_buckets": body.storage_buckets,
    }
    status, out = await _audited(request, principal, "virtual_key.create", None, details, work)
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return out


_RETENTION = _BASE + "/object-retention"


def _retention_view(tenant_settings: dict) -> dict:
    raw = (tenant_settings or {}).get(retention.OBJECT_RETENTION_SETTING_KEY)
    return {
        "retention_days": retention.valid_object_retention_days(raw),
        "effective_retention_days": retention.object_retention_days_for(tenant_settings),
    }


async def _tenant(db, tenant_id: UUID) -> Tenant:
    row = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    if row is None:
        raise _problem(404, "Not Found", "No such tenant")
    return row


# Registered before /virtual-keys/{key_id}, which would otherwise match.
@router.get(_RETENTION, summary="How long virtual key object records are kept")
async def get_object_retention(request: Request, principal: AdminPrincipal = _ADMIN):
    """``retention_days`` is the tenant's own setting (null: none);
    ``effective_retention_days`` what the purge applies (null: forever)."""
    db = request.state.db
    try:
        # Read before record_read commits (which expires the row).
        view = _retention_view(dict((await _tenant(db, principal.tenant_id)).settings or {}))
    except HTTPException as exc:
        await record_read(request, tenant_id=principal.tenant_id, status_code=exc.status_code)
        raise
    await record_read(request, tenant_id=principal.tenant_id, status_code=200)
    return view


@router.put(_RETENTION, summary="Set how long virtual key object records are kept")
async def put_object_retention(
    body: ObjectRetentionBody, request: Request, principal: AdminPrincipal = _ADMIN
):
    """Records older than this are deleted by the retention purge
    (``python -m collector.retention purge``, the Helm retentionPurge
    CronJob). A purged record makes its object one of unknown owner: its
    owner gets 404 too, only ``pool``-scoped keys reach it."""
    db = request.state.db
    tenant_id = principal.tenant_id
    details: dict = {"retention_days": body.retention_days}

    async def work():
        # Row lock and fresh read (as PUT /legal-hold and /payload-logging
        # do): the whole settings document is written back, so an unlocked
        # read could undo a concurrent legal hold or payload logging change.
        tenant = await payload_logging._tenant_for_update(db, tenant_id)
        new_settings = dict(tenant.settings or {})
        if body.retention_days is None:
            new_settings.pop(retention.OBJECT_RETENTION_SETTING_KEY, None)
        else:
            new_settings[retention.OBJECT_RETENTION_SETTING_KEY] = body.retention_days
        tenant.settings = new_settings  # reassign so the JSONB change is flushed
        await db.flush()
        view = _retention_view(new_settings)
        details["effective_retention_days"] = view["effective_retention_days"]
        return 200, view, None

    _, out = await _audited(
        request, principal, "virtual_key.object_retention_set", None, details, work
    )
    return out


@router.get(_ONE, summary="Get a virtual key")
async def get_virtual_key(key_id: UUID, request: Request, principal: AdminPrincipal = _ADMIN):
    db = request.state.db
    try:
        row = await _one(db, principal.tenant_id, key_id)
    except HTTPException as exc:
        await record_read(request, tenant_id=principal.tenant_id, status_code=exc.status_code)
        raise
    out = await _view(db, principal.tenant_id, row)
    await record_read(request, tenant_id=principal.tenant_id, status_code=200)
    return out


@router.patch(
    _ONE,
    summary=(
        "Change a virtual key's name, pool, models, strategy, expiry, limits, budget, "
        "tags or storage buckets"
    ),
)
async def update_virtual_key(
    key_id: UUID,
    body: UpdateVirtualKeyBody,
    request: Request,
    principal: AdminPrincipal = _ADMIN,
):
    db = request.state.db
    tenant_id = principal.tenant_id
    fields = body.model_fields_set

    async def work():
        # Locked: a pool change must not race a bulk object move
        # (vk.reassign_objects takes the same lock on its target).
        row = await _one(db, tenant_id, key_id, for_update=True)
        try:
            if "name" in fields:
                if body.name is None:
                    raise ValueError("name cannot be null")
                name = vk.validate_name(body.name)
                if await vk.name_taken(db, tenant_id, name, exclude=row.id):
                    raise _problem(409, "Conflict", "A virtual key with this name exists")
                row.name = name
            if "strategy" in fields:
                if body.strategy is None:
                    raise ValueError("strategy cannot be null")
                row.strategy = vk.validate_strategy(body.strategy)
            if "allowed_models" in fields:
                row.allowed_models = vk.validate_allowed_models(body.allowed_models)
            if "expires_at" in fields:
                row.expires_at = vk.validate_expires_at(body.expires_at)
            if "rate_limits" in fields:
                row.rate_limits = vk.validate_rate_limits(_limits(body.rate_limits))
            if "budget" in fields:
                row.budget = vk.validate_budget(_limits(body.budget))
            if "object_scope" in fields:
                if body.object_scope is None:
                    raise ValueError("object_scope cannot be null")
                row.object_scope = vk.validate_object_scope(body.object_scope)
            if "tags" in fields:
                row.tags = vk.validate_tags(body.tags)
            if "allow_caller_tags" in fields:
                if body.allow_caller_tags is None:
                    raise ValueError("allow_caller_tags cannot be null")
                row.allow_caller_tags = body.allow_caller_tags
            if "storage_buckets" in fields:
                row.storage_buckets = vk.validate_storage_buckets(body.storage_buckets)
            vk.check_storage_buckets_scope(row.object_scope, row.storage_buckets)
            if "credential_ids" in fields:
                if body.credential_ids is None:
                    raise ValueError("credential_ids cannot be null")
                cred_ids = await vk.check_credentials(db, tenant_id, body.credential_ids)
                await vk.set_pool(db, tenant_id, row.id, cred_ids)
        except ValueError as exc:
            raise _bad(exc) from exc
        row.updated_at = vk._utcnow()
        await db.flush()
        if "tags" in fields:
            # As stored; a refusal keeps the raw input.
            details["tags"] = row.tags
        return 200, await _view(db, tenant_id, row), row.id

    details: dict = {"fields": sorted(fields)}
    # The new limits are not secret: record them, so the trail shows who
    # raised a key's budget or limits and to what.
    if "rate_limits" in fields:
        details["rate_limits"] = _limits(body.rate_limits)
    if "budget" in fields:
        details["budget"] = _limits(body.budget)
    # Widening a key to its pool's objects is a privilege change: record it.
    if "object_scope" in fields:
        details["object_scope"] = body.object_scope
    # Tags move spend between budgets and showback rows: record them too.
    if "tags" in fields:
        details["tags"] = body.tags
    if "allow_caller_tags" in fields:
        details["allow_caller_tags"] = body.allow_caller_tags
    # Where a key's uploads and batches may write: record the new buckets.
    if "storage_buckets" in fields:
        details["storage_buckets"] = body.storage_buckets
    _, out = await _audited(request, principal, "virtual_key.update", key_id, details, work)
    return out


@router.post(_ONE + "/revoke", summary="Revoke a virtual key")
async def revoke_virtual_key(key_id: UUID, request: Request, principal: AdminPrincipal = _ADMIN):
    db = request.state.db
    tenant_id = principal.tenant_id

    async def work():
        row = await _one(db, tenant_id, key_id)
        if row.revoked_at is None:
            row.revoked_at = vk._utcnow()
            row.updated_at = row.revoked_at
        await db.flush()
        return 200, await _view(db, tenant_id, row), row.id

    _, out = await _audited(request, principal, "virtual_key.revoke", key_id, {}, work)
    return out


async def _reassign(db, tenant_id: UUID, from_id: UUID, to_id: UUID, match: str) -> int:
    try:
        return await vk.reassign_objects(db, tenant_id, from_id, to_id, match=match)
    except LookupError as exc:
        raise _problem(404, "Not Found", "No virtual key with the target id") from exc
    except vk.ReassignRefused as exc:
        raise _problem(409, "Conflict", str(exc)) from exc
    except ValueError as exc:
        raise _bad(exc) from exc


@router.delete(_ONE, status_code=204, summary="Delete a virtual key")
async def delete_virtual_key(
    key_id: UUID,
    request: Request,
    reassign_objects_to: UUID | None = None,
    match: Literal["credential", "provider"] = vk.MATCH_CREDENTIAL,
    principal: AdminPrincipal = _ADMIN,
):
    """By default the key's object records are kept: its objects stay
    unreachable to every other ``key``-scoped key and cannot be claimed
    until an admin moves them (POST .../objects/reassign, which works on a
    deleted key). With ``reassign_objects_to`` they move to that key first,
    in the same transaction (all or nothing)."""
    db = request.state.db
    tenant_id = principal.tenant_id
    details: dict = {}
    if reassign_objects_to is not None:
        details["reassign_objects_to"] = str(reassign_objects_to)
        details["match"] = match

    async def work():
        if reassign_objects_to is not None:
            # Both rows, in the order vk.reassign_objects locks them, so a
            # crosswise delete-and-reassign cannot deadlock.
            for kid in sorted({key_id, reassign_objects_to}):
                await vk.find(db, tenant_id, kid, for_update=True)
        row = await _one(db, tenant_id, key_id, for_update=True)
        if reassign_objects_to is not None:
            details["objects_reassigned"] = await _reassign(
                db, tenant_id, key_id, reassign_objects_to, match
            )
        details["objects_kept"] = await vk.count_objects(db, tenant_id, key_id)
        await db.delete(row)
        await db.flush()
        return 204, None, key_id

    await _audited(request, principal, "virtual_key.delete", key_id, details, work)
    return Response(status_code=204)


@router.get(_ONE + "/objects", summary="List the provider objects a virtual key owns")
async def list_virtual_key_objects(
    key_id: UUID, request: Request, limit: int = 100, principal: AdminPrincipal = _ADMIN
):
    db = request.state.db
    try:
        # A deleted key's records are kept (083): list them too.
        if await vk.find(db, principal.tenant_id, key_id) is None and not await vk.has_objects(
            db, principal.tenant_id, key_id
        ):
            raise _not_found()
        if not 1 <= limit <= vk.MAX_OBJECTS_PER_CALL:
            raise _problem(400, "Bad Request", f"limit must be 1-{vk.MAX_OBJECTS_PER_CALL}")
    except HTTPException as exc:
        await record_read(request, tenant_id=principal.tenant_id, status_code=exc.status_code)
        raise
    rows = await vk.list_objects(db, principal.tenant_id, key_id, limit)
    out = {"data": [vk.serialize_object(r) for r in rows]}
    await record_read(request, tenant_id=principal.tenant_id, status_code=200)
    return out


@router.post(_ONE + "/objects", summary="Assign a provider object to a virtual key")
async def assign_virtual_key_object(
    key_id: UUID,
    body: AssignObjectBody,
    request: Request,
    response: Response,
    principal: AdminPrincipal = _ADMIN,
):
    db = request.state.db
    tenant_id = principal.tenant_id
    details: dict = {
        "object_id": body.object_id,
        "object_type": body.object_type,
        "reassign": body.reassign,
    }

    async def work():
        await _one(db, tenant_id, key_id)
        try:
            ref = vk.validate_object_ref(body.object_id, body.object_type, body.provider)
        except ValueError as exc:
            raise _bad(exc) from exc
        try:
            row, previous = await vk.assign_object(
                db, tenant_id, key_id, ref, reassign=body.reassign
            )
        except LookupError as exc:
            raise _problem(
                409,
                "Conflict",
                "Another virtual key owns this object; set reassign to move it",
            ) from exc
        details["previous_virtual_key_id"] = previous
        return (201 if previous is None else 200), vk.serialize_object(row), key_id

    status, out = await _audited(
        request, principal, "virtual_key.object_assign", key_id, details, work
    )
    response.status_code = status
    return out


@router.post(
    _ONE + "/objects/reassign",
    summary="Move every provider object of a virtual key to another key",
)
async def reassign_virtual_key_objects(
    key_id: UUID,
    body: ReassignObjectsBody,
    request: Request,
    principal: AdminPrincipal = _ADMIN,
):
    """For a rotation (issue the new key, move the objects, revoke the old
    one) or a deleted key. The source may be a deleted key of this tenant;
    the target must be an active key of this tenant whose pool holds the
    credentials that made the objects (``match: credential``, default) or
    at least credentials of their providers (``match: provider``)."""
    db = request.state.db
    tenant_id = principal.tenant_id
    details: dict = {"to_virtual_key_id": str(body.to_virtual_key_id), "match": body.match}

    async def work():
        if await vk.find(db, tenant_id, key_id) is None and not await vk.has_objects(
            db, tenant_id, key_id
        ):
            raise _not_found()
        moved = await _reassign(db, tenant_id, key_id, body.to_virtual_key_id, body.match)
        details["objects_reassigned"] = moved
        return (
            200,
            {
                "from_virtual_key_id": str(key_id),
                "to_virtual_key_id": str(body.to_virtual_key_id),
                "reassigned": moved,
            },
            key_id,
        )

    _, out = await _audited(
        request, principal, "virtual_key.objects_reassign", key_id, details, work
    )
    return out


def _owners_response(owners: dict[str, str]) -> Response:
    return Response(
        content=json.dumps({"owners": owners}, separators=(",", ":")),
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


@gateway_router.post(
    "/virtual-keys/objects", summary="Record the virtual key that created provider objects"
)
async def record_virtual_key_objects(body: RecordObjectsBody, request: Request) -> Response:
    """Called by the gateway after a create succeeds. An object that already
    has an owner keeps it; the answer gives every object's owner after the
    write, so the gateway can tell. 404 when the key is not in the tenant."""
    tenant_id = await resolve_tenant(request, tenant_keys.VIRTUAL_KEYS_RESOLVE)
    db = request.state.db
    try:
        refs = [
            vk.validate_object_ref(o.object_id, o.object_type, o.provider, o.credential_id)
            for o in body.objects
        ]
    except ValueError as exc:
        raise _bad(exc) from exc
    owners = await vk.record_objects(db, tenant_id, body.virtual_key_id, refs)
    if owners is None:
        raise _not_found()
    await db.commit()
    return _owners_response(owners)


@gateway_router.post(
    "/virtual-keys/objects/lookup", summary="The virtual keys that own provider objects"
)
async def lookup_virtual_key_objects(body: LookupObjectsBody, request: Request) -> Response:
    tenant_id = await resolve_tenant(request, tenant_keys.VIRTUAL_KEYS_RESOLVE)
    try:
        ids = [vk.validate_object_id(i) for i in body.object_ids]
    except ValueError as exc:
        raise _bad(exc) from exc
    return _owners_response(await vk.owners(request.state.db, tenant_id, ids))


@gateway_router.post(
    "/virtual-keys/resolve", summary="Resolve a virtual key (gateway; returns provider keys)"
)
async def resolve_virtual_key(body: ResolveVirtualKeyBody, request: Request) -> Response:
    """The key's binding and its pool's active credentials, decrypted, for
    the gateway to use in memory. Needs an ingest key holding
    ``virtual-keys:resolve``. An unknown, revoked or expired key, or one
    bound to a disabled principal, is ``{"active": false, "reason": ...}``
    (200). Never cached by intermediaries (no-store)."""
    tenant_id = await resolve_tenant(request, tenant_keys.VIRTUAL_KEYS_RESOLVE)
    db = request.state.db
    actor = audit_trail.tenant_key_actor(request)
    result = await vk.resolve(db, tenant_id, body.key, actor=actor)
    await db.commit()
    return Response(
        content=json.dumps(result, separators=(",", ":")),
        media_type="application/json",
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )
