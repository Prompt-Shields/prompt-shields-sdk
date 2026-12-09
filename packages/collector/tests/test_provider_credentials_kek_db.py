"""Provider admin keys on the credential vault's KEK providers (#342)
against a real PostgreSQL database (PS_TEST_DATABASE_URL).

Covers: new keys sealed under a per-row data key wrapped by the KEK (not
the webhook keyring), bound to their row; keys stored under the keyring
before a KEK was configured keep opening and move under the KEK on the next
usage pull or with the ``migrate`` CLI (every tenant under its own RLS
context, conditional on the row being unchanged); ``rewrap`` after a local
KEK rotation and onto Azure Key Vault (the in-process mock from
tests/test_kms.py); ``PS_PROVIDER_CREDENTIALS_ALLOW_KEYRING=false``; KMS
failures as 503 without the key; and the per-tenant KMS write rate limit
on the provider credential routes. The key never appears in a response,
audit row or KMS request.
"""

from __future__ import annotations

import base64
import uuid

import pytest
from collector import audit_trail, kms, rls
from collector import provider_credentials as pc
from collector import provider_usage as pu
from collector.app import app
from collector.config import settings
from collector.partner_auth import hash_secret, issue_access_token
from collector.partner_rate_limit import (
    FixedWindowRateLimiter,
    get_credential_kms_rate_limiter,
)
from db.api_keys import api_key_lookup_prefix, hash_api_key
from db.models import AuditEvent, PartnerCredential, ProviderCredential, Tenant
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.test_kms import KEY_URL, V1, FakeKeyVault, azure_provider

WK = "w" * 40  # webhook keyring key
K1 = "1" * 40  # local KEK keys
K2 = "2" * 40
TENANT_KEY = {"Authorization": "Bearer ps-test-key-12345"}
KEY_B = "ps-test-key-tenant-b"
ADMIN_KEY = "sk-admin-STORED-secret-0001"
ADMIN_KEY_2 = "sk-admin-ROTATED-secret-0002"
BASE = "/api/v1/admin/provider-credentials"
ACTOR = audit_trail.system_actor("provider-kek-test")


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "webhook_secret_keys", f"wk:{WK}")
    monkeypatch.setattr(settings, "webhook_secret_key", "")
    monkeypatch.setattr(settings, "credential_kek_provider", "local")
    monkeypatch.setattr(settings, "credential_kek_keys", f"k1:{K1}")
    monkeypatch.setattr(settings, "provider_credentials_allow_keyring", True)
    monkeypatch.delenv("PS_PROVIDER_ADMIN_KEYS", raising=False)
    kms.reset()
    yield
    kms.reset()
    app.dependency_overrides.pop(get_credential_kms_rate_limiter, None)


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _admin(engine):
    return async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False, info=rls.bypass_info("test")
    )


async def _tenant(f) -> uuid.UUID:
    async with f() as s:
        return (await s.execute(select(Tenant.id).where(Tenant.name == "Test Corp"))).scalar_one()


async def _add_tenant_b(f) -> uuid.UUID:
    async with f() as s:
        b = Tenant(
            name="Other Corp",
            settings={},
            api_key_prefix=api_key_lookup_prefix(KEY_B),
            api_key_hash=hash_api_key(KEY_B),
        )
        s.add(b)
        await s.commit()
        return b.id


async def _rows(f) -> list[ProviderCredential]:
    async with f() as s:
        return list(
            (
                await s.execute(
                    select(ProviderCredential).order_by(
                        ProviderCredential.tenant_id, ProviderCredential.provider
                    )
                )
            ).scalars()
        )


async def _legacy_row(f, tenant_id, provider="openai", key=ADMIN_KEY) -> uuid.UUID:
    """A row as stored before the KEK move: keyring-sealed, no data key."""
    cred_id = uuid.uuid4()
    async with f() as s:
        s.add(
            ProviderCredential(
                id=cred_id,
                tenant_id=tenant_id,
                provider=provider,
                secret_ciphertext=pc.seal_legacy(key, tenant_id, provider, cred_id),
                key_hint=pc.key_hint(key),
            )
        )
        await s.commit()
    return cred_id


async def _audit(f, action) -> list[AuditEvent]:
    async with f() as s:
        return list(
            (await s.execute(select(AuditEvent).where(AuditEvent.action == action))).scalars()
        )


