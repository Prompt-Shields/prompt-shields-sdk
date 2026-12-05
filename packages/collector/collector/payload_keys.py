"""Per-tenant payload data keys (#352), wrapped by the credential vault KEK.

Logged payload content (collector.payload_logging) is sealed with
AES-256-GCM under the tenant's *payload data key*: a random 256-bit key
stored in ``payload_data_keys`` only wrapped by the key-encryption key of
the credential vault's provider (collector.kms: ``PS_CREDENTIAL_KEK_
PROVIDER``, Azure Key Vault in production, a local keyring for
development). ``kek_ref`` names the KEK that wrapped it, as for inference
credentials. Only the 32-byte data key goes to the KMS, never a payload.

Sealed content is ``"pk1.<data key id>." + base64url(nonce || ciphertext)``
with the tenant id, data key id and call id as associated data, so content
copied to another call, tenant or key does not open. The same token is
stored in ``call_payloads.ciphertext`` or, with object storage, as the
object body (collector.payload_storage).

The first payload a tenant stores creates its key (one KMS ``wrap``). An
unwrapped key is kept in memory for ``PS_PAYLOAD_DATA_KEY_CACHE_SECONDS``
(300), so the KMS is not called per payload.

Before data keys, payloads were sealed under a key derived per tenant from
``PS_WEBHOOK_SECRET_KEYS`` (collector.secret_keyring; tokens ``v2.``).
Those keep opening. While no KEK is configured, new payloads are still
sealed that way (with a warning), so existing deployments keep working;
``reseal-legacy`` moves stored ones to the tenant's data key.

CLI (operator; per tenant under its RLS context, tenants listed through a
logged bypass)::

    python -m collector.payload_keys status        [--tenant ID | --all-tenants]
    python -m collector.payload_keys rewrap        [--tenant ID | --all-tenants] [--dry-run]
    python -m collector.payload_keys rotate        [--tenant ID | --all-tenants]
    python -m collector.payload_keys reseal-legacy [--tenant ID | --all-tenants] [--dry-run]

``rewrap`` (after a KEK rotation) unwraps each data key with the KEK it
names and wraps it with the current one; payloads are not touched.
``rotate`` retires the tenant's active data key and creates a new one;
older payloads keep opening under the retired key. Each writes an audit
row (``payload_data_key.rewrap`` / ``.rotate``, ``payload.reseal``) with
counts and provider names only.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import secrets
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from db.models import CallPayload, PayloadDataKey, uuid7
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from collector import audit_trail, kms, rls, secret_keyring
from collector.config import settings

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "pk1."
LEGACY_PREFIX = "v2."
_WRAP_LABEL = b"prompt-shields payload data key v1\x00"
_SEAL_LABEL = b"prompt-shields call payload v1\x00"
BYPASS_REASON = "payload-keys-cli"
TARGET_TYPE = "payload_data_key"


class PayloadKeyUnavailable(RuntimeError):
    """The tenant's data key could not be created or opened (KEK provider
    unconfigured, unreachable or refusing). Never carries key material."""


def _utcnow() -> datetime:
    return datetime.now(UTC)


# ──────────────────────────────────────────────────────────────────────
# KEK availability
# ──────────────────────────────────────────────────────────────────────


def kek_configured() -> bool:
    """Whether the credential vault's KEK provider can wrap a new data key
    (checked without calling it)."""
    try:
        provider = kms.active_provider()
    except kms.KeyProviderNotConfigured:
        return False
    if isinstance(provider, kms.LocalKeyProvider):
        try:
            return bool(provider._ring())
        except secret_keyring.KeyringNotConfigured:
            return False
    if isinstance(provider, kms.VaultTransitProvider):
        return provider.key is not None and provider.addr is not None
    if isinstance(
        provider, (kms.AzureKeyVaultProvider, kms.AwsKmsProvider, kms.GcpKmsProvider)
    ):
        return provider.key is not None
    configured = getattr(provider, "configured", None)
    return bool(configured()) if callable(configured) else True


def legacy_keyring_ready() -> bool:
    try:
        return secret_keyring.active_keyring_id() is not None
    except secret_keyring.KeyringNotConfigured:
        return False


def encryption_ready() -> bool:
    """Whether content can be sealed at all: under a data key (KEK
    configured) or, as before data keys, under the webhook keyring."""
    return kek_configured() or legacy_keyring_ready()


# ──────────────────────────────────────────────────────────────────────
# Data keys
# ──────────────────────────────────────────────────────────────────────


def _wrap_context(tenant_id: UUID, key_id: UUID) -> bytes:
    # UUIDs are fixed-length, so the concatenation is unambiguous.
    return _WRAP_LABEL + tenant_id.bytes + key_id.bytes


@dataclass(frozen=True)
class DataKey:
    id: UUID
    tenant_id: UUID
    dek: bytes

    def __repr__(self) -> str:  # never print the key
        return f"DataKey(id={self.id}, tenant_id={self.tenant_id}, dek=***)"

    __str__ = __repr__


# (tenant, key id) -> (wrapped_dek, kek_ref, dek, expires at). Keyed on the
# wrapped form too, so a rewrap or a changed row is never served stale.
_cache: dict[tuple[UUID, UUID], tuple[str, str, bytes, float]] = {}


def clear_cache() -> None:
    _cache.clear()


def _cached(row: PayloadDataKey) -> bytes | None:
    hit = _cache.get((row.tenant_id, row.id))
    if hit is None:
        return None
    wrapped, ref, dek, expires = hit
    if wrapped != row.wrapped_dek or ref != row.kek_ref or expires <= time.monotonic():
        _cache.pop((row.tenant_id, row.id), None)
        return None
    return dek


def _remember(row: PayloadDataKey, dek: bytes) -> None:
    ttl = settings.payload_data_key_cache_seconds
    if ttl > 0:
        now = time.monotonic()
        # Drop expired keys (e.g. of tenants not seen since, or erased), so
        # unwrapped keys do not linger in memory past their TTL.
        for k in [k for k, v in _cache.items() if v[3] <= now]:
            _cache.pop(k, None)
        _cache[(row.tenant_id, row.id)] = (
            row.wrapped_dek,
            row.kek_ref,
            dek,
            time.monotonic() + ttl,
        )


async def _unwrap(row: PayloadDataKey) -> bytes:
    try:
        wrapped = base64.urlsafe_b64decode(row.wrapped_dek.encode())
    except ValueError:
        raise kms.KeyProviderError("stored payload data key is malformed") from None
    return await kms.provider_for_ref(row.kek_ref).unwrap(
        row.kek_ref, wrapped, _wrap_context(row.tenant_id, row.id)
    )


async def open_key(row: PayloadDataKey) -> DataKey:
    """Unwrap a stored data key (cached). Raises PayloadKeyUnavailable."""
    dek = _cached(row)
    if dek is None:
        try:
            dek = await _unwrap(row)
        except (kms.KeyProviderError, kms.KeyProviderNotConfigured) as exc:
            raise PayloadKeyUnavailable(
                f"payload data key could not be unwrapped ({type(exc).__name__})"
            ) from None
        if len(dek) != kms.DEK_BYTES:
            raise PayloadKeyUnavailable("payload data key has the wrong length")
        _remember(row, dek)
    return DataKey(id=row.id, tenant_id=row.tenant_id, dek=dek)


async def _active_row(db: AsyncSession, tenant_id: UUID) -> PayloadDataKey | None:
    return (
        await db.execute(
            select(PayloadDataKey).where(
                PayloadDataKey.tenant_id == tenant_id, PayloadDataKey.retired_at.is_(None)
            )
        )
    ).scalar_one_or_none()


async def _new_row_values(tenant_id: UUID) -> tuple[dict, bytes]:
    key_id = uuid7()
    dek = secrets.token_bytes(kms.DEK_BYTES)
    try:
        wrapped = await kms.active_provider().wrap(dek, _wrap_context(tenant_id, key_id))
    except (kms.KeyProviderError, kms.KeyProviderNotConfigured) as exc:
        raise PayloadKeyUnavailable(
            f"payload data key could not be wrapped ({type(exc).__name__})"
        ) from None
    values = {
        "id": key_id,
        "tenant_id": tenant_id,
        "wrapped_dek": base64.urlsafe_b64encode(wrapped.wrapped).decode(),
        "kek_ref": wrapped.kek_ref,
        "created_at": _utcnow(),
    }
    return values, dek


async def active_key(db: AsyncSession, tenant_id: UUID) -> DataKey:
    """The tenant's active data key, created (and wrapped by the KEK) on
    first use in ``db``'s transaction; the caller commits. Concurrent
    first writers agree on one key (partial unique index): the loser
    drops its own and uses the winner's. Raises PayloadKeyUnavailable."""
    row = await _active_row(db, tenant_id)
    if row is not None:
        return await open_key(row)
    values, dek = await _new_row_values(tenant_id)
    inserted = (
        await db.execute(
            pg_insert(PayloadDataKey)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[PayloadDataKey.tenant_id],
                index_where=PayloadDataKey.retired_at.is_(None),
            )
            .returning(PayloadDataKey.id)
        )
    ).scalar_one_or_none()
    if inserted is None:
        row = await _active_row(db, tenant_id)
        if row is None:
            raise PayloadKeyUnavailable("payload data key could not be created")
        return await open_key(row)
    logger.info(
        "payload data key created tenant=%s kek=%s",
        tenant_id,
        kms.ref_provider(values["kek_ref"]),
    )
    return DataKey(id=values["id"], tenant_id=tenant_id, dek=dek)


