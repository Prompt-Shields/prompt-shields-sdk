"""Operator endpoints: tenants, data retention and tenant erasure (#85).

Mounted at /api/v1/operator. These act across tenants, so they are not
behind a tenant API key: they take a named operator token (``ps-ot-...``,
with the route's scope) or ``PS_ADMIN_TOKEN`` as break-glass, every use of
which is audited (collector.operator_auth, #341). With ``PS_ADMIN_TOKEN``
unset and no operator token presented every route answers 404, as if absent.

Each route below names its scope; GET routes also take ``operator:read``.

Tenants:

  POST   /tenants                     create (optionally with a first ingest
                                      key, returned once: ingest:write unless
                                      api_key_scopes says otherwise); 409 on
                                      a name in use                 operator:tenants
  GET    /tenants                     list (?status=active|disabled) operator:tenants
  GET    /tenants/{id}                read                          operator:tenants
  PATCH  /tenants/{id}                name, domain, settings (merged; null
                                      removes a key), disabled;     operator:tenants
                                      per-tenant ingest limits live in
                                      settings.ingest_rate_limits
                                      (collector/tenant_limits.py)
  DELETE /tenants/{id}?confirm={id}   erase the tenant and all its data
                                      (below; unchanged)            operator:erase
  POST   /tenants/{id}/admin-tokens   bootstrap a scoped admin token operator:tenants
                                      (expires no later than a named
                                      caller; capped, #364)
  GET|PUT /tenants/{id}/retention     retention override (below)   operator:retention
  POST   /retention/purge             usage-event purge             operator:retention
  GET    /audit/verify                check the hash chains         operator:audit

Operator tokens (operator:tokens). A named token can only grant, rotate or
revoke a token whose scopes it holds (403 otherwise), and a token it issues
or rotates expires no later than itself: an omitted or later expiry is
capped to the caller's, as for tenant admin tokens (#364). PS_ADMIN_TOKEN
is not bounded.

  GET    /token-scopes                the operator scopes
  POST   /tokens                      issue (token returned once); 409 on a
                                      name ever used
  GET    /tokens, /tokens/{id}        list, read (metadata)
  POST   /tokens/{id}/rotate          new secret, same id; the old one stops
  DELETE /tokens/{id}                 revoke (row kept; repeat is 204)

Disabling a tenant keeps its data and stops its ingest keys, admin tokens
and Partner API credentials (403) until it is enabled again.

Audit trail (collector.audit_trail): purges, retention changes and
erasures are recorded in the tenant's chain by collector.retention;
reading a tenant's retention is recorded here; a wrong or missing operator
token is an ``auth.failure`` on the system chain (rate-limited). Every row
names the caller: ``operator_token`` with the token's name, or
``operator`` for PS_ADMIN_TOKEN (whose every use is also an
``operator.break_glass`` row on the system chain). Operator token issue,
rotate and revoke are ``operator_token.issue|rotate|revoke`` on the system
chain; a refused (403) attempt is the same action with outcome ``failure``,
and a capped expiry sets ``details.expiry_capped``.
``GET /audit/verify`` checks the hash chains.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from db.models import OperatorToken, Tenant
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select

from collector import (
    audit_trail,
    auth_cache,
    budget_basis,
    cost_attribution,
    payload_storage,
    retention,
    rls,
    spend_anomalies,
    tenant_keys,
    tenant_limits,
    user_identity,
    virtual_key_tag_restamp,
)
from collector.admin_auth import (
    ADMIN_SCOPES,
    TOKEN_WARNING,
    add_audit,
    issue_token,
    serialize_token,
    unknown_scopes,
)
from collector.config import settings
from collector.operator_auth import (
    OPERATOR_SCOPES,
    NameTaken,
    OperatorPrincipal,
    current_actor,
    current_label,
    require_operator_scope,
    rotate_token,
)
from collector.operator_auth import TOKEN_WARNING as OPERATOR_TOKEN_WARNING
from collector.operator_auth import issue_token as issue_operator_token
from collector.operator_auth import serialize_token as serialize_operator_token
from collector.operator_auth import unknown_scopes as unknown_operator_scopes
from collector.sanitize import BoundedJsonRoute, StorableJson, StorableStr

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/operator", tags=["Operator"], route_class=BoundedJsonRoute
)


def _problem(status: int, title: str, detail: str) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={
            "type": "about:blank",
            "title": title,
            "status": status,
            "detail": detail,
        },
    )


def _break_glass_token() -> str:
    return settings.admin_token


def operator_scope(scope: str):
    """Dependency for an operator route needing ``scope`` (collector.operator_auth:
    a named operator token with the scope, or PS_ADMIN_TOKEN as break-glass).
    Returns the actor name used in the audit log.

    Operator routes act across tenants, so the request's session bypasses
    row-level security (logged on ``collector.rls``).
    """
    # Built here, not in the signature: annotations are strings (PEP 563)
    # resolved against module globals, so a local name cannot appear there.
    check = Depends(require_operator_scope(scope, _break_glass_token))

    async def _dep(request: Request, principal: OperatorPrincipal = check) -> str:
        actor = principal.label
        await rls.bypass(
            request.state.db,
            f"operator:{request.method} {request.url.path}",
            actor=actor,
        )
        return actor

    _dep.operator_scope = scope
    return _dep


_TENANTS = Depends(operator_scope("operator:tenants"))
_RETENTION = Depends(operator_scope("operator:retention"))
_ERASE = Depends(operator_scope("operator:erase"))
_AUDIT = Depends(operator_scope("operator:audit"))
_TOKENS = Depends(operator_scope("operator:tokens"))


class PurgeBody(BaseModel):
    tenant_id: UUID | None = None
    dry_run: bool = False


@router.post("/retention/purge", summary="Delete usage events past retention")
async def purge(
    body: PurgeBody, request: Request, actor: str = _RETENTION
):
    db = request.state.db
    try:
        if body.tenant_id is not None:
            result = await retention.purge_tenant_events(
                db, body.tenant_id, dry_run=body.dry_run, actor=actor
            )
            if result is None:
                raise _problem(404, "Not Found", "Tenant not found")
            results = [result]
        else:
            results = await retention.purge_expired_events(
                db, dry_run=body.dry_run, actor=actor
            )
    except _STORAGE_ERRORS as exc:
        raise _storage_problem("purge", exc) from None
    return {"data": [asdict(r) for r in results]}


_STORAGE_ERRORS = (
    payload_storage.PayloadStorageError,
    payload_storage.PayloadStorageNotConfigured,
)


def _storage_problem(what: str, exc: Exception) -> HTTPException:
    logger.error("retention %s stopped: payload objects not deleted: %s", what, exc)
    return _problem(
        503,
        "Service Unavailable",
        "Logged payload objects in object storage could not be deleted; "
        f"the {what} stopped there. Run it again",
    )


class RetentionBody(BaseModel):
    # None clears the override, falling back to PS_RETENTION_DAYS_DEFAULT.
    retention_days: int | None = Field(
        None, ge=retention.MIN_RETENTION_DAYS, le=retention.MAX_RETENTION_DAYS
    )


@router.get("/tenants/{tenant_id}/retention", summary="Show a tenant's retention")
async def get_retention(
    tenant_id: UUID, request: Request, actor: str = _RETENTION
):
    row = (
        await request.state.db.execute(
            select(Tenant.settings).where(Tenant.id == tenant_id)
        )
    ).one_or_none()
    if row is None:
        raise _problem(404, "Not Found", "Tenant not found")
    tenant_settings = row[0] or {}
    await audit_trail.record_committed(
        request.state.db,
        tenant_id=tenant_id,
        action="tenant.retention.read",
        actor=current_actor(request),
        target_type="tenant",
        target_id=tenant_id,
        status_code=200,
    )
    return {
        "tenant_id": str(tenant_id),
        "retention_days": retention.retention_days_for(tenant_settings),
        "cutoff": retention.retention_cutoff(tenant_settings).isoformat(),
    }


@router.put("/tenants/{tenant_id}/retention", summary="Set a tenant's retention")
async def put_retention(
    tenant_id: UUID,
    body: RetentionBody,
    request: Request,
    actor: str = _RETENTION,
):
    days = await retention.set_tenant_retention(
        request.state.db, tenant_id, body.retention_days, actor=actor
    )
    if days is None:
        raise _problem(404, "Not Found", "Tenant not found")
    return {"tenant_id": str(tenant_id), "retention_days": days}


@router.delete("/tenants/{tenant_id}", summary="Erase a tenant and all its data")
async def erase(
    tenant_id: UUID,
    request: Request,
    confirm: str = Query(..., description="Must repeat the tenant id"),
    actor: str = _ERASE,
):
    if confirm.strip().lower() != str(tenant_id):
        raise _problem(400, "Bad Request", "confirm must equal the tenant id")
    try:
        result = await retention.erase_tenant(request.state.db, tenant_id, actor=actor)
    except _STORAGE_ERRORS as exc:
        raise _storage_problem("erasure", exc) from None
    auth_cache.get_key_cache().invalidate_tenant(tenant_id)
    return asdict(result)


# ──────────────────────────────────────────────────────────────────────
# Tenants
# ──────────────────────────────────────────────────────────────────────

# Settings keys the tenants API never stores: a plaintext ingest key lived
# under "api_key" before migration 004. "user_id_salt" is refused so no one
# believes they set the #334 salt: it lives in tenant_secrets, which no API
# reads or writes.
# Payload logging and legal hold (#352) are set through the tenant admin API
# only, where full logging needs an owner and every change is audited.
_FORBIDDEN_SETTINGS = (
    frozenset({"api_key", "payload_logging", "legal_hold"})
    | user_identity.PROTECTED_SETTINGS
)


def _tenant_dict(t: Tenant) -> dict:
    tid = str(t.id)
    return {
        "id": tid,
        "name": t.name,
        "domain": t.domain,
        "settings": dict(t.settings or {}),
        "status": "disabled" if t.disabled_at else "active",
        "disabled_at": t.disabled_at.isoformat() if t.disabled_at else None,
        "created_at": t.created_at.isoformat() if t.created_at else None,
        # Related operator routes; erasure is the existing DELETE.
        "links": {
            "retention": f"/api/v1/operator/tenants/{tid}/retention",
            "erase": f"/api/v1/operator/tenants/{tid}?confirm={tid}",
        },
    }


def _check_settings(values: dict) -> None:
    bad = sorted(_FORBIDDEN_SETTINGS & set(values))
    if bad:
        raise _problem(400, "Bad Request", f"settings may not contain {bad}")
    if retention.RETENTION_SETTING_KEY in values:
        days = values[retention.RETENTION_SETTING_KEY]
        if days is not None and (
            not isinstance(days, int)
            or isinstance(days, bool)
            or not retention.MIN_RETENTION_DAYS <= days <= retention.MAX_RETENTION_DAYS
        ):
            raise _problem(
                400,
                "Bad Request",
                f"settings.retention_days must be an integer between "
                f"{retention.MIN_RETENTION_DAYS} and {retention.MAX_RETENTION_DAYS}",
            )
    if retention.OBJECT_RETENTION_SETTING_KEY in values:
        days = values[retention.OBJECT_RETENTION_SETTING_KEY]
        if days is not None and retention.valid_object_retention_days(days) is None:
            raise _problem(
                400,
                "Bad Request",
                f"settings.{retention.OBJECT_RETENTION_SETTING_KEY} must be 0 (keep forever) "
                f"or an integer between {retention.MIN_RETENTION_DAYS} and "
                f"{retention.MAX_RETENTION_DAYS}",
            )
    raw_ids = values.get(user_identity.STORE_RAW_KEY)
    if raw_ids is not None and not isinstance(raw_ids, bool):
        raise _problem(
            400, "Bad Request", f"settings.{user_identity.STORE_RAW_KEY} must be a boolean"
        )
    if spend_anomalies.SETTINGS_KEY in values:
        errors = spend_anomalies.settings_errors(values[spend_anomalies.SETTINGS_KEY])
        if errors:
            raise _problem(400, "Bad Request", "; ".join(errors))
    if tenant_limits.SETTINGS_KEY in values:
        errors = tenant_limits.settings_errors(values[tenant_limits.SETTINGS_KEY])
        if errors:
            raise _problem(400, "Bad Request", "; ".join(errors))
    if cost_attribution.SETTINGS_KEY in values:
        errors = cost_attribution.settings_errors(values[cost_attribution.SETTINGS_KEY])
        if errors:
            raise _problem(400, "Bad Request", "; ".join(errors))
    if budget_basis.SETTINGS_KEY in values:
        errors = budget_basis.settings_errors(values[budget_basis.SETTINGS_KEY])
        if errors:
            raise _problem(400, "Bad Request", "; ".join(errors))
    if virtual_key_tag_restamp.SETTINGS_KEY in values:
        errors = virtual_key_tag_restamp.settings_errors(
            values[virtual_key_tag_restamp.SETTINGS_KEY]
        )
        if errors:
            raise _problem(400, "Bad Request", "; ".join(errors))


def _created_by(request: Request) -> str:
    """``created_by`` for a token the operator issues: "operator" for
    PS_ADMIN_TOKEN (as before #341), else ``operator_token:<name>``."""
    label = current_label(request)
    return "operator" if label == audit_trail.OPERATOR.id else label


def _future(expires_at: datetime | None) -> datetime | None:
    if expires_at is None:
        return None
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at <= datetime.now(UTC):
        raise _problem(400, "Bad Request", "expires_at must be in the future")
    return expires_at


async def _name_in_use(db, name: str, exclude: UUID | None = None) -> bool:
    stmt = select(Tenant.id).where(func.lower(Tenant.name) == name.strip().lower())
    if exclude is not None:
        stmt = stmt.where(Tenant.id != exclude)
    return (await db.execute(stmt)).first() is not None


async def _get_tenant(db, tenant_id: UUID, for_update: bool = False) -> Tenant:
    stmt = select(Tenant).where(Tenant.id == tenant_id)
    if for_update:
        # Concurrent settings merges must not overwrite each other's keys.
        # FOR NO KEY UPDATE, like the other settings writers: serializes them
        # without blocking inserts that reference the tenant (webhook
        # deliveries written under the audit chain lock).
        stmt = stmt.with_for_update(key_share=True).execution_options(
            populate_existing=True
        )
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise _problem(404, "Not Found", "Tenant not found")
    return row


class CreateTenantBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StorableStr = Field(..., min_length=1, max_length=200)
    domain: StorableStr | None = Field(default=None, max_length=253)
    settings: StorableJson = Field(default_factory=dict)
    # Issue a first ingest key (returned once) named api_key_name.
    issue_api_key: bool = True
    api_key_name: StorableStr = Field(default="default", min_length=1, max_length=100)
    # tenant_keys.KEY_SCOPES for that key; ingest:write only by default.
    api_key_scopes: list[str] = Field(
        default_factory=lambda: list(tenant_keys.DEFAULT_KEY_SCOPES), min_length=1
    )


class UpdateTenantBody(BaseModel):
    """Fields to change; omitted fields keep their value."""

    model_config = ConfigDict(extra="forbid")

    name: StorableStr | None = Field(default=None, min_length=1, max_length=200)
    domain: StorableStr | None = Field(default=None, max_length=253)
    # Merged into the stored settings; a key set to null is removed.
    settings: StorableJson | None = None
    # true disables the tenant (keys, tokens and partners refused), false
    # enables it again.
    disabled: bool | None = None

    @model_validator(mode="after")
    def _not_empty(self):
        if not self.model_fields_set:
            raise ValueError("give at least one of name, domain, settings, disabled")
        for f in ("name", "settings", "disabled"):
            if f in self.model_fields_set and getattr(self, f) is None:
                raise ValueError(f"{f} cannot be null")
        return self


class BootstrapAdminTokenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StorableStr = Field(..., min_length=1, max_length=100)
    scopes: list[str] = Field(..., min_length=1)
    expires_at: datetime | None = None


@router.post("/tenants", status_code=201, summary="Create a tenant")
async def create_tenant(
    body: CreateTenantBody, request: Request, actor: str = _TENANTS
):
    db = request.state.db
    _check_settings(body.settings)
    bad = tenant_keys.unknown_key_scopes(body.api_key_scopes)
    if bad:
        raise _problem(
            400,
            "Bad Request",
            f"Unknown api_key_scopes: {bad}. Allowed: {list(tenant_keys.KEY_SCOPES)}",
        )
    if await _name_in_use(db, body.name):
        raise _problem(409, "Conflict", "A tenant with this name already exists")
    tenant = Tenant(
        name=body.name.strip(),
        domain=body.domain,
        settings={k: v for k, v in body.settings.items() if v is not None},
        created_at=datetime.now(UTC),
    )
    db.add(tenant)
    await db.flush()
    api_key = None
    if body.issue_api_key:
        row, plaintext = await tenant_keys.issue_key(
            db, tenant.id, body.api_key_name, scopes=body.api_key_scopes
        )
        api_key = {**tenant_keys.serialize_key(row), "key": plaintext}
    await add_audit(
        request,
        db,
        tenant_id=tenant.id,
        status_code=201,
        action="tenant.create",
        principal=None,
        target_type="tenant",
        target_id=tenant.id,
        api_key_id=api_key["id"] if api_key else None,
    )
    out = _tenant_dict(tenant)
    await db.commit()
    return {
        **out,
        "api_key": api_key,
        "warning": tenant_keys.KEY_WARNING if api_key else None,
    }


@router.get("/tenants", summary="List tenants")
async def list_tenants(
    request: Request,
    status: Literal["active", "disabled"] | None = None,
    actor: str = _TENANTS,
):
    stmt = select(Tenant).order_by(Tenant.created_at, Tenant.id)
    if status == "active":
        stmt = stmt.where(Tenant.disabled_at.is_(None))
    elif status == "disabled":
        stmt = stmt.where(Tenant.disabled_at.is_not(None))
    rows = (await request.state.db.execute(stmt)).scalars().all()
    return {"data": [_tenant_dict(t) for t in rows]}


@router.get("/tenants/{tenant_id}", summary="Get a tenant")
async def get_tenant(
    tenant_id: UUID, request: Request, actor: str = _TENANTS
):
    return _tenant_dict(await _get_tenant(request.state.db, tenant_id))


@router.patch(
    "/tenants/{tenant_id}",
    summary="Change a tenant's name, domain or settings, or disable and enable it",
)
async def update_tenant(
    tenant_id: UUID,
    body: UpdateTenantBody,
    request: Request,
    actor: str = _TENANTS,
):
    db = request.state.db
    tenant = await _get_tenant(db, tenant_id, for_update=True)
    changed: list[str] = []
    if body.name is not None and body.name.strip() != tenant.name:
        if await _name_in_use(db, body.name, exclude=tenant.id):
            raise _problem(409, "Conflict", "A tenant with this name already exists")
        tenant.name = body.name.strip()
        changed.append("name")
    if "domain" in body.model_fields_set and body.domain != tenant.domain:
        tenant.domain = body.domain
        changed.append("domain")
    if body.settings is not None:
        _check_settings(body.settings)
        merged = dict(tenant.settings or {})
        for key, value in body.settings.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        if merged != (tenant.settings or {}):
            tenant.settings = merged
            changed.append("settings")
    if body.disabled is not None and body.disabled != (tenant.disabled_at is not None):
        tenant.disabled_at = datetime.now(UTC) if body.disabled else None
        changed.append("disabled")
        if body.disabled:
            auth_cache.get_key_cache().invalidate_tenant(tenant.id)
    if changed:
        await add_audit(
            request,
            db,
            tenant_id=tenant.id,
            status_code=200,
            action="tenant.update",
            principal=None,
            target_type="tenant",
            target_id=tenant.id,
            changed_fields=changed,
            disabled=tenant.disabled_at is not None,
        )
        await db.commit()
        if "settings" in changed:
            # After the commit, so a read in between cannot re-cache the old value.
            tenant_limits.invalidate(tenant_id)
            virtual_key_tag_restamp.invalidate(tenant_id)
        await db.refresh(tenant)
    return _tenant_dict(tenant)


@router.post(
    "/tenants/{tenant_id}/admin-tokens",
    status_code=201,
    summary="Issue a scoped admin token for a tenant (bootstrap)",
)
async def bootstrap_admin_token(
    tenant_id: UUID,
    body: BootstrapAdminTokenBody,
    request: Request,
    actor: str = _TENANTS,
):
    db = request.state.db
    tenant = await _get_tenant(db, tenant_id)
    bad = unknown_scopes(body.scopes)
    if bad:
        raise _problem(
            400, "Bad Request", f"Unknown scopes: {bad}. Allowed: {list(ADMIN_SCOPES)}"
        )
    requested = _future(body.expires_at)
    # No later than a named caller's own expiry (#364), as for operator tokens.
    expires_at = _caller(request).cap_expiry(requested)
    try:
        row, token = await issue_token(
            db,
            tenant.id,
            name=body.name,
            scopes=body.scopes,
            expires_at=expires_at,
            created_by=_created_by(request),
        )
    except tenant_keys.DuplicateName:
        raise _problem(
            409, "Conflict", "An unrevoked admin token with this name already exists"
        ) from None
    out = serialize_token(row)
    await add_audit(
        request,
        db,
        tenant_id=tenant.id,
        status_code=201,
        action="admin_token.create",
        principal=None,
        target_type="admin_token",
        target_id=out["id"],
        name=row.name,
        scopes=out["scopes"],
        **({"expiry_capped": True} if expires_at != requested else {}),
    )
    await db.commit()
    return {**out, "token": token, "warning": TOKEN_WARNING}


@router.get("/audit/verify", summary="Verify the audit trail hash chains")
async def verify_audit(
    request: Request,
    tenant_id: UUID | None = None,
    actor: str = _AUDIT,
):
    """Walks each chain (one tenant's, or every chain including the system
    chain) and reports the first break. ``ok`` is false if any chain is
    broken; ``head_hash`` is worth recording outside the database."""
    results = await audit_trail.verify_all(request.state.db, tenant_id)
    return {
        "ok": all(r.ok for r in results),
        "data": [asdict(r) for r in results],
    }


# ──────────────────────────────────────────────────────────────────────
# Operator tokens (#341)
# ──────────────────────────────────────────────────────────────────────


class CreateOperatorTokenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        ..., min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
    )
    scopes: list[str] = Field(..., min_length=1)
    expires_at: datetime | None = None