async def _all_text(f) -> str:
    async with f() as s:
        parts = [
            *(await s.execute(text("SELECT row_to_json(a)::text FROM audit_events a"))).scalars(),
            *(
                await s.execute(text("SELECT row_to_json(a)::text FROM partner_audit_log a"))
            ).scalars(),
        ]
        return "\n".join(parts)


# ── new keys go under the KEK ─────────────────────────────────────────


async def test_new_keys_are_sealed_under_the_kek_not_the_webhook_keyring(seeded_db):
    f = _admin(seeded_db)
    seen: list[str] = []
    async with _client() as c:
        r = await c.post(f"{BASE}/openai", headers=TENANT_KEY, json={"admin_key": ADMIN_KEY})
        assert r.status_code == 201, r.text
        seen.append(r.text)
        body = r.json()
        assert body["kek_provider"] == "local" and body["kek_ref"] == "local:k1"
        assert body["key_id"] is None and body["key_hint"] == "****0001"
        (row,) = await _rows(f)
        assert row.secret_ciphertext.startswith("e1.") and row.wrapped_dek
        assert ADMIN_KEY not in row.secret_ciphertext
        assert await pc.open_credential(row) == ADMIN_KEY
        # The webhook keyring plays no part: it can go away.
        settings.webhook_secret_keys = ""
        assert await pc.open_credential(row) == ADMIN_KEY

        r = await c.post(
            f"{BASE}/openai/rotate", headers=TENANT_KEY, json={"admin_key": ADMIN_KEY_2}
        )
        assert r.status_code == 200, r.text
        seen.append(r.text)
        (rotated,) = await _rows(f)
        assert rotated.wrapped_dek != row.wrapped_dek  # a fresh data key
        assert await pc.open_credential(rotated) == ADMIN_KEY_2
        for path in (BASE, f"{BASE}/openai"):
            seen.append((await c.get(path, headers=TENANT_KEY)).text)

    everything = "\n".join(seen) + await _all_text(f)
    for secret in (ADMIN_KEY, ADMIN_KEY_2, rotated.secret_ciphertext, rotated.wrapped_dek):
        assert secret not in everything


async def test_envelope_is_bound_to_its_row(seeded_db):
    f = _admin(seeded_db)
    tid = await _tenant(f)
    b = await _add_tenant_b(f)
    async with f() as s:
        a_row = await pc.create_credential(s, tid, "openai", ADMIN_KEY)
        other = await pc.create_credential(s, tid, "anthropic", ADMIN_KEY_2)
        await s.commit()

    def clone(row, **changes) -> ProviderCredential:
        fields = {
            k: getattr(row, k)
            for k in ("id", "tenant_id", "provider", "secret_ciphertext", "wrapped_dek", "kek_ref")
        }
        fields.update(changes)
        return ProviderCredential(key_hint="****", **fields)

    assert await pc.open_credential(clone(a_row)) == ADMIN_KEY
    for forged in (
        clone(a_row, id=uuid.uuid4()),  # copied to another row
        clone(a_row, tenant_id=b),  # moved to another tenant
        clone(a_row, provider="anthropic"),  # relabelled
        clone(a_row, wrapped_dek=other.wrapped_dek),  # another row's data key
        clone(a_row, secret_ciphertext=other.secret_ciphertext),
    ):
        with pytest.raises(pc.UNUSABLE_ERRORS):
            await pc.open_credential(forged)
    # An unknown KEK provider name is refused, not looked up anywhere.
    with pytest.raises(kms.KeyProviderError):
        await pc.open_credential(clone(a_row, kek_ref="https://attacker.example/k"))


# ── backwards compatibility and migration ─────────────────────────────


