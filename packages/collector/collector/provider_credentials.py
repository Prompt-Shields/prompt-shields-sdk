"""Per-tenant provider admin credentials and key fingerprint links (#93).

Credentials
-----------
A tenant's OpenAI / Anthropic admin key for the org usage pull
(collector.provider_usage) is stored in ``provider_credentials``. The key
is write-only: nothing returns it. Reads show a masked hint (last four
characters), what it is encrypted under and timestamps.
``PS_PROVIDER_ADMIN_KEYS`` (env) still works as a fallback for tenants with
no stored credential.

Encryption (#342): the same envelope scheme as the inference credential
vault (collector.credential_vault). The key is sealed with AES-256-GCM
under a fresh data key of its own (``secret_ciphertext`` ``"e1." +
base64url(nonce || ciphertext)``), with the tenant id, row id and provider
as associated data; the data key is wrapped by the key-encryption key of
the vault's KEK provider (``PS_CREDENTIAL_KEK_PROVIDER``: Azure Key Vault,
AWS KMS, Cloud KMS, Vault Transit, or the local keyring for development)
and stored in ``wrapped_dek`` with ``kek_ref``. Only the data key goes to
the KMS. Provider admin keys therefore no longer share a root with webhook
signing secrets.

Backwards compatibility: rows stored before this were sealed with the
``PS_WEBHOOK_SECRET_KEYS`` keyring (collector.secret_keyring, ``"v2."``,
``wrapped_dek`` NULL) and keep opening. While no KEK is configured, new
keys are still sealed that way (with a warning), so existing deployments
keep working unchanged; a non-local KEK provider that is named but not
usable never falls back (CredentialsNotConfigured, 503). The scheme of a
row is read from its ciphertext prefix ("e1." / "v2."), not from
``wrapped_dek``. Once a KEK is configured, a usage pull that opens
a keyring-sealed row reseals it under the KEK, and ``migrate`` moves every
row at once. ``PS_PROVIDER_CREDENTIALS_ALLOW_KEYRING=false`` then refuses
the keyring for provider admin keys altogether. A keyring-sealed row under
an older keyring key (no KEK configured) is re-encrypted with the active
keyring key the next time a pull uses it, as before.

CLI (operator; per tenant under its RLS context, tenants listed through a
logged bypass)::

    python -m collector.provider_credentials status  [--tenant ID | --all-tenants]
    python -m collector.provider_credentials migrate [--tenant ID | --all-tenants] [--dry-run]
    python -m collector.provider_credentials rewrap  [--tenant ID | --all-tenants] [--dry-run]

``migrate`` reseals keyring-sealed rows under the KEK (needs both the
keyring, to open, and a KEK). ``rewrap`` (after a KEK rotation or a
provider change) unwraps each data key with the KEK it names and wraps it
with the current one; ``secret_ciphertext`` is not touched. Each writes one
audit row (``provider_credential.migrate`` / ``.rewrap``) with counts and
KEK provider names only. Every row change is conditional on the row being
unchanged meanwhile, so a concurrent rotation wins.

Key fingerprint links (corroboration)
-------------------------------------
The SDK sends ``api_key_fingerprint`` = ``sha256(api_key)[:16]`` with each
event. Provider usage APIs report only an opaque key id (OpenAI
``key_...``, Anthropic ``apikey_...``); their key-listing APIs add a
redacted preview (OpenAI ``redacted_value``, Anthropic
``partial_key_hint``) but never the key or a hash of it. Neither is enough
to compute or safely match the fingerprint, so the collector does not try.
Instead the tenant registers ``(provider, api_key_id) -> fingerprint``,
computing the fingerprint locally where the key already lives.

`corroborate_by_fingerprint` then joins the two sightings: a
platform_signal asset for key K and model M, and SDK usage events carrying
K's fingerprint for vendor = provider and model M (asset model, requested
or served model). Each asset gets the other's source, so both become
``verified`` (two independent sources). It runs after every usage pull and
after a link is registered. Gateway events carry a fingerprint only when
the operator sets PS_TELEMETRY_CREDENTIAL_FINGERPRINT=true (#76); for a
static key it is the same sha256(api_key)[:16], so those sightings match
too. Keyless (OAuth / workload identity) gateway traffic carries a hash of
the client identity instead, which never matches a key link.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import re
import secrets
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from db.models import AIAsset, AIUsageEvent, ProviderCredential, ProviderKeyFingerprint
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from collector import audit_trail, kms, rls, secret_keyring
from collector.config import settings
from collector.dedup import compute_confidence
from collector.webhooks import AssetChanges

logger = logging.getLogger(__name__)

PROVIDERS: tuple[str, ...] = ("openai", "anthropic")
PLATFORM_SOURCE = "platform_signal"

# Purpose label for HKDF (legacy keyring tokens): a webhook token never
# opens as a credential.
_INFO = b"prompt-shields provider admin credentials v1"
# Associated-data label for envelope-sealed keys and their wrapped data
# keys: never confused with an inference credential's or a payload key's.
_CONTEXT_LABEL = b"prompt-shields provider admin credential v1\x00"
ENVELOPE_PREFIX = "e1."
KEYRING_PREFIX = "v2."

TARGET_TYPE = "provider_credential"
BYPASS_REASON = "provider-credentials-cli"

MIN_ADMIN_KEY_LENGTH = 20
MAX_ADMIN_KEY_LENGTH = 512
FINGERPRINT_RE = re.compile(r"[0-9a-f]{16}")
API_KEY_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


class CredentialsNotConfigured(secret_keyring.KeyringNotConfigured):
    """Nothing can seal a new key: no KEK is configured and the keyring is
    unset, malformed or refused (PS_PROVIDER_CREDENTIALS_ALLOW_KEYRING=false).
    A KeyringNotConfigured, as before the KEK move."""


# Everything opening a stored key can raise. Messages name settings, key
# ids, hosts and status codes at most, never key material.
UNUSABLE_ERRORS: tuple[type[Exception], ...] = (
    ValueError,
    secret_keyring.KeyringNotConfigured,
    kms.KeyProviderError,
    kms.KeyProviderNotConfigured,
)
_KMS_ERRORS = (kms.KeyProviderError, kms.KeyProviderNotConfigured)


def _utcnow() -> datetime:
    return datetime.now(UTC)


# ──────────────────────────────────────────────────────────────────────
# Credentials
# ──────────────────────────────────────────────────────────────────────


def validate_admin_key(value: str) -> str:
    """Return the trimmed key or raise ValueError. Messages never echo it."""
    key = value.strip()
    if not MIN_ADMIN_KEY_LENGTH <= len(key) <= MAX_ADMIN_KEY_LENGTH:
        raise ValueError(
            f"admin_key must be {MIN_ADMIN_KEY_LENGTH}-{MAX_ADMIN_KEY_LENGTH} characters"
        )
    if not key.isascii() or not key.isprintable() or any(c.isspace() for c in key):
        raise ValueError("admin_key must be printable ASCII without whitespace")
    return key


def key_hint(key: str) -> str:
    return "****" + key[-4:]


def _binding(tenant_id: UUID, provider: str, credential_id: UUID) -> bytes:
    # Authenticated with the ciphertext: a token copied to another row, or a
    # row moved to another tenant or provider, fails to decrypt. UUIDs are
    # fixed-length, so the concatenation is unambiguous.
    return tenant_id.bytes + credential_id.bytes + provider.encode()


def _context(tenant_id: UUID, provider: str, credential_id: UUID) -> bytes:
    return _CONTEXT_LABEL + _binding(tenant_id, provider, credential_id)


def _row_context(row: ProviderCredential) -> bytes:
    return _context(row.tenant_id, row.provider, row.id)


def is_envelope(row: ProviderCredential) -> bool:
    """Whether the row is envelope-sealed, by its ciphertext prefix alone.

    ``wrapped_dek`` is not consulted: an older collector rotating a row
    after it was migrated writes a keyring ("v2.") ciphertext and leaves
    a stale ``wrapped_dek`` / ``kek_ref`` behind. Such a row opens with the
    keyring and the next reseal clears the stale columns."""
    return row.secret_ciphertext.startswith(ENVELOPE_PREFIX)


def _kek_or_keyring() -> bool:
    """True: seal under the KEK. False: no KEK provider is configured at
    all (the default ``local`` provider without PS_CREDENTIAL_KEK_KEYS),
    so the keyring is used as before. Raises CredentialsNotConfigured when
    a non-local provider is named but not usable: a misconfigured KMS
    never falls back to the webhook keyring silently."""
    if kms.kek_configured():
        return True
    name = settings.credential_kek_provider.strip().lower()
    if name and name != kms.LOCAL:
        raise CredentialsNotConfigured(
            f"PS_CREDENTIAL_KEK_PROVIDER={name} is set but not configured; "
            "provider admin keys are not sealed with the keyring instead"
        )
    return False


def _keyring_allowed() -> None:
    if not settings.provider_credentials_allow_keyring:
        raise CredentialsNotConfigured(
            "provider admin keys may not use PS_WEBHOOK_SECRET_KEYS "
            "(PS_PROVIDER_CREDENTIALS_ALLOW_KEYRING=false)"
        )


def seal_legacy(key: str, tenant_id: UUID, provider: str, credential_id: UUID) -> str:
    """Seal with the PS_WEBHOOK_SECRET_KEYS keyring ("v2."), as before the
    KEK move. Raises CredentialsNotConfigured without a usable keyring."""
    _keyring_allowed()
    try:
        return secret_keyring.seal(key, _binding(tenant_id, provider, credential_id), _INFO)
    except CredentialsNotConfigured:
        raise
    except secret_keyring.KeyringNotConfigured as exc:
        raise CredentialsNotConfigured(str(exc)) from None


@dataclass(frozen=True)
class Sealed:
    secret_ciphertext: str
    wrapped_dek: str | None = None
    kek_ref: str | None = None


_legacy_warned = False


async def seal_credential(
    key: str,
    tenant_id: UUID,
    provider: str,
    credential_id: UUID,
    key_provider: kms.KeyProvider | None = None,
) -> Sealed:
    """Seal under a fresh data key wrapped by the active KEK, or, while no
    KEK provider is configured at all (and ``key_provider`` is not given),
    with the keyring. A named but unusable KEK provider raises
    CredentialsNotConfigured instead of falling back. Raises
    CredentialsNotConfigured, kms.KeyProviderError or
    kms.KeyProviderNotConfigured."""
    global _legacy_warned
    if key_provider is None and not _kek_or_keyring():
        sealed = Sealed(seal_legacy(key, tenant_id, provider, credential_id))
        if not _legacy_warned:
            _legacy_warned = True
            logger.warning(
                "provider admin keys are sealed with PS_WEBHOOK_SECRET_KEYS because no "
                "credential vault KEK is configured (PS_CREDENTIAL_KEK_PROVIDER); "
                "configure one and run `python -m collector.provider_credentials migrate`"
            )
        return sealed
    key_provider = key_provider or kms.active_provider()
    context = _context(tenant_id, provider, credential_id)
    dek = secrets.token_bytes(kms.DEK_BYTES)
    nonce = secrets.token_bytes(12)
    ct = AESGCM(dek).encrypt(nonce, key.encode(), context)
    wrapped = await key_provider.wrap(dek, context)
    return Sealed(
        secret_ciphertext=ENVELOPE_PREFIX + base64.urlsafe_b64encode(nonce + ct).decode(),
        wrapped_dek=base64.urlsafe_b64encode(wrapped.wrapped).decode(),
        kek_ref=wrapped.kek_ref,
    )


def _apply(row: ProviderCredential, sealed: Sealed) -> None:
    row.secret_ciphertext = sealed.secret_ciphertext
    row.wrapped_dek = sealed.wrapped_dek
    row.kek_ref = sealed.kek_ref


async def _unwrap_dek(row: ProviderCredential) -> bytes:
    try:
        wrapped = base64.urlsafe_b64decode(row.wrapped_dek.encode())
    except ValueError:
        raise kms.KeyProviderError("stored data key is malformed") from None
    if not row.kek_ref:
        raise kms.KeyProviderError("stored data key names no KEK")
    dek = await kms.provider_for_ref(row.kek_ref).unwrap(
        row.kek_ref, wrapped, _row_context(row)
    )
    if len(dek) != kms.DEK_BYTES:
        raise kms.KeyProviderError("data key has the wrong length")
    return dek


async def open_credential(row: ProviderCredential) -> str:
    """Decrypt a stored key, envelope or keyring sealed. Raises one of
    UNUSABLE_ERRORS: ValueError (does not open for this row; SecretKeyMissing
    for an unknown keyring key id), secret_keyring.KeyringNotConfigured
    (keyring malformed or refused), kms.KeyProviderError /
    kms.KeyProviderNotConfigured (unwrap failed)."""
    if not is_envelope(row):
        # Chosen by prefix: a keyring token with a stale wrapped_dek (see
        # is_envelope) opens here too.
        if not row.secret_ciphertext.startswith(KEYRING_PREFIX):
            raise ValueError("unknown sealed key format")
        _keyring_allowed()
        return secret_keyring.unseal(
            row.secret_ciphertext, _binding(row.tenant_id, row.provider, row.id), _INFO
        )
    if row.wrapped_dek is None:
        raise ValueError("envelope-sealed key has no data key")
    dek = await _unwrap_dek(row)
    try:
        raw = base64.urlsafe_b64decode(row.secret_ciphertext[len(ENVELOPE_PREFIX) :].encode())
        return AESGCM(dek).decrypt(raw[:12], raw[12:], _row_context(row)).decode()
    except (InvalidTag, ValueError):
        raise ValueError("provider credential could not be decrypted") from None


def _keyring_key_id(row: ProviderCredential) -> str | None:
    if is_envelope(row):
        return None
    try:
        return secret_keyring.token_key_id(row.secret_ciphertext)
    except ValueError:
        return None


def serialize_credential(row: ProviderCredential) -> dict:
    """Public view. Never includes the key, its ciphertext or the wrapped
    data key."""
    return {
        "provider": row.provider,
        "key_hint": row.key_hint,
        # Keyring-sealed rows: the PS_WEBHOOK_SECRET_KEYS key id. Envelope
        # rows: null, and kek_provider / kek_ref name the KEK.
        "key_id": _keyring_key_id(row),
        "kek_provider": kms.ref_provider(row.kek_ref)
        if row.kek_ref and is_envelope(row)
        else None,
        "kek_ref": row.kek_ref if is_envelope(row) else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "rotated_at": row.rotated_at.isoformat() if row.rotated_at else None,
    }


async def get_credential(
    db: AsyncSession, tenant_id: UUID, provider: str
) -> ProviderCredential | None:
    return (
        await db.execute(
            select(ProviderCredential).where(
                ProviderCredential.tenant_id == tenant_id,
                ProviderCredential.provider == provider,
            )
        )
    ).scalar_one_or_none()


async def list_credentials(
    db: AsyncSession, tenant_id: UUID
) -> list[ProviderCredential]:
    return list(
        (
            await db.execute(
                select(ProviderCredential)
                .where(ProviderCredential.tenant_id == tenant_id)
                .order_by(ProviderCredential.provider)
            )
        ).scalars()
    )


async def create_credential(
    db: AsyncSession, tenant_id: UUID, provider: str, admin_key: str
) -> ProviderCredential:
    """Store a new credential. Does not commit. The caller checks there is
    none yet for (tenant, provider). Raises ValueError,
    CredentialsNotConfigured or a kms error."""
    key = validate_admin_key(admin_key)
    cred_id = uuid4()
    sealed = await seal_credential(key, tenant_id, provider, cred_id)
    row = ProviderCredential(
        id=cred_id,
        tenant_id=tenant_id,
        provider=provider,
        key_hint=key_hint(key),
        created_at=_utcnow(),
    )
    _apply(row, sealed)
    db.add(row)
    return row


async def rotate_credential(row: ProviderCredential, admin_key: str) -> None:
    """Replace the stored key (sealed under the active KEK, or the active
    keyring key while no KEK is configured)."""
    key = validate_admin_key(admin_key)
    _apply(row, await seal_credential(key, row.tenant_id, row.provider, row.id))
    row.key_hint = key_hint(key)
    row.rotated_at = _utcnow()


async def _store_if_unchanged(
    db: AsyncSession, row: ProviderCredential, sealed: Sealed, **extra
) -> bool:
    """Replace the row's sealed form only if it is still what ``row``
    holds (a concurrent rotation wins). Does not commit."""
    old_ct, old_wrapped = row.secret_ciphertext, row.wrapped_dek
    cond = [
        ProviderCredential.id == row.id,
        ProviderCredential.tenant_id == row.tenant_id,
        ProviderCredential.secret_ciphertext == old_ct,
    ]
    cond.append(
        ProviderCredential.wrapped_dek.is_(None)
        if old_wrapped is None
        else ProviderCredential.wrapped_dek == old_wrapped
    )
    updated = await db.execute(
        update(ProviderCredential)
        .where(*cond)
        .values(
            secret_ciphertext=sealed.secret_ciphertext,
            wrapped_dek=sealed.wrapped_dek,
            kek_ref=sealed.kek_ref,
            **extra,
        )
        .execution_options(synchronize_session=False)
    )
    if updated.rowcount != 1:
        return False
    _apply(row, sealed)
    for k, v in extra.items():
        setattr(row, k, v)
    return True


async def rekey_if_needed(db: AsyncSession, row: ProviderCredential, key: str) -> bool:
    """After a pull opened ``row`` (plaintext ``key``): move a keyring-sealed
    row under the KEK when one is configured, or re-seal it under the
    active keyring key when it is under an older one. Envelope rows are
    left to ``rewrap``. Conditional on the row being unchanged; does not
    commit; a KMS failure is logged and leaves the row as it was. Returns
    True if it changed the row."""
    if is_envelope(row):
        return False
    stale = row.wrapped_dek is not None or row.kek_ref is not None
    try:
        if _kek_or_keyring():
            sealed = await seal_credential(key, row.tenant_id, row.provider, row.id)
        elif stale or secret_keyring.token_key_id(row.secret_ciphertext) != (
            secret_keyring.active_keyring_id()
        ):
            sealed = Sealed(seal_legacy(key, row.tenant_id, row.provider, row.id))
        else:
            return False
    except (*_KMS_ERRORS, ValueError, secret_keyring.KeyringNotConfigured) as exc:
        logger.warning(
            "provider credential %s/%s: not resealed (%s)",
            row.tenant_id,
            row.provider,
            type(exc).__name__,
        )
        return False
    try:
        # A savepoint, so a failed update leaves the pull's transaction usable.
        async with db.begin_nested():
            return await _store_if_unchanged(db, row, sealed)
    except SQLAlchemyError as exc:
        logger.warning(
            "provider credential %s/%s: not resealed (%s)",
            row.tenant_id,
            row.provider,
            type(exc).__name__,
        )
        return False


# ──────────────────────────────────────────────────────────────────────
# Operations: status, migrate, rewrap
# ──────────────────────────────────────────────────────────────────────


async def status(db: AsyncSession, tenant_id: UUID) -> dict:
    """Counts of the tenant's credentials per KEK, and keyring-sealed."""
    envelope = ProviderCredential.secret_ciphertext.startswith(ENVELOPE_PREFIX)
    rows = (
        await db.execute(
            select(envelope, ProviderCredential.kek_ref, func.count())
            .where(ProviderCredential.tenant_id == tenant_id)
            .group_by(envelope, ProviderCredential.kek_ref)
        )
    ).all()
    return {
        "keyring": sum(n for env, _ref, n in rows if not env),
        "kek_refs": {ref: n for env, ref, n in rows if env},
    }


