"""HTTP routes for provider admin credentials and key fingerprint links (#93).
Logic: collector.provider_credentials.

Tenant admin (tenant API key, or an admin token with scope
``admin:provider-credentials``; collector/admin_auth.py), under
/api/v1/admin; Partner API, under /partner/v1, scope
``provider-credentials:manage``. Same routes on both:

  GET    /provider-credentials                     list (masked)
  GET    /provider-credentials/{provider}          read (masked)
  POST   /provider-credentials/{provider}          store {"admin_key": ...}
  POST   /provider-credentials/{provider}/rotate   replace {"admin_key": ...}
  DELETE /provider-credentials/{provider}          delete

  GET    /provider-key-fingerprints                list links
  PUT    /provider-key-fingerprints/{provider}/{api_key_id}
                                                   {"api_key_fingerprint": ...}
  DELETE /provider-key-fingerprints/{provider}/{api_key_id}

The admin key is write-only: no response, log line or audit row carries
it. Responses show ``key_hint`` (last four characters), what it is
encrypted under (``kek_provider`` / ``kek_ref``: the credential vault KEK
wrapping its data key; or ``key_id``: the PS_WEBHOOK_SECRET_KEYS key of a
row stored before a KEK was configured) and timestamps. Storing and
rotating call the KEK provider, so they count against the tenant's
``PS_CREDENTIAL_KMS_RATE_LIMIT_PER_MINUTE`` (shared with the inference
credential vault; 429 with ``Retry-After`` past it, before anything is
stored or audited). Invalid keys are
refused with a message that does not echo them. Every call writes a
``partner_audit_log`` row (path and status, never the body). Every change,
and every refused change, also writes an ``audit_events`` row
(collector.audit_trail) in the same transaction as the change: action,
provider (and key id for links), outcome and status, never the key.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict

from collector import audit_trail, kms
from collector import provider_credentials as pc
from collector.admin_auth import AdminPrincipal, require_admin
from collector.audit import record_read
from collector.config import settings
from collector.ingest import _enforce_rate_limit as _enforce_tenant_limit
from collector.partner_auth import PartnerPrincipal, require_scope
from collector.partner_rate_limit import RateLimiter, get_credential_kms_rate_limiter
from collector.partner_registry import _audit, _enforce_rate_limit
from collector.provider_usage import ProviderUsageSettings, admin_keys_for_tenant
from collector.sanitize import BoundedJsonRoute

SCOPE = "provider-credentials:manage"
_SCOPE = Depends(require_scope(SCOPE))
_ADMIN = Depends(require_admin("admin:provider-credentials"))

Provider = Literal["openai", "anthropic"]

# Names a 422 may show in an error location; anything else (an unknown
# body field's name could itself be a pasted key) is shown as "*".
_SAFE_LOC = frozenset(
    {
        "body",
        "path",
        "query",
        "header",
        "admin_key",
        "api_key_fingerprint",
        "provider",
        "api_key_id",
    }
)


class _RedactedValidationRoute(BoundedJsonRoute):
    """Request validation errors without the submitted values.

    FastAPI's 422 body echoes each failing ``input`` (pydantic's
    ``hide_input_in_errors`` does not reach it), so a key sent with the
    wrong type or under a misspelt field name would come back in the
    response. Keep type, location and message; drop ``input`` and ``ctx``.
    Subclasses widen ``safe_loc`` with their own field names.
    """

    safe_loc: frozenset[str] = _SAFE_LOC

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def redacting_handler(request: Request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                errors = [
                    {
                        "type": err.get("type"),
                        "loc": [
                            part if part in self.safe_loc or isinstance(part, int) else "*"
                            for part in err.get("loc", ())
                        ],
                        "msg": err.get("msg"),
                    }
                    for err in exc.errors()
                ]
                raise RequestValidationError(errors) from None

        return redacting_handler


tenant_router = APIRouter(
    prefix="/api/v1/admin", tags=["Admin"], route_class=_RedactedValidationRoute
)
partner_router = APIRouter(
    prefix="/partner/v1", tags=["Partner API"], route_class=_RedactedValidationRoute
)


class AdminKeyBody(BaseModel):
    # No pydantic constraints: a failed constraint echoes the input in the
    # 422 body. Length and charset are checked in validate_admin_key (400).
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    admin_key: str

    def __repr__(self) -> str:  # never print the key
        return "AdminKeyBody(admin_key=***)"

    __str__ = __repr__


class FingerprintBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key_fingerprint: str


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


def _not_found() -> HTTPException:
    return _problem(404, "Not Found", "No stored credential for this provider")


def _not_configured() -> HTTPException:
    return _problem(
        503,
        "Service Unavailable",
        "Credential storage needs a credential vault KEK (PS_CREDENTIAL_KEK_PROVIDER) "
        "or PS_WEBHOOK_SECRET_KEYS on this collector",
    )


def _kms_problem(exc: Exception) -> HTTPException:
    # kms messages name settings, hosts and status codes, never key material.
    if isinstance(exc, kms.KeyProviderNotConfigured):
        return _problem(
            503, "Service Unavailable", f"Credential vault key provider not configured: {exc}"
        )
    return _problem(503, "Service Unavailable", f"Credential vault key provider failed: {exc}")


_KMS_ERRORS = (kms.KeyProviderNotConfigured, kms.KeyProviderError)
_KMS_LIMITER = Depends(get_credential_kms_rate_limiter)


async def enforce_kms_limit(limiter: RateLimiter, tenant_id: UUID, response: Response) -> None:
    """Per-tenant limit on credential writes that call the KEK provider
    (PS_CREDENTIAL_KMS_RATE_LIMIT_PER_MINUTE): 429 with Retry-After past
    it. Shared by these routes and the inference credential vault's."""
    await _enforce_tenant_limit(
        limiter, tenant_id, response, settings.credential_kms_rate_limit_per_minute
    )