async def test_keyring_rows_keep_opening_and_move_under_the_kek_on_the_next_pull(
    seeded_db, monkeypatch
):
    f = _admin(seeded_db)
    tid = await _tenant(f)
    # Stored before any KEK was configured.
    monkeypatch.setattr(settings, "credential_kek_keys", "")
    async with _client() as c:
        r = await c.post(f"{BASE}/openai", headers=TENANT_KEY, json={"admin_key": ADMIN_KEY})
        assert r.status_code == 201, r.text
        assert r.json()["key_id"] == "wk" and r.json()["kek_ref"] is None
    (row,) = await _rows(f)
    assert row.secret_ciphertext.startswith("v2.wk.") and row.wrapped_dek is None

    # A pull without a KEK uses it and leaves it alone.
    async with f() as s:
        keys, sources, errors = await pu.resolve_admin_keys(s, tid)
        await s.commit()
    assert keys["openai"].get_secret_value() == ADMIN_KEY and not errors
    assert (await _rows(f))[0].wrapped_dek is None

    # KEK configured: the next pull opens it with the keyring and reseals it.
    monkeypatch.setattr(settings, "credential_kek_keys", f"k1:{K1}")
    async with f() as s:
        keys, sources, errors = await pu.resolve_admin_keys(s, tid)
        await s.commit()
    assert keys["openai"].get_secret_value() == ADMIN_KEY and sources == {"openai": "stored"}
    (row,) = await _rows(f)
    assert row.secret_ciphertext.startswith("e1.") and row.kek_ref == "local:k1"
    monkeypatch.setattr(settings, "webhook_secret_keys", "")
    assert await pc.open_credential(row) == ADMIN_KEY
    uses = await _audit(f, "provider_credential.use")
    assert [u.outcome for u in uses] == ["success", "success"]


async def test_pull_reseal_failure_keeps_the_row_and_the_pull(seeded_db, monkeypatch):
    f = _admin(seeded_db)
    tid = await _tenant(f)
    await _legacy_row(f, tid)

    class Down:
        name = "local"

        async def current_ref(self):
            return "local:k1"

        async def wrap(self, dek, context):
            raise kms.KeyProviderError("local: unavailable")

        async def unwrap(self, kek_ref, wrapped, context):
            raise kms.KeyProviderError("local: unavailable")

    kms.use_provider(Down())
    async with f() as s:
        keys, _, errors = await pu.resolve_admin_keys(s, tid)
        await s.commit()
    assert keys["openai"].get_secret_value() == ADMIN_KEY and not errors
    assert (await _rows(f))[0].wrapped_dek is None


async def test_migrate_cli_moves_every_tenant_under_its_own_context(seeded_db):
    f = _admin(seeded_db)
    tid = await _tenant(f)
    b = await _add_tenant_b(f)
    await _legacy_row(f, tid, "openai", ADMIN_KEY)
    await _legacy_row(f, tid, "anthropic", ADMIN_KEY_2)
    await _legacy_row(f, b, "openai", ADMIN_KEY)

    factory = async_sessionmaker(seeded_db, class_=AsyncSession, expire_on_commit=False)
    async with seeded_db.begin() as conn:
        await rls.enable(conn)
    try:
        status = await pc.run(factory, "status", None)
        assert status["tenants"][str(tid)] == {"keyring": 2, "kek_refs": {}}
        dry = await pc.run(factory, "migrate", None, dry_run=True)
        assert dry["tenants"][str(tid)]["pending"] == 2
        assert dry["tenants"][str(tid)]["migrated"] == 0
        out = await pc.run(factory, "migrate", None)
        again = await pc.run(factory, "migrate", None)
        status = await pc.run(factory, "status", None)
    finally:
        async with seeded_db.begin() as conn:
            await rls.disable(conn)
    assert out["failed"] == 0
    assert out["tenants"][str(tid)]["migrated"] == 2
    assert out["tenants"][str(b)]["migrated"] == 1
    assert again["tenants"][str(tid)]["pending"] == 0
    assert status["tenants"][str(b)] == {"keyring": 0, "kek_refs": {"local:k1": 1}}

    rows = await _rows(f)
    assert all(r.secret_ciphertext.startswith("e1.") and r.kek_ref == "local:k1" for r in rows)
    settings.webhook_secret_keys = ""  # no longer needed
    assert sorted([await pc.open_credential(r) for r in rows]) == sorted(
        [ADMIN_KEY, ADMIN_KEY_2, ADMIN_KEY]
    )
    audits = await _audit(f, "provider_credential.migrate")
    assert {(a.tenant_id, a.details["migrated"]) for a in audits} == {(tid, 2), (b, 1)}
    assert all(a.details["to_kek_provider"] == "local" for a in audits)
    assert ADMIN_KEY not in await _all_text(f)


