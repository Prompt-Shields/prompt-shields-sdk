"""Gateway virtual keys and credential pools (#343).

A virtual key (``ps-vk-...``) lets a caller make model calls through the
gateway without holding a provider key. It is

  - bound to a team, a project (whose team it then also carries) and/or a
    principal (a person or service account, collector/rbac.py): the gateway
    stamps these on telemetry, rate limits, budgets and guardrails instead
    of the caller-declared X-PS-Team / X-PS-Project. The binding is fixed at
    issue: issue a new key to change it;
  - optionally limited to models matching ``allowed_models`` (shell-style
    globs, ``fnmatch`` semantics, matched by the gateway on the model each
    target is sent);
  - backed by a pool of inference credentials from the vault (#342), several
    per provider, used ``round_robin`` or ``least_recently_limited`` by the
    gateway, which fails over to the next credential of the same provider
    on 429 (and marks a credential that gets 401/403 unhealthy);
  - optionally limited by its own ``rate_limits`` (rpm, tpm, tpd,
    concurrency) and ``budget`` (USD or tokens per UTC day, ISO week or
    month; warn, downgrade or block), which the gateway enforces with its
    rate-limit and budget machinery (scope ``virtual_key``, keyed on the key
    id, so a caller cannot move out of them) on top of the central policy's
    rules and budgets. Changing them takes effect within the gateways' 30 s
    cache; spend already counted in the current period is kept;
  - optionally carrying cost ``tags`` (#347), pinned by the admin: the
    gateway stamps them on every call made with the key (X-PS-Tags), so they
    reach usage events, rollups, ``tag:<key>`` budgets and showback. Key
    tags win: a caller's X-PS-Tags cannot change or remove them; the
    caller's other tags are merged in after them (up to 20 in all), or
    dropped entirely when ``allow_caller_tags`` is false. Validated with the
    caller-tag rules (collector/cost_attribution.py), but a bad tag is
    refused here instead of being dropped.

Provider objects (#343, migration 081): with pooled credentials, every key
on the same provider account could list, read and delete the files,
batches, stored responses, fine-tuning jobs, ... another key created. The
gateway records which key created each object
(``virtual_key_objects``, POST /api/v1/virtual-keys/objects) and asks for
owners before it lets a key reach one (POST
/api/v1/virtual-keys/objects/lookup), both with the resolution ingest key.
A key's ``object_scope`` is ``key`` (default: only its own objects) or
``pool`` (every object its credentials reach, including objects created
outside the gateway or before ownership was recorded: the pool's admin
key). One owner per (tenant, object id), first writer wins; an admin can
assign or reassign an object to a key (``assign_object``), or move every
object of one key to another key of the tenant whose pool reaches them
(``reassign_objects``: after a rotation, or before or after deleting the
old key). Deleting a key keeps its rows (migration 083), so its objects
stay unreachable to every other ``key``-scoped key and cannot be claimed
(fail closed) until an admin moves them. Rows can be purged after a
per-tenant retention period (opt-in, collector.retention).

Storage buckets (#343, migration 084): Bedrock and Vertex AI uploads and
batches write into a storage bucket the caller names (``x-portkey-aws-s3-
bucket``, ``x-portkey-vertex-storage-bucket-name`` or the config fields), so
a ``key``-scoped key could write objects into any bucket its pool's
credentials reach. ``storage_buckets`` (``{"bedrock": "<s3 bucket>",
"vertex-ai": "<gcs bucket>"}``, NULL = not pinned) pins one bucket per
provider: the gateway then refuses another bucket (400) and uses the pinned
one when the caller names none. A provider left out is not pinned, as
before this migration. ``pool`` keys are never pinned.

Storage: ``key_hash`` is SHA-256 of the key (256 random bits after the
prefix, so a fast hash is safe and resolution needs no bcrypt) and
``key_hint`` its last four characters. The key is returned once, at issue.

Resolution (``resolve``, POST /api/v1/virtual-keys/resolve, ingest key with
``virtual-keys:resolve``): the gateway sends a key and gets its binding and
its pool's active credentials, decrypted. Each decrypt goes through
``credential_vault.get_credential`` (one ``inference_credential.use`` audit
row, purpose ``virtual_key:<id>``); decrypted keys are then kept in this
process for PS_VIRTUAL_KEY_CREDENTIAL_CACHE_SECONDS (default 300), keyed to
the row's ciphertext and data key so a rotation or rewrap is picked up at
once. A credential's status (disabled, expired) and the virtual key's
(revoked, expired, its principal disabled) are read from the database on
every resolve, so revocation reaches each gateway within its own cache TTL
(30 s).
"""

from __future__ import annotations

import fnmatch
import hashlib
import math
import re
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from db.models import (
    InferenceCredential,
    Principal,
    Project,
    Team,
    VirtualKey,
    VirtualKeyCredential,
    VirtualKeyObject,
    uuid7,
)
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from collector import audit_trail
from collector import cost_attribution as ca
from collector import credential_vault as cv
from collector.config import settings

KEY_PREFIX = "ps-vk-"
KEY_WARNING = "Save the key now. It will not be shown again."
TARGET_TYPE = "virtual_key"

