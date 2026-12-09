"""Key-encryption key (KEK) providers for envelope encryption (#342).

The inference credential vault (collector.credential_vault) encrypts each
stored secret with its own random 256-bit data key (DEK) and stores the DEK
only *wrapped* by a KEK. A ``KeyProvider`` wraps and unwraps DEKs; it never
sees the secret itself. Each wrapped DEK carries a ``kek_ref`` naming the
provider and key (and, for Azure, the key version and algorithm) that
wrapped it, so data keys wrapped under an older KEK keep unwrapping while
``credential_vault.rewrap`` moves them to the current one, without
re-encrypting the secrets.

Providers (``PS_CREDENTIAL_KEK_PROVIDER``):

``local`` (default) — **development and tests only;
not for production.** Wraps DEKs with AES-256-GCM under a key derived
(HKDF-SHA256) from ``PS_CREDENTIAL_KEK_KEYS``, a ``"kid:key,kid:key"``
keyring of its own: the first entry wraps, every entry unwraps. It is a
separate root from ``PS_WEBHOOK_SECRET_KEYS`` (webhook signing secrets and
provider admin keys), so leaking one keyring does not open the other. The
KEK lives in the collector's environment, next to the database credentials,
so it protects against a database-only leak and nothing more.
``kek_ref`` = ``local:<kid>``.

``azure-keyvault`` — Azure Key Vault or Managed HSM ``wrapKey`` /
``unwrapKey`` (REST API 7.4, over httpx). Only the 32-byte DEK is sent to
Key Vault, never the secret. The key is ``PS_AZURE_KEYVAULT_KEY_ID``
(``https://<vault>.vault.azure.net/keys/<name>[/<version>]``; without a
version, Key Vault wraps with the current version and the returned
versioned id is stored). Algorithm ``PS_AZURE_KEYVAULT_WRAP_ALGORITHM``
(RSA-OAEP-256 by default; A256KW for Managed HSM AES keys).
``kek_ref`` = ``azure-keyvault:<alg>:<versioned key id>``.

  - Hosts: the key URL must be ``https://<name>.<suffix>/keys/...`` with a
    suffix in ``AZURE_HOST_SUFFIXES`` (public, China and US Government
    clouds, Key Vault and Managed HSM). No port, query, credentials or
    other host, so a misconfiguration (or a tampered ``kek_ref`` row)
    cannot send a token or a data key anywhere else. The same check runs
    on every stored ``kek_ref`` before an unwrap and on the key id Key
    Vault returns.
  - Unwrap is also pinned to the configured key (same vault and key name,
    any version) plus the keys listed in
    ``PS_AZURE_KEYVAULT_UNWRAP_KEY_IDS`` (comma-separated, for a move
    between vaults or keys). A ``kek_ref`` naming any other key, even in
    another vault on an allowed host, is refused before any call: a vault
    an attacker controls could otherwise hand back a data key of their
    choosing for a forged row.
  - Authentication: workload identity (``AZURE_FEDERATED_TOKEN_FILE``,
    AKS) or managed identity (``AZURE_CLIENT_ID`` picks a user-assigned
    one), through the optional ``azure-identity`` package
    (``pip install "prompt-shields-collector[azure-keyvault]"``). Client
    secrets in the environment are deliberately not supported.
  - Permissions: ``wrapKey``, ``unwrapKey`` and ``get`` on the key (the
    built-in "Key Vault Crypto User" role, or a Managed HSM local role with
    those data actions). ``get`` is used only to find the current version
    for ``credential_vault rewrap``.

``aws-kms`` — AWS KMS ``Encrypt`` / ``Decrypt`` with a symmetric key
(``PS_AWS_KMS_KEY_ARN``, a key ARN, not an alias), through the optional
``boto3`` package (``pip install "prompt-shields-collector[aws-kms]"``).
``kek_ref`` = ``aws-kms:<key ARN>``.

  - Endpoint: ``https://kms.<region>.amazonaws.com`` (``.amazonaws.com.cn``
    in China; ``kms-fips.`` with ``PS_AWS_KMS_FIPS=true``), built from the
    validated ARN only: ``AWS_ENDPOINT_URL*`` and stored rows cannot point
    the client anywhere else.
  - Unwrap is pinned: ``Decrypt`` names ``KeyId`` (so KMS refuses a blob made
    under another key), the stored ARN must be the configured key or one of
    ``PS_AWS_KMS_UNWRAP_KEY_ARNS``, and the key KMS reports must match.
  - The row context goes in as encryption context (a SHA-256 digest of it).
  - Authentication: workload identity or ambient role credentials only
    (IRSA / web identity, EKS Pod Identity, ECS task role, EC2 instance
    profile; ``AWS_AMBIENT_METHODS``). Static access keys from the
    environment or a credentials file are refused.
  - Permissions: ``kms:Encrypt`` and ``kms:Decrypt`` on the key. KMS
    automatic key rotation keeps the ARN (old ciphertexts keep
    decrypting), so ``rewrap`` is only needed to move to another key.

``gcp-kms`` — Google Cloud KMS ``encrypt`` / ``decrypt`` (REST v1 over
httpx) with a symmetric key (``PS_GCP_KMS_KEY_NAME``,
``projects/<p>/locations/<l>/keyRings/<r>/cryptoKeys/<k>``), the row
context as additional authenticated data.
``kek_ref`` = ``gcp-kms:<key name>/cryptoKeyVersions/<n>``.

  - Host: ``cloudkms.googleapis.com`` only (fixed; not configurable).
  - Unwrap is pinned to the configured key plus
    ``PS_GCP_KMS_UNWRAP_KEY_NAMES``; ``decrypt`` is called on that key, and
    the key version Cloud KMS reports on encrypt must belong to it.
  - Authentication: Application Default Credentials from GKE Workload
    Identity, the metadata server or workload identity federation, through
    the optional ``google-auth`` package (``[gcp-kms]`` extra). Service
    account key files and user credentials are refused.
  - Permissions: ``cloudkms.cryptoKeyVersions.useToEncrypt`` and
    ``useToDecrypt`` (role "Cloud KMS CryptoKey Encrypter/Decrypter") and
    ``cloudkms.cryptoKeys.get`` (to find the primary version for
    ``rewrap``, e.g. "Cloud KMS Viewer").

``vault-transit`` — HashiCorp Vault (or OpenBao) Transit ``encrypt`` /
``decrypt`` at ``PS_VAULT_ADDR`` (``https://<host>[:<port>]``, nothing
else), key ``PS_VAULT_TRANSIT_KEY`` under ``PS_VAULT_TRANSIT_MOUNT``
(``transit``). No extra package.
``kek_ref`` = ``vault-transit:<mount>/<key>:v<version>``.

  - The address is never stored in a row: every call goes to the
    configured origin, without redirects, and an unwrap is pinned to the
    configured key plus ``PS_VAULT_TRANSIT_UNWRAP_KEYS`` (same Vault); the
    ciphertext's ``vault:v<n>:`` version must match the ``kek_ref``.
  - Authentication: the pod's service account token
    (``PS_VAULT_JWT_PATH``) logged in through the Kubernetes or JWT auth
    method (``PS_VAULT_AUTH_MOUNT``, ``PS_VAULT_AUTH_ROLE``); the Vault token
    lives in memory only and is renewed by logging in again. A static
    ``VAULT_TOKEN`` is deliberately not supported. ``PS_VAULT_CA_CERT``
    trusts a private CA; ``PS_VAULT_NAMESPACE`` for Vault Enterprise.
  - Policy: ``update`` on ``<mount>/encrypt/<key>`` and
    ``<mount>/decrypt/<key>``, ``read`` on ``<mount>/keys/<key>`` (for
    ``rewrap`` after ``vault write -f <mount>/keys/<key>/rotate``).

Adding a provider is a new class with the same three methods and a
``kek_ref`` prefix, registered in ``PROVIDERS`` and ``_build``.

Errors never contain key material: ``KeyProviderError`` messages carry the
provider, an HTTP status and the Key Vault error code at most.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import re
import secrets
import ssl
import time
from dataclasses import dataclass
from datetime import UTC
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
from cryptography.exceptions import InvalidTag

from collector import secret_keyring
from collector.config import settings

logger = logging.getLogger(__name__)

DEK_BYTES = 32

LOCAL = "local"
AZURE_KEYVAULT = "azure-keyvault"
AWS_KMS = "aws-kms"
GCP_KMS = "gcp-kms"
VAULT_TRANSIT = "vault-transit"
PROVIDERS = (LOCAL, AZURE_KEYVAULT, AWS_KMS, GCP_KMS, VAULT_TRANSIT)

LOCAL_KEYRING_ENV = "PS_CREDENTIAL_KEK_KEYS"
# HKDF purpose label: a local KEK never doubles as a webhook keyring key.
_LOCAL_INFO = b"prompt-shields credential kek v1"


class KeyProviderNotConfigured(RuntimeError):
    """The KEK provider is unknown, unconfigured or misconfigured."""


class KeyProviderError(RuntimeError):
    """A wrap or unwrap failed (unreachable key service, refused, wrong key
    or tampered data). The message never contains key material."""


@dataclass(frozen=True)
class WrappedKey:
    kek_ref: str
    wrapped: bytes


class KeyProvider(Protocol):
    name: str

    async def wrap(self, dek: bytes, context: bytes) -> WrappedKey:
        """Wrap ``dek`` under the current KEK. ``context`` is authenticated
        where the algorithm supports it (local); RSA-OAEP and A256KW do
        not, and the vault binds the payload to the same context anyway."""
        ...

    async def unwrap(self, kek_ref: str, wrapped: bytes, context: bytes) -> bytes:
        ...

    async def current_ref(self) -> str:
        """The ``kek_ref`` a wrap would carry now."""
        ...


def ref_provider(kek_ref: str) -> str:
    return kek_ref.split(":", 1)[0]


# ──────────────────────────────────────────────────────────────────────
# Local keyring (development only)
# ──────────────────────────────────────────────────────────────────────

_local_warned = False


class LocalKeyProvider:
    """AES-256-GCM key wrap under PS_CREDENTIAL_KEK_KEYS. Not for production."""

    name = LOCAL

    def _ring(self) -> list[tuple[str, str]]:
        return secret_keyring.parse_keyring(settings.credential_kek_keys, LOCAL_KEYRING_ENV)

    def _active(self) -> tuple[str, str]:
        try:
            ring = self._ring()
        except secret_keyring.KeyringNotConfigured as exc:
            raise KeyProviderNotConfigured(str(exc)) from None
        if not ring:
            raise KeyProviderNotConfigured(f"{LOCAL_KEYRING_ENV} is not set")
        return ring[0]

    async def current_ref(self) -> str:
        return f"{LOCAL}:{self._active()[0]}"

    async def wrap(self, dek: bytes, context: bytes) -> WrappedKey:
        global _local_warned
        kid, key = self._active()
        if not _local_warned:
            _local_warned = True
            logger.warning(
                "credential vault: PS_CREDENTIAL_KEK_PROVIDER=local wraps data keys "
                "with a key from the environment; use a KMS provider in production"
            )
        nonce = secrets.token_bytes(12)
        ct = secret_keyring.derive(key, _LOCAL_INFO).encrypt(
            nonce, dek, context + b"." + kid.encode()
        )
        return WrappedKey(f"{LOCAL}:{kid}", nonce + ct)

    async def unwrap(self, kek_ref: str, wrapped: bytes, context: bytes) -> bytes:
        prefix, _, kid = kek_ref.partition(":")
        if prefix != LOCAL or not secret_keyring.KEY_ID_RE.fullmatch(kid):
            raise KeyProviderError("not a local kek_ref")
        try:
            key = dict(self._ring()).get(kid)
        except secret_keyring.KeyringNotConfigured as exc:
            raise KeyProviderNotConfigured(str(exc)) from None
        if key is None:
            raise KeyProviderNotConfigured(
                f"data key is wrapped by {LOCAL_KEYRING_ENV} key id {kid!r}, "
                "which this process does not have"
            )
        try:
            return secret_keyring.derive(key, _LOCAL_INFO).decrypt(
                wrapped[:12], wrapped[12:], context + b"." + kid.encode()
            )
        except (InvalidTag, ValueError):
            raise KeyProviderError("data key could not be unwrapped") from None


# ──────────────────────────────────────────────────────────────────────
# Azure Key Vault / Managed HSM
# ──────────────────────────────────────────────────────────────────────

API_VERSION = "7.4"
# Key Vault and Managed HSM DNS suffixes: public, China (21Vianet) and US
# Government clouds. Nothing else is ever contacted.
AZURE_HOST_SUFFIXES: tuple[str, ...] = (
    "vault.azure.net",
    "vault.azure.cn",
    "vault.usgovcloudapi.net",
    "managedhsm.azure.net",
    "managedhsm.azure.cn",
    "managedhsm.usgovcloudapi.net",
)
WRAP_ALGORITHMS: tuple[str, ...] = ("RSA-OAEP-256", "RSA-OAEP", "A256KW")
# Vault / HSM names: 3-24 characters, letters, digits and single hyphens,
# starting with a letter and not ending with a hyphen.
_VAULT_NAME = r"[a-z](?:[a-z0-9]|-(?!-)){1,22}[a-z0-9]"
_HOST_RE = re.compile(
    rf"({_VAULT_NAME})\.({'|'.join(re.escape(s) for s in AZURE_HOST_SUFFIXES)})"
)
_KEY_NAME_RE = re.compile(r"[A-Za-z0-9-]{1,127}")
_KEY_VERSION_RE = re.compile(r"[0-9a-fA-F]{32}")
# Refresh a cached access token this long before it expires.
_TOKEN_SKEW_SECONDS = 300


@dataclass(frozen=True)
class AzureKeyId:
    host: str
    name: str
    version: str | None

    @property
    def suffix(self) -> str:
        return self.host.split(".", 1)[1]

    @property
    def scope(self) -> str:
        """OAuth scope for this cloud's Key Vault / Managed HSM data plane."""
        return f"https://{self.suffix}/.default"

    @property
    def url(self) -> str:
        base = f"https://{self.host}/keys/{self.name}"
        return f"{base}/{self.version}" if self.version else base


