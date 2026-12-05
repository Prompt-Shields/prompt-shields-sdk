"""Payload object storage backends (#352) with fake SDK clients: S3
(boto3), GCS (google-cloud-storage) and Azure Blob Storage
(azure-storage-blob). No cloud and no database: the fakes record calls.

Covers put / get / delete (missing objects are fine, other failures raise
without content or credentials in the message), prefix deletion with
paging, lazy imports (a missing optional package is a configuration error
naming the extra), Azure account URL and prefix validation, object key
ownership and the registry, plus the KEK checks of collector.payload_keys.
"""

from __future__ import annotations

import sys
import uuid
from types import SimpleNamespace

import pytest
from collector import kms, payload_keys, payload_storage
from collector.config import settings
from collector.payload_storage import (
    AzureBlobStore,
    GCSStore,
    PayloadStorageError,
    PayloadStorageNotConfigured,
    S3Store,
)

SECRET = b"pk1.SECRET-TOKEN-CONTENT"


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(settings, "payload_storage_backend", "database")
    monkeypatch.setattr(settings, "payload_storage_bucket", "")
    payload_storage.reset()
    kms.reset()
    yield
    payload_storage.reset()
    kms.reset()


# ── S3 ────────────────────────────────────────────────────────────────


class ClientError(Exception):
    pass


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.calls: list[tuple] = []
        self.fail: str | None = None
        self.delete_errors: list[dict] = []

    def _maybe_fail(self, op: str) -> None:
        if self.fail == op:
            raise ClientError("AccessDenied for arn:aws:iam::123:role/secret-role")

    def put_object(self, *, Bucket, Key, Body, ContentType):
        self._maybe_fail("put")
        self.calls.append(("put", Bucket, Key, ContentType))
        self.objects[(Bucket, Key)] = Body

    def get_object(self, *, Bucket, Key):
        self._maybe_fail("get")
        data = self.objects[(Bucket, Key)]
        return {"Body": SimpleNamespace(read=lambda: data)}

    def delete_objects(self, *, Bucket, Delete):
        self._maybe_fail("delete")
        keys = [o["Key"] for o in Delete["Objects"]]
        assert Delete["Quiet"] is True and len(keys) <= 1000
        self.calls.append(("delete", Bucket, len(keys)))
        for k in keys:
            self.objects.pop((Bucket, k), None)
        return {"Errors": self.delete_errors} if self.delete_errors else {}

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        fake = self

        class Pager:
            def paginate(self, *, Bucket, Prefix):
                keys = sorted(k for b, k in fake.objects if b == Bucket and k.startswith(Prefix))
                for i in range(0, len(keys), 2):  # pages of two
                    yield {"Contents": [{"Key": k} for k in keys[i : i + 2]]}
                if not keys:
                    yield {}

        return Pager()


async def test_s3_put_get_delete_and_prefix():
    fake = FakeS3()
    s3 = S3Store("bucket-a", client=fake)
    await s3.put("p/t1/r1", SECRET)
    assert fake.calls[0] == ("put", "bucket-a", "p/t1/r1", "application/octet-stream")
    assert await s3.get("p/t1/r1") == SECRET
    for i in range(1500):
        fake.objects[("bucket-a", f"p/t2/{i:04d}")] = b"x"
    await s3.delete([f"p/t2/{i:04d}" for i in range(1200)])  # two requests
    assert [c[2] for c in fake.calls if c[0] == "delete"] == [1000, 200]
    assert await s3.delete_prefix("p/t2/") == 300
    assert not any(k.startswith("p/t2/") for _, k in fake.objects)
    assert ("bucket-a", "p/t1/r1") in fake.objects
    await s3.delete([])
    assert await s3.delete_prefix("p/none/") == 0


async def test_s3_errors_never_carry_content_or_credentials():
    fake = FakeS3()
    s3 = S3Store("bucket-a", client=fake)
    for op, call in (
        ("put", s3.put("k", SECRET)),
        ("get", s3.get("k")),
        ("delete", s3.delete(["k"])),
    ):
        fake.fail = op
        with pytest.raises(PayloadStorageError) as exc:
            await call
        assert str(exc.value) == f"s3: {op} failed (ClientError)"
        assert "secret-role" not in str(exc.value) and exc.value.__cause__ is None
    # A missing key reported by delete_objects is fine; others fail.
    fake.fail = None
    fake.delete_errors = [{"Key": "k", "Code": "NoSuchKey"}]
    await s3.delete(["k"])
    fake.delete_errors = [{"Key": "k", "Code": "AccessDenied", "Message": "secret"}]
    with pytest.raises(PayloadStorageError, match=r"1 object\(s\) \(AccessDenied\)"):
        await s3.delete(["k"])