async def test_migrate_skips_a_row_rotated_meanwhile_and_reports_failures(seeded_db):
    f = _admin(seeded_db)
    tid = await _tenant(f)
    await _legacy_row(f, tid, "openai")
    await _legacy_row(f, tid, "anthropic")
    target = kms.LocalKeyProvider()

    class RotatesMidway:
        name = "local"

        async def current_ref(self):
            return await target.current_ref()

        async def unwrap(self, *a):
            return await target.unwrap(*a)

        async def wrap(self, dek, context):
            wrapped = await target.wrap(dek, context)
            if context.endswith(b"openai"):
                async with f() as s:
                    row = await pc.get_credential(s, tid, "openai")
                    await pc.rotate_credential(row, ADMIN_KEY_2)
                    await s.commit()
            return wrapped

    async with f() as s:
        result = await pc.migrate_tenant(s, tid, actor=ACTOR, key_provider=RotatesMidway())
    assert (result["migrated"], result["skipped"], result["failed"]) == (1, 1, 0)
    rows = {r.provider: r for r in await _rows(f)}
    assert await pc.open_credential(rows["openai"]) == ADMIN_KEY_2  # the rotation won
    assert await pc.open_credential(rows["anthropic"]) == ADMIN_KEY

    # A row the keyring no longer opens is reported, not dropped.
    await _legacy_row(f, await _add_tenant_b(f))
    settings.webhook_secret_keys = f"other:{K2}"
    async with f() as s:
        b = (await s.execute(select(Tenant.id).where(Tenant.name == "Other Corp"))).scalar_one()
        result = await pc.migrate_tenant(s, b, actor=ACTOR)
    assert result["failed"] == 1 and result["errors"] == [
        {"provider": "openai", "error": "SecretKeyMissing"}
    ]


async def test_keyring_can_be_refused_for_provider_keys(seeded_db, monkeypatch):
    f = _admin(seeded_db)
    tid = await _tenant(f)
    await _legacy_row(f, tid)
    monkeypatch.setattr(settings, "provider_credentials_allow_keyring", False)
    async with f() as s:
        keys, _, errors = await pu.resolve_admin_keys(s, tid)
        await s.commit()
    assert "openai" not in keys
    assert "PS_PROVIDER_CREDENTIALS_ALLOW_KEYRING" in errors["openai"]
    # With a KEK, new keys still work.
    async with _client() as c:
        r = await c.post(f"{BASE}/anthropic", headers=TENANT_KEY, json={"admin_key": ADMIN_KEY})
        assert r.status_code == 201, r.text
        # Without one, storing is refused (503) instead of using the keyring.
        monkeypatch.setattr(settings, "credential_kek_keys", "")
        r = await c.post(
            f"{BASE}/anthropic/rotate", headers=TENANT_KEY, json={"admin_key": ADMIN_KEY_2}
        )
        assert r.status_code == 503 and "PS_CREDENTIAL_KEK_PROVIDER" in r.text
        assert ADMIN_KEY_2 not in r.text


async def test_kms_failure_on_store_is_503_without_the_key(seeded_db, monkeypatch):
    fake = FakeKeyVault()  # no key version: every wrap is refused
    kms.use_provider(azure_provider(fake, KEY_URL))
    monkeypatch.setattr(settings, "credential_kek_provider", "azure-keyvault")
    monkeypatch.setattr(settings, "azure_keyvault_key_id", KEY_URL)
    async with _client() as c:
        r = await c.post(f"{BASE}/openai", headers=TENANT_KEY, json={"admin_key": ADMIN_KEY})
    assert r.status_code == 503, r.text
    assert "key provider" in r.text and ADMIN_KEY not in r.text
    assert await _rows(_admin(seeded_db)) == []