async def _audit_token(
    request: Request, action: str, row: OperatorToken, status_code: int, **details
) -> None:
    """operator_token.* on the system chain, in the request's transaction."""
    await audit_trail.record(
        request.state.db,
        tenant_id=audit_trail.SYSTEM_TENANT_ID,
        export=False,
        action=action,
        actor=current_actor(request),
        target_type="operator_token",
        target_id=str(row.id),
        status_code=status_code,
        details={"name": row.name, **details},
    )


async def _refuse_token(
    request: Request,
    action: str,
    detail: str,
    *,
    target: OperatorToken | None = None,
    **details,
) -> HTTPException:
    """Record a refused ``operator_token.*`` attempt (outcome ``failure``,
    status 403) on the system chain and return the 403 to raise. Nothing has changed
    in the request's session yet, so the row commits on its own."""
    if target is not None:
        details = {"name": target.name, **details}
    await audit_trail.record_committed(
        request.state.db,
        tenant_id=audit_trail.SYSTEM_TENANT_ID,
        export=False,
        action=action,
        outcome=audit_trail.FAILURE,
        actor=current_actor(request),
        target_type="operator_token",
        target_id=str(target.id) if target is not None else None,
        status_code=403,
        details=details,
    )
    return _problem(403, "Forbidden", detail)


