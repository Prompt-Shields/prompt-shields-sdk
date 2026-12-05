"""Payload object storage and per-tenant payload data keys (#352) against a
real PostgreSQL database (PS_TEST_DATABASE_URL) with row-level security
enforced.

Covers: content sealed under the tenant's data key (wrapped by the
credential vault KEK, local keyring and the Azure Key Vault mock from
tests/test_kms.py), never under another tenant's; object storage (an
in-memory fake store) holding only sealed tokens, read back through the
audited partner read; a failed upload or KMS call storing nothing (503);
the retention purge, erasure by end user and tenant erasure deleting the
objects (and, on erasure, the data keys and objects no row names); KEK
rewrap, data key rotation and resealing payloads from before data keys.
"""

from __future__ import annotations

import base64
import random
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from collector import audit_trail, kms, payload_keys, payload_storage, retention, rls
from collector.app import app
from collector.config import settings
from db.models import CallPayload, PartnerCredential, PayloadDataKey
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text, update

from tests.test_kms import KEY_URL, V1, FakeKeyVault, azure_provider
from tests.test_payload_logging_db import (
    OP_TOKEN,
    H,
    _actions,
    _bootstrap,
    _card,
    _ingest,
    _set,
)
from tests.test_rls_db import (  # noqa: F401 - fixture and keys
    KEY_A,
    KEY_B,
    PARTNER_KEY_A,
    rls_db,
)

pytestmark = pytest.mark.usefixtures("_no_seed_keys")

K1 = "k1:" + "1" * 40
K2 = "k2:" + "2" * 40
WEBHOOK_KEYRING = "w1:" + "w" * 40
ACTOR = audit_trail.system_actor("payload-storage-test")


class FakeStore:
    """An in-memory object store with the payload_storage interface."""

    def __init__(self, name: str = payload_storage.S3) -> None:
        self.name = name
        self.objects: dict[str, bytes] = {}
        self.fail: set[str] = set()  # operations that raise
        self.calls: list[tuple[str, int]] = []

    def _check(self, op: str) -> None:
        if op in self.fail:
            raise payload_storage.PayloadStorageError(f"{self.name}: {op} failed (Boom)")

    async def put(self, key: str, data: bytes) -> None:
        self._check("put")
        self.objects[key] = data

    async def get(self, key: str) -> bytes:
        self._check("get")
        if key not in self.objects:
            raise payload_storage.PayloadStorageError(f"{self.name}: get failed (NoSuchKey)")
        return self.objects[key]

    async def delete(self, keys) -> None:
        self._check("delete")
        keys = list(keys)
        self.calls.append(("delete", len(keys)))
        for k in keys:
            self.objects.pop(k, None)

    async def delete_prefix(self, prefix: str) -> int:
        self._check("delete")
        gone = [k for k in self.objects if k.startswith(prefix)]
        for k in gone:
            del self.objects[k]
        return len(gone)


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "admin_token", OP_TOKEN)
    monkeypatch.setattr(settings, "webhook_secret_keys", "")
    monkeypatch.setattr(settings, "credential_kek_provider", "local")
    monkeypatch.setattr(settings, "credential_kek_keys", K1)
    monkeypatch.setattr(settings, "payload_storage_prefix", "pl/")
    audit_trail.auth_failure_limiter.reset()
    kms.reset()
    payload_storage.reset()
    payload_keys.clear_cache()
    yield
    kms.reset()
    payload_storage.reset()
    payload_keys.clear_cache()


@pytest.fixture
async def _no_seed_keys(rls_db):  # noqa: F811
    """rls_db seeds a placeholder data key per tenant; these tests make
    real ones."""
    async with rls_db["admin"]() as s:
        await s.execute(delete(PayloadDataKey))
        await s.commit()


@pytest.fixture
def store():
    s = FakeStore()
    payload_storage.use_store(s)
    return s


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def _rows(factory, tenant) -> list[CallPayload]:
    async with factory() as s:
        await rls.set_tenant(s, tenant)
        return list(
            (
                await s.execute(
                    select(CallPayload)
                    .where(CallPayload.call_id.not_like("seed-%"))
                    .order_by(CallPayload.call_id)
                )
            ).scalars()
        )


async def _keys(factory, tenant) -> list[PayloadDataKey]:
    async with factory() as s:
        await rls.set_tenant(s, tenant)
        return list(
            (
                await s.execute(
                    select(PayloadDataKey)
                    .order_by(PayloadDataKey.created_at)
                )
            ).scalars()
        )