async def _record_job(
    db: AsyncSession,
    tenant_id: UUID,
    action: str,
    actor: audit_trail.Actor,
    result: dict,
    details: dict,
) -> None:
    await audit_trail.record(
        db,
        tenant_id=tenant_id,
        action=action,
        outcome=audit_trail.FAILURE if result["failed"] else audit_trail.SUCCESS,
        actor=actor,
        target_type=TARGET_TYPE,
        details=details,
    )


async def migrate_tenant(
    db: AsyncSession,
    tenant_id: UUID,
    *,
    actor: audit_trail.Actor,
    dry_run: bool = False,
    key_provider: kms.KeyProvider | None = None,
) -> dict:
    """Reseal the tenant's keyring-sealed credentials under the active KEK:
    open each with the keyring, seal it under a fresh data key, and store
    it only if the row is unchanged meanwhile (else skipped). Needs both
    the keyring and a KEK. Commits, with one ``provider_credential.migrate``
    audit row unless nothing needed doing or ``dry_run``."""
    rows = list(
        (
            await db.execute(
                select(ProviderCredential)
                .where(
                    ProviderCredential.tenant_id == tenant_id,
                    ProviderCredential.secret_ciphertext.startswith(KEYRING_PREFIX),
                )
                .order_by(ProviderCredential.provider)
            )
        ).scalars()
    )
    result: dict = {"pending": len(rows), "migrated": 0, "skipped": 0, "failed": 0, "errors": []}
    if dry_run or not rows:
        await db.rollback()
        return result
    key_provider = key_provider or kms.active_provider()
    target = None
    for row in rows:
        try:
            key = await open_credential(row)
            sealed = await seal_credential(
                key, row.tenant_id, row.provider, row.id, key_provider=key_provider
            )
        except UNUSABLE_ERRORS as exc:
            result["failed"] += 1
            result["errors"].append({"provider": row.provider, "error": type(exc).__name__})
            continue
        target = sealed.kek_ref
        if await _store_if_unchanged(db, row, sealed):
            result["migrated"] += 1
        else:
            result["skipped"] += 1
    await _record_job(
        db,
        tenant_id,
        "provider_credential.migrate",
        actor,
        result,
        {
            "migrated": result["migrated"],
            "skipped": result["skipped"],
            "failed": result["failed"],
            "to_kek_provider": kms.ref_provider(target) if target else key_provider.name,
        },
    )
    await db.commit()
    return result