# ──────────────────────────────────────────────────────────────────────
# Shared handlers: (db, tenant_id, ...) -> (status, body). Commit on success.
# ──────────────────────────────────────────────────────────────────────


async def _list_credentials(db, tenant_id: UUID) -> tuple[int, dict]:
    rows = await pc.list_credentials(db, tenant_id)
    stored = {r.provider for r in rows}
    env = admin_keys_for_tenant(tenant_id, ProviderUsageSettings())
    return 200, {
        "data": [pc.serialize_credential(r) for r in rows],
        "meta": {
            "providers": list(pc.PROVIDERS),
            # Providers the pull would use PS_PROVIDER_ADMIN_KEYS for.
            "env_fallback": sorted(p for p in env if p not in stored),
        },
    }


async def _get_credential(db, tenant_id: UUID, provider: str) -> tuple[int, dict]:
    row = await pc.get_credential(db, tenant_id, provider)
    if row is None:
        raise _not_found()
    return 200, pc.serialize_credential(row)


async def _create_credential(
    db, tenant_id: UUID, provider: str, body: AdminKeyBody
) -> tuple[int, dict]:
    if await pc.get_credential(db, tenant_id, provider) is not None:
        raise _problem(
            409,
            "Conflict",
            "A credential is already stored for this provider; rotate it",
        )
    try:
        row = await pc.create_credential(db, tenant_id, provider, body.admin_key)
    except pc.CredentialsNotConfigured as exc:
        raise _not_configured() from exc
    except _KMS_ERRORS as exc:
        raise _kms_problem(exc) from exc
    except ValueError as exc:
        raise _problem(400, "Bad Request", str(exc)) from exc
    return 201, pc.serialize_credential(row)


async def _rotate_credential(
    db, tenant_id: UUID, provider: str, body: AdminKeyBody
) -> tuple[int, dict]:
    row = await pc.get_credential(db, tenant_id, provider)
    if row is None:
        raise _not_found()
    try:
        await pc.rotate_credential(row, body.admin_key)
    except pc.CredentialsNotConfigured as exc:
        raise _not_configured() from exc
    except _KMS_ERRORS as exc:
        raise _kms_problem(exc) from exc
    except ValueError as exc:
        raise _problem(400, "Bad Request", str(exc)) from exc
    return 200, pc.serialize_credential(row)


async def _delete_credential(db, tenant_id: UUID, provider: str) -> tuple[int, None]:
    row = await pc.get_credential(db, tenant_id, provider)
    if row is None:
        raise _not_found()
    await db.delete(row)
    return 204, None


async def _list_links(db, tenant_id: UUID) -> tuple[int, dict]:
    return 200, {
        "data": [pc.serialize_link(r) for r in await pc.list_links(db, tenant_id)]
    }


async def _put_link(
    db, tenant_id: UUID, provider: str, api_key_id: str, body: FingerprintBody
) -> tuple[int, dict]:
    try:
        row, created = await pc.put_link(
            db, tenant_id, provider, api_key_id, body.api_key_fingerprint
        )
    except ValueError as exc:
        raise _problem(400, "Bad Request", str(exc)) from exc
    await db.flush()
    corroborated = await pc.corroborate_by_fingerprint(db, tenant_id)
    return (201 if created else 200), {
        "data": pc.serialize_link(row),
        "meta": {"corroborated_assets": corroborated},
    }


async def _delete_link(
    db, tenant_id: UUID, provider: str, api_key_id: str
) -> tuple[int, None]:
    row = await pc.get_link(db, tenant_id, provider, api_key_id)
    if row is None:
        raise _problem(404, "Not Found", "No fingerprint link for this key id")
    await db.delete(row)
    return 204, None