async def test_keyring_rotation_by_an_older_release_with_stale_data_key_still_opens(
    seeded_db,
):
    """KEK configured and rows migrated, then the collector rolled back to a
    release without this change (no alembic downgrade): its rotate writes a
    keyring ciphertext and leaves wrapped_dek / kek_ref behind. After rolling
    forward the row opens with the keyring and the next pull reseals it."""
    f = _admin(seeded_db)
    tid = await _tenant(f)
    async with f() as s:
        row = await pc.create_credential(s, tid, "openai", ADMIN_KEY)
        await s.commit()
    assert row.secret_ciphertext.startswith("e1.")
    async with f() as s:  # what the older release's rotate does
        await s.execute(
            update(ProviderCredential)
            .where(ProviderCredential.id == row.id)
            .values(secret_ciphertext=pc.seal_legacy(ADMIN_KEY_2, tid, "openai", row.id))
        )
        await s.commit()
    (stale,) = await _rows(f)
    assert stale.wrapped_dek and stale.kek_ref and stale.secret_ciphertext.startswith("v2.")
    assert not pc.is_envelope(stale)
    assert await pc.open_credential(stale) == ADMIN_KEY_2
    out = pc.serialize_credential(stale)
    assert out["key_id"] == "wk" and out["kek_ref"] is None and out["kek_provider"] is None
    async with f() as s:
        status = await pc.status(s, tid)
    assert status == {"keyring": 1, "kek_refs": {}}

    async with f() as s:
        keys, _, errors = await pu.resolve_admin_keys(s, tid)
        await s.commit()
    assert keys["openai"].get_secret_value() == ADMIN_KEY_2 and not errors
    (row,) = await _rows(f)
    assert row.secret_ciphertext.startswith("e1.") and row.wrapped_dek != stale.wrapped_dek
    assert await pc.open_credential(row) == ADMIN_KEY_2

    # Without a KEK, the stale columns are cleared by a keyring reseal.
    async with f() as s:
        await s.execute(
            update(ProviderCredential)
            .where(ProviderCredential.id == row.id)
            .values(secret_ciphertext=pc.seal_legacy(ADMIN_KEY, tid, "openai", row.id))
        )
        await s.commit()
    settings.credential_kek_keys = ""
    async with f() as s:
        keys, _, errors = await pu.resolve_admin_keys(s, tid)
        await s.commit()
    assert keys["openai"].get_secret_value() == ADMIN_KEY and not errors
    (row,) = await _rows(f)
    assert row.secret_ciphertext.startswith("v2.") and row.wrapped_dek is None
    assert row.kek_ref is None


async def test_a_named_but_unusable_kms_never_falls_back_to_the_keyring(
    seeded_db, monkeypatch
):
    f = _admin(seeded_db)
    tid = await _tenant(f)
    await _legacy_row(f, tid, "anthropic")
    # aws-kms named, no key ARN: not configured.
    monkeypatch.setattr(settings, "credential_kek_provider", "aws-kms")
    monkeypatch.setattr(settings, "aws_kms_key_arn", "")
    with pytest.raises(pc.CredentialsNotConfigured, match="aws-kms"):
        await pc.seal_credential(ADMIN_KEY, tid, "openai", uuid.uuid4())
    async with _client() as c:
        r = await c.post(f"{BASE}/openai", headers=TENANT_KEY, json={"admin_key": ADMIN_KEY})
        assert r.status_code == 503 and ADMIN_KEY not in r.text
        r = await c.post(
            f"{BASE}/anthropic/rotate", headers=TENANT_KEY, json={"admin_key": ADMIN_KEY_2}
        )
        assert r.status_code == 503
    # The pull still uses the stored keyring key and leaves it as it was.
    async with f() as s:
        keys, _, errors = await pu.resolve_admin_keys(s, tid)
        await s.commit()
    assert keys["anthropic"].get_secret_value() == ADMIN_KEY and not errors
    (row,) = await _rows(f)
    assert row.secret_ciphertext.startswith("v2.wk.")
    # No KEK provider at all (the default local one, no keys): keyring, as before.
    monkeypatch.setattr(settings, "credential_kek_provider", "local")
    monkeypatch.setattr(settings, "credential_kek_keys", "")
    sealed = await pc.seal_credential(ADMIN_KEY, tid, "openai", uuid.uuid4())
    assert sealed.secret_ciphertext.startswith("v2.wk.") and sealed.wrapped_dek is None


async def test_a_database_error_in_the_reseal_does_not_fail_the_pull(seeded_db, monkeypatch):
    from sqlalchemy.exc import OperationalError

    f = _admin(seeded_db)
    tid = await _tenant(f)
    await _legacy_row(f, tid)

    async def broken(*a, **kw):
        raise OperationalError("UPDATE provider_credentials", {}, Exception("lock timeout"))

    monkeypatch.setattr(pc, "_store_if_unchanged", broken)
    async with f() as s:
        keys, _, errors = await pu.resolve_admin_keys(s, tid)
        await s.commit()
    assert keys["openai"].get_secret_value() == ADMIN_KEY and not errors
    (row,) = await _rows(f)
    assert row.wrapped_dek is None
    assert [u.outcome for u in await _audit(f, "provider_credential.use")] == ["success"]