def test_s3_config_checks():
    with pytest.raises(PayloadStorageNotConfigured, match="BUCKET"):
        S3Store("")
    with pytest.raises(PayloadStorageNotConfigured, match="ENDPOINT_URL"):
        S3Store("b", endpoint_url="https://user:pw@minio.local")
    with pytest.raises(PayloadStorageNotConfigured, match="ENDPOINT_URL"):
        S3Store("b", endpoint_url="file:///etc/passwd")
    S3Store("b", endpoint_url="http://minio.storage.svc:9000")


async def test_missing_optional_packages_name_the_extra(monkeypatch):
    for mod in ("boto3", "botocore", "botocore.config", "google", "google.cloud",
                "azure.storage", "azure.storage.blob", "azure.identity"):
        monkeypatch.setitem(sys.modules, mod, None)
    with pytest.raises(PayloadStorageNotConfigured, match=r"prompt-shields-collector\[s3\]"):
        await S3Store("b").put("k", b"x")
    with pytest.raises(PayloadStorageNotConfigured, match=r"prompt-shields-collector\[gcs\]"):
        await GCSStore("b").get("k")
    store = AzureBlobStore("https://acct1.blob.core.windows.net", "c")
    with pytest.raises(PayloadStorageNotConfigured, match=r"prompt-shields-collector\[azure-blob\]"):
        await store.delete(["k"])
    with pytest.raises(PayloadStorageNotConfigured, match=r"\[azure-blob\]"):
        payload_storage.default_azure_credential()


async def test_s3_client_uses_the_default_credential_chain(monkeypatch):
    seen = {}

    class Config:
        def __init__(self, **kw):
            seen["config"] = kw

    def client(service, **kw):
        seen["client"] = (service, kw)
        return FakeS3()

    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "botocore", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "botocore.config", SimpleNamespace(Config=Config))
    await S3Store("b", region="eu-west-1", timeout=4).put("k", b"x")
    service, kw = seen["client"]
    assert service == "s3" and kw["region_name"] == "eu-west-1" and kw["endpoint_url"] is None
    # No access key settings: credentials come from IRSA / instance profile.
    assert not {"aws_access_key_id", "aws_secret_access_key"} & set(kw)
    assert seen["config"]["read_timeout"] == 4


# ── GCS ───────────────────────────────────────────────────────────────


class NotFound(Exception):
    code = 404


class FakeGCS:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail: str | None = None
        self.timeouts: list[float] = []

    def bucket(self, name):
        assert name == "gcs-bucket"
        return SimpleNamespace(blob=self._blob)

    def _blob(self, key):
        fake = self

        class Blob:
            name = key

            def upload_from_string(self, data, content_type, timeout):
                if fake.fail == "put":
                    raise RuntimeError("403 caller lacks storage.objects.create")
                fake.timeouts.append(timeout)
                fake.objects[key] = data

            def download_as_bytes(self, timeout):
                if key not in fake.objects:
                    raise NotFound(key)
                return fake.objects[key]

            def delete(self, timeout):
                if fake.fail == "delete":
                    raise RuntimeError("403")
                if key not in fake.objects:
                    raise NotFound(key)
                del fake.objects[key]

        return Blob()

    def list_blobs(self, bucket, prefix):
        return [SimpleNamespace(name=k) for k in sorted(self.objects) if k.startswith(prefix)]


async def test_gcs_put_get_delete_and_prefix():
    fake = FakeGCS()
    gcs = GCSStore("gcs-bucket", client=fake, timeout=3)
    await gcs.put("p/t/1", SECRET)
    await gcs.put("p/t/2", b"y")
    await gcs.put("p/u/1", b"z")
    assert fake.timeouts == [3, 3, 3]
    assert await gcs.get("p/t/1") == SECRET
    await gcs.delete(["p/t/1", "p/t/missing"])  # missing is fine
    assert await gcs.delete_prefix("p/t/") == 1
    assert list(fake.objects) == ["p/u/1"]
    with pytest.raises(PayloadStorageError, match=r"gcs: get failed \(NotFound\)"):
        await gcs.get("p/t/1")
    fake.fail = "put"
    with pytest.raises(PayloadStorageError) as exc:
        await gcs.put("p/t/3", SECRET)
    assert "storage.objects" not in str(exc.value)
    fake.fail = "delete"
    with pytest.raises(PayloadStorageError, match="delete"):
        await gcs.delete(["p/u/1"])