Handler = Callable[..., Awaitable[tuple[int, dict | None]]]

# Handlers that change something -> audit trail action. Reads are only in
# partner_audit_log.
_AUDITED: dict[Handler, str] = {
    _create_credential: "provider_credential.create",
    _rotate_credential: "provider_credential.rotate",
    _delete_credential: "provider_credential.delete",
    _put_link: "provider_key_fingerprint.put",
    _delete_link: "provider_key_fingerprint.delete",
}


def _audit_kwargs(handler: Handler, args: tuple, actor: audit_trail.Actor) -> dict | None:
    action = _AUDITED.get(handler)
    if action is None:
        return None
    provider = args[0]
    if action.startswith("provider_key_fingerprint."):
        api_key_id = args[1]
        target = ("provider_key_fingerprint", f"{provider}/{api_key_id}")
        details = {"provider": provider, "api_key_id": api_key_id}
    else:
        target = ("provider_credential", provider)
        details = {"provider": provider}
    return {
        "action": action,
        "actor": actor,
        "target_type": target[0],
        "target_id": target[1],
        "details": details,
    }


async def _run_audited(
    db, tenant_id: UUID, actor: audit_trail.Actor, handler: Handler, args: tuple
) -> tuple[int, dict | None]:
    """Run a handler, then commit its change together with its audit row.
    On refusal, roll back and record the refused attempt."""
    audit = _audit_kwargs(handler, args, actor)
    try:
        status, body = await handler(db, tenant_id, *args)
        if audit is not None:
            await audit_trail.record(db, tenant_id=tenant_id, status_code=status, **audit)
        await db.commit()
    except HTTPException as exc:
        await db.rollback()
        if audit is not None:
            await audit_trail.record_committed(
                db,
                tenant_id=tenant_id,
                outcome=audit_trail.FAILURE,
                status_code=exc.status_code,
                **audit,
            )
        raise
    return status, body


async def _as_tenant(
    request: Request,
    response: Response,
    principal: AdminPrincipal,
    handler: Handler,
    *args,
):
    tenant_id = principal.tenant_id
    db = request.state.db
    actor = audit_trail.tenant_key_actor(request)
    try:
        status, body = await _run_audited(db, tenant_id, actor, handler, args)
    except HTTPException as exc:
        await record_read(request, tenant_id=tenant_id, status_code=exc.status_code)
        raise
    await record_read(request, tenant_id=tenant_id, status_code=status)
    response.status_code = status
    return body


async def _as_partner(
    request: Request,
    response: Response,
    principal: PartnerPrincipal,
    handler: Handler,
    *args,
):
    await _enforce_rate_limit(request, response, principal)
    db = request.state.db
    endpoint, method = request.url.path, request.method
    actor = audit_trail.partner_actor(principal.partner_id)
    try:
        status, body = await _run_audited(db, principal.tenant_id, actor, handler, args)
    except HTTPException as exc:
        await _audit(request, principal, endpoint, method, exc.status_code)
        raise
    await _audit(request, principal, endpoint, method, status)
    response.status_code = status
    return body


# ──────────────────────────────────────────────────────────────────────
# Tenant admin
# ──────────────────────────────────────────────────────────────────────

_CRED = "/provider-credentials"
_LINK = "/provider-key-fingerprints"


@tenant_router.get(_CRED, summary="List stored provider admin credentials (masked)")
async def tenant_list_credentials(
    request: Request, response: Response, principal: AdminPrincipal = _ADMIN
):
    return await _as_tenant(request, response, principal, _list_credentials)


@tenant_router.get(
    _CRED + "/{provider}", summary="Get a stored provider credential (masked)"
)
async def tenant_get_credential(
    provider: Provider,
    request: Request,
    response: Response,
    principal: AdminPrincipal = _ADMIN,
):
    return await _as_tenant(request, response, principal, _get_credential, provider)


@tenant_router.post(
    _CRED + "/{provider}",
    status_code=201,
    summary="Store a provider admin key (write-only)",
)
async def tenant_create_credential(
    provider: Provider,
    body: AdminKeyBody,
    request: Request,
    response: Response,
    principal: AdminPrincipal = _ADMIN,
    kms_limiter: RateLimiter = _KMS_LIMITER,
):
    await enforce_kms_limit(kms_limiter, principal.tenant_id, response)
    return await _as_tenant(
        request, response, principal, _create_credential, provider, body
    )


@tenant_router.post(
    _CRED + "/{provider}/rotate", summary="Replace a stored provider admin key"
)
async def tenant_rotate_credential(
    provider: Provider,
    body: AdminKeyBody,
    request: Request,
    response: Response,
    principal: AdminPrincipal = _ADMIN,
    kms_limiter: RateLimiter = _KMS_LIMITER,
):
    await enforce_kms_limit(kms_limiter, principal.tenant_id, response)
    return await _as_tenant(
        request, response, principal, _rotate_credential, provider, body
    )