# ── rewrap ────────────────────────────────────────────────────────────


async def test_rewrap_after_kek_rotation_and_onto_azure_key_vault(seeded_db, monkeypatch):
    f = _admin(seeded_db)
    tid = await _tenant(f)
    async with f() as s:
        await pc.create_credential(s, tid, "openai", ADMIN_KEY)
        await pc.create_credential(s, tid, "anthropic", ADMIN_KEY_2)
        await s.commit()
    before = {r.provider: r.secret_ciphertext for r in await _rows(f)}
    await _legacy_row(f, await _add_tenant_b(f))  # keyring rows are migrate's

    # Local KEK rotation: k2 first, k1 still listed until the rewrap is done.
    monkeypatch.setattr(settings, "credential_kek_keys", f"k2:{K2},k1:{K1}")
    async with f() as s:
        await rls.set_tenant(s, tid)
        result = await pc.rewrap_tenant(s, tid, actor=ACTOR)
    assert (result["pending"], result["rewrapped"], result["failed"]) == (2, 2, 0)
    rows = await _rows(f)
    mine = [r for r in rows if r.tenant_id == tid]
    assert {r.kek_ref for r in mine} == {"local:k2"} and all(r.rewrapped_at for r in mine)
    assert {r.provider: r.secret_ciphertext for r in mine} == before  # untouched
    monkeypatch.setattr(settings, "credential_kek_keys", f"k2:{K2}")
    assert sorted([await pc.open_credential(r) for r in mine]) == sorted([ADMIN_KEY, ADMIN_KEY_2])

    # Onto Azure Key Vault: the local keyring stays until the rewrap is done.
    fake = FakeKeyVault()
    fake.add_version("credential-kek", V1)
    kms.use_provider(azure_provider(fake, KEY_URL))
    monkeypatch.setattr(settings, "credential_kek_provider", "azure-keyvault")
    async with f() as s:
        await rls.set_tenant(s, tid)
        result = await pc.rewrap_tenant(s, tid, actor=ACTOR)
    assert result["rewrapped"] == 2
    mine = [r for r in await _rows(f) if r.tenant_id == tid]
    assert {r.kek_ref for r in mine} == {f"azure-keyvault:RSA-OAEP-256:{KEY_URL}/{V1}"}
    for req in fake.requests:
        assert ADMIN_KEY.encode() not in req.content and ADMIN_KEY_2.encode() not in req.content
    monkeypatch.setattr(settings, "credential_kek_keys", "")
    assert sorted([await pc.open_credential(r) for r in mine]) == sorted([ADMIN_KEY, ADMIN_KEY_2])
    audits = await _audit(f, "provider_credential.rewrap")
    assert [a.details["to_kek_provider"] for a in audits] == ["local", "azure-keyvault"]
    assert audits[1].details["from_kek_providers"] == ["local"]

    # A data key that does not unwrap is reported and left alone.
    async with f() as s:
        await s.execute(
            update(ProviderCredential)
            .where(ProviderCredential.tenant_id == tid, ProviderCredential.provider == "openai")
            .values(kek_ref="local:k2", wrapped_dek=base64.urlsafe_b64encode(b"x" * 60).decode())
        )
        await s.commit()
    monkeypatch.setattr(settings, "credential_kek_keys", f"k2:{K2}")
    async with f() as s:
        await rls.set_tenant(s, tid)
        result = await pc.rewrap_tenant(s, tid, actor=ACTOR)
    assert result["failed"] == 1 and result["errors"][0]["error"] == "KeyProviderError"


# ── rate limit on KMS writes ──────────────────────────────────────────