def parse_azure_key_id(value: str, *, require_version: bool = False) -> AzureKeyId:
    """Validate a Key Vault key id. Raises KeyProviderNotConfigured, naming
    what is wrong but not echoing the value."""
    try:
        parts = urlsplit(value.strip())
        port = parts.port  # raises ValueError for a malformed port
    except ValueError:
        parts, port = urlsplit(""), -1
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https"
        or parts.username is not None
        or parts.password is not None
        or port is not None
        or parts.query
        or parts.fragment
        or not _HOST_RE.fullmatch(host)
        # hostname drops a trailing dot and lowercases; the netloc must be
        # exactly the host, so nothing about it is ambiguous.
        or parts.netloc.lower() != host
    ):
        raise KeyProviderNotConfigured(
            "Azure Key Vault key id must be https://<vault>.<suffix>/keys/<name>"
            f"[/<version>] with a suffix in {', '.join(AZURE_HOST_SUFFIXES)}, "
            "and no port, query or credentials"
        )
    segments = parts.path.split("/")
    if (
        len(segments) not in (3, 4)
        or segments[0] != ""
        or segments[1] != "keys"
        or not _KEY_NAME_RE.fullmatch(segments[2])
        or (len(segments) == 4 and not _KEY_VERSION_RE.fullmatch(segments[3]))
    ):
        raise KeyProviderNotConfigured(
            "Azure Key Vault key id path must be /keys/<name>[/<32 hex version>]"
        )
    version = segments[3].lower() if len(segments) == 4 else None
    if require_version and version is None:
        raise KeyProviderNotConfigured("stored Azure Key Vault key id has no version")
    return AzureKeyId(host=host, name=segments[2], version=version)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64url(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def default_azure_credential() -> Any:
    """Workload identity when AZURE_FEDERATED_TOKEN_FILE is set (AKS
    workload identity webhook), else managed identity (AZURE_CLIENT_ID
    picks a user-assigned identity). Never a client secret."""
    try:
        from azure.identity import (  # type: ignore[import-not-found]
            ManagedIdentityCredential,
            WorkloadIdentityCredential,
        )
    except ImportError:
        raise KeyProviderNotConfigured(
            "PS_CREDENTIAL_KEK_PROVIDER=azure-keyvault needs the azure-identity "
            'package: pip install "prompt-shields-collector[azure-keyvault]"'
        ) from None
    if os.environ.get("AZURE_FEDERATED_TOKEN_FILE"):
        return WorkloadIdentityCredential()
    client_id = os.environ.get("AZURE_CLIENT_ID") or None
    return ManagedIdentityCredential(client_id=client_id)


class AzureKeyVaultProvider:
    """wrapKey / unwrapKey against Azure Key Vault or Managed HSM."""

    name = AZURE_KEYVAULT

    def __init__(
        self,
        key_id: str,
        *,
        algorithm: str = "RSA-OAEP-256",
        timeout: float = 5.0,
        credential: Any = None,
        transport: httpx.AsyncBaseTransport | None = None,
        unwrap_key_ids: tuple[str, ...] = (),
    ) -> None:
        if algorithm not in WRAP_ALGORITHMS:
            raise KeyProviderNotConfigured(
                f"PS_AZURE_KEYVAULT_WRAP_ALGORITHM must be one of {', '.join(WRAP_ALGORITHMS)}"
            )
        self.key = parse_azure_key_id(key_id) if key_id else None
        self.unwrap_keys = tuple(parse_azure_key_id(k) for k in unwrap_key_ids if k.strip())
        self.algorithm = algorithm
        self.timeout = timeout
        self._credential = credential
        self._transport = transport
        self._tokens: dict[str, tuple[str, float]] = {}
        self._lock = asyncio.Lock()

    def _configured_key(self) -> AzureKeyId:
        if self.key is None:
            raise KeyProviderNotConfigured("PS_AZURE_KEYVAULT_KEY_ID is not set")
        return self.key

    async def _token(self, scope: str) -> str:
        async with self._lock:
            cached = self._tokens.get(scope)
            if cached and cached[1] - _TOKEN_SKEW_SECONDS > time.time():
                return cached[0]
            if self._credential is None:
                self._credential = default_azure_credential()
            try:
                # azure-identity's credentials are synchronous: keep the
                # event loop free while one talks to the identity endpoint.
                token = await asyncio.to_thread(self._credential.get_token, scope)
            except Exception as exc:  # noqa: BLE001 - azure-identity raises many types
                raise KeyProviderError(
                    f"azure-keyvault: could not get an access token ({type(exc).__name__})"
                ) from None
            self._tokens[scope] = (token.token, float(token.expires_on))
            return token.token

    async def _call(self, key: AzureKeyId, op: str, body: dict | None) -> dict:
        url = f"{key.url}/{op}" if op else key.url
        token = await self._token(key.scope)
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout, transport=self._transport, follow_redirects=False
            ) as client:
                if body is None:
                    resp = await client.get(
                        url, params={"api-version": API_VERSION}, headers=headers
                    )
                else:
                    resp = await client.post(
                        url, params={"api-version": API_VERSION}, headers=headers, json=body
                    )
        except httpx.HTTPError as exc:
            raise KeyProviderError(
                f"azure-keyvault: {op or 'get'} failed ({type(exc).__name__})"
            ) from None
        if resp.status_code != 200:
            code = ""
            try:
                code = str(resp.json().get("error", {}).get("code", ""))[:64]
            except Exception:  # noqa: BLE001 - any non-JSON error body
                code = ""
            if resp.status_code == 401:
                self._tokens.pop(key.scope, None)
            raise KeyProviderError(
                f"azure-keyvault: {op or 'get'} returned HTTP {resp.status_code}"
                + (f" ({code})" if re.fullmatch(r"[A-Za-z0-9_.-]+", code) else "")
            )
        try:
            data = resp.json()
        except ValueError:
            raise KeyProviderError(f"azure-keyvault: {op or 'get'} returned invalid JSON") from None
        if not isinstance(data, dict):
            raise KeyProviderError(f"azure-keyvault: {op or 'get'} returned invalid JSON")
        return data

    def _may_unwrap(self, key: AzureKeyId) -> bool:
        """Whether a stored key id is the configured key (any version) or one
        listed in PS_AZURE_KEYVAULT_UNWRAP_KEY_IDS (same vault and name)."""
        return any(
            allowed.host == key.host and allowed.name.lower() == key.name.lower()
            for allowed in (self.key, *self.unwrap_keys)
            if allowed is not None
        )

    def _returned_key(self, requested: AzureKeyId, kid: object) -> AzureKeyId:
        """The versioned key id Key Vault reports, which must be the key we
        asked for (same host and name)."""
        try:
            got = parse_azure_key_id(str(kid), require_version=True)
        except KeyProviderNotConfigured:
            raise KeyProviderError("azure-keyvault: response has an invalid key id") from None
        if got.host != requested.host or got.name.lower() != requested.name.lower():
            raise KeyProviderError("azure-keyvault: response names another key")
        if requested.version and got.version != requested.version:
            raise KeyProviderError("azure-keyvault: response names another key version")
        return got

    def _ref(self, key: AzureKeyId) -> str:
        return f"{AZURE_KEYVAULT}:{self.algorithm}:{key.url}"

    async def current_ref(self) -> str:
        key = self._configured_key()
        if key.version:
            return self._ref(key)
        data = await self._call(key, "", None)
        return self._ref(self._returned_key(key, (data.get("key") or {}).get("kid")))

    async def wrap(self, dek: bytes, context: bytes) -> WrappedKey:
        key = self._configured_key()
        data = await self._call(key, "wrapkey", {"alg": self.algorithm, "value": _b64url(dek)})
        got = self._returned_key(key, data.get("kid"))
        value = data.get("value")
        if not isinstance(value, str) or not value:
            raise KeyProviderError("azure-keyvault: wrapkey returned no value")
        try:
            wrapped = _unb64url(value)
        except ValueError:
            raise KeyProviderError("azure-keyvault: wrapkey returned invalid base64") from None
        return WrappedKey(self._ref(got), wrapped)

    async def unwrap(self, kek_ref: str, wrapped: bytes, context: bytes) -> bytes:
        prefix, _, rest = kek_ref.partition(":")
        algorithm, _, key_url = rest.partition(":")
        if prefix != AZURE_KEYVAULT or algorithm not in WRAP_ALGORITHMS:
            raise KeyProviderError("not an azure-keyvault kek_ref")
        try:
            key = parse_azure_key_id(key_url, require_version=True)
        except KeyProviderNotConfigured:
            raise KeyProviderError("stored azure-keyvault kek_ref is invalid") from None
        if not self._may_unwrap(key):
            if self.key is None and not self.unwrap_keys:
                raise KeyProviderNotConfigured("PS_AZURE_KEYVAULT_KEY_ID is not set")
            raise KeyProviderError(
                "stored azure-keyvault kek_ref names a key that is neither "
                "PS_AZURE_KEYVAULT_KEY_ID nor in PS_AZURE_KEYVAULT_UNWRAP_KEY_IDS"
            )
        data = await self._call(key, "unwrapkey", {"alg": algorithm, "value": _b64url(wrapped)})
        self._returned_key(key, data.get("kid"))
        value = data.get("value")
        try:
            dek = _unb64url(value) if isinstance(value, str) else b""
        except ValueError:
            dek = b""
        if len(dek) != DEK_BYTES:
            raise KeyProviderError("azure-keyvault: unwrapkey returned no data key")
        return dek