async def key_by_id(db: AsyncSession, tenant_id: UUID, key_id: UUID) -> DataKey:
    """One of the tenant's data keys (active or retired), checked against
    ``tenant_id`` explicitly, not only by RLS. Raises PayloadKeyUnavailable."""
    row = (
        await db.execute(
            select(PayloadDataKey).where(
                PayloadDataKey.tenant_id == tenant_id, PayloadDataKey.id == key_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise PayloadKeyUnavailable("payload data key not found")
    return await open_key(row)


# ──────────────────────────────────────────────────────────────────────
# Sealing
# ──────────────────────────────────────────────────────────────────────


def _aad(tenant_id: UUID, key_id: UUID, call_id: str) -> bytes:
    return _SEAL_LABEL + tenant_id.bytes + key_id.bytes + call_id.encode()


def seal(key: DataKey, call_id: str, content: dict) -> str:
    plaintext = json.dumps(content, separators=(",", ":"), sort_keys=True).encode()
    nonce = secrets.token_bytes(12)
    ct = AESGCM(key.dek).encrypt(nonce, plaintext, _aad(key.tenant_id, key.id, call_id))
    return f"{TOKEN_PREFIX}{key.id}." + base64.urlsafe_b64encode(nonce + ct).decode()


def token_key_id(token: str) -> UUID | None:
    """The data key id a ``pk1.`` token names, or None for any other."""
    if not token.startswith(TOKEN_PREFIX):
        return None
    kid, _, _ = token[len(TOKEN_PREFIX) :].partition(".")
    try:
        return UUID(kid)
    except ValueError:
        return None


def open_token(key: DataKey, call_id: str, token: str) -> dict:
    """Raises ValueError when the token does not open under ``key`` for
    this tenant and call."""
    if token_key_id(token) != key.id:
        raise ValueError("payload is sealed under another data key")
    body = token[len(TOKEN_PREFIX) :].partition(".")[2]
    try:
        raw = base64.urlsafe_b64decode(body.encode())
        pt = AESGCM(key.dek).decrypt(raw[:12], raw[12:], _aad(key.tenant_id, key.id, call_id))
    except (InvalidTag, ValueError):
        raise ValueError("payload could not be decrypted") from None
    return json.loads(pt)


async def unseal(db: AsyncSession, tenant_id: UUID, call_id: str, token: str) -> dict:
    """Open sealed content of any generation: a data key token, or a
    keyring token from before data keys. Raises ValueError (does not open),
    PayloadKeyUnavailable or secret_keyring.KeyringNotConfigured."""
    key_id = token_key_id(token)
    if key_id is not None:
        return open_token(await key_by_id(db, tenant_id, key_id), call_id, token)
    if token.startswith(TOKEN_PREFIX):
        raise ValueError("malformed payload token")
    from collector.payload_logging import unseal_payload  # legacy keyring token

    return unseal_payload(tenant_id, call_id, token)


# ──────────────────────────────────────────────────────────────────────
# Operations: status, rewrap, rotate, reseal-legacy
# ──────────────────────────────────────────────────────────────────────


async def status(db: AsyncSession, tenant_id: UUID) -> dict:
    keys = list(
        (
            await db.execute(
                select(PayloadDataKey)
                .where(PayloadDataKey.tenant_id == tenant_id)
                .order_by(PayloadDataKey.created_at)
            )
        ).scalars()
    )
    legacy = (
        await db.execute(
            select(func.count())
            .select_from(CallPayload)
            .where(
                CallPayload.tenant_id == tenant_id,
                CallPayload.ciphertext.like(LEGACY_PREFIX + "%"),
            )
        )
    ).scalar_one()
    return {
        "keys": [
            {
                "id": str(k.id),
                "kek_ref": k.kek_ref,
                "active": k.retired_at is None,
                "created_at": k.created_at.isoformat() if k.created_at else None,
                "rewrapped_at": k.rewrapped_at.isoformat() if k.rewrapped_at else None,
                "retired_at": k.retired_at.isoformat() if k.retired_at else None,
            }
            for k in keys
        ],
        "legacy_payloads": legacy,
    }


async def rewrap_tenant(
    db: AsyncSession,
    tenant_id: UUID,
    *,
    actor: audit_trail.Actor,
    dry_run: bool = False,
    key_provider: kms.KeyProvider | None = None,
) -> dict:
    """Rewrap every data key of ``tenant_id`` not under the current KEK.

    Unwraps each with the KEK its ``kek_ref`` names, wraps it with the
    active provider's current KEK and updates the row only if it is
    unchanged meanwhile (else reported as skipped). Payloads are never
    touched. Commits, with one ``payload_data_key.rewrap`` audit row
    unless nothing needed doing or ``dry_run``.
    """
    key_provider = key_provider or kms.active_provider()
    target = await key_provider.current_ref()
    rows = list(
        (
            await db.execute(
                select(PayloadDataKey)
                .where(PayloadDataKey.tenant_id == tenant_id, PayloadDataKey.kek_ref != target)
                .order_by(PayloadDataKey.id)
            )
        ).scalars()
    )
    result: dict = {
        "target_kek_ref": target,
        "pending": len(rows),
        "rewrapped": 0,
        "skipped": 0,
        "failed": 0,
        "errors": [],
    }
    if dry_run or not rows:
        await db.rollback()
        return result
    from_providers: set[str] = set()
    for row in rows:
        old_wrapped, old_ref = row.wrapped_dek, row.kek_ref
        try:
            dek = await _unwrap(row)
            new = await key_provider.wrap(dek, _wrap_context(row.tenant_id, row.id))
        except (kms.KeyProviderError, kms.KeyProviderNotConfigured) as exc:
            result["failed"] += 1
            result["errors"].append({"id": str(row.id), "error": type(exc).__name__})
            continue
        updated = await db.execute(
            update(PayloadDataKey)
            .where(
                PayloadDataKey.id == row.id,
                PayloadDataKey.tenant_id == tenant_id,
                PayloadDataKey.wrapped_dek == old_wrapped,
                PayloadDataKey.kek_ref == old_ref,
            )
            .values(
                wrapped_dek=base64.urlsafe_b64encode(new.wrapped).decode(),
                kek_ref=new.kek_ref,
                rewrapped_at=_utcnow(),
            )
            .execution_options(synchronize_session=False)
        )
        if updated.rowcount == 1:
            result["rewrapped"] += 1
            from_providers.add(kms.ref_provider(old_ref))
            _cache.pop((tenant_id, row.id), None)
        else:
            result["skipped"] += 1
    await audit_trail.record(
        db,
        tenant_id=tenant_id,
        action="payload_data_key.rewrap",
        outcome=audit_trail.FAILURE if result["failed"] else audit_trail.SUCCESS,
        actor=actor,
        target_type=TARGET_TYPE,
        details={
            "rewrapped": result["rewrapped"],
            "skipped": result["skipped"],
            "failed": result["failed"],
            "from_kek_providers": sorted(from_providers),
            "to_kek_provider": kms.ref_provider(target),
        },
    )
    await db.commit()
    return result


async def rotate_tenant(db: AsyncSession, tenant_id: UUID, *, actor: audit_trail.Actor) -> dict:
    """Retire the tenant's active data key and create a new one (wrapped by
    the current KEK). Payloads sealed under the retired key keep opening.
    Commits, with a ``payload_data_key.rotate`` audit row."""
    values, _dek = await _new_row_values(tenant_id)
    now = _utcnow()
    retired = await db.execute(
        update(PayloadDataKey)
        .where(PayloadDataKey.tenant_id == tenant_id, PayloadDataKey.retired_at.is_(None))
        .values(retired_at=now)
        .returning(PayloadDataKey.id)
        .execution_options(synchronize_session=False)
    )
    retired_ids = [str(i) for i in retired.scalars()]
    await db.execute(pg_insert(PayloadDataKey).values(**values))
    await audit_trail.record(
        db,
        tenant_id=tenant_id,
        action="payload_data_key.rotate",
        actor=actor,
        target_type=TARGET_TYPE,
        target_id=values["id"],
        details={
            "retired": len(retired_ids),
            "kek_provider": kms.ref_provider(values["kek_ref"]),
        },
    )
    await db.commit()
    return {"active_key": str(values["id"]), "retired_keys": retired_ids}


async def reseal_legacy(
    db: AsyncSession,
    tenant_id: UUID,
    *,
    actor: audit_trail.Actor,
    dry_run: bool = False,
    batch_size: int = 500,
) -> dict:
    """Re-encrypt the tenant's keyring-sealed payloads (``v2.`` tokens,
    from before data keys) under its active data key, in batches,
    committing each; a row changed meanwhile is skipped. Needs both the
    old keyring (to open) and a KEK (to seal). One ``payload.reseal``
    audit row unless nothing needed doing or ``dry_run``."""
    legacy = [CallPayload.tenant_id == tenant_id, CallPayload.ciphertext.like(LEGACY_PREFIX + "%")]
    pending = (
        await db.execute(select(func.count()).select_from(CallPayload).where(*legacy))
    ).scalar_one()
    result: dict = {"pending": pending, "resealed": 0, "skipped": 0, "failed": 0}
    if dry_run or not pending:
        await db.rollback()
        return result
    from collector.payload_logging import unseal_payload

    last_id: UUID | None = None
    while True:
        q = select(CallPayload.id, CallPayload.call_id, CallPayload.ciphertext).where(*legacy)
        if last_id is not None:
            q = q.where(CallPayload.id > last_id)
        batch = (await db.execute(q.order_by(CallPayload.id).limit(batch_size))).all()
        if not batch:
            break
        key = await active_key(db, tenant_id)
        for row_id, call_id, token in batch:
            last_id = row_id
            try:
                content = unseal_payload(tenant_id, call_id, token)
            except (ValueError, secret_keyring.KeyringNotConfigured):
                result["failed"] += 1
                continue
            new_token = seal(key, call_id, content)
            updated = await db.execute(
                update(CallPayload)
                .where(
                    CallPayload.id == row_id,
                    CallPayload.tenant_id == tenant_id,
                    CallPayload.ciphertext == token,
                )
                .values(ciphertext=new_token, key_id=str(key.id))
                .execution_options(synchronize_session=False)
            )
            if updated.rowcount == 1:
                result["resealed"] += 1
            else:
                result["skipped"] += 1
        await db.commit()
    await audit_trail.record(
        db,
        tenant_id=tenant_id,
        action="payload.reseal",
        outcome=audit_trail.FAILURE if result["failed"] else audit_trail.SUCCESS,
        actor=actor,
        target_type="tenant",
        target_id=tenant_id,
        details={k: result[k] for k in ("resealed", "skipped", "failed")},
    )
    await db.commit()
    return result


# ──────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────

COMMANDS = ("status", "rewrap", "rotate", "reseal-legacy")


async def _tenants(session_factory) -> list[UUID]:
    from db.models import Tenant

    async with session_factory(info=rls.bypass_info(BYPASS_REASON)) as db:
        return list((await db.execute(select(Tenant.id).order_by(Tenant.id))).scalars())


async def run(
    session_factory, command: str, tenant: UUID | None, dry_run: bool = False
) -> dict:
    tenants = [tenant] if tenant else await _tenants(session_factory)
    out: dict = {"command": command, "tenants": {}}
    actor = audit_trail.system_actor("payload-keys-cli")
    for tenant_id in tenants:
        async with session_factory() as db:
            await rls.set_tenant(db, tenant_id)
            try:
                if command == "status":
                    res = await status(db, tenant_id)
                elif command == "rewrap":
                    res = await rewrap_tenant(db, tenant_id, actor=actor, dry_run=dry_run)
                elif command == "rotate":
                    res = await rotate_tenant(db, tenant_id, actor=actor)
                else:
                    res = await reseal_legacy(db, tenant_id, actor=actor, dry_run=dry_run)
            except (kms.KeyProviderError, kms.KeyProviderNotConfigured, PayloadKeyUnavailable) as exc:
                await db.rollback()
                res = {"error": str(exc)}
            out["tenants"][str(tenant_id)] = res
    if command != "status":
        out["failed"] = sum(
            t.get("failed", 0) + (1 if "error" in t else 0) for t in out["tenants"].values()
        )
    return out


async def _main(command: str, tenant: UUID | None, dry_run: bool) -> dict:
    from collector.app import SessionLocal, engine

    try:
        return await run(SessionLocal, command, tenant, dry_run)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Payload data keys")
    parser.add_argument("command", choices=COMMANDS)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--tenant", type=UUID)
    target.add_argument("--all-tenants", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="rewrap, reseal-legacy: only count")
    args = parser.parse_args(argv)
    out = asyncio.run(_main(args.command, args.tenant, args.dry_run))
    print(json.dumps(out, indent=2, sort_keys=True))
    return 1 if out.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())