async def test_store_and_rotate_count_against_the_tenant_kms_limit(seeded_db, monkeypatch):
    f = _admin(seeded_db)
    tid = await _tenant(f)
    limiter = FixedWindowRateLimiter(clock=lambda: 1_800_000_000.0)
    app.dependency_overrides[get_credential_kms_rate_limiter] = lambda: limiter
    monkeypatch.setattr(settings, "credential_kms_rate_limit_per_minute", 2)
    async with f() as s:
        partner = PartnerCredential(
            tenant_id=tid,
            partner_name="mgr",
            client_id="mgr-client",
            client_secret_hash=hash_secret("x"),
            scopes=["provider-credentials:manage"],
        )
        s.add(partner)
        await s.commit()
    tok, _ = issue_access_token(tid, partner.id, "mgr-client", ["provider-credentials:manage"])
    mgr = {"Authorization": f"Bearer {tok}"}
    async with _client() as c:
        r = await c.post(f"{BASE}/openai", headers=TENANT_KEY, json={"admin_key": ADMIN_KEY})
        assert r.status_code == 201 and r.headers["X-RateLimit-Remaining"] == "1"
        r = await c.post(
            "/partner/v1/provider-credentials/openai/rotate",
            headers=mgr,
            json={"admin_key": ADMIN_KEY_2},
        )
        assert r.status_code == 200, r.text
        # Third KMS write this minute, from either surface: 429.
        r = await c.post(
            f"{BASE}/anthropic", headers=TENANT_KEY, json={"admin_key": ADMIN_KEY}
        )
        assert r.status_code == 429
        assert int(r.headers["Retry-After"]) >= 1 and ADMIN_KEY not in r.text
        r = await c.post(
            "/partner/v1/provider-credentials/openai/rotate",
            headers=mgr,
            json={"admin_key": ADMIN_KEY},
        )
        assert r.status_code == 429 and "Retry-After" in r.headers
        # Reads and deletes do not call the KMS and are not limited by it.
        assert (await c.get(BASE, headers=TENANT_KEY)).status_code == 200
        # Another tenant has its own bucket.
        b = await _add_tenant_b(f)
        r = await c.post(
            f"{BASE}/openai",
            headers={"Authorization": f"Bearer {KEY_B}"},
            json={"admin_key": ADMIN_KEY},
        )
        assert r.status_code == 201, r.text
    # Nothing stored or audited for the refused writes.
    assert {(r.tenant_id, r.provider) for r in await _rows(f)} == {
        (tid, "openai"),
        (b, "openai"),
    }
    assert len(await _audit(f, "provider_credential.create")) == 2
    assert len(await _audit(f, "provider_credential.rotate")) == 1


# ── migration 075 ─────────────────────────────────────────────────────


def _load_migration_075():
    import importlib.util
    from pathlib import Path

    pytest.importorskip("alembic")
    path = (
        Path(__file__).resolve().parents[2]
        / "db"
        / "alembic"
        / "versions"
        / "075_provider_credentials_envelope.py"
    )
    spec = importlib.util.spec_from_file_location("migration_075", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_migration_075_upgrade_and_downgrade(seeded_db):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    m = _load_migration_075()
    f = _admin(seeded_db)
    tid = await _tenant(f)

    def run(sync_conn, step):
        ctx = MigrationContext.configure(sync_conn)
        with Operations.context(ctx):
            step()

    async with f() as s:
        await pc.create_credential(s, tid, "openai", ADMIN_KEY)  # KEK-sealed
        await s.commit()
    # A KEK-sealed row would no longer open: the downgrade refuses.
    with pytest.raises(RuntimeError, match="sealed under a KEK"):
        async with seeded_db.begin() as conn:
            await conn.run_sync(run, m.downgrade)
    async with f() as s:
        await s.execute(text("DELETE FROM provider_credentials"))
        await s.commit()
    await _legacy_row(f, tid)
    async with seeded_db.begin() as conn:
        await conn.run_sync(run, m.downgrade)
        cols = (
            await conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'provider_credentials'"
                )
            )
        ).scalars().all()
        assert "wrapped_dek" not in cols and "kek_ref" not in cols
        await conn.run_sync(run, m.upgrade)
    # The keyring row survived both ways and still opens.
    (row,) = await _rows(f)
    assert row.wrapped_dek is None and await pc.open_credential(row) == ADMIN_KEY
    # wrapped_dek and kek_ref go together.
    with pytest.raises(Exception, match="ck_provider_credentials_envelope"):
        async with f() as s:
            await s.execute(
                update(ProviderCredential).values(wrapped_dek="x").where(
                    ProviderCredential.id == row.id
                )
            )
            await s.commit()