ROUND_ROBIN = "round_robin"
LEAST_RECENTLY_LIMITED = "least_recently_limited"
STRATEGIES = (ROUND_ROBIN, LEAST_RECENTLY_LIMITED)

ACTIVE, EXPIRED, REVOKED = "active", "expired", "revoked"

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
MODEL_PATTERN_RE = re.compile(r"[A-Za-z0-9._:/@*?\[\]-]{1,200}")
MAX_VIRTUAL_KEYS_PER_TENANT = 1000
MAX_POOL_SIZE = 20
MAX_ALLOWED_MODELS = 100
RATE_LIMIT_KINDS = ("rpm", "tpm", "tpd", "concurrency")
# The gateway reads limits as safe integers (Number.isSafeInteger).
MAX_LIMIT = 2**53 - 1
BUDGET_WINDOWS = ("day", "week", "month")
BUDGET_MODES = ("warn", "downgrade", "block")
MAX_BUDGET_USD = 1e12
# Gateways cache a resolution (active or not) this long.
GATEWAY_CACHE_TTL_SECONDS = 30
# key: only the objects the key created; pool: every object its pool reaches.
OBJECT_SCOPE_KEY, OBJECT_SCOPE_POOL = "key", "pool"
OBJECT_SCOPES = (OBJECT_SCOPE_KEY, OBJECT_SCOPE_POOL)
# Provider object ids as the gateway returns them: printable ASCII, no
# spaces (Bedrock batch ids are URL-encoded ARNs).
OBJECT_ID_RE = re.compile(r"[\x21-\x7e]{1,512}")
OBJECT_TYPE_RE = re.compile(r"[a-z][a-z0-9_.]{0,63}")
PROVIDER_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
MAX_OBJECTS_PER_CALL = 500
# Providers whose uploads and batches write to a bucket the caller names.
BUCKET_PROVIDERS = ("bedrock", "vertex-ai")
# S3 and GCS bucket names: lower-case letters, digits, dots, hyphens (and
# underscores on GCS), 3-63 characters, starting and ending with a letter
# or digit. Dotted GCS names may be longer (222): allowed up to that.
BUCKET_RE = re.compile(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]")


def _utcnow() -> datetime:
    return datetime.now(UTC)


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def key_hint(key: str) -> str:
    return key[-4:]


# ──────────────────────────────────────────────────────────────────────
# Validation
# ──────────────────────────────────────────────────────────────────────


def validate_name(value: str) -> str:
    name = value.strip()
    if not NAME_RE.fullmatch(name):
        raise ValueError(
            "name must be 1-128 characters from A-Z a-z 0-9 . _ -, starting with a "
            "letter or digit"
        )
    return name


def validate_strategy(value: str) -> str:
    if value not in STRATEGIES:
        raise ValueError(f"strategy must be one of {', '.join(STRATEGIES)}")
    return value


def validate_allowed_models(value: list[str] | None) -> list[str] | None:
    """None: any model. A list: at least one pattern."""
    if value is None:
        return None
    if not value:
        raise ValueError("allowed_models must not be empty (omit it or use null for any model)")
    if len(value) > MAX_ALLOWED_MODELS:
        raise ValueError(f"allowed_models takes at most {MAX_ALLOWED_MODELS} patterns")
    out: list[str] = []
    for item in value:
        pattern = item.strip() if isinstance(item, str) else ""
        if not MODEL_PATTERN_RE.fullmatch(pattern):
            raise ValueError(
                "each allowed_models entry is a model name or glob of 1-200 characters "
                "from A-Z a-z 0-9 . _ : / @ - * ? [ ]"
            )
        if pattern not in out:
            out.append(pattern)
    return out


def validate_rate_limits(value: dict | None) -> dict | None:
    """None: no limits of its own. Else a positive integer for at least
    one of rpm, tpm, tpd, concurrency (unset or null entries dropped)."""
    if value is None:
        return None
    unknown = sorted(set(value) - set(RATE_LIMIT_KINDS))
    if unknown:
        raise ValueError(f"rate_limits: unknown keys {unknown}")
    out: dict = {}
    for kind in RATE_LIMIT_KINDS:
        v = value.get(kind)
        if v is None:
            continue
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= MAX_LIMIT:
            raise ValueError(f"rate_limits.{kind} must be a positive integer")
        out[kind] = v
    if not out:
        raise ValueError(
            "rate_limits needs at least one of rpm, tpm, tpd, concurrency "
            "(use null for no limits)"
        )
    return out