async def _get_operator_token(db, token_id: UUID) -> OperatorToken:
    row = (
        await db.execute(select(OperatorToken).where(OperatorToken.id == token_id))
    ).scalar_one_or_none()
    if row is None:
        raise _problem(404, "Not Found", "Operator token not found")
    return row


def _caller(request: Request) -> OperatorPrincipal:
    return request.state.operator


@router.get("/token-scopes", summary="List the operator token scopes")
async def list_operator_token_scopes(actor: str = _TOKENS) -> dict:
    return {
        "data": [{"name": k, "description": v} for k, v in OPERATOR_SCOPES.items()]
    }


@router.post("/tokens", status_code=201, summary="Issue a named operator token")
async def create_operator_token(
    body: CreateOperatorTokenBody, request: Request, actor: str = _TOKENS
) -> dict:
    bad = unknown_operator_scopes(body.scopes)
    if bad:
        raise _problem(
            400,
            "Bad Request",
            f"Unknown scopes: {bad}. Allowed: {list(OPERATOR_SCOPES)}",
        )
    caller = _caller(request)
    beyond = caller.lacks(body.scopes)
    if beyond:
        raise await _refuse_token(
            request,
            "operator_token.issue",
            f"Cannot grant scopes the caller does not hold: {beyond}",
            name=body.name,
            reason="scope_not_held",
            scopes=beyond,
        )
    requested = _future(body.expires_at)
    # No later than the caller's own expiry (#364): capped, as for tenant
    # admin tokens; the audit row says when.
    expires_at = caller.cap_expiry(requested)
    db = request.state.db
    try:
        row, token = await issue_operator_token(
            db,
            name=body.name,
            scopes=body.scopes,
            expires_at=expires_at,
            created_by=_created_by(request),
        )
    except NameTaken:
        raise _problem(
            409,
            "Conflict",
            "An operator token with this name exists or existed; names are not reused",
        ) from None
    out = serialize_operator_token(row)
    capped = {"expiry_capped": True} if expires_at != requested else {}
    await _audit_token(
        request, "operator_token.issue", row, 201, scopes=out["scopes"], **capped
    )
    await db.commit()
    return {**out, "token": token, "warning": OPERATOR_TOKEN_WARNING}