# ── Azure Blob ────────────────────────────────────────────────────────


class ResourceNotFoundError(Exception):
    pass


class FakeAzure:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail = False

    def get_container_client(self, name):
        assert name == "payloads"
        fake = self

        class Container:
            def upload_blob(self, key, data, overwrite, timeout):
                assert overwrite is True
                if fake.fail:
                    raise RuntimeError("AuthorizationPermissionMismatch")
                fake.objects[key] = data

            def download_blob(self, key, timeout):
                if key not in fake.objects:
                    raise ResourceNotFoundError(key)
                return SimpleNamespace(readall=lambda: fake.objects[key])

            def delete_blob(self, key, timeout):
                if fake.fail:
                    raise RuntimeError("AuthorizationPermissionMismatch")
                if key not in fake.objects:
                    raise ResourceNotFoundError(key)
                del fake.objects[key]

            def list_blobs(self, name_starts_with):
                return [SimpleNamespace(name=k) for k in list(fake.objects)
                        if k.startswith(name_starts_with)]

        return Container()


async def test_azure_blob_put_get_delete_and_prefix():
    fake = FakeAzure()
    az = AzureBlobStore("https://acct.blob.core.windows.net", "payloads", client=fake)
    await az.put("p/t/1", SECRET)
    await az.put("p/t/2", b"y")
    assert await az.get("p/t/1") == SECRET
    await az.delete(["p/t/1", "p/t/nope"])
    assert await az.delete_prefix("p/") == 1 and fake.objects == {}
    fake.fail = True
    with pytest.raises(PayloadStorageError, match=r"azure-blob: put failed \(RuntimeError\)"):
        await az.put("p/t/3", SECRET)


def test_azure_account_url_is_pinned_to_blob_hosts():
    ok = payload_storage.parse_azure_account_url
    assert ok("https://acct1.blob.core.windows.net/") == "https://acct1.blob.core.windows.net"
    assert ok("https://acct1.blob.core.usgovcloudapi.net").endswith("usgovcloudapi.net")
    for bad in (
        "http://acct1.blob.core.windows.net",
        "https://acct1.blob.core.windows.net:8443",
        "https://acct1.blob.core.windows.net/container",
        "https://acct1.blob.core.windows.net?sig=abc",
        "https://u:p@acct1.blob.core.windows.net",
        "https://acct1.blob.core.windows.net.evil.example",
        "https://evil.example/acct1.blob.core.windows.net",
        "https://ACCT_1.blob.core.windows.net",
        "",
    ):
        with pytest.raises(PayloadStorageNotConfigured):
            ok(bad)


def test_azure_credential_prefers_workload_identity(monkeypatch):
    made = []

    class WorkloadIdentityCredential:
        def __init__(self):
            made.append("workload")

    class ManagedIdentityCredential:
        def __init__(self, client_id=None):
            made.append(("managed", client_id))

    monkeypatch.setitem(
        sys.modules,
        "azure.identity",
        SimpleNamespace(
            WorkloadIdentityCredential=WorkloadIdentityCredential,
            ManagedIdentityCredential=ManagedIdentityCredential,
        ),
    )
    monkeypatch.setenv("AZURE_FEDERATED_TOKEN_FILE", "/var/run/secrets/token")
    payload_storage.default_azure_credential()
    monkeypatch.delenv("AZURE_FEDERATED_TOKEN_FILE")
    monkeypatch.setenv("AZURE_CLIENT_ID", "uami-1")
    payload_storage.default_azure_credential()
    assert made == ["workload", ("managed", "uami-1")]


# ── Keys, prefixes and the registry ───────────────────────────────────


def test_prefix_and_object_keys():
    norm = payload_storage.normalize_prefix
    assert norm("payloads") == "payloads/" and norm("/a/b/") == "a/b/" and norm("") == ""
    for bad in ("a/../b", "a b", "a\\b", "x" * 201):
        with pytest.raises(PayloadStorageNotConfigured):
            norm(bad)
    t, r = uuid.uuid4(), uuid.uuid4()
    key = payload_storage.object_key("pl/", t, r)
    assert key == f"pl/{t}/{r}" and payload_storage.key_owned_by(key, t)
    assert not payload_storage.key_owned_by(key, uuid.uuid4())
    assert not payload_storage.key_owned_by(f"pl/{t}/", t)
    assert not payload_storage.key_owned_by(str(r), t)