def validate_budget(value: dict | None) -> dict | None:
    """None: no budget of its own. Else a budget.v1 entry without id, scope
    and subject (schemas/budget/): window, exactly one of limit_usd and
    limit_tokens, mode, and warn_at in (0, 1] (default 0.8). A token budget
    cannot downgrade."""
    if value is None:
        return None
    unknown = sorted(set(value) - {"window", "limit_usd", "limit_tokens", "mode", "warn_at"})
    if unknown:
        raise ValueError(f"budget: unknown keys {unknown}")
    window = value.get("window")
    if window not in BUDGET_WINDOWS:
        raise ValueError(f"budget.window must be one of {', '.join(BUDGET_WINDOWS)}")
    mode = value.get("mode")
    if mode not in BUDGET_MODES:
        raise ValueError(f"budget.mode must be one of {', '.join(BUDGET_MODES)}")
    usd, tokens = value.get("limit_usd"), value.get("limit_tokens")
    if (usd is None) == (tokens is None):
        raise ValueError("budget needs exactly one of limit_usd, limit_tokens")
    out: dict = {"window": window, "mode": mode}
    if usd is not None:
        if (
            isinstance(usd, bool)
            or not isinstance(usd, int | float)
            or not math.isfinite(usd)
            or not 0 <= usd <= MAX_BUDGET_USD
        ):
            raise ValueError("budget.limit_usd must be a number from 0 to 1e12")
        out["limit_usd"] = usd
    else:
        if isinstance(tokens, bool) or not isinstance(tokens, int) or not 0 <= tokens <= MAX_LIMIT:
            raise ValueError("budget.limit_tokens must be a non-negative integer")
        if mode == "downgrade":
            raise ValueError('a token budget\'s mode must be "warn" or "block"')
        out["limit_tokens"] = tokens
    warn_at = value.get("warn_at")
    if warn_at is not None:
        if (
            isinstance(warn_at, bool)
            or not isinstance(warn_at, int | float)
            or not math.isfinite(warn_at)
            or not 0 < warn_at <= 1
        ):
            raise ValueError("budget.warn_at must be in (0, 1]")
        out["warn_at"] = warn_at
    return out


def validate_object_scope(value: str) -> str:
    if value not in OBJECT_SCOPES:
        raise ValueError(f"object_scope must be one of {', '.join(OBJECT_SCOPES)}")
    return value


def _valid_s3_bucket(bucket: str) -> bool:
    """S3 general-purpose bucket naming rules on top of BUCKET_RE: at most
    63 characters, no ``_``, no ``.-`` / ``-.``, none of the reserved
    prefixes and suffixes."""
    return not (
        len(bucket) > 63
        or "_" in bucket
        or ".-" in bucket
        or "-." in bucket
        or bucket.startswith(("xn--", "sthree-", "amzn-s3-demo-"))
        or bucket.endswith(("-s3alias", "--ol-s3", ".mrap", "--x-s3", "--table-s3"))
    )


def check_storage_buckets_scope(object_scope: str, storage_buckets: dict | None) -> None:
    """A pool key is never pinned: refuse a pin on one rather than store a
    setting the gateway would ignore."""
    if storage_buckets and object_scope == OBJECT_SCOPE_POOL:
        raise ValueError("storage_buckets cannot be set on a key with object_scope pool")


def validate_storage_buckets(value: dict | None) -> dict | None:
    """None or {}: no bucket pinned. Else ``{provider: bucket}`` for
    providers in BUCKET_PROVIDERS, each a valid S3 / GCS bucket name (no
    ``..``, not an IP address, no scheme or path): the gateway compares the
    caller's bucket with it exactly."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("storage_buckets must be an object of provider: bucket")  # noqa: TRY004
    out: dict[str, str] = {}
    for provider, bucket in value.items():
        if provider not in BUCKET_PROVIDERS:
            raise ValueError(
                f"storage_buckets: provider must be one of {', '.join(BUCKET_PROVIDERS)}"
            )
        if (
            not isinstance(bucket, str)
            or not BUCKET_RE.fullmatch(bucket)
            or ".." in bucket
            or re.fullmatch(r"\d+\.\d+\.\d+\.\d+", bucket)
            or (provider == "bedrock" and not _valid_s3_bucket(bucket))
        ):
            raise ValueError(
                f"storage_buckets.{provider} must be a bucket name: 3-63 characters from "
                "a-z 0-9 . - (and _ for vertex-ai), starting and ending with a letter or digit"
            )
        out[provider] = bucket
    return out or None


def validate_tags(value: dict | None) -> dict | None:
    """None or {}: no tags of the key's own. Else at most ca.MAX_TAGS cost
    tags under the same rules as X-PS-Tags (ca.parse_tags): keys trimmed and
    lower-cased, [a-z0-9_.:/-], 1-63 characters, not ``ps:``; values
    trimmed, [A-Za-z0-9_.:/@+ -], 1-128 characters. Unlike parse_tags, an
    invalid or repeated tag is an error, not silently dropped, so the
    stored tags are exactly what the gateway will stamp."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("tags must be an object of key: value strings")  # noqa: TRY004
    if len(value) > ca.MAX_TAGS:
        raise ValueError(f"tags takes at most {ca.MAX_TAGS} entries")
    out: dict[str, str] = {}
    for raw_key, raw_value in value.items():
        if not isinstance(raw_key, str) or not isinstance(raw_value, str):
            raise ValueError("tags must be an object of key: value strings")  # noqa: TRY004
        key = raw_key.strip().lower()
        val = raw_value.strip()
        if not ca.TAG_KEY_RE.fullmatch(key) or key.startswith(ca.RESERVED_TAG_PREFIX):
            raise ValueError(
                f"tag key {raw_key[:70]!r} must be 1-63 characters from a-z 0-9 _ . : / -, "
                "starting with a letter or digit, and must not start with ps:"
            )
        if not ca.TAG_VALUE_RE.fullmatch(val):
            raise ValueError(
                f"tag {key!r}: the value must be 1-128 characters from "
                "A-Z a-z 0-9 _ . : / @ + - and space"
            )
        if key in out:
            raise ValueError(f"tag {key!r} is given twice")
        out[key] = val
    return out or None