async def _grant_logs_read(rls_db) -> None:  # noqa: F811
    async with rls_db["admin"]() as s:
        await s.execute(update(PartnerCredential).values(scopes=["logs:read"]))
        await s.commit()


async def _unseal(rls_db, tenant, row: CallPayload, token: str | None = None) -> dict:  # noqa: F811
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, tenant)
        return await payload_keys.unseal(s, tenant, row.call_id, token or row.ciphertext)


async def test_content_is_sealed_under_the_tenants_wrapped_data_key(rls_db, client):  # noqa: F811
    c, a, b = client, rls_db["a"], rls_db["b"]
    for tenant, key in ((a, KEY_A), (b, KEY_B)):
        boot = await _bootstrap(c, tenant)
        await _set(c, boot, mode="full")
        await _ingest(c, key, "dk-1", request={"q": "mail jane@example.com"})
        await _ingest(c, key, "dk-2")

    keys_a = await _keys(rls_db["plain"], a)
    keys_b = await _keys(rls_db["plain"], b)
    # One data key per tenant, created by the first payload, stored only
    # wrapped by the local KEK.
    assert len(keys_a) == 1 and len(keys_b) == 1 and keys_a[0].id != keys_b[0].id
    assert keys_a[0].kek_ref == "local:k1" and keys_a[0].retired_at is None
    assert len(base64.urlsafe_b64decode(keys_a[0].wrapped_dek)) == 12 + 32 + 16

    rows = await _rows(rls_db["plain"], a)
    assert [r.call_id for r in rows] == ["dk-1", "dk-2"]
    row = rows[0]
    assert row.storage == "database" and row.object_key is None
    assert row.ciphertext.startswith(f"pk1.{keys_a[0].id}.") and row.key_id == str(keys_a[0].id)
    assert "jane" not in row.ciphertext
    assert (await _unseal(rls_db, a, row))["request"] == {"q": "mail jane@example.com"}
    # Bound to tenant and call: not as tenant b, not as another call.
    with pytest.raises(payload_keys.PayloadKeyUnavailable):
        await _unseal(rls_db, b, row)
    with pytest.raises(ValueError):
        await _unseal(rls_db, a, rows[1], row.ciphertext)

    await _grant_logs_read(rls_db)
    payload_keys.clear_cache()  # the read unwraps the key again
    r = await c.get("/partner/v1/calls/dk-1", headers=H(PARTNER_KEY_A))
    assert r.status_code == 200, r.text
    assert r.json()["request"] == {"q": "mail jane@example.com"}


async def test_a_kek_failure_stores_nothing(rls_db, client, monkeypatch):  # noqa: F811
    c, a = client, rls_db["a"]
    boot = await _bootstrap(c, a)
    await _set(c, boot, mode="full")

    class Down:
        name = kms.LOCAL

        async def wrap(self, dek, context):
            raise kms.KeyProviderError("local: down")

        async def unwrap(self, kek_ref, wrapped, context):
            raise kms.KeyProviderError("local: down")

        async def current_ref(self):
            return "local:k1"

    kms.use_provider(Down())
    resp = await c.post(
        "/ingest/payloads", headers=H(KEY_A), json={"call_id": "kek-down", "request": {"q": 1}}
    )
    assert resp.status_code == 503, resp.text
    assert await _rows(rls_db["plain"], a) == []
    assert await _keys(rls_db["plain"], a) == []
    # Metadata needs no key and is still stored.
    kms.reset()
    await _set(c, boot, mode="metadata")
    kms.use_provider(Down())
    assert (await _ingest(c, KEY_A, "meta-ok"))["stored"]