def test_registry(monkeypatch):
    assert payload_storage.object_store() is None  # database (default)
    monkeypatch.setattr(settings, "payload_storage_backend", "ftp")
    with pytest.raises(PayloadStorageNotConfigured, match="must be one of"):
        payload_storage.object_store()
    monkeypatch.setattr(settings, "payload_storage_backend", "s3")
    with pytest.raises(PayloadStorageNotConfigured, match="BUCKET"):
        payload_storage.object_store()
    monkeypatch.setattr(settings, "payload_storage_bucket", "b1")
    first = payload_storage.object_store()
    assert isinstance(first, S3Store) and payload_storage.object_store() is first
    monkeypatch.setattr(settings, "payload_storage_bucket", "b2")
    assert payload_storage.object_store().bucket == "b2"
    monkeypatch.setattr(settings, "payload_storage_backend", "GCS")
    assert isinstance(payload_storage.object_store(), GCSStore)
    monkeypatch.setattr(settings, "payload_storage_backend", "azure-blob")
    monkeypatch.setattr(settings, "payload_storage_azure_account_url", "https://evil.example")
    with pytest.raises(PayloadStorageNotConfigured, match="ACCOUNT_URL"):
        payload_storage.object_store()


async def test_rows_in_a_backend_that_is_not_configured_are_refused():
    row = SimpleNamespace(
        tenant_id=uuid.uuid4(), storage="gcs", ciphertext=None, object_key=None
    )
    row.object_key = f"pl/{row.tenant_id}/{uuid.uuid4()}"
    with pytest.raises(PayloadStorageNotConfigured, match="stored in gcs"):
        await payload_storage.get_content(row)
    row.object_key = f"pl/{uuid.uuid4()}/{uuid.uuid4()}"
    with pytest.raises(PayloadStorageError, match="another tenant"):
        await payload_storage.get_content(row)
    db_row = SimpleNamespace(tenant_id=row.tenant_id, storage="database",
                             ciphertext="pk1.x", object_key=None)
    assert await payload_storage.get_content(db_row) == "pk1.x"


def test_kek_configured(monkeypatch):
    monkeypatch.setattr(settings, "credential_kek_provider", "local")
    monkeypatch.setattr(settings, "credential_kek_keys", "")
    monkeypatch.setattr(settings, "webhook_secret_keys", "")
    assert not payload_keys.kek_configured() and not payload_keys.encryption_ready()
    monkeypatch.setattr(settings, "webhook_secret_keys", "w1:" + "w" * 40)
    assert not payload_keys.kek_configured() and payload_keys.encryption_ready()
    monkeypatch.setattr(settings, "credential_kek_keys", "k1:" + "k" * 40)
    assert payload_keys.kek_configured()
    monkeypatch.setattr(settings, "credential_kek_provider", "azure-keyvault")
    monkeypatch.setattr(settings, "azure_keyvault_key_id", "")
    kms.reset()
    assert not payload_keys.kek_configured()
    monkeypatch.setattr(
        settings, "azure_keyvault_key_id", "https://ps-kek.vault.azure.net/keys/payload-kek"
    )
    assert payload_keys.kek_configured()
    # The other KMS providers count only once their key is set.
    for provider, field in (
        ("aws-kms", "aws_kms_key_arn"),
        ("gcp-kms", "gcp_kms_key_name"),
        ("vault-transit", "vault_transit_key"),
    ):
        monkeypatch.setattr(settings, "credential_kek_provider", provider)
        monkeypatch.setattr(settings, field, "")
        kms.reset()
        assert not payload_keys.kek_configured(), provider
    monkeypatch.setattr(settings, "credential_kek_provider", "nope")
    assert not payload_keys.kek_configured()


def test_tokens_and_data_key_repr():
    key = payload_keys.DataKey(id=uuid.uuid4(), tenant_id=uuid.uuid4(), dek=b"\x01" * 32)
    token = payload_keys.seal(key, "call-1", {"request": {"q": "hi"}, "response": None})
    assert payload_keys.token_key_id(token) == key.id
    assert payload_keys.open_token(key, "call-1", token)["request"] == {"q": "hi"}
    with pytest.raises(ValueError):
        payload_keys.open_token(key, "call-2", token)
    other = payload_keys.DataKey(id=key.id, tenant_id=uuid.uuid4(), dek=key.dek)
    with pytest.raises(ValueError):
        payload_keys.open_token(other, "call-1", token)
    assert payload_keys.token_key_id("v2.k1.abc") is None
    assert payload_keys.token_key_id("pk1.not-a-uuid.abc") is None
    assert "\\x01" not in repr(key) and "dek=***" in repr(key)