@router.get("/tokens", summary="List operator tokens (metadata only)")
async def list_operator_tokens(
    request: Request,
    status: Literal["active", "expired", "revoked"] | None = None,
    actor: str = _TOKENS,
) -> dict:
    rows = (
        (
            await request.state.db.execute(
                select(OperatorToken).order_by(
                    OperatorToken.created_at, OperatorToken.id
                )
            )
        )
        .scalars()
        .all()
    )
    data = [serialize_operator_token(r) for r in rows]
    return {"data": [d for d in data if status is None or d["status"] == status]}


@router.get("/tokens/{token_id}", summary="Get an operator token (metadata only)")
async def get_operator_token(
    token_id: UUID, request: Request, actor: str = _TOKENS
) -> dict:
    return serialize_operator_token(
        await _get_operator_token(request.state.db, token_id)
    )


@router.post(
    "/tokens/{token_id}/rotate",
    summary="Replace an operator token's secret (same id); the old one stops working",
)
async def rotate_operator_token(
    token_id: UUID, request: Request, actor: str = _TOKENS
) -> dict:
    db = request.state.db
    row = await _get_operator_token(db, token_id)
    caller = _caller(request)
    # Rotating hands out the token's scopes, so the caller must hold them.
    beyond = caller.lacks(row.scopes)
    if beyond:
        raise await _refuse_token(
            request,
            "operator_token.rotate",
            f"Cannot rotate a token with scopes the caller does not hold: {beyond}",
            target=row,
            reason="scope_not_held",
            scopes=beyond,
        )
    try:
        token = rotate_token(row)
    except ValueError as exc:
        raise _problem(409, "Conflict", f"Cannot rotate a {exc} token") from None
    # The new secret expires no later than the caller (#364): a later or
    # missing expiry is capped to the caller's own.
    expires_at = caller.cap_expiry(row.expires_at)
    capped = {}
    if expires_at != row.expires_at:
        row.expires_at = expires_at
        capped = {"expiry_capped": True}
    await _audit_token(request, "operator_token.rotate", row, 200, **capped)
    out = serialize_operator_token(row)
    await db.commit()
    return {**out, "token": token, "warning": OPERATOR_TOKEN_WARNING}


@router.delete(
    "/tokens/{token_id}", status_code=204, summary="Revoke an operator token"
)
async def revoke_operator_token(
    token_id: UUID, request: Request, actor: str = _TOKENS
) -> None:
    db = request.state.db
    row = await _get_operator_token(db, token_id)
    # A narrower token cannot disrupt a broader one (#364).
    beyond = _caller(request).lacks(row.scopes)
    if beyond:
        raise await _refuse_token(
            request,
            "operator_token.revoke",
            f"Cannot revoke a token with scopes the caller does not hold: {beyond}",
            target=row,
            reason="scope_not_held",
            scopes=beyond,
        )
    if row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)
        await _audit_token(request, "operator_token.revoke", row, 204)
        await db.commit()
