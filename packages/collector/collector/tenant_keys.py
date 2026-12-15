"""Tenant ingest keys: issue, rotate with a grace window, revoke.

Keys live in ``tenant_api_keys`` (one row per key, stable ``id``), hashed
like the legacy key (db/api_keys.py): a SHA-256 lookup prefix and a bcrypt
hash. The plaintext is returned once, by issue and rotate.

Legacy keys
-----------
Before this table a tenant had one key, on ``tenants.api_key_prefix`` /
``api_key_hash`` (still written by the demo seed and older fixtures). They
keep working: auth checks this table first and then the tenant row. A
legacy key is moved into this table, under the name ``legacy-ingest-key``
and ``origin = 'legacy'``, by migration 022, or for a key written to the
tenant row later by the first key *write* for that tenant (issuing a key,
``adopt_legacy_key``), so it can be listed, rotated and revoked like any
other. Listing keys never writes: until then the list does not show it. Moving clears the tenant-row columns, so a revoked
key cannot come back through the fallback. The key itself does not change.

Scopes (#341)
-------------
Each key carries scopes (``tenant_api_keys.scopes``, ``KEY_SCOPES``):
``ingest:write`` (the /ingest routes and OTLP/Kong/MCP/learner/feedback
ingest), ``registry:read`` (the /api/v1/registry reads and
/telemetry/loss), ``registry:attest`` (POST attestations) and
``policy:read`` (the gateway's policy pull, GET /api/v1/policy/effective,
#340). Keys that existed before migration 037, and a legacy key on the
tenant row, hold the first three (``ALL_KEY_SCOPES``), so nothing breaks on
upgrade; holding them is what makes a key "full". ``policy:read`` is never
granted implicitly (not by migration, not to a legacy key): the compiled
policy names the tenant's teams, projects and identity-provider groups, and
ingest keys also live in SDK clients, so the gateway's key is issued with it
explicitly. ``virtual-keys:resolve`` (#343, POST
/api/v1/virtual-keys/resolve) returns decrypted inference keys to the
gateway; like ``policy:read`` it is never granted implicitly and is meant
for the gateway's key only. ``ingest:gateway-attested`` (#347) grants no
route: it marks the gateway's telemetry key, so the collector trusts the
``virtual_key_id`` its usage events carry (collector/
virtual_key_tag_restamp.py) without that key also decrypting credential
pools; a key holding ``virtual-keys:resolve`` is trusted the same way, for
gateways that send telemetry with their resolver key. Like the two above it
is never granted implicitly. A key issued since holds
``ingest:write`` unless more are asked for. Only a key holding every scope
can act on the tenant admin API (collector.admin_auth), because that is
what an ingest key could do before scopes existed.

Validity
--------
A key authenticates when it is not revoked, not past ``expires_at``, and
either is the current key or is the previous key of a rotation whose grace
window (``previous_expires_at``) has not ended.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from db.api_keys import api_key_lookup_prefix, hash_api_key
from db.models import CredentialCreator, Tenant, TenantApiKey
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

KEY_PREFIX = "ps-ik-"
LEGACY_KEY_NAME = "legacy-ingest-key"
# Longest rotation grace window, as for webhook secrets.
MAX_ROTATION_GRACE = timedelta(days=7)
KEY_WARNING = "Save the key now. It will not be shown again."

STATUSES = ("active", "expired", "revoked")

# Ingest key scopes (#341). Order is the order shown in docs and errors.
INGEST_WRITE = "ingest:write"
REGISTRY_READ = "registry:read"
REGISTRY_ATTEST = "registry:attest"
POLICY_READ = "policy:read"
VIRTUAL_KEYS_RESOLVE = "virtual-keys:resolve"
INGEST_GATEWAY_ATTESTED = "ingest:gateway-attested"
# credential_creators.credential_type for ingest keys (#396).
CREDENTIAL_TYPE = "tenant_api_key"

KEY_SCOPES: dict[str, str] = {
    INGEST_WRITE: "Send usage, OTLP, Kong, MCP, learner and feedback events",
    REGISTRY_READ: "Read the tenant registry (/api/v1/registry) and /telemetry/loss",
    REGISTRY_ATTEST: "Record attestations on registry assets",
    POLICY_READ: (
        "Read the tenant's compiled governance policy (GET /api/v1/policy/effective); "
        "the gateway's policy pull credential"
    ),
    VIRTUAL_KEYS_RESOLVE: (
        "Resolve gateway virtual keys to their binding and decrypted credential "
        "pool (POST /api/v1/virtual-keys/resolve); the gateway's credential only"
    ),
    INGEST_GATEWAY_ATTESTED: (
        "Mark the gateway's telemetry key: the collector trusts the virtual key id "
        "its usage events carry (re-stamping pinned cost tags); grants no route"
    ),
}
# Keys whose usage events' virtual_key_id the collector trusts (#347).
GATEWAY_ATTESTED_SCOPES: frozenset[str] = frozenset({INGEST_GATEWAY_ATTESTED, VIRTUAL_KEYS_RESOLVE})
# The scopes every key held before scopes existed (#341). A key holding
# all of them is a "full" key: it may reach the tenant admin API while
# PS_ADMIN_REQUIRE_SCOPED_TOKENS is off (collector.admin_auth). Frozen:
# scopes added later (policy:read, #340) do not change what "full" means.
ALL_KEY_SCOPES: frozenset[str] = frozenset({INGEST_WRITE, REGISTRY_READ, REGISTRY_ATTEST})
# What a legacy tenant-row key holds: the scopes from before #340, not
# policy:read or virtual-keys:resolve (issued explicitly, to the gateway's
# key only).
LEGACY_KEY_SCOPES: frozenset[str] = ALL_KEY_SCOPES
# What a newly issued key holds unless more are asked for.
DEFAULT_KEY_SCOPES: tuple[str, ...] = (INGEST_WRITE,)


def unknown_key_scopes(requested) -> list[str]:
    return sorted(set(requested) - set(KEY_SCOPES))


def ordered_scopes(scopes) -> list[str]:
    """Scopes in ``KEY_SCOPES`` order, without duplicates."""
    held = set(scopes or ())
    return [s for s in KEY_SCOPES if s in held]


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hint(plaintext: str) -> str:
    return plaintext[-4:]


def key_status(row, now: datetime | None = None) -> str:
    """'revoked', 'expired' or 'active' for a key or admin token row."""
    now = now or datetime.now(UTC)
    if row.revoked_at is not None:
        return "revoked"
    if row.expires_at is not None and row.expires_at <= now:
        return "expired"
    return "active"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def grace_ends_at(row: TenantApiKey, now: datetime | None = None) -> datetime | None:
    now = now or datetime.now(UTC)
    if (
        row.previous_key_hash
        and row.previous_expires_at
        and row.previous_expires_at > now
        and key_status(row, now) == "active"
    ):
        return row.previous_expires_at
    return None


def serialize_key(row: TenantApiKey) -> dict:
    """Metadata only: never the key or its hashes."""
    now = datetime.now(UTC)
    return {
        "id": str(row.id),
        "name": row.name,
        "key_hint": row.key_hint,
        "origin": row.origin or "api",
        "scopes": ordered_scopes(row.scopes),
        "status": key_status(row, now),
        # Set while the key replaced by the last rotation still authenticates.
        "rotation_grace_ends_at": _iso(grace_ends_at(row, now)),
        "created_at": _iso(row.created_at),
        "rotated_at": _iso(row.rotated_at),
        "expires_at": _iso(row.expires_at),
        "revoked_at": _iso(row.revoked_at),
    }


class DuplicateName(Exception):
    """A live key (or token) already has this name."""


class NotRotatable(Exception):
    """The key is revoked or expired."""


async def _name_taken(db: AsyncSession, tenant_id: UUID, name: str) -> bool:
    return (
        await db.execute(
            select(TenantApiKey.id).where(
                TenantApiKey.tenant_id == tenant_id,
                TenantApiKey.name == name,
                TenantApiKey.revoked_at.is_(None),
            )
        )
    ).first() is not None


async def adopt_legacy_key(db: AsyncSession, tenant_id: UUID) -> TenantApiKey | None:
    """Move the tenant row's legacy key into tenant_api_keys (see module doc).

    Returns the new row, or None when the tenant has no legacy key. Flushes;
    the caller commits.
    """
    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    if tenant is None or not tenant.api_key_hash or not tenant.api_key_prefix:
        return None
    name, n = LEGACY_KEY_NAME, 1
    while await _name_taken(db, tenant_id, name):
        n += 1
        name = f"{LEGACY_KEY_NAME}-{n}"
    row = TenantApiKey(
        tenant_id=tenant_id,
        name=name,
        key_prefix=tenant.api_key_prefix,
        key_hash=tenant.api_key_hash,
        key_hint=None,
        origin="legacy",
        scopes=ordered_scopes(LEGACY_KEY_SCOPES),
        created_at=tenant.created_at or datetime.now(UTC),
    )
    tenant.api_key_prefix = None
    tenant.api_key_hash = None
    # Clear the tenant row in the same transaction, so auth never finds the
    # key in both places.
    await db.flush()
    db.add(row)
    await db.flush()
    return row


async def issue_key(
    db: AsyncSession,
    tenant_id: UUID,
    name: str,
    *,
    expires_at: datetime | None = None,
    scopes=DEFAULT_KEY_SCOPES,
    created_by: str | None = None,
) -> tuple[TenantApiKey, str]:
    """Create a key holding ``scopes`` (``ingest:write`` by default).
    ``created_by`` is who issued it (admin_auth.created_by), recorded in
    ``credential_creators`` so disabling a principal can revoke the keys
    its tokens made (#396).
    Returns (row, plaintext). Flushes; the caller commits."""
    bad = unknown_key_scopes(scopes)
    if bad or not scopes:
        raise ValueError(f"invalid ingest key scopes: {bad or 'none'}")
    if await _name_taken(db, tenant_id, name):
        raise DuplicateName(name)
    plaintext = generate_key()
    row = TenantApiKey(
        tenant_id=tenant_id,
        name=name,
        key_prefix=api_key_lookup_prefix(plaintext),
        key_hash=hash_api_key(plaintext),
        key_hint=hint(plaintext),
        origin="api",
        scopes=ordered_scopes(scopes),
        created_at=datetime.now(UTC),
        expires_at=expires_at,
    )
    db.add(row)
    await db.flush()
    if created_by is not None:
        db.add(
            CredentialCreator(
                tenant_id=tenant_id,
                credential_type=CREDENTIAL_TYPE,
                credential_id=row.id,
                created_by=created_by,
                created_at=row.created_at,
            )
        )
        await db.flush()
    return row, plaintext


def rotate_key(row: TenantApiKey, grace: timedelta) -> str:
    """Give the key a new secret, keeping the same id. The old secret keeps
    authenticating for ``grace`` (zero ends it now). Returns the plaintext."""
    now = datetime.now(UTC)
    if key_status(row, now) != "active":
        raise NotRotatable(key_status(row, now))
    plaintext = generate_key()
    if grace > timedelta(0):
        # Only the secret being replaced is kept; one still in an earlier
        # grace window ends now.
        row.previous_key_prefix = row.key_prefix
        row.previous_key_hash = row.key_hash
        row.previous_expires_at = now + grace
    else:
        row.previous_key_prefix = None
        row.previous_key_hash = None
        row.previous_expires_at = None
    row.key_prefix = api_key_lookup_prefix(plaintext)
    row.key_hash = hash_api_key(plaintext)
    row.key_hint = hint(plaintext)
    row.rotated_at = now
    return plaintext


def revoke_key(row: TenantApiKey) -> bool:
    """Revoke (idempotent). Returns True if this call revoked it."""
    if row.revoked_at is not None:
        return False
    row.revoked_at = datetime.now(UTC)
    row.previous_key_prefix = None
    row.previous_key_hash = None
    row.previous_expires_at = None
    return True


# ──────────────────────────────────────────────────────────────────────
# Auth lookup (collector/auth.py)
# ──────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class KeyCandidate:
    """The one stored hash a presented key could match, and whether a match
    would be allowed in."""

    tenant_id: UUID
    stored_hash: str
    live: bool
    tenant_disabled: bool
    # tenant_api_keys.id; None for a legacy key on the tenant row.
    key_id: UUID | None = None
    # What the key may do (#341); a legacy tenant-row key holds LEGACY_KEY_SCOPES.
    scopes: frozenset[str] = LEGACY_KEY_SCOPES


async def find_candidate(db: AsyncSession, plaintext: str) -> KeyCandidate | None:
    """Find the hash to check ``plaintext`` against (current or previous
    secret in tenant_api_keys, then the legacy tenant row). Run inside
    ``rls.auth_lookup``."""
    prefix = api_key_lookup_prefix(plaintext)
    now = datetime.now(UTC)
    row = (
        await db.execute(
            select(TenantApiKey, Tenant.disabled_at)
            .join(Tenant, Tenant.id == TenantApiKey.tenant_id)
            .where(
                or_(
                    TenantApiKey.key_prefix == prefix,
                    TenantApiKey.previous_key_prefix == prefix,
                )
            )
        )
    ).first()
    if row is not None:
        key, disabled_at = row
        active = key_status(key, now) == "active"
        scopes = frozenset(key.scopes or ())
        if key.key_prefix == prefix:
            return KeyCandidate(
                key.tenant_id,
                key.key_hash,
                active,
                disabled_at is not None,
                key.id,
                scopes,
            )
        in_grace = bool(key.previous_expires_at and key.previous_expires_at > now)
        return KeyCandidate(
            key.tenant_id,
            key.previous_key_hash or "",
            active and in_grace,
            disabled_at is not None,
            key.id,
            scopes,
        )

    legacy = (
        await db.execute(
            select(Tenant.id, Tenant.api_key_hash, Tenant.disabled_at).where(
                Tenant.api_key_prefix == prefix,
                Tenant.api_key_hash.is_not(None),
            )
        )
    ).one_or_none()
    if legacy is None:
        return None
    return KeyCandidate(
        legacy.id, legacy.api_key_hash, True, legacy.disabled_at is not None
    )