@tenant_router.delete(
    _CRED + "/{provider}", status_code=204, summary="Delete a stored provider admin key"
)
async def tenant_delete_credential(
    provider: Provider,
    request: Request,
    response: Response,
    principal: AdminPrincipal = _ADMIN,
):
    await _as_tenant(request, response, principal, _delete_credential, provider)


@tenant_router.get(_LINK, summary="List provider key id -> api_key_fingerprint links")
async def tenant_list_links(
    request: Request, response: Response, principal: AdminPrincipal = _ADMIN
):
    return await _as_tenant(request, response, principal, _list_links)


@tenant_router.put(
    _LINK + "/{provider}/{api_key_id}",
    summary="Link a provider key id to the SDK api_key_fingerprint",
)
async def tenant_put_link(
    provider: Provider,
    api_key_id: str,
    body: FingerprintBody,
    request: Request,
    response: Response,
    principal: AdminPrincipal = _ADMIN,
):
    return await _as_tenant(
        request, response, principal, _put_link, provider, api_key_id, body
    )


@tenant_router.delete(
    _LINK + "/{provider}/{api_key_id}",
    status_code=204,
    summary="Delete a fingerprint link",
)
async def tenant_delete_link(
    provider: Provider,
    api_key_id: str,
    request: Request,
    response: Response,
    principal: AdminPrincipal = _ADMIN,
):
    await _as_tenant(request, response, principal, _delete_link, provider, api_key_id)


# ──────────────────────────────────────────────────────────────────────
# Partner API
# ──────────────────────────────────────────────────────────────────────


@partner_router.get(_CRED, summary="List stored provider admin credentials (masked)")
async def partner_list_credentials(
    request: Request, response: Response, principal: PartnerPrincipal = _SCOPE
):
    return await _as_partner(request, response, principal, _list_credentials)


@partner_router.get(
    _CRED + "/{provider}", summary="Get a stored provider credential (masked)"
)
async def partner_get_credential(
    provider: Provider,
    request: Request,
    response: Response,
    principal: PartnerPrincipal = _SCOPE,
):
    return await _as_partner(request, response, principal, _get_credential, provider)


@partner_router.post(
    _CRED + "/{provider}",
    status_code=201,
    summary="Store a provider admin key (write-only)",
)
async def partner_create_credential(
    provider: Provider,
    body: AdminKeyBody,
    request: Request,
    response: Response,
    principal: PartnerPrincipal = _SCOPE,
    kms_limiter: RateLimiter = _KMS_LIMITER,
):
    await enforce_kms_limit(kms_limiter, principal.tenant_id, response)
    return await _as_partner(
        request, response, principal, _create_credential, provider, body
    )


@partner_router.post(
    _CRED + "/{provider}/rotate", summary="Replace a stored provider admin key"
)
async def partner_rotate_credential(
    provider: Provider,
    body: AdminKeyBody,
    request: Request,
    response: Response,
    principal: PartnerPrincipal = _SCOPE,
    kms_limiter: RateLimiter = _KMS_LIMITER,
):
    await enforce_kms_limit(kms_limiter, principal.tenant_id, response)
    return await _as_partner(
        request, response, principal, _rotate_credential, provider, body
    )


@partner_router.delete(
    _CRED + "/{provider}", status_code=204, summary="Delete a stored provider admin key"
)
async def partner_delete_credential(
    provider: Provider,
    request: Request,
    response: Response,
    principal: PartnerPrincipal = _SCOPE,
):
    await _as_partner(request, response, principal, _delete_credential, provider)


@partner_router.get(_LINK, summary="List provider key id -> api_key_fingerprint links")
async def partner_list_links(
    request: Request, response: Response, principal: PartnerPrincipal = _SCOPE
):
    return await _as_partner(request, response, principal, _list_links)


@partner_router.put(
    _LINK + "/{provider}/{api_key_id}",
    summary="Link a provider key id to the SDK api_key_fingerprint",
)
async def partner_put_link(
    provider: Provider,
    api_key_id: str,
    body: FingerprintBody,
    request: Request,
    response: Response,
    principal: PartnerPrincipal = _SCOPE,
):
    return await _as_partner(
        request, response, principal, _put_link, provider, api_key_id, body
    )


@partner_router.delete(
    _LINK + "/{provider}/{api_key_id}",
    status_code=204,
    summary="Delete a fingerprint link",
)
async def partner_delete_link(
    provider: Provider,
    api_key_id: str,
    request: Request,
    response: Response,
    principal: PartnerPrincipal = _SCOPE,
):
    await _as_partner(request, response, principal, _delete_link, provider, api_key_id)