def validate_expires_at(value: datetime | None, now: datetime | None = None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        raise ValueError("expires_at must include a time zone")
    if value <= (now or _utcnow()):
        raise ValueError("expires_at must be in the future")
    return value


def model_allowed(patterns: list[str] | None, model: str) -> bool:
    """Same rule as the gateway (psVirtualKeys/pool.ts modelAllowed)."""
    if patterns is None:
        return True
    return any(fnmatch.fnmatchcase(model, p) for p in patterns)


# ──────────────────────────────────────────────────────────────────────
# Records
# ──────────────────────────────────────────────────────────────────────


def status(row: VirtualKey, now: datetime | None = None) -> str:
    if row.revoked_at is not None:
        return REVOKED
    if row.expires_at is not None and row.expires_at <= (now or _utcnow()):
        return EXPIRED
    return ACTIVE


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _sid(value: UUID | None) -> str | None:
    return str(value) if value else None


def _json_or_none(value: dict | None) -> dict | None:
    return dict(value) if value else None


def serialize(
    row: VirtualKey, pool: list[InferenceCredential], now: datetime | None = None
) -> dict:
    """Public view: never the key or its hash."""
    return {
        "id": str(row.id),
        "name": row.name,
        "key_hint": row.key_hint,
        "status": status(row, now),
        "team_id": _sid(row.team_id),
        "project_id": _sid(row.project_id),
        "principal_id": _sid(row.principal_id),
        "allowed_models": list(row.allowed_models) if row.allowed_models is not None else None,
        "strategy": row.strategy,
        "object_scope": getattr(row, "object_scope", None) or OBJECT_SCOPE_KEY,
        "rate_limits": _json_or_none(row.rate_limits),
        "budget": _json_or_none(row.budget),
        "tags": _json_or_none(row.tags),
        "allow_caller_tags": row.allow_caller_tags is not False,
        "storage_buckets": _json_or_none(getattr(row, "storage_buckets", None)),
        "credentials": [
            {
                "id": str(c.id),
                "provider": c.provider,
                "label": c.label,
                "key_fingerprint": c.key_fingerprint,
                "status": cv.status(c, now),
            }
            for c in pool
        ],
        "created_by": row.created_by,
        "expires_at": _iso(row.expires_at),
        "revoked_at": _iso(row.revoked_at),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "last_resolved_at": _iso(row.last_resolved_at),
    }


async def find(
    db: AsyncSession, tenant_id: UUID, key_id: UUID, *, for_update: bool = False
) -> VirtualKey | None:
    """The tenant's key. ``for_update`` locks its row first: every change to
    a key's pool (PATCH) and every bulk object move (``reassign_objects``)
    takes this lock, so a move's reachability check cannot race a pool
    change."""
    q = select(VirtualKey).where(VirtualKey.tenant_id == tenant_id, VirtualKey.id == key_id)
    if for_update:
        q = q.with_for_update().execution_options(populate_existing=True)
    return (await db.execute(q)).scalar_one_or_none()


async def list_keys(db: AsyncSession, tenant_id: UUID) -> list[VirtualKey]:
    return list(
        (
            await db.execute(
                select(VirtualKey)
                .where(VirtualKey.tenant_id == tenant_id)
                .order_by(VirtualKey.name)
            )
        ).scalars()
    )


async def pool(db: AsyncSession, tenant_id: UUID, key_id: UUID) -> list[InferenceCredential]:
    """The key's credentials, in pool order."""
    return list(
        (
            await db.execute(
                select(InferenceCredential)
                .join(
                    VirtualKeyCredential,
                    VirtualKeyCredential.credential_id == InferenceCredential.id,
                )
                .where(
                    VirtualKeyCredential.tenant_id == tenant_id,
                    VirtualKeyCredential.virtual_key_id == key_id,
                    InferenceCredential.tenant_id == tenant_id,
                )
                .order_by(VirtualKeyCredential.position, VirtualKeyCredential.id)
            )
        ).scalars()
    )


async def pools(
    db: AsyncSession, tenant_id: UUID, key_ids: list[UUID]
) -> dict[UUID, list[InferenceCredential]]:
    out: dict[UUID, list[InferenceCredential]] = {k: [] for k in key_ids}
    if not key_ids:
        return out
    rows = (
        await db.execute(
            select(VirtualKeyCredential.virtual_key_id, InferenceCredential)
            .join(
                InferenceCredential,
                VirtualKeyCredential.credential_id == InferenceCredential.id,
            )
            .where(
                VirtualKeyCredential.tenant_id == tenant_id,
                VirtualKeyCredential.virtual_key_id.in_(key_ids),
                InferenceCredential.tenant_id == tenant_id,
            )
            .order_by(VirtualKeyCredential.position, VirtualKeyCredential.id)
        )
    ).all()
    for key_id, cred in rows:
        out[key_id].append(cred)
    return out


async def name_taken(
    db: AsyncSession, tenant_id: UUID, name: str, exclude: UUID | None = None
) -> bool:
    q = select(VirtualKey.id).where(VirtualKey.tenant_id == tenant_id, VirtualKey.name == name)
    if exclude is not None:
        q = q.where(VirtualKey.id != exclude)
    return (await db.execute(q)).first() is not None


async def count(db: AsyncSession, tenant_id: UUID) -> int:
    return (
        await db.execute(
            select(func.count()).select_from(VirtualKey).where(VirtualKey.tenant_id == tenant_id)
        )
    ).scalar_one()


async def check_credentials(
    db: AsyncSession, tenant_id: UUID, credential_ids: list[UUID]
) -> list[UUID]:
    """Deduplicated, in the order given; every id must be one of the
    tenant's credentials. Raises ValueError."""
    ids = list(dict.fromkeys(credential_ids))
    if not ids:
        raise ValueError("credential_ids must name at least one inference credential")
    if len(ids) > MAX_POOL_SIZE:
        raise ValueError(f"a pool takes at most {MAX_POOL_SIZE} credentials")
    found = set(
        (
            await db.execute(
                select(InferenceCredential.id).where(
                    InferenceCredential.tenant_id == tenant_id,
                    InferenceCredential.id.in_(ids),
                )
            )
        ).scalars()
    )
    missing = [str(i) for i in ids if i not in found]
    if missing:
        raise ValueError(f"unknown inference credential(s): {', '.join(missing)}")
    return ids


async def set_pool(
    db: AsyncSession, tenant_id: UUID, key_id: UUID, credential_ids: list[UUID]
) -> None:
    """Replace the pool (ids already checked by ``check_credentials``)."""
    await db.execute(
        delete(VirtualKeyCredential).where(
            VirtualKeyCredential.tenant_id == tenant_id,
            VirtualKeyCredential.virtual_key_id == key_id,
        )
    )
    for position, cred_id in enumerate(credential_ids):
        db.add(
            VirtualKeyCredential(
                tenant_id=tenant_id,
                virtual_key_id=key_id,
                credential_id=cred_id,
                position=position,
            )
        )


@dataclass(frozen=True)
class Binding:
    team_id: UUID | None
    project_id: UUID | None
    principal_id: UUID | None


async def check_binding(
    db: AsyncSession,
    tenant_id: UUID,
    team_id: UUID | None,
    project_id: UUID | None,
    principal_id: UUID | None,
) -> Binding:
    """Every id must exist in the tenant; a project implies its team (a
    different team is refused); the principal must be enabled. Raises
    ValueError."""
    if project_id is not None:
        project = (
            await db.execute(
                select(Project).where(Project.tenant_id == tenant_id, Project.id == project_id)
            )
        ).scalar_one_or_none()
        if project is None:
            raise ValueError("project_id names no project of this tenant")
        if team_id is not None and team_id != project.team_id:
            raise ValueError("project_id belongs to another team than team_id")
        team_id = project.team_id
    elif team_id is not None:
        found = (
            await db.execute(select(Team.id).where(Team.tenant_id == tenant_id, Team.id == team_id))
        ).first()
        if found is None:
            raise ValueError("team_id names no team of this tenant")
    if principal_id is not None:
        principal = (
            await db.execute(
                select(Principal).where(
                    Principal.tenant_id == tenant_id, Principal.id == principal_id
                )
            )
        ).scalar_one_or_none()
        if principal is None:
            raise ValueError("principal_id names no principal of this tenant")
        if principal.disabled_at is not None:
            raise ValueError("principal_id names a disabled principal")
    return Binding(team_id, project_id, principal_id)


async def create(
    db: AsyncSession,
    tenant_id: UUID,
    *,
    name: str,
    binding: Binding,
    credential_ids: list[UUID],
    allowed_models: list[str] | None,
    strategy: str,
    expires_at: datetime | None,
    created_by: str | None,
    rate_limits: dict | None = None,
    budget: dict | None = None,
    object_scope: str = OBJECT_SCOPE_KEY,
    tags: dict | None = None,
    allow_caller_tags: bool = True,
    storage_buckets: dict | None = None,
) -> tuple[VirtualKey, str]:
    """Add a key and its pool (inputs already validated). Returns the row
    and the plaintext key. Does not commit."""
    plaintext = generate_key()
    row = VirtualKey(
        tenant_id=tenant_id,
        name=name,
        key_hash=hash_key(plaintext),
        key_hint=key_hint(plaintext),
        team_id=binding.team_id,
        project_id=binding.project_id,
        principal_id=binding.principal_id,
        allowed_models=allowed_models,
        strategy=strategy,
        rate_limits=rate_limits,
        budget=budget,
        object_scope=object_scope,
        tags=tags,
        allow_caller_tags=allow_caller_tags,
        storage_buckets=storage_buckets,
        created_by=created_by,
        expires_at=expires_at,
        created_at=_utcnow(),
    )
    db.add(row)
    await db.flush()
    await set_pool(db, tenant_id, row.id, credential_ids)
    return row, plaintext


# ──────────────────────────────────────────────────────────────────────
# Decrypted credential cache (resolution only)
# ──────────────────────────────────────────────────────────────────────


class CredentialCache:
    """Decrypted keys by (tenant, credential id), valid while the row's
    ciphertext and wrapped data key are unchanged and the entry is younger
    than the TTL. Process memory only; never logged or serialised."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[UUID, UUID], tuple[str, str, float, str]] = {}

    @staticmethod
    def _version(row: InferenceCredential) -> str:
        return hashlib.sha256(
            f"{row.sealed_key}\x00{row.wrapped_dek}\x00{row.kek_ref}".encode()
        ).hexdigest()

    def get(self, row: InferenceCredential, ttl: float) -> str | None:
        if ttl <= 0:
            return None
        key = (row.tenant_id, row.id)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            version, _, stored_at, secret = entry
            if version != self._version(row) or time.monotonic() - stored_at > ttl:
                del self._entries[key]
                return None
            return secret

    def put(self, row: InferenceCredential, secret: str, ttl: float) -> None:
        if ttl <= 0:
            return
        with self._lock:
            self._entries[(row.tenant_id, row.id)] = (
                self._version(row),
                row.provider,
                time.monotonic(),
                secret,
            )

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_cache = CredentialCache()


def credential_cache() -> CredentialCache:
    return _cache


# ──────────────────────────────────────────────────────────────────────
# Resolution (gateway)
# ──────────────────────────────────────────────────────────────────────


def _inactive(reason: str) -> dict:
    return {"active": False, "reason": reason, "cache_ttl_seconds": GATEWAY_CACHE_TTL_SECONDS}


async def resolve(
    db: AsyncSession,
    tenant_id: UUID,
    key: str,
    *,
    actor: audit_trail.Actor,
    now: datetime | None = None,
) -> dict:
    """The gateway's view of ``key`` in ``tenant_id``: inactive (with a
    reason: not_found, revoked, expired, principal_disabled) or its binding
    and the pool's usable credentials, decrypted, in pool order. Writes an
    ``inference_credential.use`` audit row per decrypt (not per cache hit)
    and sets ``last_resolved_at``. Does not commit: commit soon after, also
    when the result is inactive or a credential was refused, to keep the
    audit rows."""
    now = now or _utcnow()
    if not key.startswith(KEY_PREFIX) or len(key) > 200:
        return _inactive("not_found")
    row = (
        await db.execute(
            select(VirtualKey).where(
                VirtualKey.tenant_id == tenant_id, VirtualKey.key_hash == hash_key(key)
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return _inactive("not_found")
    state = status(row, now)
    if state != ACTIVE:
        return _inactive(state)
    if row.principal_id is not None:
        disabled = (
            await db.execute(
                select(Principal.disabled_at).where(
                    Principal.tenant_id == tenant_id, Principal.id == row.principal_id
                )
            )
        ).first()
        if disabled is None or disabled[0] is not None:
            return _inactive("principal_disabled")

    team_id = row.team_id
    if row.project_id is not None:
        # The project's current team: a project moved to another team
        # (collector/rbac_admin.py) takes its keys' attribution with it.
        current = (
            await db.execute(
                select(Project.team_id).where(
                    Project.tenant_id == tenant_id, Project.id == row.project_id
                )
            )
        ).first()
        if current is not None:
            team_id = current[0]

    ttl = float(settings.virtual_key_credential_cache_seconds)
    credentials: list[dict] = []
    unavailable: list[dict] = []
    for cred in await pool(db, tenant_id, row.id):
        cred_status = cv.status(cred, now)
        if cred_status != cv.ACTIVE:
            unavailable.append({"id": str(cred.id), "reason": cred_status})
            continue
        secret = _cache.get(cred, ttl)
        if secret is None:
            try:
                opened = await cv.get_credential(
                    db, tenant_id, cred.id, actor=actor, purpose=f"virtual_key:{row.id}", now=now
                )
            except cv.CredentialUnavailable as exc:
                unavailable.append({"id": str(cred.id), "reason": exc.reason})
                continue
            secret = opened.secret.get_secret_value()
            _cache.put(cred, secret, ttl)
        credentials.append(
            {
                "id": str(cred.id),
                "provider": cred.provider,
                "label": cred.label,
                "key_fingerprint": cred.key_fingerprint,
                "api_key": secret,
            }
        )
    row.last_resolved_at = now
    return {
        "active": True,
        "cache_ttl_seconds": GATEWAY_CACHE_TTL_SECONDS,
        "virtual_key": {
            "id": str(row.id),
            "name": row.name,
            "team_id": _sid(team_id),
            "project_id": _sid(row.project_id),
            "principal_id": _sid(row.principal_id),
            # The pseudonymous user id the gateway reports for calls made
            # with this key when it has no OIDC subject; the collector
            # hashes it like any user_id (collector/user_identity.py).
            "user_id": f"principal:{row.principal_id}" if row.principal_id else None,
            "allowed_models": (
                list(row.allowed_models) if row.allowed_models is not None else None
            ),
            "strategy": row.strategy,
            "expires_at": _iso(row.expires_at),
            # Enforced by the gateway on this key's id (psRateLimit rule
            # `virtual-key`, psBudget budget `virtual-key`).
            "rate_limits": _json_or_none(row.rate_limits),
            "budget": _json_or_none(row.budget),
            # Which provider objects the gateway lets the key reach (#343):
            # "key" (its own) or "pool" (all its pool reaches).
            "object_scope": row.object_scope or OBJECT_SCOPE_KEY,
            # Cost tags the gateway stamps on every call made with this key
            # (X-PS-Tags), over the caller's: the caller's other tags are
            # merged in after them, or dropped when allow_caller_tags is
            # false (psVirtualKeys/tags.ts).
            "tags": _json_or_none(row.tags),
            "allow_caller_tags": row.allow_caller_tags is not False,
            # The bucket per provider a key-scoped key's Bedrock / Vertex AI
            # uploads and batches must use (psVirtualKeys/buckets.ts);
            # null: not pinned.
            "storage_buckets": _json_or_none(row.storage_buckets),
        },
        "credentials": credentials,
        "unavailable_credentials": unavailable,
    }


# ──────────────────────────────────────────────────────────────────────
# Provider object ownership (gateway; admin assignment)
# ──────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ObjectRef:
    object_id: str
    object_type: str
    provider: str | None = None
    credential_id: UUID | None = None


def validate_object_id(value: str) -> str:
    if not isinstance(value, str) or not OBJECT_ID_RE.fullmatch(value):
        raise ValueError("object ids are 1-512 printable ASCII characters without spaces")
    return value


def validate_object_ref(
    object_id: str,
    object_type: str,
    provider: str | None = None,
    credential_id: UUID | None = None,
) -> ObjectRef:
    validate_object_id(object_id)
    if not OBJECT_TYPE_RE.fullmatch(object_type or ""):
        raise ValueError("object_type must be 1-64 characters from a-z 0-9 _ . starting with a letter")
    if provider is not None:
        provider = provider.strip().lower()
        if not PROVIDER_RE.fullmatch(provider):
            raise ValueError("provider must be 1-64 characters from a-z 0-9 . _ -")
    return ObjectRef(object_id, object_type, provider, credential_id)


async def owners(db: AsyncSession, tenant_id: UUID, object_ids: list[str]) -> dict[str, str]:
    """The owning virtual key id of each known object id (unknown ids are
    left out)."""
    if not object_ids:
        return {}
    rows = await db.execute(
        select(VirtualKeyObject.object_id, VirtualKeyObject.virtual_key_id).where(
            VirtualKeyObject.tenant_id == tenant_id,
            VirtualKeyObject.object_id.in_(sorted(set(object_ids))),
        )
    )
    return {oid: str(kid) for oid, kid in rows.all()}


async def record_objects(
    db: AsyncSession, tenant_id: UUID, key_id: UUID, refs: list[ObjectRef]
) -> dict[str, str] | None:
    """Record ``key_id`` as the owner of each object that has none yet (first
    writer wins: an object another key owns keeps its owner). Returns the
    owner of every object after the write, or None when the key is not in
    this tenant. Does not commit."""
    if await find(db, tenant_id, key_id) is None:
        return None
    if refs:
        now = _utcnow()
        await db.execute(
            pg_insert(VirtualKeyObject)
            .values(
                [
                    {
                        "id": uuid7(),
                        "tenant_id": tenant_id,
                        "virtual_key_id": key_id,
                        "object_id": r.object_id,
                        "object_type": r.object_type,
                        "provider": r.provider,
                        "credential_id": r.credential_id,
                        "created_at": now,
                    }
                    for r in {r.object_id: r for r in refs}.values()
                ]
            )
            .on_conflict_do_nothing(constraint="uq_virtual_key_objects_object")
        )
    return await owners(db, tenant_id, [r.object_id for r in refs])


async def list_objects(
    db: AsyncSession, tenant_id: UUID, key_id: UUID, limit: int = 100
) -> list[VirtualKeyObject]:
    rows = await db.execute(
        select(VirtualKeyObject)
        .where(VirtualKeyObject.tenant_id == tenant_id, VirtualKeyObject.virtual_key_id == key_id)
        .order_by(VirtualKeyObject.created_at.desc(), VirtualKeyObject.id.desc())
        .limit(limit)
    )
    return list(rows.scalars())


async def assign_object(
    db: AsyncSession, tenant_id: UUID, key_id: UUID, ref: ObjectRef, *, reassign: bool
) -> tuple[VirtualKeyObject, str | None]:
    """Make ``key_id`` the owner of ``ref`` (an admin assignment, for objects
    created outside the gateway or before ownership was recorded). Returns
    the row and the previous owner's id (None when it had none). Raises
    LookupError when the object belongs to another key and ``reassign`` is
    false. Does not commit."""
    row = (
        await db.execute(
            select(VirtualKeyObject).where(
                VirtualKeyObject.tenant_id == tenant_id,
                VirtualKeyObject.object_id == ref.object_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        row = VirtualKeyObject(
            tenant_id=tenant_id,
            virtual_key_id=key_id,
            object_id=ref.object_id,
            object_type=ref.object_type,
            provider=ref.provider,
            created_at=_utcnow(),
        )
        db.add(row)
        await db.flush()
        return row, None
    previous = str(row.virtual_key_id)
    if row.virtual_key_id != key_id and not reassign:
        raise LookupError(previous)
    row.virtual_key_id = key_id
    row.object_type = ref.object_type
    if ref.provider is not None:
        row.provider = ref.provider
    await db.flush()
    return row, previous


# How reassign_objects checks that the target key can reach the objects:
# credential: an object recorded with the pool credential that created it
# needs that credential in the target's pool, one recorded with only a
# provider needs a credential of that provider; provider: a credential of
# the object's provider is enough (a pool rebuilt on new credentials for
# the same provider accounts). Objects recorded with neither always move.
MATCH_CREDENTIAL, MATCH_PROVIDER = "credential", "provider"
MATCHES = (MATCH_CREDENTIAL, MATCH_PROVIDER)


class ReassignRefused(Exception):
    """The target key cannot take the objects (detail says why)."""


async def has_objects(db: AsyncSession, tenant_id: UUID, key_id: UUID) -> bool:
    return (
        await db.execute(
            select(VirtualKeyObject.id)
            .where(VirtualKeyObject.tenant_id == tenant_id, VirtualKeyObject.virtual_key_id == key_id)
            .limit(1)
        )
    ).first() is not None


async def count_objects(db: AsyncSession, tenant_id: UUID, key_id: UUID) -> int:
    return (
        await db.execute(
            select(func.count())
            .select_from(VirtualKeyObject)
            .where(VirtualKeyObject.tenant_id == tenant_id, VirtualKeyObject.virtual_key_id == key_id)
        )
    ).scalar_one()


async def reassign_objects(
    db: AsyncSession,
    tenant_id: UUID,
    from_key_id: UUID,
    to_key_id: UUID,
    *,
    match: str = MATCH_CREDENTIAL,
    now: datetime | None = None,
) -> int:
    """Move every object ``from_key_id`` owns to ``to_key_id`` (after a
    rotation, or before or after deleting the first key: a deleted key's
    rows are kept, migration 083). Both are read in ``tenant_id`` only; the
    source may be a deleted key, the target must be an active key of the
    tenant. All or nothing: raises ReassignRefused when the target is not
    active or its pool cannot reach every object (``match``), LookupError
    when the target is not in the tenant, ValueError on bad input. Returns
    how many objects moved. Does not commit."""
    if match not in MATCHES:
        raise ValueError(f"match must be one of {', '.join(MATCHES)}")
    if from_key_id == to_key_id:
        raise ValueError("the target key must differ from the source key")
    # Lock both keys, in a fixed (sorted) order so crosswise moves (A to B
    # while B to A, or a delete with reassign) cannot deadlock. PATCH takes
    # the same lock before it changes a pool, so the target's pool read
    # below holds until this transaction ends. A deleted source has no row.
    target = None
    for kid in sorted({from_key_id, to_key_id}):
        row = await find(db, tenant_id, kid, for_update=True)
        if kid == to_key_id:
            target = row
    if target is None:
        raise LookupError(str(to_key_id))
    now = now or _utcnow()
    if status(target, now) != ACTIVE:
        raise ReassignRefused(f"the target key is {status(target, now)}")
    # Only credentials the gateway would serve (not disabled, not expired).
    creds = [
        c
        for c in await pool(db, tenant_id, to_key_id)
        if c.disabled_at is None and (c.expires_at is None or c.expires_at > now)
    ]
    cred_ids = {c.id for c in creds}
    providers = {(c.provider or "").lower() for c in creds}
    # Move and check in one statement (UPDATE ... RETURNING), inside a
    # savepoint: rows recorded for the source while this runs are either
    # moved and checked here or left with the source; never moved unchecked.
    # Raising inside the block rolls the savepoint (and only it) back.
    # Aggregated in the database (WITH moved AS (UPDATE ... RETURNING)
    # ... GROUP BY), so a large key is not loaded row by row.
    async with db.begin_nested():
        moved_cte = (
            update(VirtualKeyObject)
            .where(
                VirtualKeyObject.tenant_id == tenant_id,
                VirtualKeyObject.virtual_key_id == from_key_id,
            )
            .values(virtual_key_id=to_key_id)
            .returning(VirtualKeyObject.credential_id, VirtualKeyObject.provider)
            .cte("moved")
        )
        groups = (
            await db.execute(
                select(moved_cte.c.credential_id, moved_cte.c.provider, func.count()).group_by(
                    moved_cte.c.credential_id, moved_cte.c.provider
                )
            )
        ).all()
        total = sum(n for _, _, n in groups)
        unreachable = 0
        for cred_id, provider, n in groups:
            if match == MATCH_CREDENTIAL and cred_id is not None:
                ok = cred_id in cred_ids
            elif provider is not None:
                ok = provider.lower() in providers
            else:
                # Recorded with neither (an admin assignment without provider).
                ok = True
            if not ok:
                unreachable += n
        if unreachable:
            hint = " (or set match to provider)" if match == MATCH_CREDENTIAL else ""
            raise ReassignRefused(
                f"{unreachable} object(s) were made with credentials the target key's "
                f"pool does not hold or does not serve{hint}"
            )
    return total


def serialize_object(row: VirtualKeyObject) -> dict:
    return {
        "object_id": row.object_id,
        "object_type": row.object_type,
        "provider": row.provider,
        "virtual_key_id": str(row.virtual_key_id),
        "credential_id": _sid(row.credential_id),
        "created_at": _iso(row.created_at),
    }