async def test_object_storage_holds_only_sealed_tokens(rls_db, client, store):  # noqa: F811
    c, a, b = client, rls_db["a"], rls_db["b"]
    boot = await _bootstrap(c, a)
    await _set(c, boot, mode="redacted")
    rng = random.Random(4352)
    raw: list[str] = []
    for i in range(20):
        email = f"person.{rng.randrange(10**9)}@corp{i}.example.org"
        card = _card(rng)
        raw += [email, card]
        out = await _ingest(
            c, KEY_A, f"o-{i}", request={"content": f"{email} pays with {card}"},
            response={"text": f"ok {email}"},
        )
        assert out["stored"] and out["redactions"] == {"card": 1, "email": 2}

    rows = await _rows(rls_db["plain"], a)
    assert len(rows) == 20 and len(store.objects) == 20
    for row in rows:
        assert row.storage == "s3" and row.ciphertext is None
        assert row.object_key == f"pl/{a}/{row.id}"
        assert store.objects[row.object_key].startswith(f"pk1.{row.key_id}.".encode())
    # Scan the bucket, the rows and the decrypted content for raw values.
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        dumped = (
            await s.execute(text("SELECT row_to_json(c)::text FROM call_payloads c"))
        ).scalars().all()
    plain = [
        await _unseal(rls_db, a, r, store.objects[r.object_key].decode()) for r in rows
    ]
    haystack = "\n".join(dumped) + b"\n".join(store.objects.values()).decode() + str(plain)
    assert [v for v in raw if v in haystack] == []
    assert plain[0]["request"] == {"content": "[EMAIL] pays with [CARD]"}

    await _grant_logs_read(rls_db)
    r = await c.get("/partner/v1/calls/o-3", headers=H(PARTNER_KEY_A))
    assert r.status_code == 200 and r.json()["request"]["content"] == "[EMAIL] pays with [CARD]"
    # The store failing on read is a 503, and audited.
    store.fail.add("get")
    r = await c.get("/partner/v1/calls/o-3", headers=H(PARTNER_KEY_A))
    assert r.status_code == 503 and "CARD" not in r.text
    store.fail.clear()
    # A row pointing at another tenant's object is refused before any get.
    async with rls_db["admin"]() as s:
        await s.execute(
            update(CallPayload)
            .where(CallPayload.call_id == "o-4")
            .values(object_key=f"pl/{b}/{rows[4].id}")
        )
        await s.commit()
    assert (await c.get("/partner/v1/calls/o-4", headers=H(PARTNER_KEY_A))).status_code == 503
    reads = await _actions(rls_db["plain"], a, "payload.read")
    assert [r.status_code for r in reads] == [200, 503, 503]


async def test_a_failed_upload_stores_nothing(rls_db, client, store):  # noqa: F811
    c, a = client, rls_db["a"]
    boot = await _bootstrap(c, a)
    await _set(c, boot, mode="full")
    store.fail.add("put")
    resp = await c.post(
        "/ingest/payloads", headers=H(KEY_A), json={"call_id": "up-1", "request": {"q": 1}}
    )
    assert resp.status_code == 503 and resp.json()["detail"]["status"] == 503
    assert await _rows(rls_db["plain"], a) == [] and store.objects == {}
    store.fail.clear()
    # Resent once the store is back: stored, then a duplicate (no 2nd object).
    assert (await _ingest(c, KEY_A, "up-1"))["stored"]
    assert (await _ingest(c, KEY_A, "up-1"))["reason"] == "duplicate"
    assert len(store.objects) == 1


async def test_an_upload_that_fails_after_the_store_wrote_it_leaves_no_object(
    rls_db, client, store, monkeypatch  # noqa: F811
):
    # e.g. a read timeout after the store accepted the object.
    c, a = client, rls_db["a"]
    boot = await _bootstrap(c, a)
    await _set(c, boot, mode="full")

    async def put_then_fail(key: str, data: bytes) -> None:
        store.objects[key] = data
        raise payload_storage.PayloadStorageError(f"{store.name}: put failed (ReadTimeout)")

    monkeypatch.setattr(store, "put", put_then_fail)
    resp = await c.post(
        "/ingest/payloads", headers=H(KEY_A), json={"call_id": "up-2", "request": {"q": 1}}
    )
    assert resp.status_code == 503
    assert await _rows(rls_db["plain"], a) == [] and store.objects == {}


