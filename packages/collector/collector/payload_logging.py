"""Opt-in request/response payload logging (#352).

Off by default. A tenant turns it on through the tenant admin API (scope
``admin:privacy``)::

  GET  /api/v1/admin/payload-logging
  PUT  /api/v1/admin/payload-logging   {"mode": "off|metadata|redacted|full",
                                        "sample_rate": 1.0,
                                        "on_error_only": false,
                                        "routes": ["/v1/chat/completions", "/v1/*"],
                                        "retention_days": 30}

stored in ``tenants.settings["payload_logging"]``. ``mode``:

* ``off`` (the default, also for an absent or invalid setting): nothing is
  stored.
* ``metadata``: route, status, error flag, request and response sizes; no
  content.
* ``redacted``: the request and response with every PII span (email, card,
  IBAN, SSN, phone, IPv4; collector.payload_redaction) replaced by a
  category placeholder **before** anything is encrypted or written.
* ``full``: the request and response as sent. Only an owner may turn it on
  (an admin token issued for a principal with the tenant-wide ``owner``
  role, or an unbound token holding every admin scope, as for owner
  memberships; ``admin_auth.can_manage_owner``). Every change is audited
  (``payload_logging.set``); while it is on, ingest responses carry
  ``x-ps-logging: full``.

``sample_rate`` (0-1) keeps that share of calls, decided from a hash of
tenant and call id, so a resent call gets the same answer. ``on_error_only``
keeps only calls with ``error: true`` or a status of 400 or more.
``routes`` limits logging to those routes (exact, or a prefix ending in
``*``); empty means every route.

A project can have a setting of its own, which replaces the tenant's for
the project's calls (same fields, no ``retention_days``: retention stays
the tenant's)::

  GET    /api/v1/admin/projects/{project_id}/payload-logging
  PUT    /api/v1/admin/projects/{project_id}/payload-logging   {"mode": ...}
  DELETE /api/v1/admin/projects/{project_id}/payload-logging   (inherit again)

with the same rules (full needs an owner; every change audited as
``payload_logging.set`` with target ``project``). The gateway names a
call's project only from the caller's virtual key (its binding), never from
a caller-declared ``X-PS-Project`` header. At ingest, a project setting that
logs more than the tenant's (higher mode, larger sample, more routes, or
dropping ``on_error_only``; payload_policy.narrower_or_equal) is applied
only for a sender whose key holds ``virtual-keys:resolve`` (the gateway's
credential, which resolves those bindings); any other ingest key (OTLP,
Kong, MCP, SDK senders) can name any project, so for it only a project
setting equal to or narrower than the tenant's applies, else the tenant's.
Calls without a project get the tenant's setting.

Ingest (tenant ingest key, scope ``ingest:write``; one call per request)::

  POST /ingest/payloads  {"call_id": "...", "route": "...", "status_code": 200,
                          "error": false, "user_id": "...",
                          "request": <JSON>, "response": <JSON>}

``request_bytes`` / ``response_bytes`` (optional, non-negative integers)
give a side's size when its content is left out (null), as the gateway does
in ``metadata`` mode so that no content leaves it; the stored size is
otherwise measured from the content.

``project_id`` (optional) is the call's project: its setting applies when
it has one of its own, within the rule above (an id that is not one of the
tenant's projects is ignored). ``refused_by`` (optional: ``guardrails``, ``budget`` or
``rate_limit``) marks a call the gateway refused before it ran; it is
stored as a ``metadata`` row whatever the mode, and any content sent with
it is discarded unread (never redacted, encrypted or written), so blocked
content is never logged.

The tenant's setting is read on every request (no cache), so turning
logging off stops writes at once. The answer (202) says whether the payload
was stored and, if not, why. A call id already stored is not stored again.
Rate limited per tenant with the tenant's ``events`` ingest limit, counted
apart from ``/ingest/events``; the body is bounded like the OTLP receiver's.

Storage: ``call_payloads`` (row-level security), one row per tenant and call
id. Content is the JSON ``{"request", "response"}`` sealed with AES-256-GCM
under the tenant's payload data key, wrapped by the credential vault KEK
(collector.payload_keys), bound to tenant, key and call id. It is kept in
the row or, when the deployment opts in, in S3, GCS or Azure Blob Storage
(collector.payload_storage; the row records ``storage`` and
``object_key``). Without a KEK, content is sealed as before data keys,
under a key derived per tenant from ``PS_WEBHOOK_SECRET_KEYS``; with
neither, ``redacted`` and ``full`` cannot be turned on, and a payload that
arrives anyway is not stored (``reason: encryption_unavailable``). If the
KEK provider or the object store fails, ingest answers 503 and stores
nothing, so the sender can retry. ``user_id`` is stored only as the
tenant-salted hash (collector.user_identity).

Read (Partner API, scope ``logs:read``)::

  GET /partner/v1/calls/{call_id}

Every read, found or not, writes a ``payload.read`` row to the tenant's
hash-chained audit trail before the body is returned; if that write fails
the read fails (503).

Retention per data class (collector.retention): payloads are purged after
the tenant's ``payload_logging.retention_days`` (``PS_PAYLOAD_RETENTION_DAYS_
DEFAULT``, 30 days); usage events, rollups and the audit trail keep their
own periods. A tenant on legal hold (``PUT /api/v1/admin/legal-hold``,
audited ``tenant.legal_hold.set``) is skipped by every purge until the hold
is lifted. Tenant erasure deletes the tenant's payloads; erasure by end user
deletes the user's payloads (by the stored hash, and by the call ids of the
user's usage events).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from db.models import CallPayload, Project, Tenant, uuid7
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from collector import (
    audit_trail,
    payload_keys,
    payload_storage,
    secret_keyring,
    tenant_keys,
    tenant_limits,
    user_identity,
)
from collector.admin_auth import (
    AdminPrincipal,
    admin_actor,
    can_manage_owner,
    require_admin,
)
from collector.auth import resolve_tenant
from collector.ingest import _enforce_rate_limit as _enforce_ingest_rate_limit
from collector.otel_ingest import _read_bounded_body
from collector.partner_auth import PartnerPrincipal, require_scope
from collector.partner_rate_limit import RateLimiter, get_payload_rate_limiter
from collector.partner_registry import _enforce_rate_limit
from collector.payload_policy import (  # noqa: F401 - re-exported
    LEGAL_HOLD_KEY,
    MAX_RETENTION_DAYS,
    MAX_ROUTES,
    MIN_RETENTION_DAYS,
    MODES,
    OFF,
    REFUSALS,
    ROUTE_RE,
    SETTINGS_KEY,
    PayloadLoggingConfig,
    config_from_settings,
    default_retention_days,
    effective_config,
    legal_hold_since,
    on_legal_hold,
    payload_cutoff,
    project_config,
    retention_days_for,
    route_logged,
    sampled,
)
from collector.payload_redaction import redact_value
from collector.sanitize import (
    BodyTooDeep,
    BoundedJsonRoute,
    loads_bounded,
    too_deep_problem,
)

logger = logging.getLogger("prompt_shields.payload_logging")

CONTENT_MODES = frozenset({"redacted", "full"})
LOGGING_HEADER = "x-ps-logging"
SCOPE = "admin:privacy"
READ_SCOPE = "logs:read"
STORAGE_DATABASE = "database"
MAX_USER_ID_LENGTH = 512

SET_ACTION = "payload_logging.set"
READ_ACTION = "payload.read"
LEGAL_HOLD_ACTION = "tenant.legal_hold.set"

CALL_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")

# Why a payload was not stored.
Reason = Literal[
    "off",
    "not_sampled",
    "not_error",
    "route_not_logged",
    "duplicate",
    "encryption_unavailable",
]

_SEAL_INFO = b"ps-call-payload.v1:"


# ──────────────────────────────────────────────────────────────────────
# Encryption
# ──────────────────────────────────────────────────────────────────────


def keyring_ready() -> bool:
    """Whether content can be sealed: under a data key (the credential vault
    KEK is configured) or under the legacy keyring."""
    return payload_keys.encryption_ready()


def _binding(tenant_id: UUID, call_id: str) -> bytes:
    return f"{tenant_id}:{call_id}".encode()


def _info(tenant_id: UUID) -> bytes:
    # A key per tenant: HKDF info names the tenant.
    return _SEAL_INFO + tenant_id.bytes


def seal_payload(tenant_id: UUID, call_id: str, content: dict) -> str:
    """Legacy sealing (before data keys), under PS_WEBHOOK_SECRET_KEYS."""
    plaintext = json.dumps(content, separators=(",", ":"), sort_keys=True)
    return secret_keyring.seal(plaintext, _binding(tenant_id, call_id), _info(tenant_id))


def unseal_payload(tenant_id: UUID, call_id: str, token: str) -> dict:
    return json.loads(
        secret_keyring.unseal(token, _binding(tenant_id, call_id), _info(tenant_id))
    )


async def _tenant_settings(db: AsyncSession, tenant_id: UUID) -> dict:
    row = (
        await db.execute(select(Tenant.settings).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    return row or {}


# ──────────────────────────────────────────────────────────────────────
# Ingest
# ──────────────────────────────────────────────────────────────────────


@dataclass
class IngestResult:
    call_id: str
    stored: bool = False
    mode: str = "off"
    reason: str | None = None
    redactions: dict[str, int] = field(default_factory=dict)
    # The project whose own setting applied (None: the tenant's).
    project_id: str | None = None

    def as_dict(self) -> dict:
        return {
            "call_id": self.call_id,
            "stored": self.stored,
            "mode": self.mode,
            "reason": self.reason,
            "redactions": self.redactions,
            "project_id": self.project_id,
        }


def _problem(status: int, title: str, detail: str) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"type": "about:blank", "title": title, "status": status, "detail": detail},
    )


@dataclass
class PayloadIn:
    call_id: str
    route: str | None
    status_code: int | None
    error: bool
    user_id: str | None
    request: Any
    response: Any
    request_bytes: int | None = None
    response_bytes: int | None = None
    project_id: UUID | None = None
    refused_by: str | None = None


MAX_DECLARED_BYTES = 2**53 - 1


def parse_payload(body: Any) -> PayloadIn:
    """Validate an ingest body. Raises a 400 naming the field, never its
    value."""
    if not isinstance(body, dict):
        raise _problem(400, "Bad Request", "Expected a JSON object")
    unknown = sorted(
        set(body)
        - {
            "call_id",
            "route",
            "status_code",
            "error",
            "user_id",
            "request",
            "response",
            "request_bytes",
            "response_bytes",
            "project_id",
            "refused_by",
        }
    )
    if unknown:
        raise _problem(400, "Bad Request", f"Unknown fields: {unknown[:10]}")
    call_id = body.get("call_id")
    if not isinstance(call_id, str) or not CALL_ID_RE.fullmatch(call_id):
        raise _problem(
            400, "Bad Request", "call_id must be 1-128 characters from A-Z a-z 0-9 _ . : -"
        )
    route = body.get("route")
    if route is not None and (not isinstance(route, str) or not ROUTE_RE.fullmatch(route)):
        raise _problem(400, "Bad Request", "route must be 1-256 printable ASCII characters")
    status = body.get("status_code")
    if status is not None and (
        isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599
    ):
        raise _problem(400, "Bad Request", "status_code must be an integer from 100 to 599")
    error = body.get("error", False)
    if not isinstance(error, bool):
        raise _problem(400, "Bad Request", "error must be a boolean")
    user_id = body.get("user_id")
    if user_id is not None and (
        not isinstance(user_id, str)
        or not 1 <= len(user_id) <= MAX_USER_ID_LENGTH
        or "\x00" in user_id
    ):
        raise _problem(
            400, "Bad Request", f"user_id must be a string of 1-{MAX_USER_ID_LENGTH} characters"
        )
    declared: dict[str, int | None] = {}
    for name in ("request_bytes", "response_bytes"):
        value = body.get(name)
        if value is not None and (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= MAX_DECLARED_BYTES
        ):
            raise _problem(400, "Bad Request", f"{name} must be a non-negative integer")
        declared[name] = value
    project_id = body.get("project_id")
    if project_id is not None:
        try:
            project_id = UUID(project_id) if isinstance(project_id, str) else None
        except ValueError:
            project_id = None
        if project_id is None:
            raise _problem(400, "Bad Request", "project_id must be a UUID")
    refused_by = body.get("refused_by")
    if refused_by is not None and refused_by not in REFUSALS:
        raise _problem(
            400, "Bad Request", f"refused_by must be one of {', '.join(REFUSALS)}"
        )
    return PayloadIn(
        call_id=call_id,
        route=route,
        status_code=status,
        error=error or (status is not None and status >= 400),
        user_id=user_id,
        request=body.get("request"),
        response=body.get("response"),
        request_bytes=declared["request_bytes"],
        response_bytes=declared["response_bytes"],
        project_id=project_id,
        refused_by=refused_by,
    )


def _size(value: Any, declared: int | None = None) -> int:
    if value is None:
        return declared or 0
    return len(json.dumps(value, separators=(",", ":")).encode())


def skip_reason(
    config: PayloadLoggingConfig, tenant_id: UUID, payload: PayloadIn
) -> str | None:
    """Why the tenant's setting keeps this payload out, or None to store it."""
    if config.mode == "off":
        return "off"
    if not route_logged(payload.route, config.routes):
        return "route_not_logged"
    if config.on_error_only and not payload.error:
        return "not_error"
    if not sampled(tenant_id, payload.call_id, config.sample_rate):
        return "not_sampled"
    if _stores_content(config, payload) and not keyring_ready():
        return "encryption_unavailable"
    return None