# ──────────────────────────────────────────────────────────────────────
# Shared helpers for the cloud providers
# ──────────────────────────────────────────────────────────────────────

_ERROR_CODE_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def _safe_code(value: object) -> str:
    """An error code from a KMS reply, if it looks like one (never free text,
    which could echo request data)."""
    code = str(value or "")
    return f" ({code})" if _ERROR_CODE_RE.fullmatch(code) else ""


def _split_list(value: str) -> tuple[str, ...]:
    return tuple(v.strip() for v in (value or "").split(",") if v.strip())


def _context_digest(context: bytes) -> str:
    return hashlib.sha256(context).hexdigest()


# ──────────────────────────────────────────────────────────────────────
# AWS KMS
# ──────────────────────────────────────────────────────────────────────

# Partition -> DNS suffix of its KMS endpoints, and the region prefixes it
# owns. Nothing else is ever contacted: the endpoint is built from the
# validated key ARN, never from AWS_ENDPOINT_URL* or a stored row.
AWS_PARTITIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "aws": ("amazonaws.com", ()),
    "aws-cn": ("amazonaws.com.cn", ("cn-",)),
    "aws-us-gov": ("amazonaws.com", ("us-gov-",)),
}
_AWS_KEY_ARN_RE = re.compile(
    r"arn:(aws|aws-cn|aws-us-gov):kms:([a-z]{2}(?:-gov)?-[a-z]+-[0-9]):([0-9]{12}):key/"
    r"((?:mrk-)?[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
)
# botocore credential sources that are workload identity or ambient role
# credentials: IRSA / web identity, EKS Pod Identity and ECS task roles,
# EC2 instance profiles. Static access keys (environment, credentials or
# config file) and credential_process are refused.
AWS_AMBIENT_METHODS: tuple[str, ...] = (
    "assume-role-with-web-identity",
    "container-role",
    "iam-role",
)