async def test_purge_and_erasure_delete_the_objects(rls_db, client, store):  # noqa: F811
    c, a, b = client, rls_db["a"], rls_db["b"]
    for tenant, key in ((a, KEY_A), (b, KEY_B)):
        boot = await _bootstrap(c, tenant)
        await _set(c, boot, mode="full", retention_days=10)
        await _ingest(c, key, "old")
        await _ingest(c, key, "new", user_id="alice")
        await _ingest(c, key, "bob", user_id="bob")
    assert len(store.objects) == 6
    rows_a = {r.call_id: r for r in await _rows(rls_db["plain"], a)}
    async with rls_db["admin"]() as s:
        await s.execute(
            update(CallPayload)
            .where(CallPayload.call_id == "old")
            .values(received_at=datetime.now(UTC) - timedelta(days=11))
        )
        await s.commit()

    # The store refusing: the purge keeps the rows, is audited, then raises.
    store.fail.add("delete")
    async with rls_db["admin"]() as s:
        with pytest.raises(payload_storage.PayloadStorageError):
            await retention.purge_tenant_events(s, a)
    assert rows_a["old"].object_key in store.objects
    assert len(await _rows(rls_db["plain"], a)) == 3
    resp = await c.post("/api/v1/operator/retention/purge", headers=H(OP_TOKEN), json={})
    assert resp.status_code == 503, resp.text
    store.fail.clear()

    async with rls_db["admin"]() as s:
        result = await retention.purge_tenant_events(s, a)
    assert result.payloads_deleted == 1
    assert rows_a["old"].object_key not in store.objects
    assert sorted(r.call_id for r in await _rows(rls_db["plain"], a)) == ["bob", "new"]

    # Erasure by end user deletes the user's object.
    resp = await c.post("/api/v1/admin/users/erase", headers=H(KEY_A), json={"user_id": "alice"})
    assert resp.status_code == 200 and resp.json()["rows_erased"]["call_payloads"] == 1
    assert rows_a["new"].object_key not in store.objects
    assert rows_a["bob"].object_key in store.objects
    store.fail.add("delete")
    resp = await c.post("/api/v1/admin/users/erase", headers=H(KEY_A), json={"user_id": "bob"})
    assert resp.status_code == 503
    assert rows_a["bob"].object_key in store.objects
    store.fail.clear()

    # Tenant erasure: objects, an object no row names (an upload whose row
    # never committed), and the tenant's data keys.
    store.objects[f"pl/{b}/{uuid.uuid4()}"] = b"pk1.orphan"
    b_objects = [k for k in store.objects if k.startswith(f"pl/{b}/")]
    assert len(b_objects) == 4
    async with rls_db["admin"]() as s:
        erased = await retention.erase_tenant(s, b)
    assert erased.rows_deleted["call_payloads"] == 4  # 3 + the rls seed row
    assert erased.rows_deleted["call_payload_objects_unreferenced"] == 1
    assert erased.rows_deleted["payload_data_keys"] == 1
    assert not any(k.startswith(f"pl/{b}/") for k in store.objects)
    assert any(k.startswith(f"pl/{a}/") for k in store.objects)


async def test_rewrap_moves_data_keys_to_the_current_kek(rls_db, client, monkeypatch):  # noqa: F811
    c, a = client, rls_db["a"]
    boot = await _bootstrap(c, a)
    await _set(c, boot, mode="full")
    await _ingest(c, KEY_A, "rw-1", request={"q": "before"})

    # Local keyring rotation: k2 wraps now, k1 still unwraps.
    monkeypatch.setattr(settings, "credential_kek_keys", f"{K2},{K1}")
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        dry = await payload_keys.rewrap_tenant(s, a, actor=ACTOR, dry_run=True)
    assert dry["pending"] == 1 and dry["rewrapped"] == 0
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        out = await payload_keys.rewrap_tenant(s, a, actor=ACTOR)
    assert out["rewrapped"] == 1 and out["target_kek_ref"] == "local:k2"
    (key,) = await _keys(rls_db["plain"], a)
    assert key.kek_ref == "local:k2" and key.rewrapped_at is not None

    # k1 gone: the payload still opens (rewrapped), without the cache.
    monkeypatch.setattr(settings, "credential_kek_keys", K2)
    payload_keys.clear_cache()
    (row,) = await _rows(rls_db["plain"], a)
    assert (await _unseal(rls_db, a, row))["request"] == {"q": "before"}

    # Local to Azure Key Vault.
    fake = FakeKeyVault()
    fake.add_version("credential-kek", V1)
    kms.use_provider(azure_provider(fake))
    monkeypatch.setattr(settings, "credential_kek_provider", kms.AZURE_KEYVAULT)
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        out = await payload_keys.rewrap_tenant(s, a, actor=ACTOR)
    assert out["rewrapped"] == 1
    (key,) = await _keys(rls_db["plain"], a)
    assert key.kek_ref == f"azure-keyvault:RSA-OAEP-256:{KEY_URL}/{V1}"
    payload_keys.clear_cache()
    monkeypatch.setattr(settings, "credential_kek_keys", "")
    assert (await _unseal(rls_db, a, row))["request"] == {"q": "before"}
    assert [r.details["to_kek_provider"] for r in await _actions(
        rls_db["plain"], a, "payload_data_key.rewrap"
    )] == ["local", "azure-keyvault"]
    # New payloads under Azure.
    assert (await _ingest(c, KEY_A, "rw-2"))["stored"]