def _stores_content(config: PayloadLoggingConfig, payload: PayloadIn) -> bool:
    """Whether content is kept: a content mode, and not a refused call."""
    return config.mode in CONTENT_MODES and payload.refused_by is None


async def store_payload(
    db: AsyncSession,
    tenant_id: UUID,
    payload: PayloadIn,
    *,
    now: datetime | None = None,
    trusted: bool = False,
) -> IngestResult:
    """Apply the setting (the call's project's, else the tenant's; read
    now) and store the payload if it says so. ``trusted``: the sender may
    apply a project setting wider than the tenant's
    (payload_policy.effective_config). Commits."""
    effective = await effective_config(db, tenant_id, payload.project_id, trusted=trusted)
    config = effective.config
    result = IngestResult(
        call_id=payload.call_id,
        mode=config.mode,
        project_id=str(effective.project_id) if effective.from_project else None,
    )
    reason = skip_reason(config, tenant_id, payload)
    if reason is not None:
        result.reason = reason
        if reason == "encryption_unavailable":
            logger.warning(
                "payload not stored: neither a credential vault KEK nor "
                "PS_WEBHOOK_SECRET_KEYS is configured tenant=%s",
                tenant_id,
            )
        return result

    content_kept = _stores_content(config, payload)
    values: dict[str, Any] = {
        "tenant_id": tenant_id,
        "call_id": payload.call_id,
        "received_at": now or datetime.now(UTC),
        # A refused call is metadata only, whatever the mode.
        "mode": config.mode if payload.refused_by is None else "metadata",
        "route": payload.route,
        "status_code": payload.status_code,
        "is_error": payload.error,
        "request_bytes": _size(payload.request, payload.request_bytes),
        "response_bytes": _size(payload.response, payload.response_bytes),
        "redactions": {},
        "storage": STORAGE_DATABASE,
        "key_id": None,
        "ciphertext": None,
        "user_id_hash": None,
        "project_id": effective.project_id,
        "refused_by": payload.refused_by,
    }
    if payload.user_id is not None:
        salt = await user_identity.tenant_salt(db, tenant_id)
        values["user_id_hash"] = user_identity.hash_user_id(salt, payload.user_id)
    row_id = uuid7()
    token: str | None = None
    store: payload_storage.ObjectStore | None = None
    if content_kept:
        content = {"request": payload.request, "response": payload.response}
        if config.mode == "redacted":
            # Before anything is encrypted or written.
            content, counts = redact_value(content)
            values["redactions"] = counts
            result.redactions = counts
        if payload_keys.kek_configured():
            key = await payload_keys.active_key(db, tenant_id)
            token = payload_keys.seal(key, payload.call_id, content)
            values["key_id"] = str(key.id)
        else:
            _warn_legacy_sealing()
            token = seal_payload(tenant_id, payload.call_id, content)
            values["key_id"] = secret_keyring.token_key_id(token)
        store = payload_storage.object_store()
        if store is None:
            values["ciphertext"] = token
        else:
            values["storage"] = store.name
            values["object_key"] = payload_storage.object_key(
                payload_storage.prefix(), tenant_id, row_id
            )

    stmt = (
        pg_insert(CallPayload)
        .values(id=row_id, **values)
        .on_conflict_do_nothing(constraint="ux_call_payloads_call")
        .returning(CallPayload.id)
    )
    inserted = (await db.execute(stmt)).scalar_one_or_none()
    if inserted is None:
        await db.commit()
        result.reason = "duplicate"
        result.redactions = {}
        return result
    if store is not None and token is not None:
        # The object first, then the row commits: a failed upload stores
        # nothing; a failed commit leaves an object no row names, which is
        # removed here (best effort) and by tenant erasure. A failed put
        # (e.g. a timeout after the store accepted it) is cleaned up too.
        try:
            await store.put(values["object_key"], token.encode("ascii"))
            await db.commit()
        except BaseException:
            try:
                await store.delete([values["object_key"]])
            except Exception:  # noqa: BLE001 - the original error matters more
                logger.warning("orphaned payload object not deleted tenant=%s", tenant_id)
            raise
    else:
        await db.commit()
    result.stored = True
    return result


