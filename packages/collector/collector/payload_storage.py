"""Object storage for logged payload content (#352): S3, GCS, Azure Blob.

By default (``PS_PAYLOAD_STORAGE_BACKEND=database``) sealed payload content
stays in ``call_payloads.ciphertext``. A deployment can opt in to keeping
it in object storage instead; the row then records ``storage`` (the
backend) and ``object_key`` and keeps ``ciphertext`` NULL. What is stored
is the same sealed token (collector.payload_keys), so the bucket never
holds plaintext and an object copied elsewhere does not open without the
tenant's data key.

Backends (each an optional extra, imported only when selected)::

  s3          pip install "prompt-shields-collector[s3]"          (boto3)
  gcs         pip install "prompt-shields-collector[gcs]"         (google-cloud-storage)
  azure-blob  pip install "prompt-shields-collector[azure-blob]"  (azure-storage-blob, azure-identity)

Settings: ``PS_PAYLOAD_STORAGE_BUCKET`` (bucket, or the Azure container),
``PS_PAYLOAD_STORAGE_PREFIX`` (``payloads/``), ``PS_PAYLOAD_STORAGE_
TIMEOUT_SECONDS`` (10); S3: ``PS_PAYLOAD_STORAGE_S3_REGION``, ``PS_PAYLOAD_
STORAGE_S3_ENDPOINT_URL`` (S3-compatible stores); Azure: ``PS_PAYLOAD_
STORAGE_AZURE_ACCOUNT_URL`` (``https://<account>.blob.core.windows.net``,
or the China / US Government cloud suffix; nothing else is accepted).

Credentials come from workload identity, never from collector settings:
the AWS default chain (EKS IRSA / Pod Identity, instance profile), Google
application default credentials (GKE Workload Identity), and Azure
workload identity (``AZURE_FEDERATED_TOKEN_FILE``) or managed identity
(``AZURE_CLIENT_ID`` for a user-assigned one).

Objects are named ``<prefix><tenant id>/<payload row id>``. Reads and
deletes check that a stored key names the row's tenant, so a tampered row
cannot reach another tenant's object. Changing the bucket leaves earlier
objects where they were: they stay referenced but unreadable until the old
bucket is configured again.

Deletion: the retention purge, tenant erasure and erasure by end user
delete a payload's object before its row (``delete_rows``), so an object
is never left without a row pointing at it; if the store refuses, the row
stays and the next run retries. Tenant erasure also deletes everything
under the tenant's prefix (objects whose row was never committed).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Iterable, Sequence
from typing import Any, Protocol
from urllib.parse import urlsplit
from uuid import UUID

from db.models import CallPayload
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from collector.config import settings

logger = logging.getLogger(__name__)

DATABASE = "database"
S3 = "s3"
GCS = "gcs"
AZURE_BLOB = "azure-blob"
BACKENDS = (DATABASE, S3, GCS, AZURE_BLOB)

AZURE_BLOB_HOST_SUFFIXES: tuple[str, ...] = (
    "blob.core.windows.net",
    "blob.core.chinacloudapi.cn",
    "blob.core.usgovcloudapi.net",
)
_AZURE_ACCOUNT_RE = re.compile(
    rf"[a-z0-9]{{3,24}}\.({'|'.join(re.escape(s) for s in AZURE_BLOB_HOST_SUFFIXES)})"
)
_PREFIX_RE = re.compile(r"[A-Za-z0-9!_.*'()/-]{0,200}")
_S3_DELETE_CHUNK = 1000


class PayloadStorageNotConfigured(RuntimeError):
    """The backend is unknown, misconfigured or its package is missing."""


class PayloadStorageError(RuntimeError):
    """A put, get or delete failed. The message names the backend and the
    error type, never content or credentials."""


class ObjectStore(Protocol):
    name: str

    async def put(self, key: str, data: bytes) -> None: ...

    async def get(self, key: str) -> bytes: ...

    async def delete(self, keys: Sequence[str]) -> None:
        """Delete these objects; ones already gone are fine."""
        ...

    async def delete_prefix(self, prefix: str) -> int:
        """Delete every object under ``prefix``; returns how many."""
        ...


def _fail(backend: str, op: str, exc: BaseException) -> PayloadStorageError:
    return PayloadStorageError(f"{backend}: {op} failed ({type(exc).__name__})")


def normalize_prefix(raw: str) -> str:
    prefix = raw.strip().lstrip("/")
    if not _PREFIX_RE.fullmatch(prefix) or ".." in prefix.split("/"):
        raise PayloadStorageNotConfigured(
            "PS_PAYLOAD_STORAGE_PREFIX must be up to 200 characters from "
            "A-Z a-z 0-9 ! _ . * ' ( ) / -"
        )
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return prefix


def object_key(prefix: str, tenant_id: UUID, row_id: UUID) -> str:
    return f"{prefix}{tenant_id}/{row_id}"


def tenant_prefix(prefix: str, tenant_id: UUID) -> str:
    return f"{prefix}{tenant_id}/"


def key_owned_by(key: str, tenant_id: UUID) -> bool:
    """Whether a stored object key names ``tenant_id`` (``.../<tenant>/<row>``)."""
    parts = key.split("/")
    return len(parts) >= 2 and parts[-2] == str(tenant_id) and bool(parts[-1])


# ──────────────────────────────────────────────────────────────────────
# Amazon S3 (and S3-compatible stores)
# ──────────────────────────────────────────────────────────────────────


class S3Store:
    name = S3

    def __init__(
        self,
        bucket: str,
        *,
        region: str = "",
        endpoint_url: str = "",
        timeout: float = 10.0,
        client: Any = None,
    ) -> None:
        if not bucket:
            raise PayloadStorageNotConfigured("PS_PAYLOAD_STORAGE_BUCKET is not set")
        if endpoint_url:
            parts = urlsplit(endpoint_url)
            if parts.scheme not in ("https", "http") or not parts.hostname or parts.username:
                raise PayloadStorageNotConfigured(
                    "PS_PAYLOAD_STORAGE_S3_ENDPOINT_URL must be an http(s) URL without credentials"
                )
        self.bucket = bucket
        self._client = client
        self._region = region or None
        self._endpoint = endpoint_url or None
        self._timeout = timeout

    def _c(self) -> Any:
        if self._client is None:
            try:
                import boto3  # type: ignore[import-not-found]
                from botocore.config import Config  # type: ignore[import-not-found]
            except ImportError:
                raise PayloadStorageNotConfigured(
                    "PS_PAYLOAD_STORAGE_BACKEND=s3 needs boto3: "
                    'pip install "prompt-shields-collector[s3]"'
                ) from None
            # The default credential chain: IRSA / Pod Identity web identity
            # token, then the instance profile.
            self._client = boto3.client(
                "s3",
                region_name=self._region,
                endpoint_url=self._endpoint,
                config=Config(
                    connect_timeout=self._timeout,
                    read_timeout=self._timeout,
                    retries={"max_attempts": 3, "mode": "standard"},
                ),
            )
        return self._client

    async def put(self, key: str, data: bytes) -> None:
        try:
            await asyncio.to_thread(
                self._c().put_object,
                Bucket=self.bucket,
                Key=key,
                Body=data,
                ContentType="application/octet-stream",
            )
        except PayloadStorageNotConfigured:
            raise
        except Exception as exc:  # noqa: BLE001 - botocore raises many types
            raise _fail(self.name, "put", exc) from None

    async def get(self, key: str) -> bytes:
        try:
            resp = await asyncio.to_thread(self._c().get_object, Bucket=self.bucket, Key=key)
            return await asyncio.to_thread(resp["Body"].read)
        except PayloadStorageNotConfigured:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _fail(self.name, "get", exc) from None

    async def delete(self, keys: Sequence[str]) -> None:
        keys = list(keys)
        for i in range(0, len(keys), _S3_DELETE_CHUNK):
            chunk = keys[i : i + _S3_DELETE_CHUNK]
            try:
                resp = await asyncio.to_thread(
                    self._c().delete_objects,
                    Bucket=self.bucket,
                    Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": True},
                )
            except PayloadStorageNotConfigured:
                raise
            except Exception as exc:  # noqa: BLE001
                raise _fail(self.name, "delete", exc) from None
            # S3 reports a missing key as deleted; anything listed failed.
            errors = [e for e in (resp or {}).get("Errors", []) if e.get("Code") != "NoSuchKey"]
            if errors:
                code = str(errors[0].get("Code", ""))[:64]
                raise PayloadStorageError(
                    f"{self.name}: delete failed for {len(errors)} object(s) ({code})"
                )

    async def delete_prefix(self, prefix: str) -> int:
        try:
            pages = await asyncio.to_thread(
                lambda: list(
                    self._c()
                    .get_paginator("list_objects_v2")
                    .paginate(Bucket=self.bucket, Prefix=prefix)
                )
            )
        except PayloadStorageNotConfigured:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _fail(self.name, "list", exc) from None
        keys = [o["Key"] for page in pages for o in page.get("Contents", []) or []]
        await self.delete(keys)
        return len(keys)


# ──────────────────────────────────────────────────────────────────────
# Google Cloud Storage
# ──────────────────────────────────────────────────────────────────────


def _is_not_found(exc: BaseException) -> bool:
    return type(exc).__name__ in ("NotFound", "ResourceNotFoundError") or (
        getattr(exc, "code", None) == 404
    )


class GCSStore:
    name = GCS

    def __init__(self, bucket: str, *, timeout: float = 10.0, client: Any = None) -> None:
        if not bucket:
            raise PayloadStorageNotConfigured("PS_PAYLOAD_STORAGE_BUCKET is not set")
        self.bucket = bucket
        self._client = client
        self._timeout = timeout

    def _bucket(self) -> Any:
        if self._client is None:
            try:
                from google.cloud import storage  # type: ignore[import-not-found]
            except ImportError:
                raise PayloadStorageNotConfigured(
                    "PS_PAYLOAD_STORAGE_BACKEND=gcs needs google-cloud-storage: "
                    'pip install "prompt-shields-collector[gcs]"'
                ) from None
            # Application default credentials: GKE Workload Identity, or the
            # attached service account.
            self._client = storage.Client()
        return self._client.bucket(self.bucket)

    async def put(self, key: str, data: bytes) -> None:
        try:
            blob = self._bucket().blob(key)
            await asyncio.to_thread(
                blob.upload_from_string,
                data,
                content_type="application/octet-stream",
                timeout=self._timeout,
            )
        except PayloadStorageNotConfigured:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _fail(self.name, "put", exc) from None

    async def get(self, key: str) -> bytes:
        try:
            blob = self._bucket().blob(key)
            return await asyncio.to_thread(blob.download_as_bytes, timeout=self._timeout)
        except PayloadStorageNotConfigured:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _fail(self.name, "get", exc) from None

    async def delete(self, keys: Sequence[str]) -> None:
        if not keys:
            return
        bucket = self._bucket()
        for key in keys:
            try:
                await asyncio.to_thread(bucket.blob(key).delete, timeout=self._timeout)
            except Exception as exc:  # noqa: BLE001
                if _is_not_found(exc):
                    continue
                raise _fail(self.name, "delete", exc) from None

    async def delete_prefix(self, prefix: str) -> int:
        try:
            bucket = self._bucket()
            names = await asyncio.to_thread(
                lambda: [b.name for b in self._client.list_blobs(bucket, prefix=prefix)]
            )
        except PayloadStorageNotConfigured:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _fail(self.name, "list", exc) from None
        await self.delete(names)
        return len(names)


# ──────────────────────────────────────────────────────────────────────
# Azure Blob Storage
# ──────────────────────────────────────────────────────────────────────


def parse_azure_account_url(value: str) -> str:
    """``https://<account>.blob.core.windows.net`` (or a China / US
    Government suffix), nothing else: no port, path, query or credentials."""
    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError:
        parts, port = urlsplit(""), -1
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https"
        or parts.username is not None
        or port is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or parts.netloc.lower() != host
        or not _AZURE_ACCOUNT_RE.fullmatch(host)
    ):
        raise PayloadStorageNotConfigured(
            "PS_PAYLOAD_STORAGE_AZURE_ACCOUNT_URL must be https://<account>.<suffix> "
            f"with a suffix in {', '.join(AZURE_BLOB_HOST_SUFFIXES)}"
        )
    return f"https://{host}"


def default_azure_credential() -> Any:
    """Workload identity (AKS) when AZURE_FEDERATED_TOKEN_FILE is set, else
    managed identity (AZURE_CLIENT_ID picks a user-assigned one)."""
    try:
        from azure.identity import (  # type: ignore[import-not-found]
            ManagedIdentityCredential,
            WorkloadIdentityCredential,
        )
    except ImportError:
        raise PayloadStorageNotConfigured(
            "PS_PAYLOAD_STORAGE_BACKEND=azure-blob needs azure-identity: "
            'pip install "prompt-shields-collector[azure-blob]"'
        ) from None
    if os.environ.get("AZURE_FEDERATED_TOKEN_FILE"):
        return WorkloadIdentityCredential()
    return ManagedIdentityCredential(client_id=os.environ.get("AZURE_CLIENT_ID") or None)


class AzureBlobStore:
    name = AZURE_BLOB

    def __init__(
        self,
        account_url: str,
        container: str,
        *,
        timeout: float = 10.0,
        client: Any = None,
    ) -> None:
        if not container:
            raise PayloadStorageNotConfigured(
                "PS_PAYLOAD_STORAGE_BUCKET (the container) is not set"
            )
        self.account_url = parse_azure_account_url(account_url) if client is None else account_url
        self.container = container
        self._client = client
        self._timeout = timeout

    def _container(self) -> Any:
        if self._client is None:
            try:
                from azure.storage.blob import BlobServiceClient  # type: ignore[import-not-found]
            except ImportError:
                raise PayloadStorageNotConfigured(
                    "PS_PAYLOAD_STORAGE_BACKEND=azure-blob needs azure-storage-blob: "
                    'pip install "prompt-shields-collector[azure-blob]"'
                ) from None
            self._client = BlobServiceClient(
                self.account_url, credential=default_azure_credential()
            )
        return self._client.get_container_client(self.container)

    async def put(self, key: str, data: bytes) -> None:
        try:
            container = self._container()
            await asyncio.to_thread(
                container.upload_blob, key, data, overwrite=True, timeout=self._timeout
            )
        except PayloadStorageNotConfigured:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _fail(self.name, "put", exc) from None

    async def get(self, key: str) -> bytes:
        try:
            container = self._container()
            return await asyncio.to_thread(
                lambda: container.download_blob(key, timeout=self._timeout).readall()
            )
        except PayloadStorageNotConfigured:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _fail(self.name, "get", exc) from None

    async def delete(self, keys: Sequence[str]) -> None:
        if not keys:
            return
        container = self._container()
        for key in keys:
            try:
                await asyncio.to_thread(container.delete_blob, key, timeout=self._timeout)
            except Exception as exc:  # noqa: BLE001
                if _is_not_found(exc):
                    continue
                raise _fail(self.name, "delete", exc) from None

    async def delete_prefix(self, prefix: str) -> int:
        try:
            container = self._container()
            names = await asyncio.to_thread(
                lambda: [b.name for b in container.list_blobs(name_starts_with=prefix)]
            )
        except PayloadStorageNotConfigured:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _fail(self.name, "list", exc) from None
        await self.delete(names)
        return len(names)


# ──────────────────────────────────────────────────────────────────────
# Registry
# ──────────────────────────────────────────────────────────────────────

_instance: tuple[tuple, ObjectStore] | None = None
_override: ObjectStore | None = None


def use_store(store: ObjectStore | None) -> None:
    """Tests: serve ``store`` (None removes the override)."""
    global _override
    _override = store


def reset() -> None:
    global _instance, _override
    _instance = None
    _override = None


def backend() -> str:
    name = (settings.payload_storage_backend or DATABASE).strip().lower()
    if name not in BACKENDS:
        raise PayloadStorageNotConfigured(
            f"PS_PAYLOAD_STORAGE_BACKEND must be one of {', '.join(BACKENDS)}"
        )
    return name


def prefix() -> str:
    return normalize_prefix(settings.payload_storage_prefix)


def _build(name: str) -> ObjectStore:
    timeout = settings.payload_storage_timeout_seconds
    if name == S3:
        return S3Store(
            settings.payload_storage_bucket,
            region=settings.payload_storage_s3_region,
            endpoint_url=settings.payload_storage_s3_endpoint_url,
            timeout=timeout,
        )
    if name == GCS:
        return GCSStore(settings.payload_storage_bucket, timeout=timeout)
    return AzureBlobStore(
        settings.payload_storage_azure_account_url,
        settings.payload_storage_bucket,
        timeout=timeout,
    )


def object_store() -> ObjectStore | None:
    """The configured object store, or None for ``database``. Raises
    PayloadStorageNotConfigured."""
    global _instance
    if _override is not None:
        return _override
    name = backend()
    if name == DATABASE:
        return None
    cache_key = (
        name,
        settings.payload_storage_bucket,
        settings.payload_storage_s3_region,
        settings.payload_storage_s3_endpoint_url,
        settings.payload_storage_azure_account_url,
        settings.payload_storage_timeout_seconds,
    )
    if _instance is None or _instance[0] != cache_key:
        _instance = (cache_key, _build(name))
    return _instance[1]


def _store_for_rows(stored: Iterable[str]) -> ObjectStore:
    """The store that holds rows recorded with these ``storage`` names:
    the configured one, which must be that backend."""
    store = object_store()
    names = set(stored)
    if store is None or names - {store.name}:
        raise PayloadStorageNotConfigured(
            f"payloads are stored in {', '.join(sorted(names))}, but "
            f"PS_PAYLOAD_STORAGE_BACKEND is {backend() if _override is None else store.name}"
        )
    return store


async def get_content(row: CallPayload) -> str:
    """A row's sealed token, from the row or its object."""
    if not row.object_key:
        return row.ciphertext or ""
    if not key_owned_by(row.object_key, row.tenant_id):
        raise PayloadStorageError("stored object key names another tenant")
    data = await _store_for_rows([row.storage]).get(row.object_key)
    try:
        return data.decode("ascii")
    except UnicodeDecodeError:
        raise PayloadStorageError("stored object is not a sealed payload") from None