async def test_rotate_creates_a_new_key_and_old_payloads_still_open(rls_db, client):  # noqa: F811
    c, a = client, rls_db["a"]
    boot = await _bootstrap(c, a)
    await _set(c, boot, mode="full")
    await _ingest(c, KEY_A, "rot-1", request={"n": 1})
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        out = await payload_keys.rotate_tenant(s, a, actor=ACTOR)
    assert len(out["retired_keys"]) == 1
    await _ingest(c, KEY_A, "rot-2", request={"n": 2})
    keys = await _keys(rls_db["plain"], a)
    assert [k.retired_at is None for k in keys] == [False, True]
    rows = await _rows(rls_db["plain"], a)
    assert rows[0].key_id == str(keys[0].id) and rows[1].key_id == str(keys[1].id)
    payload_keys.clear_cache()
    assert [(await _unseal(rls_db, a, r))["request"]["n"] for r in rows] == [1, 2]
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        st = await payload_keys.status(s, a)
    assert [k["active"] for k in st["keys"]] == [False, True]


async def test_payloads_from_before_data_keys_open_and_reseal(rls_db, client, monkeypatch):  # noqa: F811
    c, a = client, rls_db["a"]
    # No KEK: sealed as before, under the webhook keyring.
    monkeypatch.setattr(settings, "credential_kek_keys", "")
    monkeypatch.setattr(settings, "webhook_secret_keys", WEBHOOK_KEYRING)
    boot = await _bootstrap(c, a)
    await _set(c, boot, mode="full")
    await _ingest(c, KEY_A, "lg-1", request={"old": True})
    (row,) = await _rows(rls_db["plain"], a)
    assert row.ciphertext.startswith("v2.w1.") and row.key_id == "w1"
    assert await _keys(rls_db["plain"], a) == []

    # KEK configured: new payloads under a data key, old ones still open.
    monkeypatch.setattr(settings, "credential_kek_keys", K1)
    await _ingest(c, KEY_A, "lg-2", request={"old": False})
    await _grant_logs_read(rls_db)
    for call, old in (("lg-1", True), ("lg-2", False)):
        r = await c.get(f"/partner/v1/calls/{call}", headers=H(PARTNER_KEY_A))
        assert r.status_code == 200 and r.json()["request"] == {"old": old}

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        assert (await payload_keys.status(s, a))["legacy_payloads"] == 1
        out = await payload_keys.reseal_legacy(s, a, actor=ACTOR, batch_size=1)
    assert out == {"pending": 1, "resealed": 1, "skipped": 0, "failed": 0}
    rows = await _rows(rls_db["plain"], a)
    (key,) = await _keys(rls_db["plain"], a)
    assert all(r.ciphertext.startswith(f"pk1.{key.id}.") for r in rows)
    # The webhook keyring is no longer needed to read them.
    monkeypatch.setattr(settings, "webhook_secret_keys", "")
    r = await c.get("/partner/v1/calls/lg-1", headers=H(PARTNER_KEY_A))
    assert r.status_code == 200 and r.json()["request"] == {"old": True}
    assert len(await _actions(rls_db["plain"], a, "payload.reseal")) == 1


async def test_cli_runs_per_tenant(rls_db, client, monkeypatch):  # noqa: F811
    c, a = client, rls_db["a"]
    boot = await _bootstrap(c, a)
    await _set(c, boot, mode="full")
    await _ingest(c, KEY_A, "cli-1")
    monkeypatch.setattr(settings, "credential_kek_keys", f"{K2},{K1}")
    out = await payload_keys.run(rls_db["plain"], "rewrap", None)
    assert out["failed"] == 0
    assert out["tenants"][str(a)]["rewrapped"] == 1
    assert out["tenants"][str(rls_db["b"])]["pending"] == 0
    status = await payload_keys.run(rls_db["plain"], "status", a)
    assert status["tenants"][str(a)]["keys"][-1]["kek_ref"] == "local:k2"