_legacy_warned = False


def _warn_legacy_sealing() -> None:
    global _legacy_warned
    if not _legacy_warned:
        _legacy_warned = True
        logger.warning(
            "payload logging: no credential vault KEK is configured "
            "(PS_CREDENTIAL_KEK_PROVIDER); payloads are sealed under "
            "PS_WEBHOOK_SECRET_KEYS as before data keys"
        )


router = APIRouter()

_LIMITER = Depends(get_payload_rate_limiter)


@router.post("/ingest/payloads", status_code=202)
async def ingest_payload(
    request: Request,
    response: Response,
    limiter: Annotated[RateLimiter, _LIMITER],
) -> dict:
    """One call's request and response, stored as the tenant's payload
    logging setting says (nothing while it is off)."""
    tenant_id = await resolve_tenant(request, tenant_keys.INGEST_WRITE)
    limit = await tenant_limits.limit_for(request.state.db, tenant_id, "events")
    await _enforce_ingest_rate_limit(limiter, tenant_id, response, limit)
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type not in ("", "application/json"):
        raise _problem(415, "Unsupported Media Type", "Use application/json")
    raw = await _read_bounded_body(request)
    try:
        body = loads_bounded(raw)
    except BodyTooDeep:
        raise too_deep_problem() from None
    except ValueError:
        raise _problem(400, "Bad Request", "Body is not valid JSON") from None
    payload = parse_payload(body)
    try:
        scopes = getattr(request.state, "tenant_key_scopes", frozenset())
        result = await store_payload(
            request.state.db,
            tenant_id,
            payload,
            trusted=tenant_keys.VIRTUAL_KEYS_RESOLVE in scopes,
        )
    except (
        payload_keys.PayloadKeyUnavailable,
        payload_storage.PayloadStorageError,
        payload_storage.PayloadStorageNotConfigured,
    ) as exc:
        await request.state.db.rollback()
        logger.error("payload not stored tenant=%s: %s", tenant_id, exc)
        raise _problem(
            503, "Service Unavailable", "The payload could not be stored; try again"
        ) from None
    if result.mode == "full":
        response.headers[LOGGING_HEADER] = "full"
    return result.as_dict()