@dataclass(frozen=True)
class AwsKeyArn:
    partition: str
    region: str
    account: str
    key_id: str

    @property
    def arn(self) -> str:
        return f"arn:{self.partition}:kms:{self.region}:{self.account}:key/{self.key_id}"

    def endpoint(self, fips: bool = False) -> str:
        suffix = AWS_PARTITIONS[self.partition][0]
        return f"https://{'kms-fips' if fips else 'kms'}.{self.region}.{suffix}"


def parse_aws_key_arn(value: str) -> AwsKeyArn:
    """Validate a KMS key ARN (not an alias: unwrap is pinned to a key).
    Raises KeyProviderNotConfigured without echoing the value."""
    m = _AWS_KEY_ARN_RE.fullmatch(value.strip())
    if m:
        partition, region, account, key_id = m.groups()
        prefixes = AWS_PARTITIONS[partition][1]
        owned = any(region.startswith(p) for p in prefixes) if prefixes else not any(
            region.startswith(p) for _, (_, ps) in AWS_PARTITIONS.items() for p in ps
        )
        if owned:
            return AwsKeyArn(partition, region, account, key_id)
    raise KeyProviderNotConfigured(
        "AWS KMS key must be a key ARN, arn:<aws|aws-cn|aws-us-gov>:kms:<region>:"
        "<account>:key/<key id> (not an alias), with a region of that partition"
    )