# ──────────────────────────────────────────────────────────────────────
# Deletion: objects first, then their rows
# ──────────────────────────────────────────────────────────────────────


async def delete_rows(db: AsyncSession, conditions: list, batch_size: int) -> int:
    """Delete ``call_payloads`` rows matching ``conditions`` (which must
    include a tenant filter) in batches, committing each: first the
    batch's objects, then the rows. Raises PayloadStorageError /
    PayloadStorageNotConfigured if objects cannot be deleted; the rows of
    that batch stay, so a rerun retries. The exception's ``deleted`` is the
    number of rows deleted before it."""
    cp = CallPayload.__table__
    total = 0
    while True:
        batch = (
            await db.execute(
                select(cp.c.id, cp.c.tenant_id, cp.c.storage, cp.c.object_key)
                .where(*conditions)
                .order_by(cp.c.id)
                .limit(batch_size)
            )
        ).all()
        if not batch:
            return total
        with_objects = [r for r in batch if r.object_key]
        if with_objects:
            owned = [r.object_key for r in with_objects if key_owned_by(r.object_key, r.tenant_id)]
            if len(owned) != len(with_objects):
                logger.warning(
                    "payload rows with an object key of another tenant: rows deleted, "
                    "objects left (%d)",
                    len(with_objects) - len(owned),
                )
            try:
                await _store_for_rows(r.storage for r in with_objects).delete(owned)
            except (PayloadStorageError, PayloadStorageNotConfigured) as exc:
                await db.rollback()
                exc.deleted = total  # type: ignore[attr-defined]
                raise
        result = await db.execute(delete(cp).where(cp.c.id.in_([r.id for r in batch])))
        await db.commit()
        total += result.rowcount or 0
        if len(batch) < batch_size:
            return total


async def delete_tenant_objects(tenant_id: UUID) -> int:
    """Delete everything under the tenant's prefix in the configured store
    (tenant erasure). 0 with the database backend."""
    store = object_store()
    if store is None:
        return 0
    return await store.delete_prefix(tenant_prefix(prefix(), tenant_id))