# ──────────────────────────────────────────────────────────────────────
# Tenant admin: setting and legal hold
# ──────────────────────────────────────────────────────────────────────

admin_router = APIRouter(
    prefix="/api/v1/admin", tags=["Admin"], route_class=BoundedJsonRoute
)

_PRIVACY = Depends(require_admin(SCOPE))


class PayloadLoggingBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["off", "metadata", "redacted", "full"]
    sample_rate: float = Field(default=1.0, ge=0, le=1)
    on_error_only: bool = False
    routes: list[Annotated[str, Field(pattern=r"^[\x21-\x7e]{1,256}$")]] = Field(
        default_factory=list, max_length=MAX_ROUTES
    )
    retention_days: int | None = Field(
        default=None, ge=MIN_RETENTION_DAYS, le=MAX_RETENTION_DAYS
    )


class LegalHoldBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


async def _tenant_for_update(db: AsyncSession, tenant_id: UUID) -> Tenant:
    tenant = (
        await db.execute(
            select(Tenant)
            .where(Tenant.id == tenant_id)
            # FOR NO KEY UPDATE: serializes the settings writers without
            # blocking inserts whose foreign key needs KEY SHARE on the row
            # (webhook deliveries written under the audit chain lock).
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if tenant is None:
        raise _problem(404, "Not Found", "Tenant not found")
    return tenant


@admin_router.get("/payload-logging", summary="Get the tenant's payload logging setting")
async def get_payload_logging(request: Request, principal: AdminPrincipal = _PRIVACY) -> dict:
    return config_from_settings(
        await _tenant_settings(request.state.db, principal.tenant_id)
    ).as_dict()


@admin_router.put("/payload-logging", summary="Set the tenant's payload logging setting")
async def put_payload_logging(
    body: PayloadLoggingBody, request: Request, principal: AdminPrincipal = _PRIVACY
) -> dict:
    _check_mode_allowed(body.mode, principal)
    db = request.state.db
    tenant = await _tenant_for_update(db, principal.tenant_id)
    previous = config_from_settings(tenant.settings or {})
    stored = {
        "mode": body.mode,
        "sample_rate": body.sample_rate,
        "on_error_only": body.on_error_only,
        "routes": list(body.routes),
    }
    if body.retention_days is not None:
        stored["retention_days"] = body.retention_days
    new_settings = dict(tenant.settings or {})
    new_settings[SETTINGS_KEY] = stored
    tenant.settings = new_settings  # reassign so the JSONB change is flushed
    config = config_from_settings(new_settings)
    await audit_trail.record(
        db,
        tenant_id=principal.tenant_id,
        action=SET_ACTION,
        actor=admin_actor(request, principal),
        target_type="tenant",
        target_id=principal.tenant_id,
        status_code=200,
        details={
            "mode": config.mode,
            "previous_mode": previous.mode,
            "sample_rate": config.sample_rate,
            "on_error_only": config.on_error_only,
            "routes": len(config.routes),
            "retention_days": config.as_dict()["retention_days"],
        },
    )
    await db.commit()
    return config.as_dict()


class ProjectPayloadLoggingBody(BaseModel):
    """A project's own setting: the tenant's fields without retention."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["off", "metadata", "redacted", "full"]
    sample_rate: float = Field(default=1.0, ge=0, le=1)
    on_error_only: bool = False
    routes: list[Annotated[str, Field(pattern=r"^[\x21-\x7e]{1,256}$")]] = Field(
        default_factory=list, max_length=MAX_ROUTES
    )


def project_setting_dict(project_id: UUID, raw: Any, tenant_settings: Any) -> dict:
    """What a project's calls are logged under: its own setting, or the
    tenant's (``inherited``)."""
    own = project_config(raw)
    config = own if own is not None else config_from_settings(tenant_settings)
    out = config.as_dict()
    out.pop("retention_days", None)
    return {"project_id": str(project_id), "inherited": own is None, **out}


async def _project_for_update(db: AsyncSession, tenant_id: UUID, project_id: UUID) -> Project:
    project = (
        await db.execute(
            select(Project)
            .where(Project.tenant_id == tenant_id, Project.id == project_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if project is None:
        raise _problem(404, "Not Found", "Project not found")
    return project


def _check_mode_allowed(mode: str, principal: AdminPrincipal) -> None:
    if mode == "full" and not can_manage_owner(principal):
        raise _problem(
            403,
            "Forbidden",
            "Only a tenant owner may turn on full payload logging (an admin token "
            "issued for an owner, or one holding every admin scope)",
        )
    if mode in CONTENT_MODES and not keyring_ready():
        raise _problem(
            409,
            "Conflict",
            "Payloads are stored encrypted: configure the credential vault KEK "
            "(PS_CREDENTIAL_KEK_PROVIDER) on the collector before turning on "
            "redacted or full logging",
        )


async def _audit_project_set(
    db: AsyncSession,
    request: Request,
    principal: AdminPrincipal,
    project_id: UUID,
    previous: PayloadLoggingConfig | None,
    config: PayloadLoggingConfig | None,
    effective_mode: str | None = None,
) -> None:
    await audit_trail.record(
        db,
        tenant_id=principal.tenant_id,
        action=SET_ACTION,
        actor=admin_actor(request, principal),
        target_type="project",
        target_id=project_id,
        status_code=200,
        details={
            "mode": config.mode if config else "inherit",
            "previous_mode": previous.mode if previous else "inherit",
            **({} if config else {"effective_mode": effective_mode}),
            **(
                {
                    "sample_rate": config.sample_rate,
                    "on_error_only": config.on_error_only,
                    "routes": len(config.routes),
                }
                if config
                else {}
            ),
        },
    )


@admin_router.get(
    "/projects/{project_id}/payload-logging",
    summary="Get a project's payload logging setting",
)
async def get_project_payload_logging(
    project_id: UUID, request: Request, principal: AdminPrincipal = _PRIVACY
) -> dict:
    db = request.state.db
    row = (
        await db.execute(
            select(Project.payload_logging).where(
                Project.tenant_id == principal.tenant_id, Project.id == project_id
            )
        )
    ).one_or_none()
    if row is None:
        raise _problem(404, "Not Found", "Project not found")
    return project_setting_dict(
        project_id, row.payload_logging, await _tenant_settings(db, principal.tenant_id)
    )


@admin_router.put(
    "/projects/{project_id}/payload-logging",
    summary="Set a project's own payload logging setting",
)
async def put_project_payload_logging(
    project_id: UUID,
    body: ProjectPayloadLoggingBody,
    request: Request,
    principal: AdminPrincipal = _PRIVACY,
) -> dict:
    _check_mode_allowed(body.mode, principal)
    db = request.state.db
    project = await _project_for_update(db, principal.tenant_id, project_id)
    previous = project_config(project.payload_logging)
    stored = {
        "mode": body.mode,
        "sample_rate": body.sample_rate,
        "on_error_only": body.on_error_only,
        "routes": list(body.routes),
    }
    project.payload_logging = stored
    await _audit_project_set(
        db, request, principal, project_id, previous, project_config(stored)
    )
    out = project_setting_dict(project_id, stored, {})
    await db.commit()
    return out


@admin_router.delete(
    "/projects/{project_id}/payload-logging",
    summary="Remove a project's own payload logging setting (inherit the tenant's)",
)
async def delete_project_payload_logging(
    project_id: UUID, request: Request, principal: AdminPrincipal = _PRIVACY
) -> dict:
    db = request.state.db
    project = await _project_for_update(db, principal.tenant_id, project_id)
    previous = project_config(project.payload_logging)
    tenant_settings = await _tenant_settings(db, principal.tenant_id)
    # Inheriting the tenant's full logging turns full logging on for the
    # project: an owner's decision, as setting it would be.
    if (
        previous is not None
        and previous.mode != "full"
        and config_from_settings(tenant_settings).mode == "full"
        and not can_manage_owner(principal)
    ):
        raise _problem(
            403,
            "Forbidden",
            "The tenant logs full payloads: only a tenant owner may make this "
            "project inherit it",
        )
    if previous is not None:
        project.payload_logging = None
        await _audit_project_set(
            db,
            request,
            principal,
            project_id,
            previous,
            None,
            effective_mode=config_from_settings(tenant_settings).mode,
        )
    await db.commit()
    return project_setting_dict(project_id, None, tenant_settings)


def _legal_hold_dict(tenant_settings: Any) -> dict:
    since = legal_hold_since(tenant_settings)
    return {"legal_hold": since is not None, "since": since}


@admin_router.get("/legal-hold", summary="Get the tenant's legal hold")
async def get_legal_hold(request: Request, principal: AdminPrincipal = _PRIVACY) -> dict:
    return _legal_hold_dict(await _tenant_settings(request.state.db, principal.tenant_id))


@admin_router.put("/legal-hold", summary="Place or lift the tenant's legal hold")
async def put_legal_hold(
    body: LegalHoldBody, request: Request, principal: AdminPrincipal = _PRIVACY
) -> dict:
    db = request.state.db
    tenant = await _tenant_for_update(db, principal.tenant_id)
    new_settings = dict(tenant.settings or {})
    was_held = on_legal_hold(new_settings)
    if body.enabled and not was_held:
        new_settings[LEGAL_HOLD_KEY] = {
            "since": datetime.now(UTC).isoformat().replace("+00:00", "Z")
        }
    elif not body.enabled:
        new_settings.pop(LEGAL_HOLD_KEY, None)
    tenant.settings = new_settings
    await audit_trail.record(
        db,
        tenant_id=principal.tenant_id,
        action=LEGAL_HOLD_ACTION,
        actor=admin_actor(request, principal),
        target_type="tenant",
        target_id=principal.tenant_id,
        status_code=200,
        details={"legal_hold": body.enabled, "was_held": was_held},
    )
    await db.commit()
    return _legal_hold_dict(new_settings)


# ──────────────────────────────────────────────────────────────────────
# Partner read
# ──────────────────────────────────────────────────────────────────────

partner_router = APIRouter(prefix="/partner/v1", tags=["Partner API"])

_READ = Depends(require_scope(READ_SCOPE))


def _ts(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def call_payload_dict(row: CallPayload, content: dict | None) -> dict:
    return {
        "call_id": row.call_id,
        "mode": row.mode,
        "received_at": _ts(row.received_at),
        "route": row.route,
        "status_code": row.status_code,
        "error": bool(row.is_error),
        "request_bytes": row.request_bytes or 0,
        "response_bytes": row.response_bytes or 0,
        "redactions": dict(row.redactions or {}),
        "project_id": str(row.project_id) if row.project_id else None,
        "refused_by": row.refused_by,
        "request": content.get("request") if content else None,
        "response": content.get("response") if content else None,
    }


async def _audit_read(
    request: Request, principal: PartnerPrincipal, call_id: str, status: int, mode: str | None
) -> None:
    """The ``payload.read`` audit row, committed. Raises 503 when it cannot
    be written: no payload leaves without its audit row."""
    db = request.state.db
    try:
        await audit_trail.record(
            db,
            tenant_id=principal.tenant_id,
            action=READ_ACTION,
            actor=audit_trail.partner_actor(principal.partner_id),
            outcome=audit_trail.SUCCESS if status == 200 else audit_trail.FAILURE,
            target_type="call",
            target_id=call_id,
            status_code=status,
            details={"mode": mode} if mode else {},
        )
        await db.commit()
    except Exception:
        logger.exception("payload read audit write failed tenant=%s", principal.tenant_id)
        try:
            await db.rollback()
        except Exception:
            logger.debug("rollback after the read audit failure also failed", exc_info=True)
        raise _problem(
            503, "Service Unavailable", "The read could not be audited; try again"
        ) from None


@partner_router.get("/calls/{call_id}", summary="Get one call's logged payload")
async def get_call_payload(
    call_id: str,
    request: Request,
    response: Response,
    principal: PartnerPrincipal = _READ,
) -> dict:
    await _enforce_rate_limit(request, response, principal)
    if not CALL_ID_RE.fullmatch(call_id):
        raise _problem(400, "Bad Request", "Invalid call_id")
    db = request.state.db
    tenant_settings = await _tenant_settings(db, principal.tenant_id)
    row = (
        await db.execute(
            select(CallPayload).where(
                CallPayload.tenant_id == principal.tenant_id, CallPayload.call_id == call_id
            )
        )
    ).scalar_one_or_none()
    # Past retention and not yet purged: gone as far as readers go.
    if (
        row is not None
        and not on_legal_hold(tenant_settings)
        and row.received_at < payload_cutoff(tenant_settings)
    ):
        row = None
    if row is None:
        await _audit_read(request, principal, call_id, 404, None)
        raise _problem(404, "Not Found", "No payload is stored for this call")
    content = None
    if row.ciphertext or row.object_key:
        try:
            token = await payload_storage.get_content(row)
            content = await payload_keys.unseal(db, principal.tenant_id, row.call_id, token)
        except (
            payload_keys.PayloadKeyUnavailable,
            payload_storage.PayloadStorageError,
            payload_storage.PayloadStorageNotConfigured,
        ) as exc:
            logger.error("payload could not be fetched tenant=%s: %s", principal.tenant_id, exc)
            await _audit_read(request, principal, call_id, 503, row.mode)
            raise _problem(
                503, "Service Unavailable", "The payload could not be fetched; try again"
            ) from None
        except (ValueError, secret_keyring.KeyringNotConfigured):
            logger.exception("payload could not be decrypted tenant=%s", principal.tenant_id)
            await _audit_read(request, principal, call_id, 500, row.mode)
            raise _problem(
                500, "Internal Server Error", "The payload could not be decrypted"
            ) from None
    body = call_payload_dict(row, content)
    await _audit_read(request, principal, call_id, 200, row.mode)
    return body