async def rewrap_tenant(
    db: AsyncSession,
    tenant_id: UUID,
    *,
    actor: audit_trail.Actor,
    dry_run: bool = False,
    key_provider: kms.KeyProvider | None = None,
) -> dict:
    """Rewrap every envelope data key of the tenant not under the current
    KEK (``secret_ciphertext`` untouched), conditional on the row being
    unchanged. Keyring-sealed rows are ``migrate``'s. Commits, with one
    ``provider_credential.rewrap`` audit row unless nothing needed doing
    or ``dry_run``."""
    key_provider = key_provider or kms.active_provider()
    target = await key_provider.current_ref()
    rows = list(
        (
            await db.execute(
                select(ProviderCredential)
                .where(
                    ProviderCredential.tenant_id == tenant_id,
                    ProviderCredential.secret_ciphertext.startswith(ENVELOPE_PREFIX),
                    ProviderCredential.kek_ref != target,
                )
                .order_by(ProviderCredential.provider)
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
        old_ref = row.kek_ref
        try:
            dek = await _unwrap_dek(row)
            new = await key_provider.wrap(dek, _row_context(row))
        except _KMS_ERRORS as exc:
            result["failed"] += 1
            result["errors"].append({"provider": row.provider, "error": type(exc).__name__})
            continue
        sealed = Sealed(
            row.secret_ciphertext, base64.urlsafe_b64encode(new.wrapped).decode(), new.kek_ref
        )
        if await _store_if_unchanged(db, row, sealed, rewrapped_at=_utcnow()):
            result["rewrapped"] += 1
            from_providers.add(kms.ref_provider(old_ref))
        else:
            result["skipped"] += 1
    await _record_job(
        db,
        tenant_id,
        "provider_credential.rewrap",
        actor,
        result,
        {
            "rewrapped": result["rewrapped"],
            "skipped": result["skipped"],
            "failed": result["failed"],
            "from_kek_providers": sorted(from_providers),
            "to_kek_provider": kms.ref_provider(target),
        },
    )
    await db.commit()
    return result


# ──────────────────────────────────────────────────────────────────────
# Key fingerprint links
# ──────────────────────────────────────────────────────────────────────


def validate_fingerprint(value: str) -> str:
    fp = value.strip().lower()
    if not FINGERPRINT_RE.fullmatch(fp):
        raise ValueError(
            "api_key_fingerprint must be 16 hex characters: the first 16 of "
            "sha256(api key), as the SDK sends it"
        )
    return fp


def validate_api_key_id(value: str) -> str:
    if not API_KEY_ID_RE.fullmatch(value):
        raise ValueError("api_key_id must be 1-128 characters from A-Z a-z 0-9 _ -")
    return value


def serialize_link(row: ProviderKeyFingerprint) -> dict:
    return {
        "provider": row.provider,
        "api_key_id": row.api_key_id,
        "api_key_fingerprint": row.api_key_fingerprint,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


async def list_links(db: AsyncSession, tenant_id: UUID) -> list[ProviderKeyFingerprint]:
    return list(
        (
            await db.execute(
                select(ProviderKeyFingerprint)
                .where(ProviderKeyFingerprint.tenant_id == tenant_id)
                .order_by(
                    ProviderKeyFingerprint.provider, ProviderKeyFingerprint.api_key_id
                )
            )
        ).scalars()
    )


async def get_link(
    db: AsyncSession, tenant_id: UUID, provider: str, api_key_id: str
) -> ProviderKeyFingerprint | None:
    return (
        await db.execute(
            select(ProviderKeyFingerprint).where(
                ProviderKeyFingerprint.tenant_id == tenant_id,
                ProviderKeyFingerprint.provider == provider,
                ProviderKeyFingerprint.api_key_id == api_key_id,
            )
        )
    ).scalar_one_or_none()


async def put_link(
    db: AsyncSession, tenant_id: UUID, provider: str, api_key_id: str, fingerprint: str
) -> tuple[ProviderKeyFingerprint, bool]:
    """Create or replace a link. Does not commit. Returns (row, created)."""
    api_key_id = validate_api_key_id(api_key_id)
    fingerprint = validate_fingerprint(fingerprint)
    row = await get_link(db, tenant_id, provider, api_key_id)
    if row is not None:
        row.api_key_fingerprint = fingerprint
        return row, False
    row = ProviderKeyFingerprint(
        tenant_id=tenant_id,
        provider=provider,
        api_key_id=api_key_id,
        api_key_fingerprint=fingerprint,
        created_at=_utcnow(),
    )
    db.add(row)
    return row, True


def _platform_key_id(asset: AIAsset) -> str | None:
    """Key id from a platform_signal asset's calling_service
    ("<provider>:<project|workspace>=<id>:key=<key id>")."""
    _, sep, key = (asset.calling_service or "").rpartition(":key=")
    return key if sep and key and key != "none" else None


def _add_source(asset: AIAsset, source: str) -> bool:
    sources = list(asset.discovery_source or [])
    if source in sources:
        return False
    asset.discovery_source = sources + [source]
    asset.confidence = compute_confidence(asset.discovery_source)
    return True


async def corroborate_by_fingerprint(db: AsyncSession, tenant_id: UUID) -> int:
    """Cross-mark platform_signal assets and SDK assets that saw the same
    key (by registered fingerprint link) and model. Does not commit.

    Returns the number of platform_signal assets that gained a source.
    """
    links = await list_links(db, tenant_id)
    if not links:
        return 0
    by_provider_key = {
        (link.provider, link.api_key_id): link.api_key_fingerprint for link in links
    }
    providers = sorted({link.provider for link in links})

    platform_assets = [
        a
        for a in (
            await db.execute(
                select(AIAsset).where(
                    AIAsset.tenant_id == tenant_id, AIAsset.vendor.in_(providers)
                )
            )
        ).scalars()
        if PLATFORM_SOURCE in (a.discovery_source or [])
    ]
    if not platform_assets:
        return 0

    fingerprints = sorted(set(by_provider_key.values()))
    # DISTINCT: one row per (key, source, models, asset), not one per event,
    # so the cost does not grow with the tenant's event history.
    observed = (
        await db.execute(
            select(
                AIUsageEvent.api_key_fingerprint,
                AIUsageEvent.source,
                AIUsageEvent.requested_model,
                AIUsageEvent.served_model,
                AIUsageEvent.asset_id,
            )
            .distinct()
            .join(AIAsset, AIAsset.id == AIUsageEvent.asset_id)
            .where(
                AIUsageEvent.tenant_id == tenant_id,
                AIUsageEvent.api_key_fingerprint.in_(fingerprints),
                AIUsageEvent.source != PLATFORM_SOURCE,
                AIAsset.tenant_id == tenant_id,
                AIAsset.vendor.in_(providers),
            )
        )
    ).all()
    asset_ids = {row.asset_id for row in observed}
    assets_by_id = (
        {
            a.id: a
            for a in (
                await db.execute(
                    select(AIAsset).where(
                        AIAsset.tenant_id == tenant_id, AIAsset.id.in_(asset_ids)
                    )
                )
            ).scalars()
        }
        if asset_ids
        else {}
    )

    # (vendor, fingerprint, model) -> [(source, observed asset)]
    sightings: dict[tuple[str, str, str], list[tuple[str, AIAsset]]] = {}
    for fp, source, requested, served, asset_id in observed:
        asset = assets_by_id.get(asset_id)
        if asset is None:
            continue
        for model in {asset.model, requested, served} - {None}:
            seen = sightings.setdefault((asset.vendor, fp, model), [])
            if (source, asset) not in seen:
                seen.append((source, asset))

    changes = AssetChanges()
    corroborated = 0
    for p_asset in platform_assets:
        key_id = _platform_key_id(p_asset)
        fp = by_provider_key.get((p_asset.vendor, key_id)) if key_id else None
        if fp is None or not p_asset.model:
            continue
        gained = False
        for source, o_asset in sightings.get((p_asset.vendor, fp, p_asset.model), []):
            gained |= _add_source(p_asset, source)
            if o_asset.id != p_asset.id and _add_source(o_asset, PLATFORM_SOURCE):
                changes.record(o_asset, False)
        if gained:
            corroborated += 1
            changes.record(p_asset, False)
    await changes.enqueue(db, tenant_id)
    return corroborated


# ──────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────

COMMANDS = ("status", "migrate", "rewrap")


async def _tenants(session_factory) -> list[UUID]:
    async with session_factory(info=rls.bypass_info(BYPASS_REASON)) as db:
        return list(
            (
                await db.execute(
                    select(ProviderCredential.tenant_id)
                    .distinct()
                    .order_by(ProviderCredential.tenant_id)
                )
            ).scalars()
        )


async def run(
    session_factory, command: str, tenant: UUID | None, dry_run: bool = False
) -> dict:
    tenants = [tenant] if tenant else await _tenants(session_factory)
    out: dict = {"command": command, "tenants": {}}
    actor = audit_trail.system_actor("provider-credentials-cli")
    for tenant_id in tenants:
        async with session_factory() as db:
            await rls.set_tenant(db, tenant_id)
            try:
                if command == "status":
                    res = await status(db, tenant_id)
                elif command == "migrate":
                    res = await migrate_tenant(db, tenant_id, actor=actor, dry_run=dry_run)
                else:
                    res = await rewrap_tenant(db, tenant_id, actor=actor, dry_run=dry_run)
            except _KMS_ERRORS as exc:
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
    parser = argparse.ArgumentParser(description="Provider admin credentials")
    parser.add_argument("command", choices=COMMANDS)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--tenant", type=UUID)
    target.add_argument("--all-tenants", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="migrate, rewrap: only count")
    args = parser.parse_args(argv)
    out = asyncio.run(_main(args.command, args.tenant, args.dry_run))
    print(json.dumps(out, indent=2, sort_keys=True))
    return 1 if out.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())