def default_aws_kms_client(key: AwsKeyArn, endpoint: str, timeout: float) -> Any:
    """A boto3 KMS client for ``key``'s region and ``endpoint``, on ambient
    credentials only (AWS_AMBIENT_METHODS). Blocking: call in a thread."""
    try:
        import boto3  # type: ignore[import-not-found]
        from botocore.config import Config  # type: ignore[import-not-found]
    except ImportError:
        raise KeyProviderNotConfigured(
            "PS_CREDENTIAL_KEK_PROVIDER=aws-kms needs boto3: "
            'pip install "prompt-shields-collector[aws-kms]"'
        ) from None
    session = boto3.session.Session()
    creds = session.get_credentials()
    method = getattr(creds, "method", None) if creds is not None else None
    if method not in AWS_AMBIENT_METHODS:
        raise KeyProviderNotConfigured(
            "aws-kms: use workload identity (IRSA / web identity, EKS Pod Identity, "
            "an ECS task role or an EC2 instance profile); static access keys are "
            f"not supported (credentials found: {method or 'none'})"
        )
    return session.client(
        "kms",
        region_name=key.region,
        endpoint_url=endpoint,
        config=Config(
            connect_timeout=timeout,
            read_timeout=timeout,
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


class AwsKmsProvider:
    """Encrypt / Decrypt of the data key under an AWS KMS symmetric key."""

    name = AWS_KMS

    def __init__(
        self,
        key_arn: str,
        *,
        unwrap_key_arns: tuple[str, ...] = (),
        fips: bool = False,
        timeout: float = 5.0,
        client_factory: Any = None,
    ) -> None:
        self.key = parse_aws_key_arn(key_arn) if key_arn.strip() else None
        self.unwrap_keys = tuple(parse_aws_key_arn(k) for k in unwrap_key_arns if k.strip())
        self.fips = fips
        self.timeout = timeout
        self._factory = client_factory or default_aws_kms_client
        self._clients: dict[str, Any] = {}
        self._lock = asyncio.Lock()

    def _configured_key(self) -> AwsKeyArn:
        if self.key is None:
            raise KeyProviderNotConfigured("PS_AWS_KMS_KEY_ARN is not set")
        return self.key

    async def _client(self, key: AwsKeyArn) -> Any:
        endpoint = key.endpoint(self.fips)
        async with self._lock:
            client = self._clients.get(endpoint)
            if client is None:
                try:
                    client = await asyncio.to_thread(self._factory, key, endpoint, self.timeout)
                except KeyProviderNotConfigured:
                    raise
                except Exception as exc:  # noqa: BLE001 - botocore raises many types
                    raise KeyProviderError(
                        f"aws-kms: could not create a client ({type(exc).__name__})"
                    ) from None
                self._clients[endpoint] = client
            return client

    async def _invoke(self, key: AwsKeyArn, op: str, **kwargs: Any) -> dict:
        client = await self._client(key)
        try:
            resp = await asyncio.to_thread(getattr(client, op), **kwargs)
        except Exception as exc:  # noqa: BLE001 - botocore raises many types
            code = ""
            response = getattr(exc, "response", None)
            if isinstance(response, dict):
                code = (response.get("Error") or {}).get("Code", "")
            raise KeyProviderError(
                f"aws-kms: {op} failed ({type(exc).__name__}){_safe_code(code)}"
            ) from None
        if not isinstance(resp, dict):
            raise KeyProviderError(f"aws-kms: {op} returned an invalid response")
        return resp

    @staticmethod
    def _encryption_context(context: bytes) -> dict[str, str]:
        # Authenticated by KMS and visible in CloudTrail: a digest, so the
        # trail shows a stable value per row without the tenant and row ids.
        return {
            "prompt-shields:purpose": "credential-dek",
            "prompt-shields:context": _context_digest(context),
        }

    def _may_unwrap(self, key: AwsKeyArn) -> bool:
        return any(key == allowed for allowed in (self.key, *self.unwrap_keys) if allowed)

    @staticmethod
    def _check_key(op: str, requested: AwsKeyArn, got: object) -> None:
        if got != requested.arn:
            raise KeyProviderError(f"aws-kms: {op} response names another key")

    async def current_ref(self) -> str:
        return f"{AWS_KMS}:{self._configured_key().arn}"

    async def wrap(self, dek: bytes, context: bytes) -> WrappedKey:
        key = self._configured_key()
        resp = await self._invoke(
            key,
            "encrypt",
            KeyId=key.arn,
            Plaintext=dek,
            EncryptionContext=self._encryption_context(context),
            EncryptionAlgorithm="SYMMETRIC_DEFAULT",
        )
        self._check_key("encrypt", key, resp.get("KeyId"))
        blob = resp.get("CiphertextBlob")
        if not isinstance(blob, bytes | bytearray) or not blob:
            raise KeyProviderError("aws-kms: encrypt returned no ciphertext")
        return WrappedKey(f"{AWS_KMS}:{key.arn}", bytes(blob))

    async def unwrap(self, kek_ref: str, wrapped: bytes, context: bytes) -> bytes:
        prefix, _, arn = kek_ref.partition(":")
        if prefix != AWS_KMS:
            raise KeyProviderError("not an aws-kms kek_ref")
        try:
            key = parse_aws_key_arn(arn)
        except KeyProviderNotConfigured:
            raise KeyProviderError("stored aws-kms kek_ref is invalid") from None
        if not self._may_unwrap(key):
            if self.key is None and not self.unwrap_keys:
                raise KeyProviderNotConfigured("PS_AWS_KMS_KEY_ARN is not set")
            raise KeyProviderError(
                "stored aws-kms kek_ref names a key that is neither PS_AWS_KMS_KEY_ARN "
                "nor in PS_AWS_KMS_UNWRAP_KEY_ARNS"
            )
        # KeyId pins the call: KMS refuses a ciphertext made under any other
        # key instead of using the key id embedded in the blob.
        resp = await self._invoke(
            key,
            "decrypt",
            KeyId=key.arn,
            CiphertextBlob=wrapped,
            EncryptionContext=self._encryption_context(context),
            EncryptionAlgorithm="SYMMETRIC_DEFAULT",
        )
        self._check_key("decrypt", key, resp.get("KeyId"))
        dek = resp.get("Plaintext")
        if not isinstance(dek, bytes | bytearray) or len(dek) != DEK_BYTES:
            raise KeyProviderError("aws-kms: decrypt returned no data key")
        return bytes(dek)


# ──────────────────────────────────────────────────────────────────────
# Google Cloud KMS
# ──────────────────────────────────────────────────────────────────────

# The only host contacted: the global Cloud KMS endpoint (it serves every
# location). Never configurable, never taken from a stored row.
GCP_KMS_HOST = "cloudkms.googleapis.com"
GCP_KMS_SCOPE = "https://www.googleapis.com/auth/cloudkms"
_GCP_ID = r"[A-Za-z0-9_-]{1,63}"
_GCP_KEY_RE = re.compile(
    r"projects/([a-z][a-z0-9-]{4,28}[a-z0-9])/locations/([a-z0-9-]{1,63})"
    rf"/keyRings/({_GCP_ID})/cryptoKeys/({_GCP_ID})(?:/cryptoKeyVersions/([1-9][0-9]{{0,9}}))?"
)


@dataclass(frozen=True)
class GcpKeyName:
    project: str
    location: str
    key_ring: str
    key: str
    version: str | None = None

    @property
    def key_path(self) -> str:
        return (
            f"projects/{self.project}/locations/{self.location}/keyRings/{self.key_ring}"
            f"/cryptoKeys/{self.key}"
        )

    @property
    def path(self) -> str:
        return f"{self.key_path}/cryptoKeyVersions/{self.version}" if self.version else (
            self.key_path
        )

    def same_key(self, other: GcpKeyName) -> bool:
        return self.key_path == other.key_path


def parse_gcp_key_name(value: str, *, version: str = "forbid") -> GcpKeyName:
    """Validate a Cloud KMS key name. ``version``: forbid, allow or require a
    ``/cryptoKeyVersions/<n>`` suffix. Raises KeyProviderNotConfigured."""
    m = _GCP_KEY_RE.fullmatch(value.strip())
    if not m or (version == "forbid" and m.group(5)) or (version == "require" and not m.group(5)):
        raise KeyProviderNotConfigured(
            "Cloud KMS key must be projects/<project>/locations/<location>/keyRings/"
            "<ring>/cryptoKeys/<key>"
            + (" (no version)" if version == "forbid" else "")
            + (" with /cryptoKeyVersions/<n>" if version == "require" else "")
        )
    return GcpKeyName(*m.groups())


def default_gcp_token_source() -> Any:
    """Application Default Credentials restricted to ambient identities:
    GKE Workload Identity / the metadata server, workload identity
    federation, impersonation. Service account key files and user
    credentials are refused. Returns a blocking ``() -> (token, expiry)``."""
    try:
        import google.auth  # type: ignore[import-not-found]
        from google.auth.transport.requests import Request  # type: ignore[import-not-found]
    except ImportError:
        raise KeyProviderNotConfigured(
            "PS_CREDENTIAL_KEK_PROVIDER=gcp-kms needs google-auth: "
            'pip install "prompt-shields-collector[gcp-kms]"'
        ) from None
    try:
        creds, _ = google.auth.default(scopes=[GCP_KMS_SCOPE])
    except Exception as exc:  # noqa: BLE001 - DefaultCredentialsError and friends
        raise KeyProviderNotConfigured(
            f"gcp-kms: no Google credentials ({type(exc).__name__})"
        ) from None
    module = type(creds).__module__
    if module.startswith(("google.oauth2.service_account", "google.oauth2.credentials")):
        raise KeyProviderNotConfigured(
            "gcp-kms: use GKE Workload Identity, the metadata server or workload "
            "identity federation; service account key files and user credentials "
            "are not supported"
        )

    def fetch() -> tuple[str, float]:
        creds.refresh(Request())
        expiry = getattr(creds, "expiry", None)
        expires = expiry.replace(tzinfo=expiry.tzinfo or UTC).timestamp() if expiry else (
            time.time() + 300
        )
        return creds.token, expires

    return fetch


class GcpKmsProvider:
    """encrypt / decrypt of the data key under a Cloud KMS symmetric key
    (REST v1 over httpx), with the row context as additional
    authenticated data."""

    name = GCP_KMS

    def __init__(
        self,
        key_name: str,
        *,
        unwrap_key_names: tuple[str, ...] = (),
        timeout: float = 5.0,
        token_source: Any = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.key = parse_gcp_key_name(key_name) if key_name.strip() else None
        self.unwrap_keys = tuple(
            parse_gcp_key_name(k, version="allow") for k in unwrap_key_names if k.strip()
        )
        self.timeout = timeout
        self._token_source = token_source
        self._transport = transport
        self._token: tuple[str, float] | None = None
        self._lock = asyncio.Lock()

    def _configured_key(self) -> GcpKeyName:
        if self.key is None:
            raise KeyProviderNotConfigured("PS_GCP_KMS_KEY_NAME is not set")
        return self.key

    async def _access_token(self) -> str:
        async with self._lock:
            if self._token and self._token[1] - _TOKEN_SKEW_SECONDS > time.time():
                return self._token[0]
            if self._token_source is None:
                self._token_source = default_gcp_token_source()
            try:
                token, expires = await asyncio.to_thread(self._token_source)
            except KeyProviderNotConfigured:
                raise
            except Exception as exc:  # noqa: BLE001 - google-auth raises many types
                raise KeyProviderError(
                    f"gcp-kms: could not get an access token ({type(exc).__name__})"
                ) from None
            self._token = (str(token), float(expires))
            return self._token[0]

    async def _call(self, op: str, path: str, body: dict | None) -> dict:
        url = f"https://{GCP_KMS_HOST}/v1/{path}" + (f":{op}" if body is not None else "")
        headers = {"Authorization": f"Bearer {await self._access_token()}"}
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout, transport=self._transport, follow_redirects=False
            ) as client:
                if body is None:
                    resp = await client.get(url, headers=headers)
                else:
                    resp = await client.post(url, headers=headers, json=body)
        except httpx.HTTPError as exc:
            raise KeyProviderError(f"gcp-kms: {op} failed ({type(exc).__name__})") from None
        if resp.status_code != 200:
            code = ""
            try:
                code = resp.json().get("error", {}).get("status", "")
            except Exception:  # noqa: BLE001 - any non-JSON error body
                code = ""
            if resp.status_code == 401:
                self._token = None
            raise KeyProviderError(
                f"gcp-kms: {op} returned HTTP {resp.status_code}{_safe_code(code)}"
            )
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise KeyProviderError(f"gcp-kms: {op} returned invalid JSON")
        return data

    def _returned_version(self, op: str, requested: GcpKeyName, name: object) -> GcpKeyName:
        try:
            got = parse_gcp_key_name(str(name), version="require")
        except KeyProviderNotConfigured:
            raise KeyProviderError(f"gcp-kms: {op} response has an invalid key name") from None
        if not got.same_key(requested):
            raise KeyProviderError(f"gcp-kms: {op} response names another key")
        return got

    def _may_unwrap(self, key: GcpKeyName) -> bool:
        return any(key.same_key(a) for a in (self.key, *self.unwrap_keys) if a is not None)

    async def current_ref(self) -> str:
        key = self._configured_key()
        data = await self._call("get", key.key_path, None)
        primary = data.get("primary") if isinstance(data.get("primary"), dict) else {}
        got = self._returned_version("get", key, primary.get("name"))
        return f"{GCP_KMS}:{got.path}"

    async def wrap(self, dek: bytes, context: bytes) -> WrappedKey:
        key = self._configured_key()
        data = await self._call(
            "encrypt",
            key.key_path,
            {
                "plaintext": base64.b64encode(dek).decode(),
                "additionalAuthenticatedData": base64.b64encode(context).decode(),
            },
        )
        got = self._returned_version("encrypt", key, data.get("name"))
        try:
            wrapped = base64.b64decode(str(data.get("ciphertext") or ""), validate=True)
        except ValueError:
            wrapped = b""
        if not wrapped:
            raise KeyProviderError("gcp-kms: encrypt returned no ciphertext")
        return WrappedKey(f"{GCP_KMS}:{got.path}", wrapped)

    async def unwrap(self, kek_ref: str, wrapped: bytes, context: bytes) -> bytes:
        prefix, _, name = kek_ref.partition(":")
        if prefix != GCP_KMS:
            raise KeyProviderError("not a gcp-kms kek_ref")
        try:
            key = parse_gcp_key_name(name, version="require")
        except KeyProviderNotConfigured:
            raise KeyProviderError("stored gcp-kms kek_ref is invalid") from None
        if not self._may_unwrap(key):
            if self.key is None and not self.unwrap_keys:
                raise KeyProviderNotConfigured("PS_GCP_KMS_KEY_NAME is not set")
            raise KeyProviderError(
                "stored gcp-kms kek_ref names a key that is neither PS_GCP_KMS_KEY_NAME "
                "nor in PS_GCP_KMS_UNWRAP_KEY_NAMES"
            )
        # decrypt is called on the pinned key: Cloud KMS refuses a
        # ciphertext made under any other key.
        data = await self._call(
            "decrypt",
            key.key_path,
            {
                "ciphertext": base64.b64encode(wrapped).decode(),
                "additionalAuthenticatedData": base64.b64encode(context).decode(),
            },
        )
        try:
            dek = base64.b64decode(str(data.get("plaintext") or ""), validate=True)
        except ValueError:
            dek = b""
        if len(dek) != DEK_BYTES:
            raise KeyProviderError("gcp-kms: decrypt returned no data key")
        return dek


# ──────────────────────────────────────────────────────────────────────
# HashiCorp Vault Transit
# ──────────────────────────────────────────────────────────────────────

VAULT_DEFAULT_JWT_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"
_VAULT_PATH_RE = re.compile(r"[A-Za-z0-9_-]{1,64}(?:/[A-Za-z0-9_-]{1,64}){0,7}")
_VAULT_KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_VAULT_CIPHERTEXT_RE = re.compile(r"vault:v([1-9][0-9]{0,9}):[A-Za-z0-9+/]+={0,2}")
_VAULT_HOST_RE = re.compile(
    r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)


def parse_vault_addr(value: str) -> str:
    """``https://<host>[:<port>]``, nothing else: no path, query,
    credentials or fragment. Returns the normalised origin."""
    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError:
        parts, port = urlsplit(""), None
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https"
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or not _VAULT_HOST_RE.fullmatch(host)
        or parts.netloc.lower() != (f"{host}:{port}" if port is not None else host)
    ):
        raise KeyProviderNotConfigured(
            "PS_VAULT_ADDR must be https://<host>[:<port>] with no path, query or credentials"
        )
    return f"https://{host}" + (f":{port}" if port is not None else "")


def parse_vault_key(value: str, default_mount: str = "transit") -> tuple[str, str]:
    """``<mount>/<key>`` (or a bare ``<key>`` under ``default_mount``)."""
    mount, _, key = value.strip().rpartition("/")
    mount = mount or default_mount
    if not _VAULT_PATH_RE.fullmatch(mount) or not _VAULT_KEY_RE.fullmatch(key):
        raise KeyProviderNotConfigured(
            "Vault Transit key must be <mount>/<key> (letters, digits, _ and -)"
        )
    return mount, key


class VaultTransitProvider:
    """encrypt / decrypt of the data key with a HashiCorp Vault (or OpenBao)
    Transit key, authenticated with the pod's Kubernetes service account
    token (Kubernetes or JWT auth method), never a static Vault token."""

    name = VAULT_TRANSIT

    def __init__(
        self,
        addr: str,
        key: str,
        *,
        mount: str = "transit",
        unwrap_keys: tuple[str, ...] = (),
        namespace: str = "",
        auth_mount: str = "kubernetes",
        auth_role: str = "",
        jwt_path: str = VAULT_DEFAULT_JWT_PATH,
        ca_cert: str = "",
        timeout: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.addr = parse_vault_addr(addr) if addr.strip() else None
        if not _VAULT_PATH_RE.fullmatch(mount):
            raise KeyProviderNotConfigured("PS_VAULT_TRANSIT_MOUNT is invalid")
        self.key = parse_vault_key(f"{mount}/{key}") if key.strip() else None
        self.unwrap_keys = tuple(parse_vault_key(k, mount) for k in unwrap_keys if k.strip())
        if namespace and not _VAULT_PATH_RE.fullmatch(namespace.strip("/")):
            raise KeyProviderNotConfigured("PS_VAULT_NAMESPACE is invalid")
        self.namespace = namespace.strip("/")
        if not _VAULT_PATH_RE.fullmatch(auth_mount):
            raise KeyProviderNotConfigured("PS_VAULT_AUTH_MOUNT is invalid")
        self.auth_mount = auth_mount
        self.auth_role = auth_role.strip()
        self.jwt_path = jwt_path or VAULT_DEFAULT_JWT_PATH
        self.ca_cert = ca_cert
        self._ssl: ssl.SSLContext | None = None
        self.timeout = timeout
        self._transport = transport
        self._token: tuple[str, float] | None = None
        self._lock = asyncio.Lock()

    def _require(self) -> tuple[str, tuple[str, str]]:
        if self.addr is None:
            raise KeyProviderNotConfigured("PS_VAULT_ADDR is not set")
        if self.key is None:
            raise KeyProviderNotConfigured("PS_VAULT_TRANSIT_KEY is not set")
        return self.addr, self.key

    def _verify(self) -> ssl.SSLContext | bool:
        if not self.ca_cert:
            return True
        if self._ssl is None:
            try:
                self._ssl = ssl.create_default_context(cafile=self.ca_cert)
            except (OSError, ssl.SSLError):
                raise KeyProviderNotConfigured(
                    "PS_VAULT_CA_CERT is not a readable PEM bundle"
                ) from None
        return self._ssl

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.addr or "",
            timeout=self.timeout,
            transport=self._transport,
            follow_redirects=False,
            verify=self._verify(),
        )

    def _headers(self, token: str | None = None) -> dict[str, str]:
        headers = {"X-Vault-Request": "true"}
        if self.namespace:
            headers["X-Vault-Namespace"] = self.namespace
        if token:
            headers["X-Vault-Token"] = token
        return headers

    @staticmethod
    def _error(op: str, resp: httpx.Response) -> KeyProviderError:
        # Vault error bodies are free text: only the status is reported.
        return KeyProviderError(f"vault-transit: {op} returned HTTP {resp.status_code}")

    async def _login(self) -> str:
        async with self._lock:
            if self._token and self._token[1] > time.time():
                return self._token[0]
            if not self.auth_role:
                raise KeyProviderNotConfigured("PS_VAULT_AUTH_ROLE is not set")
            try:
                jwt = (await asyncio.to_thread(_read_text, self.jwt_path)).strip()
            except OSError:
                raise KeyProviderNotConfigured(
                    "vault-transit: no service account token at PS_VAULT_JWT_PATH "
                    "(mount a projected token or turn on automountServiceAccountToken)"
                ) from None
            if not jwt:
                raise KeyProviderNotConfigured("vault-transit: service account token is empty")
            try:
                async with self._client() as client:
                    resp = await client.post(
                        f"/v1/auth/{self.auth_mount}/login",
                        headers=self._headers(),
                        json={"role": self.auth_role, "jwt": jwt},
                    )
            except httpx.HTTPError as exc:
                raise KeyProviderError(
                    f"vault-transit: login failed ({type(exc).__name__})"
                ) from None
            if resp.status_code != 200:
                raise self._error("login", resp)
            try:
                auth = resp.json().get("auth") or {}
                token = str(auth["client_token"])
                lease = float(auth.get("lease_duration") or 0)
            except (ValueError, KeyError, TypeError, AttributeError):
                raise KeyProviderError("vault-transit: login returned no token") from None
            if not token:
                raise KeyProviderError("vault-transit: login returned no token")
            # Renew well before the lease ends (half of it, at most 5 minutes early).
            margin = min(_TOKEN_SKEW_SECONDS, lease / 2) if lease else 0
            self._token = (token, time.time() + (lease - margin if lease else 60))
            return token

    async def _call(self, op: str, method: str, path: str, body: dict | None = None) -> dict:
        self._require()
        for attempt in (1, 2):
            token = await self._login()
            try:
                async with self._client() as client:
                    resp = await client.request(
                        method, path, headers=self._headers(token), json=body
                    )
            except httpx.HTTPError as exc:
                raise KeyProviderError(
                    f"vault-transit: {op} failed ({type(exc).__name__})"
                ) from None
            if resp.status_code == 403 and attempt == 1:
                # Token revoked or expired early: log in again once.
                self._token = None
                continue
            if resp.status_code != 200:
                raise self._error(op, resp)
            try:
                data = resp.json().get("data")
            except (ValueError, AttributeError):
                data = None
            if not isinstance(data, dict):
                raise KeyProviderError(f"vault-transit: {op} returned invalid JSON")
            return data
        raise KeyProviderError(f"vault-transit: {op} was refused")  # pragma: no cover

    @staticmethod
    def _ref(mount: str, key: str, version: int | str) -> str:
        return f"{VAULT_TRANSIT}:{mount}/{key}:v{version}"

    def _may_unwrap(self, key: tuple[str, str]) -> bool:
        return any(key == allowed for allowed in (self.key, *self.unwrap_keys) if allowed)

    async def current_ref(self) -> str:
        _, (mount, key) = self._require()
        data = await self._call("read key", "GET", f"/v1/{mount}/keys/{key}")
        version = data.get("latest_version")
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise KeyProviderError("vault-transit: read key returned no latest_version")
        return self._ref(mount, key, version)

    async def wrap(self, dek: bytes, context: bytes) -> WrappedKey:
        _, (mount, key) = self._require()
        data = await self._call(
            "encrypt",
            "POST",
            f"/v1/{mount}/encrypt/{key}",
            {"plaintext": base64.b64encode(dek).decode()},
        )
        ciphertext = data.get("ciphertext")
        m = _VAULT_CIPHERTEXT_RE.fullmatch(ciphertext) if isinstance(ciphertext, str) else None
        if m is None:
            raise KeyProviderError("vault-transit: encrypt returned no ciphertext")
        return WrappedKey(self._ref(mount, key, m.group(1)), ciphertext.encode())

    async def unwrap(self, kek_ref: str, wrapped: bytes, context: bytes) -> bytes:
        prefix, _, rest = kek_ref.partition(":")
        name, _, version = rest.rpartition(":v")
        if prefix != VAULT_TRANSIT or not name or not re.fullmatch(r"[1-9][0-9]{0,9}", version):
            raise KeyProviderError("not a vault-transit kek_ref")
        try:
            mount, key = parse_vault_key(name, "")
        except KeyProviderNotConfigured:
            raise KeyProviderError("stored vault-transit kek_ref is invalid") from None
        if not self._may_unwrap((mount, key)):
            if self.key is None and not self.unwrap_keys:
                raise KeyProviderNotConfigured("PS_VAULT_TRANSIT_KEY is not set")
            raise KeyProviderError(
                "stored vault-transit kek_ref names a key that is neither "
                "PS_VAULT_TRANSIT_KEY nor in PS_VAULT_TRANSIT_UNWRAP_KEYS"
            )
        try:
            ciphertext = wrapped.decode("ascii")
        except UnicodeDecodeError:
            ciphertext = ""
        m = _VAULT_CIPHERTEXT_RE.fullmatch(ciphertext)
        if m is None or m.group(1) != version:
            raise KeyProviderError("stored vault-transit data key does not match its kek_ref")
        data = await self._call(
            "decrypt", "POST", f"/v1/{mount}/decrypt/{key}", {"ciphertext": ciphertext}
        )
        try:
            dek = base64.b64decode(str(data.get("plaintext") or ""), validate=True)
        except ValueError:
            dek = b""
        if len(dek) != DEK_BYTES:
            raise KeyProviderError("vault-transit: decrypt returned no data key")
        return dek


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read(65536)


# ──────────────────────────────────────────────────────────────────────
# Registry
# ──────────────────────────────────────────────────────────────────────

_instances: dict[tuple, KeyProvider] = {}
_overrides: dict[str, KeyProvider] = {}


def use_provider(provider: KeyProvider | None, name: str | None = None) -> None:
    """Tests: serve ``provider`` for its name (``None`` removes the override
    for ``name``)."""
    if provider is None:
        _overrides.pop(name or "", None)
    else:
        _overrides[provider.name] = provider


def reset() -> None:
    _instances.clear()
    _overrides.clear()


def _settings_for(name: str) -> tuple:
    s = settings
    if name == AZURE_KEYVAULT:
        return (
            s.azure_keyvault_key_id,
            s.azure_keyvault_wrap_algorithm,
            s.azure_keyvault_timeout_seconds,
            s.azure_keyvault_unwrap_key_ids,
        )
    if name == AWS_KMS:
        return (
            s.aws_kms_key_arn,
            s.aws_kms_unwrap_key_arns,
            s.aws_kms_fips,
            s.aws_kms_timeout_seconds,
        )
    if name == GCP_KMS:
        return (s.gcp_kms_key_name, s.gcp_kms_unwrap_key_names, s.gcp_kms_timeout_seconds)
    return (
        s.vault_addr,
        s.vault_transit_mount,
        s.vault_transit_key,
        s.vault_transit_unwrap_keys,
        s.vault_namespace,
        s.vault_auth_mount,
        s.vault_auth_role,
        s.vault_jwt_path,
        s.vault_ca_cert,
        s.vault_timeout_seconds,
    )


def _construct(name: str) -> KeyProvider:
    s = settings
    if name == AZURE_KEYVAULT:
        return AzureKeyVaultProvider(
            s.azure_keyvault_key_id,
            algorithm=s.azure_keyvault_wrap_algorithm,
            timeout=s.azure_keyvault_timeout_seconds,
            unwrap_key_ids=_split_list(s.azure_keyvault_unwrap_key_ids),
        )
    if name == AWS_KMS:
        return AwsKmsProvider(
            s.aws_kms_key_arn,
            unwrap_key_arns=_split_list(s.aws_kms_unwrap_key_arns),
            fips=s.aws_kms_fips,
            timeout=s.aws_kms_timeout_seconds,
        )
    if name == GCP_KMS:
        return GcpKmsProvider(
            s.gcp_kms_key_name,
            unwrap_key_names=_split_list(s.gcp_kms_unwrap_key_names),
            timeout=s.gcp_kms_timeout_seconds,
        )
    return VaultTransitProvider(
        s.vault_addr,
        s.vault_transit_key,
        mount=s.vault_transit_mount,
        unwrap_keys=_split_list(s.vault_transit_unwrap_keys),
        namespace=s.vault_namespace,
        auth_mount=s.vault_auth_mount,
        auth_role=s.vault_auth_role,
        jwt_path=s.vault_jwt_path,
        ca_cert=s.vault_ca_cert,
        timeout=s.vault_timeout_seconds,
    )


def _build(name: str) -> KeyProvider:
    if name == LOCAL:
        return LocalKeyProvider()
    if name in PROVIDERS:
        # One instance per configuration, so cached tokens and clients
        # survive between calls.
        cache_key = (name, *_settings_for(name))
        provider = _instances.get(cache_key)
        if provider is None:
            provider = _construct(name)
            _instances[cache_key] = provider
        return provider
    raise KeyProviderNotConfigured(
        f"PS_CREDENTIAL_KEK_PROVIDER must be one of {', '.join(PROVIDERS)}"
    )


def provider_named(name: str) -> KeyProvider:
    return _overrides.get(name) or _build(name)


def active_provider() -> KeyProvider:
    """The provider new data keys are wrapped with."""
    return provider_named(settings.credential_kek_provider.strip().lower())


def provider_for_ref(kek_ref: str) -> KeyProvider:
    """The provider that can unwrap a data key carrying ``kek_ref``, which
    need not be the active one (data keys wrapped before a provider
    change keep working until rewrapped)."""
    name = ref_provider(kek_ref)
    if name not in PROVIDERS:
        raise KeyProviderError("unknown kek_ref provider")
    return provider_named(name)


def kek_configured() -> bool:
    """Whether the active KEK provider can wrap a new data key, checked
    from its settings without calling it. Callers that keep a legacy
    keyring fallback (payload data keys, provider admin keys) use it to
    choose between the two."""
    try:
        provider = active_provider()
    except KeyProviderNotConfigured:
        return False
    if isinstance(provider, LocalKeyProvider):
        try:
            return bool(provider._ring())
        except secret_keyring.KeyringNotConfigured:
            return False
    if isinstance(provider, VaultTransitProvider):
        return provider.key is not None and provider.addr is not None
    if isinstance(
        provider, (AzureKeyVaultProvider, AwsKmsProvider, GcpKmsProvider)
    ):
        return provider.key is not None
    configured = getattr(provider, "configured", None)
    return bool(configured()) if callable(configured) else True
