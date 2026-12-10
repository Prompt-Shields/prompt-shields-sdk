"""Postgres row-level security (#83) against a real database
(PS_TEST_DATABASE_URL).

These go around the application's tenant_id predicates on purpose: raw SQL
with no WHERE clause must still only reach the current tenant's rows, and
nothing at all without a tenant context. The tables are created by the test
user, which therefore owns them, so this also checks that FORCE ROW LEVEL
SECURITY binds the owner.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from collector import (
    audit_trail,
    budget_alerts,
    cost_reconciliation,
    learner,
    rls,
    spend_anomalies,
    usage_rollups,
)
from collector.app import app
from collector.config import settings
from collector.partner_auth import hash_secret
from db import audit_chain
from db import rls as rls_sql
from db.api_keys import api_key_lookup_prefix, hash_api_key
from db.models import (
    AdminToken,
    AIAsset,
    AIUsageEvent,
    AssetAttestation,
    AuditEvent,
    Base,
    BudgetNotification,
    CallFeedback,
    CallPayload,
    CostAllocationRule,
    CostReconciliation,
    CredentialCreator,
    DataFlow,
    GatewaySecurityEvent,
    IdpGroupRole,
    InferenceCredential,
    LearnerRecommendation,
    LearnerSnapshot,
    McpToolUsage,
    McpToolUsageDaily,
    Membership,
    OidcLoginState,
    PartnerAuditLog,
    PartnerCredential,
    PayloadDataKey,
    Policy,
    PolicyVersion,
    Principal,
    Project,
    ProviderCost,
    ProviderCredential,
    ProviderKeyFingerprint,
    RetentionAuditLog,
    RiskMapping,
    RiskMappingReview,
    ScimToken,
    SpendAlert,
    Team,
    TelemetryClientStats,
    Tenant,
    TenantApiKey,
    TenantOidcConfig,
    TenantSecret,
    TraceSpan,
    UsageRollupDaily,
    UsageRollupHourly,
    UsageRollupState,
    VirtualKey,
    VirtualKeyCredential,
    VirtualKeyObject,
    WebhookDelivery,
    WebhookSubscription,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

KEY_A = "ps-test-key-12345"  # the seeded_db tenant
KEY_B = "ps-test-key-tenant-b"
PARTNER_KEY_A = "ps-pk-ardoq-tenant-a-key"
PARTNER_KEY_B = "ps-pk-ardoq-tenant-b-key"
TOKEN = "op-secret-token"


def test_every_tenant_table_has_a_policy():
    expected = {Tenant.__tablename__} | {
        t.name for t in Base.metadata.tables.values() if "tenant_id" in t.c
    }
    assert set(rls_sql.TENANT_TABLES) == expected


def _audit_seed(tenant_id) -> AuditEvent:
    """A valid first row of the tenant's audit chain."""
    row = AuditEvent(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        seq=1,
        created_at=datetime.now(UTC),
        action="seed",
        outcome="success",
        actor_type="system",
        actor_id="test",
        details={},
        prev_hash=audit_chain.GENESIS_HASH,
    )
    row.row_hash = audit_chain.compute_row_hash(
        row.prev_hash, audit_trail.chained_fields(row)
    )
    return row


async def _seed(factory, tenant_id, name: str, partner_key: str) -> None:
    now = datetime.now(UTC)
    async with factory() as s:
        a = AIAsset(
            tenant_id=tenant_id, vendor=f"vendor-{name}", model="m", discovery_source=["sdk"]
        )
        p = PartnerCredential(
            tenant_id=tenant_id,
            partner_name="ardoq",
            client_id=f"client-{name}",
            client_secret_hash=hash_secret("secret"),
            api_key_hash=hash_secret(partner_key),
            scopes=["registry:read"],
            is_active="true",
        )
        s.add_all([a, p])
        await s.flush()
        s.add_all(
            [
                AIUsageEvent(
                    tenant_id=tenant_id,
                    asset_id=a.id,
                    source="sdk",
                    timestamp=now - timedelta(days=400),
                ),
                AIUsageEvent(tenant_id=tenant_id, asset_id=a.id, source="sdk"),
                DataFlow(
                    tenant_id=tenant_id,
                    asset_id=a.id,
                    source_system="crm",
                    destination_system="openai",
                    direction="outbound",
                ),
                RiskMapping(
                    tenant_id=tenant_id, asset_id=a.id, risk_category="pii", risk_level="high"
                ),
                RiskMappingReview(
                    tenant_id=tenant_id,
                    risk_mapping_id=uuid.uuid4(),
                    asset_id=a.id,
                    status="confirmed",
                    reviewed_by=f"dpo@{name}.example",
                    actor_type="tenant_key",
                ),
                PartnerAuditLog(
                    tenant_id=tenant_id, endpoint="/x", method="GET", status_code=200
                ),
                RetentionAuditLog(tenant_id=tenant_id, action="purge", actor="test"),
                TelemetryClientStats(tenant_id=tenant_id, client_id=f"client-{name}"),
                AssetAttestation(
                    tenant_id=tenant_id,
                    asset_id=a.id,
                    field="owner",
                    state="attested",
                    attested_by=f"owner@{name}.example",
                    actor_type="tenant",
                ),
                ProviderCredential(
                    tenant_id=tenant_id,
                    provider="openai",
                    secret_ciphertext="unused",
                    key_hint="****seed",
                ),
                ProviderKeyFingerprint(
                    tenant_id=tenant_id,
                    provider="openai",
                    api_key_id=f"key_{name}",
                    api_key_fingerprint="0123456789abcdef",
                ),
                McpToolUsage(
                    tenant_id=tenant_id,
                    source="sdk",
                    server_name=f"server-{name}",
                    tool_name="search",
                    call_count=1,
                ),
                McpToolUsageDaily(
                    tenant_id=tenant_id,
                    day=date(2026, 11, 1),
                    source="sdk",
                    server_name=f"server-{name}",
                    tool_name="search",
                    call_count=1,
                ),
                CallFeedback(
                    tenant_id=tenant_id,
                    call_id=f"seed-call-{name}",
                    score=1.0,
                    source="sdk",
                ),
                CostReconciliation(
                    tenant_id=tenant_id,
                    month=date(2026, 1, 1),
                    provider="openai",
                    model=f"seed-{name}",
                    basis="tokens",
                    estimated_value=1,
                    provider_value=1,
                    threshold_pct=5.0,
                ),
                SpendAlert(
                    tenant_id=tenant_id,
                    group_by="use_case",
                    group_key=f"seed-{name}",
                    day=date(2026, 1, 1),
                    observed_cost=10,
                    baseline_cost=1.0,
                    baseline_sigma=0.5,
                    z_score=18.0,
                    threshold_sigma=3.0,
                    history_days=28,
                    severity="critical",
                ),
                BudgetNotification(
                    tenant_id=tenant_id,
                    kind="threshold",
                    dedupe_key=f"seed-{name}",
                    period="2026-01",
                    event_id=uuid.uuid4(),
                ),
                ProviderCost(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    provider="openai",
                    day=date(2026, 1, 15),
                    line_item=f"seed-{name}, input",
                    model=f"seed-{name}",
                    cost_type="tokens",
                    amount=1,
                    currency="usd",
                    pulled_at=datetime(2026, 1, 16, tzinfo=UTC),
                ),
                TenantApiKey(
                    tenant_id=tenant_id,
                    name="seed",
                    key_prefix=api_key_lookup_prefix(f"ps-ik-seed-{name}"),
                    key_hash=hash_api_key(f"ps-ik-seed-{name}"),
                    key_hint="ed-" + name,
                ),
                AdminToken(
                    tenant_id=tenant_id,
                    name="seed",
                    scopes=["admin:read"],
                    token_prefix=api_key_lookup_prefix(f"ps-at-seed-{name}"),
                    token_hash=hash_api_key(f"ps-at-seed-{name}"),
                    token_hint="ed-" + name,
                    created_by="operator",
                ),
                _audit_seed(tenant_id),
                TenantSecret(tenant_id=tenant_id, user_id_salt=f"seed-salt-{name}"),
                GatewaySecurityEvent(
                    tenant_id=tenant_id,
                    event_id=f"seed-{name}",
                    name="auth.failure",
                    occurred_at=datetime.now(UTC),
                ),
                CallPayload(tenant_id=tenant_id, call_id=f"seed-{name}", mode="metadata"),
                PayloadDataKey(
                    tenant_id=tenant_id,
                    wrapped_dek="unused",
                    kek_ref="local:k1",
                    retired_at=datetime(2026, 1, 1, tzinfo=UTC),
                ),
                UsageRollupHourly(
                    tenant_id=tenant_id,
                    bucket_start=datetime(2026, 1, 1, 12, tzinfo=UTC),
                    requests=1,
                ),
                UsageRollupDaily(
                    tenant_id=tenant_id,
                    bucket_start=datetime(2026, 1, 1, tzinfo=UTC),
                    requests=1,
                ),
                UsageRollupState(tenant_id=tenant_id, watermark=None),
                InferenceCredential(
                    tenant_id=tenant_id,
                    provider="openai",
                    label=f"seed-{name}",
                    sealed_key="v1.unused",
                    wrapped_dek="unused",
                    kek_ref="local:k1",
                    key_hint="****seed",
                    key_fingerprint="0" * 16,
                ),
                TraceSpan(
                    tenant_id=tenant_id,
                    trace_id="1" * 31 + name,
                    span_id="1" * 15 + name,
                    name="seed",
                    status="ok",
                    start_time=datetime(2026, 1, 1, tzinfo=UTC),
                ),
            ]
        )
        sub = WebhookSubscription(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            partner_id=p.id,
            url="https://hooks.example/seed",
            event_types=["asset.created"],
            secret_ciphertext="unused",
            is_active=False,
        )
        s.add(sub)
        await s.flush()
        snap = LearnerSnapshot(
            tenant_id=tenant_id,
            learner_version=f"lv1-seed{name:0>12}",
            mode="recommend",
            algorithm="linear-thompson.v1",
            data_fingerprint="0" * 64,
            training_rows=0,
            scored_rows=0,
            snapshot={},
        )
        s.add(snap)
        await s.flush()
        s.add_all(
            [
                WebhookDelivery(
                    tenant_id=tenant_id,
                    subscription_id=sub.id,
                    event_id=uuid.uuid4(),
                    event_type="asset.created",
                    payload={},
                    status="succeeded",
                ),
                LearnerRecommendation(
                    tenant_id=tenant_id,
                    snapshot_id=snap.id,
                    learner_version=snap.learner_version,
                    sensitivity_level="internal",
                    current_model="openai:gpt-4o",
                    recommended_model="mistral:mistral-small",
                    candidates=["mistral:mistral-small"],
                    projection={},
                ),
            ]
        )
        principal = Principal(
            tenant_id=tenant_id, kind="user", external_id=f"sub-{name}", email=f"u@{name}.example"
        )
        team = Team(tenant_id=tenant_id, name=f"team-{name}")
        s.add_all([principal, team])
        await s.flush()
        project = Project(tenant_id=tenant_id, team_id=team.id, name=f"project-{name}")
        s.add(project)
        await s.flush()
        s.add(
            Membership(
                tenant_id=tenant_id,
                principal_id=principal.id,
                team_id=team.id,
                project_id=project.id,
                role="viewer",
                created_by="operator",
            )
        )
        now = datetime.now(UTC)
        s.add_all(
            [
                TenantOidcConfig(
                    tenant_id=tenant_id,
                    issuer=f"https://idp.{name}.example",
                    client_id="ps",
                    redirect_uri="https://c.example/api/v1/sso/callback",
                    algorithms=["RS256"],
                    created_by="operator",
                ),
                OidcLoginState(
                    tenant_id=tenant_id,
                    state_hash=f"state-{name}",
                    browser_hash="b",
                    nonce="n",
                    code_verifier="v",
                    expires_at=now,
                ),
                ScimToken(
                    tenant_id=tenant_id,
                    name="idp",
                    scopes=["scim:users"],
                    token_prefix=f"scim-{name}",
                    token_hash="x",
                    token_hint="abcd",
                    created_by="operator",
                ),
                IdpGroupRole(tenant_id=tenant_id, team_id=team.id, created_by="operator"),
                CredentialCreator(
                    tenant_id=tenant_id,
                    credential_type="tenant_api_key",
                    credential_id=uuid.uuid4(),
                    created_by="operator",
                ),
            ]
        )
        # Virtual keys (#343): one key with the tenant's seeded credential.
        vkey = VirtualKey(
            tenant_id=tenant_id,
            name=f"vk-{name}",
            key_hash=f"{name:0>64}",
            key_hint="seed",
            team_id=team.id,
            project_id=project.id,
            principal_id=principal.id,
        )
        s.add(vkey)
        await s.flush()
        seed_cred = (
            await s.execute(
                select(InferenceCredential.id).where(InferenceCredential.tenant_id == tenant_id)
            )
        ).scalar_one()
        s.add(
            VirtualKeyCredential(
                tenant_id=tenant_id, virtual_key_id=vkey.id, credential_id=seed_cred
            )
        )
        s.add(
            VirtualKeyObject(
                tenant_id=tenant_id,
                virtual_key_id=vkey.id,
                object_id=f"file-{name}",
                object_type="file",
            )
        )
        policy = Policy(
            tenant_id=tenant_id,
            name=f"policy-{name}",
            scope="team",
            team_id=team.id,
            active_version=1,
            created_by="operator",
        )
        # Shared-cost allocation rules (#347): one rule moving the
        # unallocated spend to the tenant's team.
        s.add(
            CostAllocationRule(
                tenant_id=tenant_id,
                name=f"rule-{name}",
                source={"type": "unallocated"},
                method="fixed",
                target_type="team",
                targets=[{"id": str(team.id), "percent": "100"}],
                created_by="operator",
            )
        )
        s.add(policy)
        await s.flush()
        s.add(
            PolicyVersion(
                tenant_id=tenant_id,
                policy_id=policy.id,
                version=1,
                document={"schema": "ps-policy.v1", "sections": {}},
                sha256="0" * 64,
                created_by="operator",
            )
        )
        await s.commit()


@pytest.fixture
async def rls_db(seeded_db):
    """Two tenants with a row in every tenant table, RLS enforced."""
    admin = async_sessionmaker(
        seeded_db,
        class_=AsyncSession,
        expire_on_commit=False,
        info=rls.bypass_info("test-seed"),
    )
    async with admin() as s:
        a = (await s.execute(select(Tenant.id))).scalar_one()
        b = Tenant(
            name="Other Corp",
            settings={},
            api_key_prefix=api_key_lookup_prefix(KEY_B),
            api_key_hash=hash_api_key(KEY_B),
        )
        s.add(b)
        await s.commit()
        b = b.id
    await _seed(admin, a, "a", PARTNER_KEY_A)
    await _seed(admin, b, "b", PARTNER_KEY_B)
    async with seeded_db.begin() as conn:
        await rls.enable(conn)
    plain = async_sessionmaker(seeded_db, class_=AsyncSession, expire_on_commit=False)
    yield {"engine": seeded_db, "plain": plain, "admin": admin, "a": a, "b": b}


async def _tenant_ids(session, table: str) -> list:
    col = rls_sql.TENANT_TABLES[table]
    return list((await session.execute(text(f"SELECT {col} FROM {table}"))).scalars())


async def test_status_reports_enforced(rls_db):
    async with rls_db["engine"].connect() as conn:
        st = await rls.status(conn)
    assert st.tables_enforced
    assert not st.missing_tables
    assert {t.table for t in st.tables} == set(rls_sql.TENANT_TABLES)


async def test_query_without_tenant_context_returns_nothing(rls_db):
    async with rls_db["plain"]() as s:
        for table in rls_sql.TENANT_TABLES:
            assert await _tenant_ids(s, table) == [], table


async def test_unfiltered_query_returns_only_own_tenant(rls_db):
    for me in ("a", "b"):
        async with rls_db["plain"]() as s:
            await rls.set_tenant(s, rls_db[me])
            for table in rls_sql.TENANT_TABLES:
                ids = await _tenant_ids(s, table)
                assert ids, table
                assert set(ids) == {rls_db[me]}, table


async def test_cross_tenant_writes_fail_at_the_database(rls_db):
    a, b = rls_db["a"], rls_db["b"]
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        s.add(AIAsset(tenant_id=b, vendor="evil", discovery_source=["sdk"]))
        with pytest.raises(DBAPIError, match="row-level security"):
            await s.flush()

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        # Moving an own row to another tenant is refused (WITH CHECK).
        with pytest.raises(DBAPIError, match="row-level security"):
            await s.execute(text("UPDATE ai_assets SET tenant_id = :b"), {"b": b})

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        hit = await s.execute(
            text("UPDATE ai_assets SET vendor = 'x' WHERE tenant_id = :b"), {"b": b}
        )
        assert hit.rowcount == 0
        hit = await s.execute(
            text("DELETE FROM ai_usage_events WHERE tenant_id = :b"), {"b": b}
        )
        assert hit.rowcount == 0
        await s.commit()

    async with rls_db["admin"]() as s:
        vendors = (
            await s.execute(select(AIAsset.vendor).where(AIAsset.tenant_id == b))
        ).scalars().all()
        events = (
            await s.execute(select(AIUsageEvent.id).where(AIUsageEvent.tenant_id == b))
        ).scalars().all()
    assert vendors == ["vendor-b"]
    assert len(events) == 2


async def test_context_survives_commit_and_never_leaks_through_the_pool(rls_db):
    url = rls_db["engine"].url.render_as_string(hide_password=False)
    engine = create_async_engine(url, pool_size=1, max_overflow=0)
    try:
        factory = async_sessionmaker(engine, class_=AsyncSession)
        async with factory() as s:
            await rls.set_tenant(s, rls_db["a"])
            assert set(await _tenant_ids(s, "ai_assets")) == {rls_db["a"]}
            await s.commit()  # ends the transaction that held the setting
            assert set(await _tenant_ids(s, "ai_assets")) == {rls_db["a"]}
            await s.rollback()
            assert set(await _tenant_ids(s, "ai_assets")) == {rls_db["a"]}
        # Same pooled connection, no context.
        async with factory() as s:
            assert await _tenant_ids(s, "ai_assets") == []
            setting = (
                await s.execute(
                    text(f"SELECT current_setting('{rls_sql.TENANT_SETTING}', true)")
                )
            ).scalar()
            assert not setting
    finally:
        await engine.dispose()


async def test_auth_lookup_bypass_ends_with_the_block(rls_db):
    async with rls_db["plain"]() as s:
        async with rls.auth_lookup(s):
            seen = set(await _tenant_ids(s, "tenants"))
            creds = (await s.execute(select(PartnerCredential))).scalars().all()
        assert seen == {rls_db["a"], rls_db["b"]}
        # Rows loaded under the bypass are not left in the identity map.
        assert all(c not in s for c in creds)
        assert await _tenant_ids(s, "tenants") == []

        await rls.set_tenant(s, rls_db["a"])
        async with rls.auth_lookup(s):
            pass
        # The previous context is restored.
        assert set(await _tenant_ids(s, "tenants")) == {rls_db["a"]}


async def test_bypass_requires_a_reason(rls_db):
    async with rls_db["plain"]() as s:
        with pytest.raises(ValueError):
            await rls.bypass(s, "")


async def test_tenant_and_partner_routes_work_under_rls(rls_db):
    a, b = rls_db["a"], rls_db["b"]
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        resp = await c.post(
            "/ingest/events",
            headers={"Authorization": f"Bearer {KEY_A}"},
            json={"events": [{"vendor": "anthropic", "model": "claude"}]},
        )
        assert resp.status_code == 200, resp.text

        for key, expected in ((KEY_A, {"vendor-a", "anthropic"}), (KEY_B, {"vendor-b"})):
            resp = await c.get(
                "/api/v1/registry/assets", headers={"Authorization": f"Bearer {key}"}
            )
            assert resp.status_code == 200, resp.text
            assert {x["vendor"] for x in resp.json()["data"]} == expected

        resp = await c.get(
            "/partner/v1/assets", headers={"Authorization": f"Bearer {PARTNER_KEY_B}"}
        )
        assert resp.status_code == 200, resp.text
        assert {x["vendor"] for x in resp.json()["data"]} == {"vendor-b"}

        resp = await c.post(
            "/oauth/token",
            data={
                "grant_type": "client_credentials",
                "client_id": "client-a",
                "client_secret": "secret",
            },
        )
        assert resp.status_code == 200, resp.text
        jwt = resp.json()["access_token"]
        resp = await c.get("/partner/v1/assets", headers={"Authorization": f"Bearer {jwt}"})
        assert resp.status_code == 200, resp.text
        assert {x["vendor"] for x in resp.json()["data"]} == {"vendor-a", "anthropic"}

        resp = await c.get(
            "/api/v1/registry/assets", headers={"Authorization": "Bearer wrong-key"}
        )
        assert resp.status_code == 401

    async with rls_db["admin"]() as s:
        audit_tenants = (await s.execute(select(PartnerAuditLog.tenant_id))).scalars().all()
        stats = (
            await s.execute(
                select(TelemetryClientStats.received_events).where(
                    TelemetryClientStats.tenant_id == a,
                    TelemetryClientStats.client_id == "unidentified",
                )
            )
        ).scalar_one()
    assert audit_tenants.count(a) > 1 and audit_tenants.count(b) > 1
    assert stats == 1


async def test_extended_usage_fields_ingest_under_rls(rls_db):
    a = rls_db["a"]
    event = {
        "vendor": "deepgram",
        "model": "nova-3",
        "source": "gateway",
        "modality": "audio",
        "usage_units": 30,
        "usage_unit_type": "seconds",
        "requested_model": "nova-3",
        "served_model": "nova-3-general",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(
            "/ingest/events", headers={"Authorization": f"Bearer {KEY_A}"},
            json={"events": [event]},
        )
        assert resp.status_code == 200, resp.text
        resp = await c.get(
            "/api/v1/registry/assets", headers={"Authorization": f"Bearer {KEY_A}"}
        )
        assert {x["vendor"]: x["modality"] for x in resp.json()["data"]}["deepgram"] == "audio"
        resp = await c.get(
            "/api/v1/registry/assets", headers={"Authorization": f"Bearer {KEY_B}"}
        )
        assert "deepgram" not in {x["vendor"] for x in resp.json()["data"]}

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        ev = (
            await s.execute(select(AIUsageEvent).where(AIUsageEvent.served_model.is_not(None)))
        ).scalar_one()
    assert (ev.modality, ev.usage_unit_type, ev.served_model) == (
        "audio", "seconds", "nova-3-general"
    )


async def test_kong_ingest_under_rls(rls_db):
    a, b = rls_db["a"], rls_db["b"]
    entry = {
        "route": {"name": "hr-chat"},
        "ai": {
            "proxy": {
                "meta": {"provider_name": "kong-test-vendor", "request_model": "m1"},
                "usage": {"prompt_tokens": 3, "completion_tokens": 4},
            }
        },
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(
            "/ingest/kong", headers={"Authorization": f"Bearer {KEY_A}"},
            json=[entry, entry],
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["ingested"] == 2
        mine = await c.get(
            "/api/v1/registry/assets", headers={"Authorization": f"Bearer {KEY_A}"}
        )
        theirs = await c.get(
            "/api/v1/registry/assets", headers={"Authorization": f"Bearer {KEY_B}"}
        )
    assert "kong-test-vendor" in {x["vendor"] for x in mine.json()["data"]}
    assert "kong-test-vendor" not in {x["vendor"] for x in theirs.json()["data"]}

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, b)
        assert (
            await s.execute(select(AIUsageEvent).where(AIUsageEvent.source == "kong"))
        ).scalars().all() == []
        assert (
            await s.execute(
                select(TelemetryClientStats).where(TelemetryClientStats.client_id == "kong")
            )
        ).scalars().all() == []
        await s.rollback()
        await rls.set_tenant(s, a)
        events = (
            await s.execute(select(AIUsageEvent).where(AIUsageEvent.source == "kong"))
        ).scalars().all()
        stats = (
            await s.execute(
                select(TelemetryClientStats).where(TelemetryClientStats.client_id == "kong")
            )
        ).scalar_one()
    assert [e.tenant_id for e in events] == [a, a]
    assert (stats.tenant_id, stats.received_events, stats.sdk) == (a, 2, "kong")


async def test_mcp_tool_usage_under_rls(rls_db):
    a, b = rls_db["a"], rls_db["b"]
    head_a = {"Authorization": f"Bearer {KEY_A}"}
    head_b = {"Authorization": f"Bearer {KEY_B}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(
            "/ingest/mcp", headers=head_a,
            json={"events": [{"server_name": "jira", "tool_name": "create"}] * 2},
        )
        assert resp.status_code == 200, resp.text
        span = {
            "name": "tools/call search", "kind": 3,
            "attributes": [
                {"key": "mcp.method.name", "value": {"stringValue": "tools/call"}},
                {"key": "gen_ai.tool.name", "value": {"stringValue": "search"}},
            ],
        }
        resp = await c.post(
            "/ingest/otel/v1/traces",
            headers={**head_a, "Content-Type": "application/json"},
            content=json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]}),
        )
        assert resp.status_code == 200, resp.text

        seen = {}
        for me, head in (("a", head_a), ("b", head_b)):
            resp = await c.get("/api/v1/registry/mcp-tools", headers=head)
            assert resp.status_code == 200, resp.text
            seen[me] = {(d["server_name"], d["tool_name"], d["call_count"])
                        for d in resp.json()["data"]}
    assert seen["a"] == {("server-a", "search", 1), ("jira", "create", 2),
                         ("unknown", "search", 1)}
    assert seen["b"] == {("server-b", "search", 1)}

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        s.add(McpToolUsage(tenant_id=b, source="sdk", server_name="evil",
                           tool_name="t"))
        with pytest.raises(DBAPIError, match="row-level security"):
            await s.flush()
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        hit = await s.execute(text("UPDATE mcp_tool_usage SET call_count = 0"))
        assert hit.rowcount == 3  # only tenant a's rows
        await s.rollback()


async def test_call_feedback_under_rls(rls_db):
    a, b = rls_db["a"], rls_db["b"]
    head_a = {"Authorization": f"Bearer {KEY_A}"}
    head_b = {"Authorization": f"Bearer {KEY_B}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post("/ingest/events", headers=head_a, json={"events": [
            {"vendor": "openai", "model": "gpt-4o", "call_id": "call-a1"}]})
        assert resp.status_code == 200, resp.text
        resp = await c.post("/ingest/feedback", headers=head_a,
                            json={"call_id": "call-a1", "score": 0})
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"call_id": "call-a1", "created": True, "matched": True}
        # Tenant b cannot see a's event, and its feedback is its own row.
        resp = await c.post("/ingest/feedback", headers=head_b,
                            json={"call_id": "call-a1", "score": 1})
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"call_id": "call-a1", "created": True, "matched": False}

    async with rls_db["admin"]() as s:
        rows = (await s.execute(
            select(CallFeedback.tenant_id, CallFeedback.score)
            .where(CallFeedback.call_id == "call-a1")
        )).all()
    assert sorted((str(t), sc) for t, sc in rows) == sorted(
        [(str(a), 0.0), (str(b), 1.0)])

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        s.add(CallFeedback(tenant_id=b, call_id="evil", score=1.0, source="sdk"))
        with pytest.raises(DBAPIError, match="row-level security"):
            await s.flush()
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        hit = await s.execute(text("UPDATE call_feedback SET score = 0.5"))
        assert hit.rowcount == 2  # the seed row and call-a1, tenant a only
        await s.rollback()


async def test_budget_and_cache_fields_under_rls(rls_db):
    a, b = rls_db["a"], rls_db["b"]
    event = {
        "vendor": "openai", "model": "gpt-4o-mini", "source": "gateway",
        "budget_state": "exceeded", "budget_id": "mkt-monthly",
        "budget_action": "downgraded", "cache_status": "SEMANTIC HIT",
        "cost": 0, "cost_source": "cache", "cache_saved_cost": 0.002,
        "est_tokens_saved": 75,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post("/ingest/events", headers={"Authorization": f"Bearer {KEY_A}"},
                            json={"events": [event]})
        assert resp.status_code == 200, resp.text
        async with rls_db["plain"]() as s:
            await rls.set_tenant(s, a)
            ev = (await s.execute(
                select(AIUsageEvent).where(AIUsageEvent.budget_id.is_not(None))
            )).scalar_one()
        assert (ev.budget_state, ev.budget_action, ev.cache_status) == (
            "exceeded", "downgraded", "semantic hit")
        assert ev.est_tokens_saved == 75
        url = f"/partner/v1/assets/{ev.asset_id}/usage-summary"
        resp = await c.get(url, headers={"Authorization": f"Bearer {PARTNER_KEY_A}"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["budget_downgraded_requests"] == 1
        assert body["cache_hit_rate"] == 1.0 and body["cache_saved_usd"] == 0.002
        assert body["cache_tokens_saved"] == 75
        # Tenant b neither sees the asset nor its aggregates.
        resp = await c.get(url, headers={"Authorization": f"Bearer {PARTNER_KEY_B}"})
        assert resp.status_code == 404

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, b)
        n = (await s.execute(
            text("SELECT count(*) FROM ai_usage_events WHERE budget_id IS NOT NULL")
        )).scalar_one()
    assert n == 0


async def test_cache_tokens_saved_summary_is_tenant_scoped_under_rls(rls_db):
    """Both tenants report est_tokens_saved on one model; each tenant's
    usage summary sums only its own events, and tenant b's credential gets
    404 for tenant a's asset."""
    a, b = rls_db["a"], rls_db["b"]
    lookup = {"vendor": "openai", "model": "gpt-4o-mini", "source": "gateway",
              "cache_status": "HIT"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        for key, tokens in ((KEY_A, (40, 60)), (KEY_B, (1000,))):
            resp = await c.post(
                "/ingest/events", headers={"Authorization": f"Bearer {key}"},
                json={"events": [{**lookup, "est_tokens_saved": t} for t in tokens]})
            assert resp.status_code == 200, resp.text

        assets = {}
        for tenant in (a, b):
            async with rls_db["plain"]() as s:
                await rls.set_tenant(s, tenant)
                assets[tenant] = (await s.execute(
                    select(AIUsageEvent.asset_id)
                    .where(AIUsageEvent.est_tokens_saved.is_not(None))
                )).scalars().first()
                total = (await s.execute(
                    text("SELECT sum(est_tokens_saved) FROM ai_usage_events")
                )).scalar_one()
            assert total == (100 if tenant == a else 1000)

        for tenant, key, expected in ((a, PARTNER_KEY_A, 100), (b, PARTNER_KEY_B, 1000)):
            url = f"/partner/v1/assets/{assets[tenant]}/usage-summary"
            resp = await c.get(url, headers={"Authorization": f"Bearer {key}"})
            assert resp.status_code == 200, resp.text
            assert resp.json()["cache_tokens_saved"] == expected
        resp = await c.get(f"/partner/v1/assets/{assets[a]}/usage-summary",
                           headers={"Authorization": f"Bearer {PARTNER_KEY_B}"})
        assert resp.status_code == 404


async def test_identity_trace_fields_and_salt_under_rls(rls_db):
    """#334: ingest in tenant context creates each tenant's user_id salt in
    tenant_secrets and stores the salted hash; neither tenant sees the
    other's rows or salt."""
    import hashlib
    import hmac

    a, b = rls_db["a"], rls_db["b"]
    # Drop the seeded salts so ingest takes the insert path under RLS.
    async with rls_db["admin"]() as s:
        await s.execute(text("DELETE FROM tenant_secrets"))
        await s.commit()
    event = {
        "vendor": "openai", "model": "gpt-4o", "source": "gateway",
        "user_id": "sub-123", "user_group": "eng", "trace_id": "t-rls",
        "retry_count": 0, "attempts": [{"attempt": 1, "latency_ms": 9, "status": 200}],
        "stream_truncated": False, "route_sensitivity_level": "internal",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        for key in (KEY_A, KEY_B):
            resp = await c.post("/ingest/events", headers={"Authorization": f"Bearer {key}"},
                                json={"events": [event]})
            assert resp.status_code == 200, resp.text

    salts = {}
    for tenant in (a, b):
        async with rls_db["plain"]() as s:
            await rls.set_tenant(s, tenant)
            rows = (await s.execute(select(Tenant.id))).scalars().all()
            assert rows == [tenant]
            secrets = (await s.execute(
                select(TenantSecret.tenant_id, TenantSecret.user_id_salt)
            )).all()
            assert [r[0] for r in secrets] == [tenant]
            salts[tenant] = secrets[0][1]
            ev = (await s.execute(
                select(AIUsageEvent).where(AIUsageEvent.trace_id == "t-rls")
            )).scalar_one()
        assert ev.tenant_id == tenant
        assert ev.user_id_hash == hmac.new(
            salts[tenant].encode(), b"sub-123", hashlib.sha256).hexdigest()
        assert ev.user_id_raw is None and ev.sensitivity_level == "internal"
    assert salts[a] != salts[b]
    assert all(len(salt) == 64 for salt in salts.values())


async def test_learner_route_fields_under_rls(rls_db):
    a, b = rls_db["a"], rls_db["b"]
    event = {
        "vendor": "mistral", "model": "auto", "served_model": "mistral-small-rls",
        "source": "sdk", "route_learner_mode": "explore", "route_propensity": 0.0125,
        "route_learner_version": "lv1-0123456789abcdef", "route_learner_frozen": False,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post("/ingest/events", headers={"Authorization": f"Bearer {KEY_A}"},
                            json={"events": [event, {**event, "route_learner_mode": "policy",
                                                     "route_propensity": 0.9875}]})
        assert resp.status_code == 200, resp.text
        # Tenant b's learner traffic for the same model stays out of a's numbers.
        resp = await c.post("/ingest/events", headers={"Authorization": f"Bearer {KEY_B}"},
                            json={"events": [event] * 3})
        assert resp.status_code == 200, resp.text
        async with rls_db["plain"]() as s:
            await rls.set_tenant(s, a)
            rows = (await s.execute(
                select(AIUsageEvent).where(AIUsageEvent.route_learner_mode.is_not(None))
            )).scalars().all()
        assert sorted(e.route_learner_mode for e in rows) == ["explore", "policy"]
        assert all(e.route_learner_version == "lv1-0123456789abcdef" for e in rows)
        url = f"/partner/v1/assets/{rows[0].asset_id}/usage-summary"
        resp = await c.get(url, headers={"Authorization": f"Bearer {PARTNER_KEY_A}"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["learner_requests"] == 2
        assert body["learner_routed_share"] == 1.0 and body["learner_explore_share"] == 0.5
        resp = await c.get(url, headers={"Authorization": f"Bearer {PARTNER_KEY_B}"})
        assert resp.status_code == 404

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, b)
        n = (await s.execute(text(
            "SELECT count(*) FROM ai_usage_events WHERE route_learner_mode IS NOT NULL"
        ))).scalar_one()
    assert n == 3


def _learner_snapshot() -> dict:
    snap = {
        "schema": "ps-learner-snapshot.v1",
        "mode": "recommend",
        "algorithm": "linear-thompson.v1",
        "data": {"fingerprint": "1" * 64, "rows": 10, "scored_rows": 10},
        "groups": [],
        "recommendations": [
            {
                "use_case": "support",
                "sensitivity": "internal",
                "current_model": "openai:gpt-4o",
                "recommended_model": "mistral:mistral-small",
                "candidates": ["mistral:mistral-small", "openai:gpt-4o"],
                "projection": {
                    "calls": 10,
                    "current": {"quality": 0.9, "cost_per_call": 0.01},
                    "recommended": {"quality": 0.9, "cost_per_call": 0.002},
                    "quality_delta": 0.0,
                    "savings_per_call": 0.008,
                    "savings_pct": 0.8,
                    "prob_best": 0.95,
                },
            }
        ],
    }
    snap["learner_version"] = learner.expected_version(snap)
    return snap


async def test_learner_snapshots_under_rls(rls_db):
    a, b = rls_db["a"], rls_db["b"]
    snap = _learner_snapshot()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        for key in (KEY_A, KEY_B):
            # The same snapshot is a new row per tenant; nothing is superseded
            # across tenants.
            resp = await c.post(
                "/ingest/learner-snapshots",
                headers={"Authorization": f"Bearer {key}"},
                json=snap,
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["created"] is True
            assert resp.json()["superseded"] == 0

    async with rls_db["admin"]() as s:
        rows = (
            await s.execute(
                select(LearnerRecommendation.tenant_id, LearnerRecommendation.status).where(
                    LearnerRecommendation.learner_version == snap["learner_version"]
                )
            )
        ).all()
    assert sorted(str(t) for t, _ in rows) == sorted([str(a), str(b)])
    assert {st for _, st in rows} == {"pending"}

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        s.add(
            LearnerSnapshot(
                tenant_id=b,
                learner_version="lv1-0000000000000bad",
                mode="recommend",
                algorithm="x",
                data_fingerprint="0" * 64,
                training_rows=0,
                scored_rows=0,
                snapshot={},
            )
        )
        with pytest.raises(DBAPIError, match="row-level security"):
            await s.flush()

async def test_spend_anomaly_job_and_partner_api_under_rls(rls_db, caplog):
    a, b = rls_db["a"], rls_db["b"]
    day = date(2026, 2, 10)
    async with rls_db["admin"]() as s:
        for tenant_id, spike in ((a, 50), (b, 80)):
            asset = AIAsset(tenant_id=tenant_id, vendor="openai", use_case_name="chat",
                            discovery_source=["sdk"])
            s.add(asset)
            await s.flush()
            for i in range(14, -1, -1):
                ts = datetime(2026, 2, 10, 12, tzinfo=UTC) - timedelta(days=i)
                s.add(AIUsageEvent(tenant_id=tenant_id, asset_id=asset.id, source="sdk",
                                   timestamp=ts, cost=spike if i == 0 else 5))
        p = (await s.execute(select(PartnerCredential).where(
            PartnerCredential.tenant_id == a))).scalar_one()
        p.scopes = ["spend-alerts:read", "spend-alerts:acknowledge"]
        await s.commit()

    # The real job: lists tenants through the logged bypass, then each
    # tenant under its own context, with RLS enforced.
    with caplog.at_level(logging.INFO, logger="collector.rls"):
        summary = await spend_anomalies.run_all_tenants(
            rls_db["plain"], day=day, now=datetime(2026, 2, 11, tzinfo=UTC))
    assert "rls bypass granted reason=spend-anomaly-job" in caplog.text
    assert summary["tenants"][str(a)][0]["alerts_created"] == 1
    assert summary["tenants"][str(b)][0]["alerts_created"] == 1

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        rows = (await s.execute(text("SELECT tenant_id, group_key FROM spend_alerts"))).all()
        assert sorted(r.group_key for r in rows) == ["chat", "seed-a"]
        assert {r.tenant_id for r in rows} == {a}
    async with rls_db["admin"]() as s:
        alert_b = (await s.execute(select(SpendAlert.id).where(
            SpendAlert.tenant_id == b, SpendAlert.group_key == "chat"))).scalar_one()
        alert_a = (await s.execute(select(SpendAlert.id).where(
            SpendAlert.tenant_id == a, SpendAlert.group_key == "chat"))).scalar_one()

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        s.add(SpendAlert(tenant_id=b, group_by="use_case", group_key="evil", day=day,
                         observed_cost=1, baseline_cost=0, baseline_sigma=0, z_score=0,
                         threshold_sigma=3, history_days=7, severity="warning"))
        with pytest.raises(DBAPIError, match="row-level security"):
            await s.flush()

    head = {"Authorization": f"Bearer {PARTNER_KEY_A}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        listed = await c.get("/partner/v1/spend-alerts", headers=head)
        assert listed.status_code == 200, listed.text
        assert {x["group_key"] for x in listed.json()["data"]} == {"chat", "seed-a"}
        acked = await c.post(f"/partner/v1/spend-alerts/{alert_a}/acknowledge", headers=head)
        assert acked.status_code == 200, acked.text
        cross = await c.post(f"/partner/v1/spend-alerts/{alert_b}/acknowledge", headers=head)
        assert cross.status_code == 404


async def test_budget_alert_job_under_rls(rls_db, caplog):
    """The budget alert job lists tenants through its logged bypass, then
    reads each tenant's policies and rollups and records its notifications
    under that tenant's context only."""
    a, b = rls_db["a"], rls_db["b"]
    now = datetime.now(UTC)
    doc = {
        "schema": "ps-policy.v1",
        "sections": {
            "budget_alerts": {
                "version": 1,
                "alerts": [{"id": "all", "scope": "global", "window": "day",
                            "limit_usd": 10, "thresholds": [1]}],
            }
        },
    }
    async with rls_db["admin"]() as s:
        for tenant_id, cost in ((a, 12), (b, 5)):
            pol = Policy(tenant_id=tenant_id, name="budget-alerts", scope="tenant",
                         active_version=1, created_by="test")
            s.add(pol)
            await s.flush()
            s.add(PolicyVersion(tenant_id=tenant_id, policy_id=pol.id, version=1,
                                document=doc, sha256="x", created_by="test"))
            s.add(UsageRollupDaily(
                tenant_id=tenant_id,
                bucket_start=datetime(now.year, now.month, now.day, tzinfo=UTC),
                requests=1, cost=cost, cost_requests=1))
            p = (await s.execute(select(PartnerCredential).where(
                PartnerCredential.tenant_id == tenant_id))).scalar_one()
            p.scopes = ["spend-alerts:read"]
            sub = (await s.execute(select(WebhookSubscription).where(
                WebhookSubscription.tenant_id == tenant_id))).scalar_one()
            sub.event_types = ["budget.threshold_crossed"]
            sub.is_active = True
        await s.commit()

    with caplog.at_level(logging.INFO, logger="collector.rls"):
        summary = await budget_alerts.run_all_tenants(rls_db["plain"], now=now, digest=False)
    assert "rls bypass granted reason=budget-alert-job" in caplog.text
    assert summary["tenants"][str(a)]["crossings"] == 1
    assert summary["tenants"][str(a)]["webhooks_queued"] == 1
    assert summary["tenants"][str(b)]["crossings"] == 0

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        rows = (await s.execute(text("SELECT tenant_id, kind FROM budget_notifications"))).all()
        assert {r.tenant_id for r in rows} == {a} and len(rows) == 2  # seed + crossing
        s.add(BudgetNotification(tenant_id=b, kind="threshold", dedupe_key="evil",
                                 period="2026-01", event_id=uuid.uuid4()))
        with pytest.raises(DBAPIError, match="row-level security"):
            await s.flush()


async def test_cost_reconciliation_job_and_partner_api_under_rls(rls_db, caplog):
    a, b = rls_db["a"], rls_db["b"]
    async with rls_db["admin"]() as s:
        for tenant_id, extra in ((a, 100_000), (b, 0)):
            sdk = AIAsset(tenant_id=tenant_id, vendor="openai", model="gpt-4o",
                          discovery_source=["sdk"])
            pull = AIAsset(tenant_id=tenant_id, vendor="openai", model="gpt-4o",
                           discovery_source=["platform_signal"])
            s.add_all([sdk, pull])
            await s.flush()
            ts = datetime(2026, 10, 5, tzinfo=UTC)
            s.add_all([
                AIUsageEvent(tenant_id=tenant_id, asset_id=sdk.id, source="sdk", timestamp=ts,
                             tokens_in=1_000_000 + extra, tokens_out=100_000),
                AIUsageEvent(tenant_id=tenant_id, asset_id=pull.id, source="platform_signal",
                             timestamp=ts, tokens_in=1_000_000, tokens_out=100_000),
            ])
        await s.commit()

    with caplog.at_level(logging.INFO, logger="collector.rls"):
        summary = await cost_reconciliation.run_all_tenants(
            rls_db["plain"], month=date(2026, 10, 1), now=datetime(2026, 11, 2, tzinfo=UTC))
    assert "rls bypass granted reason=cost-reconciliation-job" in caplog.text
    assert summary["tenants"][str(a)]["flagged"] == 1
    assert summary["tenants"][str(b)]["flagged"] == 0

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        rows = (await s.execute(text(
            "SELECT tenant_id, flagged FROM cost_reconciliations WHERE month = '2026-10-01'"
        ))).all()
        assert [(r.tenant_id, r.flagged) for r in rows] == [(a, True)]
        s.add(CostReconciliation(tenant_id=b, month=date(2026, 9, 1), provider="openai",
                                 model="evil", basis="tokens", estimated_value=0,
                                 provider_value=0, threshold_pct=5))
        with pytest.raises(DBAPIError, match="row-level security"):
            await s.flush()

    head = {"Authorization": f"Bearer {PARTNER_KEY_A}"}  # registry:read covers usage:read
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        listed = await c.get("/partner/v1/cost-reconciliations?month=2026-10", headers=head)
        assert listed.status_code == 200, listed.text
        assert [x["flagged"] for x in listed.json()["data"]] == [True]
    row_id = uuid.UUID(listed.json()["data"][0]["id"])

    # Tenant B cannot see (so cannot acknowledge) A's row, even by id.
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, b)
        assert await cost_reconciliation._load(s, a, row_id) is None
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        row = await cost_reconciliation._load(s, a, row_id)
        assert await cost_reconciliation.acknowledge(s, row, "partner:test")
        await s.commit()
    # A re-run under RLS updates the row in place and keeps the acknowledgement.
    summary = await cost_reconciliation.run_all_tenants(
        rls_db["plain"], month=date(2026, 10, 1), now=datetime(2026, 11, 3, tzinfo=UTC))
    assert summary["tenants"][str(a)]["newly_flagged"] == 0
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        row = await cost_reconciliation._load(s, a, row_id)
        assert row is not None and row.acknowledged_by == "partner:test"



async def test_invoice_reconciliation_reads_only_own_cost_reports_under_rls(rls_db):
    """Both tenants report $1.00 of gpt-4o and the provider metered the same
    usage; A's cost report bills $10.00, B's $1.00. Under RLS each run sees
    its own cost report only, and a cross-tenant cost row is refused."""
    a, b = rls_db["a"], rls_db["b"]
    async with rls_db["admin"]() as s:
        for tenant_id, billed in ((a, "10.00"), (b, "1.00")):
            sdk = AIAsset(tenant_id=tenant_id, vendor="openai", model="gpt-4o",
                          discovery_source=["sdk"])
            pull = AIAsset(tenant_id=tenant_id, vendor="openai", model="gpt-4o",
                           discovery_source=["platform_signal"])
            s.add_all([sdk, pull])
            await s.flush()
            ts = datetime(2026, 10, 5, tzinfo=UTC)
            s.add_all([
                AIUsageEvent(tenant_id=tenant_id, asset_id=sdk.id, source="sdk", timestamp=ts,
                             tokens_in=200_000, tokens_out=50_000, cost=1),
                AIUsageEvent(tenant_id=tenant_id, asset_id=pull.id, source="platform_signal",
                             timestamp=ts, tokens_in=200_000, tokens_out=50_000),
                ProviderCost(id=uuid.uuid4(), tenant_id=tenant_id, provider="openai",
                             day=date(2026, 10, 5), line_item="gpt-4o-2024-08-06, input",
                             model="gpt-4o-2024-08-06", cost_type="tokens",
                             amount=billed, currency="usd",
                             pulled_at=datetime(2026, 10, 6, tzinfo=UTC)),
            ])
        await s.commit()

    summary = await cost_reconciliation.run_all_tenants(
        rls_db["plain"], month=date(2026, 10, 1), now=datetime(2026, 11, 2, tzinfo=UTC))
    assert summary["tenants"][str(a)]["invoices"]["openai"]["invoiced_usd"] == 10.0
    assert summary["tenants"][str(b)]["invoices"]["openai"]["invoiced_usd"] == 1.0
    assert summary["tenants"][str(a)]["flagged"] == 1
    assert summary["tenants"][str(b)]["flagged"] == 0

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        rows = (await s.execute(text(
            "SELECT tenant_id, invoice_flagged, invoice_variance_pct FROM cost_reconciliations "
            "WHERE month = '2026-10-01'"
        ))).all()
        assert [(r.tenant_id, r.invoice_flagged) for r in rows] == [(a, True)]
        assert rows[0].invoice_variance_pct == pytest.approx(-90.0)
        s.add(ProviderCost(id=uuid.uuid4(), tenant_id=b, provider="openai",
                           day=date(2026, 10, 6), line_item="evil", cost_type="other",
                           amount=1, currency="usd", pulled_at=datetime(2026, 10, 7, tzinfo=UTC)))
        with pytest.raises(DBAPIError, match="row-level security"):
            await s.flush()

async def test_usage_rollup_job_and_series_under_rls(rls_db, caplog):
    a, b = rls_db["a"], rls_db["b"]
    with caplog.at_level(logging.INFO, logger="collector.rls"):
        results = await usage_rollups.refresh_all_tenants(rls_db["plain"])
    assert "rls bypass granted reason=usage-rollup-job" in caplog.text
    assert {r["tenant_id"] for r in results} == {str(a), str(b)}
    assert all("error" not in r and not r["skipped"] for r in results)

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        rows = (
            await s.execute(text("SELECT tenant_id, requests FROM usage_rollup_hourly"))
        ).all()
        assert {r.tenant_id for r in rows} == {a}
        # The seeded rollup row plus the hour of the seeded recent event
        # (the 400-day-old one is past raw retention and never rolled up).
        assert sorted(r.requests for r in rows) == [1, 1]
        s.add(UsageRollupHourly(tenant_id=b, bucket_start=datetime.now(UTC), requests=9))
        with pytest.raises(DBAPIError, match="row-level security"):
            await s.flush()

    head = {"Authorization": f"Bearer {PARTNER_KEY_A}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get(
            "/partner/v1/usage/series", params={"granularity": "hour"}, headers=head
        )
    assert r.status_code == 200, r.text
    assert [p["requests"] for p in r.json()["data"]] == [1]
    assert r.json()["meta"]["rolled_up_at"] is not None


async def test_operator_routes_bypass_with_an_audit_log(rls_db, monkeypatch, caplog):
    monkeypatch.setattr(settings, "admin_token", TOKEN)
    a, b = rls_db["a"], rls_db["b"]
    op = {"Authorization": f"Bearer {TOKEN}"}
    caplog.set_level(logging.INFO, logger="collector.rls")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post("/api/v1/operator/retention/purge", headers=op, json={})
        assert resp.status_code == 200, resp.text
        deleted = {r["tenant_id"]: r["events_deleted"] for r in resp.json()["data"]}
        assert deleted == {str(a): 1, str(b): 1}

        resp = await c.delete(
            f"/api/v1/operator/tenants/{b}", params={"confirm": str(b)}, headers=op
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["rows_deleted"]["tenants"] == 1
        assert resp.json()["rows_deleted"]["asset_attestations"] == 1
        assert resp.json()["rows_deleted"]["risk_mapping_reviews"] == 1
        assert resp.json()["rows_deleted"]["webhook_deliveries"] == 1
        assert resp.json()["rows_deleted"]["webhook_subscriptions"] == 1
        assert resp.json()["rows_deleted"]["mcp_tool_usage"] == 1
        assert resp.json()["rows_deleted"]["call_feedback"] == 1
        assert resp.json()["rows_deleted"]["learner_recommendations"] == 1
        assert resp.json()["rows_deleted"]["learner_snapshots"] == 1
        assert resp.json()["rows_deleted"]["spend_alerts"] == 1

    assert any(
        "rls bypass granted reason=operator:POST /api/v1/operator/retention/purge"
        in r.getMessage()
        for r in caplog.records
    )
    async with rls_db["admin"]() as s:
        tenants = set((await s.execute(select(Tenant.id))).scalars())
        attested = set((await s.execute(select(AssetAttestation.tenant_id))).scalars())
    assert tenants == {a}
    assert attested == {a}


async def test_attestation_delete_stays_blocked_under_a_bypass(rls_db):
    """An RLS bypass is not an erasure: the append-only trigger still
    refuses a DELETE that doesn't name the tenant being erased."""
    async with rls_db["admin"]() as s:
        with pytest.raises(DBAPIError, match="append-only"):
            await s.execute(text("DELETE FROM asset_attestations"))


async def test_risk_review_delete_stays_blocked_under_a_bypass(rls_db):
    async with rls_db["admin"]() as s:
        with pytest.raises(DBAPIError, match="append-only"):
            await s.execute(text("DELETE FROM risk_mapping_reviews"))


async def test_risk_reviews_admin_and_partner_routes_under_rls(rls_db):
    """Reviews written through the admin and Partner API land in the
    caller's tenant only, and the other tenant cannot read or write them."""
    a, b = rls_db["a"], rls_db["b"]
    async with rls_db["admin"]() as s:
        p = (
            await s.execute(
                select(PartnerCredential).where(PartnerCredential.tenant_id == a)
            )
        ).scalar_one()
        p.scopes = ["risks:read", "risks:review"]
        risk_a = (
            await s.execute(select(RiskMapping).where(RiskMapping.tenant_id == a))
        ).scalar_one()
        risk_a_id, asset_a = risk_a.id, risk_a.asset_id
        await s.commit()
    body = {"status": "rejected", "reviewed_by": "dpo@a.example", "comment": "n/a"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        ha = {"Authorization": f"Bearer {KEY_A}"}
        hb = {"Authorization": f"Bearer {KEY_B}"}
        pa = {"Authorization": f"Bearer {PARTNER_KEY_A}"}
        pb = {"Authorization": f"Bearer {PARTNER_KEY_B}"}
        path = f"/api/v1/admin/risk-mappings/{risk_a_id}"
        resp = await c.post(f"{path}/review", headers=ha, json=body)
        assert resp.status_code == 200, resp.text
        resp = await c.post(
            f"/partner/v1/assets/{asset_a}/risks/{risk_a_id}/review",
            headers=pa,
            json={**body, "status": "confirmed"},
        )
        assert resp.status_code == 201, resp.text
        resp = await c.get(f"{path}/reviews", headers=ha)
        assert resp.status_code == 200, resp.text
        assert [r["status"] for r in resp.json()["data"]] == ["confirmed", "rejected"]
        # Tenant B: not found, through either API.
        assert (await c.get(f"{path}/reviews", headers=hb)).status_code == 404
        assert (await c.post(f"{path}/review", headers=hb, json=body)).status_code == 404
        resp = await c.get(
            f"/partner/v1/assets/{asset_a}/risks/{risk_a_id}/reviews", headers=pb
        )
        assert resp.status_code == 404
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, b)
        assert set(await _tenant_ids(s, "risk_mapping_reviews")) == {b}
    async with rls_db["admin"]() as s:
        mine = (
            await s.execute(
                select(RiskMappingReview.tenant_id).where(
                    RiskMappingReview.risk_mapping_id == risk_a_id
                )
            )
        ).scalars().all()
    assert mine == [a, a]


async def test_disable_turns_enforcement_off(rls_db):
    async with rls_db["engine"].begin() as conn:
        await rls.disable(conn)
    async with rls_db["engine"].connect() as conn:
        assert not (await rls.status(conn)).tables_enforced
    async with rls_db["plain"]() as s:
        assert set(await _tenant_ids(s, "ai_assets")) == {rls_db["a"], rls_db["b"]}


async def test_rls_required_refuses_an_unenforced_database(rls_db):
    async with rls_db["engine"].connect() as conn:
        await rls.check_required(conn)  # enforced: no error
    async with rls_db["engine"].begin() as conn:
        await rls.disable(conn)
    async with rls_db["engine"].connect() as conn:
        with pytest.raises(RuntimeError, match="PS_RLS_REQUIRED"):
            await rls.check_required(conn)


async def test_cloud_inventory_and_partner_admin_routes_work_under_rls(rls_db, monkeypatch):
    """The cloud inventory operator pull is scoped to its target tenant (no
    bypass); the partner credential PATCH (scopes, rate-limit tier) and the
    per-route scope check, whose 403 writes an audit row, run as the tenant."""
    a, b = rls_db["a"], rls_db["b"]
    monkeypatch.setenv("PS_ADMIN_TOKEN", TOKEN)
    monkeypatch.delenv("PS_CLOUD_INVENTORY", raising=False)
    async with rls_db["admin"]() as s:
        asset_b = (
            await s.execute(select(AIAsset.id).where(AIAsset.tenant_id == b))
        ).scalar_one()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(
            "/api/v1/admin/cloud-inventory/pull",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={"tenant_id": str(b)},
        )
        assert resp.status_code == 200, resp.text
        clouds = resp.json()["clouds"]
        assert clouds and all(v == {"status": "not_configured"} for v in clouds.values())

        monkeypatch.delenv("PS_LEANIX", raising=False)
        resp = await c.post(
            "/api/v1/admin/connectors/leanix/sync",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={"tenant_id": str(b)},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "not_configured"
        resp = await c.get(
            "/api/v1/admin/connectors/leanix/status",
            headers={"Authorization": f"Bearer {TOKEN}"},
            params={"tenant_id": str(b)},
        )
        assert resp.status_code == 200, resp.text

        key_b = {"Authorization": f"Bearer {KEY_B}"}
        creds = (await c.get("/api/v1/admin/partner-credentials", headers=key_b)).json()
        assert [x["client_id"] for x in creds["data"]] == ["client-b"]
        url = f"/api/v1/admin/partner-credentials/{creds['data'][0]['id']}"
        resp = await c.patch(
            url, headers=key_b, json={"scopes": ["assets:read"], "rate_limit_tier": "basic"}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["rate_limit_tier"] == "basic"

        resp = await c.patch(
            url, headers={"Authorization": f"Bearer {KEY_A}"}, json={"scopes": ["risks:read"]}
        )
        assert resp.status_code == 404

        partner_b = {"Authorization": f"Bearer {PARTNER_KEY_B}"}
        resp = await c.get(f"/partner/v1/assets/{asset_b}/risks", headers=partner_b)
        assert resp.status_code == 403

        attest = f"/api/v1/registry/assets/{asset_b}/attestations"
        body = {"field": "asset", "state": "attested", "attested_by": "x@b.example"}
        resp = await c.post(attest, headers=key_b, json=body)
        assert resp.status_code == 201, resp.text
        resp = await c.get(attest, headers=key_b)
        assert resp.status_code == 200, resp.text
        resp = await c.post(
            attest, headers={"Authorization": f"Bearer {KEY_A}"}, json=body
        )
        assert resp.status_code == 404

    async with rls_db["admin"]() as s:
        denied = (
            await s.execute(
                select(PartnerAuditLog.tenant_id).where(PartnerAuditLog.status_code == 403)
            )
        ).scalars().all()
    assert denied == [b] and a not in denied


async def test_vertex_inventory_pull_runs_as_the_target_tenant_under_rls(rls_db):
    """A Vertex AI pull scoped to tenant B (as the route and CLI do) writes
    and later updates B's asset; tenant A cannot see it."""
    from collector import cloud_inventory as ci
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    a, b = rls_db["a"], rls_db["b"]
    endpoint = "projects/42/locations/europe-west4/endpoints/7"

    def vertex(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "tok"})
        assert request.url.host == "europe-west4-aiplatform.googleapis.com"
        if request.url.path.endswith("/endpoints"):
            dm = {"id": "1", "displayName": "gemini-tuned-claims"}
            return httpx.Response(
                200, json={"endpoints": [{"name": endpoint, "deployedModels": [dm]}]}
            )
        return httpx.Response(200, json={})

    pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )
    gcp = ci.GcpInventoryCredentials(
        service_account={
            "client_email": "inv@acme-ml.iam.gserviceaccount.com",
            "private_key": pem,
        },
        project_ids=["acme-ml-prod"],
        regions=["europe-west4"],
    )
    settings = ci.CloudInventorySettings(
        cloud_inventory={str(b): ci.TenantCloudCredentials(gcp=gcp)}
    )

    async def _no_sleep(_s: float) -> None:
        return None

    for _ in range(2):
        async with rls_db["plain"]() as s:
            await rls.set_tenant(s, b)
            result = await ci.pull_cloud_inventory(
                s,
                b,
                clouds=["gcp"],
                settings=settings,
                transport=httpx.MockTransport(vertex),
                sleep=_no_sleep,
            )
        assert result["clouds"]["gcp"]["status"] == "ok", result

    calling = f"gcp:{endpoint}/deployedModels/1"
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, b)
        rows = (
            await s.execute(
                select(AIAsset.vendor, AIAsset.region).where(
                    AIAsset.calling_service == calling
                )
            )
        ).all()
        assert rows == [("google", "europe-west4")]
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        hidden = await s.execute(
            select(AIAsset.id).where(AIAsset.calling_service == calling)
        )
        assert hidden.first() is None


async def test_cloud_inventory_import_route_runs_as_the_target_tenant_under_rls(
    rls_db, monkeypatch
):
    """The offline import (#94) is scoped to its target tenant (no bypass):
    tenant B's import writes B's assets, which tenant A cannot see."""
    from tests.test_cloud_inventory_import import EXPECTED, fixture_export

    a, b = rls_db["a"], rls_db["b"]
    monkeypatch.setenv("PS_ADMIN_TOKEN", TOKEN)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(
            "/api/v1/admin/cloud-inventory/import",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={"tenant_id": str(b), "export": fixture_export()},
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["assets_created"] == len(EXPECTED)
    services = [f"aws:{arn}" for arn in EXPECTED]
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, b)
        rows = (
            await s.execute(
                select(AIAsset.tenant_id).where(AIAsset.calling_service.in_(services))
            )
        ).scalars().all()
        assert rows == [b] * len(EXPECTED)
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        hidden = await s.execute(
            select(AIAsset.id).where(AIAsset.calling_service.in_(services))
        )
        assert hidden.first() is None


@pytest.mark.parametrize("cloud", ["azure", "gcp"])
async def test_azure_and_gcp_inventory_imports_run_as_the_target_tenant_under_rls(
    rls_db, monkeypatch, cloud
):
    """The Azure and Vertex AI offline imports (#94) are scoped to their
    target tenant too: B's import writes B's assets, hidden from A."""
    if cloud == "azure":
        from tests.test_cloud_inventory_import_azure import EXPECTED, fixture_export
    else:
        from tests.test_cloud_inventory_import_gcp import EXPECTED, fixture_export

    a, b = rls_db["a"], rls_db["b"]
    monkeypatch.setenv("PS_ADMIN_TOKEN", TOKEN)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(
            "/api/v1/admin/cloud-inventory/import",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={"tenant_id": str(b), "export": fixture_export()},
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["assets_created"] == len(EXPECTED)
    services = [f"{cloud}:{rid}" for rid in EXPECTED]
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, b)
        rows = (
            await s.execute(
                select(AIAsset.tenant_id).where(AIAsset.calling_service.in_(services))
            )
        ).scalars().all()
        assert rows == [b] * len(EXPECTED)
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        hidden = await s.execute(
            select(AIAsset.id).where(AIAsset.calling_service.in_(services))
        )
        assert hidden.first() is None


async def test_inventoried_region_reaches_registry_partner_api_and_ai_bom(rls_db):
    """Region is captured for sovereignty reporting (#94): an Azure, AWS
    and GCP pull for tenant B (under RLS) shows each asset's region in the
    tenant registry API, the Partner API (list, detail, JSON export) and
    the CycloneDX AI-BOM, and none of it to tenant A."""
    from collector import cloud_inventory as ci
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    b = rls_db["b"]
    sub = "aaaaaaaa-0000-0000-0000-000000000001"
    account = (
        f"/subscriptions/{sub}/resourceGroups/rg/providers/"
        "Microsoft.CognitiveServices/accounts/foundry-se"
    )
    pt = "arn:aws:bedrock:eu-central-1:123456789012:provisioned-model/pt-1"
    endpoint = "projects/42/locations/europe-west4/endpoints/7"

    def cloud(request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host in ("login.microsoftonline.com", "oauth2.googleapis.com"):
            return httpx.Response(200, json={"access_token": "tok"})
        if host == "management.azure.com":
            if path.endswith("/accounts"):
                acct = {"id": account, "kind": "OpenAI", "location": "swedencentral"}
                return httpx.Response(200, json={"value": [acct]})
            dep = {
                "name": "gpt4o",
                "properties": {
                    "model": {"name": "gpt-4o"},
                    "provisioningState": "Succeeded",
                },
            }
            return httpx.Response(200, json={"value": [dep]})
        if host == "bedrock.eu-central-1.amazonaws.com":
            if path == "/provisioned-model-throughputs":
                summary = {
                    "provisionedModelArn": pt,
                    "foundationModelArn": "arn:aws:bedrock:eu-central-1::"
                    "foundation-model/anthropic.claude-3-haiku-20240307-v1:0",
                    "status": "InService",
                }
                return httpx.Response(
                    200, json={"provisionedModelSummaries": [summary]}
                )
            return httpx.Response(200, json={})
        assert host == "europe-west4-aiplatform.googleapis.com"
        if path.endswith("/endpoints"):
            dm = {"id": "1", "displayName": "gemma2-claims"}
            return httpx.Response(
                200, json={"endpoints": [{"name": endpoint, "deployedModels": [dm]}]}
            )
        return httpx.Response(200, json={})

    pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )
    settings = ci.CloudInventorySettings(
        cloud_inventory={
            str(b): ci.TenantCloudCredentials(
                azure=ci.AzureInventoryCredentials(
                    directory_id="contoso.onmicrosoft.com",
                    client_id="app",
                    client_secret="s",
                    subscription_ids=[sub],
                ),
                aws=ci.AwsInventoryCredentials(
                    access_key_id="AKIAEXAMPLEKEY12345",
                    secret_access_key="s",
                    regions=["eu-central-1"],
                ),
                gcp=ci.GcpInventoryCredentials(
                    service_account={
                        "client_email": "inv@acme-ml.iam.gserviceaccount.com",
                        "private_key": pem,
                    },
                    project_ids=["acme-ml-prod"],
                    regions=["europe-west4"],
                ),
            )
        }
    )

    async def _no_sleep(_s: float) -> None:
        return None

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, b)
        result = await ci.pull_cloud_inventory(
            s,
            b,
            settings=settings,
            transport=httpx.MockTransport(cloud),
            sleep=_no_sleep,
        )
    assert {k: v["status"] for k, v in result["clouds"].items()} == {
        "azure": "ok",
        "aws": "ok",
        "gcp": "ok",
    }, result

    expected = {
        "microsoft": "swedencentral",
        "amazon": "eu-central-1",
        "google": "europe-west4",
    }

    def regions(rows: list[dict]) -> dict:
        return {r["vendor"]: r["region"] for r in rows if r["vendor"] in expected}

    tenant_b = {"Authorization": f"Bearer {KEY_B}"}
    partner_b = {"Authorization": f"Bearer {PARTNER_KEY_B}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.get("/api/v1/registry/assets", headers=tenant_b)
        assert resp.status_code == 200, resp.text
        assert regions(resp.json()["data"]) == expected

        resp = await c.get("/partner/v1/assets", headers=partner_b)
        assert resp.status_code == 200, resp.text
        rows = resp.json()["data"]
        assert regions(rows) == expected
        for row in rows:
            if row["vendor"] in expected:
                detail = await c.get(f"/partner/v1/assets/{row['id']}", headers=partner_b)
                assert detail.status_code == 200, detail.text
                assert detail.json()["region"] == expected[row["vendor"]]

        resp = await c.get("/partner/v1/export", headers=partner_b)
        assert resp.status_code == 200, resp.text
        assert regions(resp.json()["data"]) == expected

        resp = await c.get("/partner/v1/export?format=cyclonedx", headers=partner_b)
        assert resp.status_code == 200, resp.text
        bom_regions = {}
        for comp in resp.json()["components"]:
            props = {p["name"]: p["value"] for p in comp.get("properties", [])}
            if props.get("promptshields:vendor") in expected:
                bom_regions[props["promptshields:vendor"]] = props.get(
                    "promptshields:region"
                )
        assert bom_regions == expected

        # Tenant A sees none of B's inventoried assets.
        resp = await c.get(
            "/api/v1/registry/assets", headers={"Authorization": f"Bearer {KEY_A}"}
        )
        assert resp.status_code == 200, resp.text
        assert regions(resp.json()["data"]) == {}


async def test_webhook_worker_claims_across_tenants_and_delivers_as_each(
    rls_db, monkeypatch, caplog
):
    """Webhook events are queued under the tenant's context; the worker's
    claim is a logged bypass and each attempt runs as the row's tenant."""
    from collector import webhooks

    monkeypatch.setattr(settings, "webhook_secret_key", "s" * 40)
    monkeypatch.setattr(settings, "rate_limit_per_minute", 0)

    async def public(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(webhooks, "_resolve_host", public)
    async with rls_db["admin"]() as s:
        partners = dict(
            (await s.execute(select(PartnerCredential.tenant_id, PartnerCredential.id))).all()
        )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        for key, tenant in ((KEY_A, rls_db["a"]), (KEY_B, rls_db["b"])):
            h = {"Authorization": f"Bearer {key}"}
            resp = await c.post(
                "/api/v1/admin/webhooks/subscriptions",
                headers=h,
                json={"partner_id": str(partners[tenant]), "url": "https://hooks.example/x"},
            )
            assert resp.status_code == 201, resp.text
            resp = await c.post(
                "/ingest/events", headers=h, json={"events": [{"vendor": f"v-{key}"}]}
            )
            assert resp.status_code == 200, resp.text

    sent = []

    def handler(request):
        sent.append(json.loads(request.content)["tenant_id"])
        return httpx.Response(200)

    transport = httpx.MockTransport(handler)
    # Without the bypass the claim sees no tenant's rows.
    run = await webhooks.deliver_due(
        rls_db["plain"], transport=transport, claim_factory=rls_db["plain"]
    )
    assert run.claimed == 0

    caplog.set_level(logging.INFO, logger="collector.rls")
    run = await webhooks.deliver_due(rls_db["plain"], transport=transport)
    assert (run.claimed, run.succeeded) == (2, 2)
    assert sorted(sent) == sorted([str(rls_db["a"]), str(rls_db["b"])])
    assert any("reason=webhook-worker" in r.getMessage() for r in caplog.records)


async def test_webhook_attestation_events_and_rekey_under_rls(rls_db, monkeypatch, caplog):
    """asset.attested is queued under the attesting tenant's context, and
    the rekey job lists tenants through a logged bypass, then re-encrypts
    each tenant's secrets as that tenant."""
    from collector import webhooks

    monkeypatch.setattr(settings, "webhook_secret_key", "s" * 40)
    monkeypatch.setattr(settings, "webhook_secret_keys", "")
    monkeypatch.setattr(settings, "rate_limit_per_minute", 0)

    async def public(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(webhooks, "_resolve_host", public)
    async with rls_db["admin"]() as s:
        partners = dict(
            (await s.execute(select(PartnerCredential.tenant_id, PartnerCredential.id))).all()
        )
        assets = dict((await s.execute(select(AIAsset.tenant_id, AIAsset.id))).all())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        for key, tenant in ((KEY_A, rls_db["a"]), (KEY_B, rls_db["b"])):
            h = {"Authorization": f"Bearer {key}"}
            resp = await c.post(
                "/api/v1/admin/webhooks/subscriptions",
                headers=h,
                json={
                    "partner_id": str(partners[tenant]),
                    "url": "https://hooks.example/x",
                    "event_types": ["asset.attested"],
                },
            )
            assert resp.status_code == 201, resp.text
            resp = await c.post(
                f"/api/v1/registry/assets/{assets[tenant]}/attestations",
                headers=h,
                json={"field": "asset", "state": "attested", "attested_by": "r@x.example"},
            )
            assert resp.status_code == 201, resp.text

    async with rls_db["admin"]() as s:
        queued = (
            await s.execute(
                select(WebhookDelivery.tenant_id, WebhookDelivery.payload).where(
                    WebhookDelivery.event_type == "asset.attested"
                )
            )
        ).all()
    assert sorted(str(t) for t, _ in queued) == sorted([str(rls_db["a"]), str(rls_db["b"])])
    assert all(p["tenant_id"] == str(t) for t, p in queued)

    monkeypatch.setattr(settings, "webhook_secret_keys", "k2:" + "n" * 40)
    # Without the bypass the listing sees no tenant's subscriptions.
    run = await webhooks.rekey_all(rls_db["plain"], list_factory=rls_db["plain"])
    assert run.checked == 0
    caplog.set_level(logging.INFO, logger="collector.rls")
    run = await webhooks.rekey_all(rls_db["plain"])
    # Two real subscriptions rekeyed; the seeded placeholders are unreadable.
    assert (run.checked, run.rekeyed, run.unreadable) == (4, 2, 2)
    assert any("reason=webhook-rekey" in r.getMessage() for r in caplog.records)


async def test_webhook_patch_and_secret_sweep_under_rls(rls_db, monkeypatch, caplog):
    """PATCH runs as the caller's tenant (another tenant's subscription is
    a 404, and the audit row lands under the caller); the expired-secret
    sweep lists tenants through a logged bypass and clears each tenant's
    rows as that tenant."""
    from collector import webhooks

    monkeypatch.setattr(settings, "webhook_secret_key", "s" * 40)
    monkeypatch.setattr(settings, "webhook_secret_keys", "")
    monkeypatch.setattr(settings, "rate_limit_per_minute", 0)

    async def public(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(webhooks, "_resolve_host", public)
    async with rls_db["admin"]() as s:
        partners = dict(
            (await s.execute(select(PartnerCredential.tenant_id, PartnerCredential.id))).all()
        )
    subs = {}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        for key, tenant in ((KEY_A, rls_db["a"]), (KEY_B, rls_db["b"])):
            h = {"Authorization": f"Bearer {key}"}
            resp = await c.post(
                "/api/v1/admin/webhooks/subscriptions",
                headers=h,
                json={"partner_id": str(partners[tenant]), "url": "https://hooks.example/x"},
            )
            assert resp.status_code == 201, resp.text
            subs[tenant] = resp.json()["id"]
            resp = await c.post(
                f"/api/v1/admin/webhooks/subscriptions/{subs[tenant]}/rotate-secret",
                headers=h,
                json={"grace_period_seconds": 60},
            )
            assert resp.status_code == 200, resp.text

        h_a = {"Authorization": f"Bearer {KEY_A}"}
        url = "/api/v1/admin/webhooks/subscriptions/{}"
        resp = await c.patch(url.format(subs[rls_db["b"]]), headers=h_a, json={"is_active": False})
        assert resp.status_code == 404
        resp = await c.patch(
            url.format(subs[rls_db["a"]]),
            headers=h_a,
            json={"is_active": False, "event_types": ["asset.retired"]},
        )
        assert resp.status_code == 200, resp.text

    async with rls_db["admin"]() as s:
        b_row = await s.get(WebhookSubscription, uuid.UUID(subs[rls_db["b"]]))
        audit = (
            await s.execute(
                select(PartnerAuditLog.tenant_id, PartnerAuditLog.status_code).where(
                    PartnerAuditLog.method == "PATCH"
                )
            )
        ).all()
    assert sorted((str(t), code) for t, code in audit) == [
        (str(rls_db["a"]), 200),
        (str(rls_db["a"]), 404),
    ]
    assert b_row.is_active is True

    later = datetime.now(UTC) + timedelta(minutes=5)
    # Without the bypass the listing sees no tenant's subscriptions.
    cleared = await webhooks.clear_expired_previous_secrets(
        rls_db["plain"], now=later, list_factory=rls_db["plain"]
    )
    assert cleared == 0
    caplog.set_level(logging.INFO, logger="collector.rls")
    assert await webhooks.clear_expired_previous_secrets(rls_db["plain"], now=later) == 2
    assert any("reason=webhook-secret-sweep" in r.getMessage() for r in caplog.records)
    async with rls_db["admin"]() as s:
        left = (
            await s.execute(
                select(WebhookSubscription.id).where(
                    WebhookSubscription.previous_secret_ciphertext.is_not(None)
                )
            )
        ).all()
    assert left == []


async def test_risk_suggestions_run_and_all_tenants_cli_under_rls(rls_db):
    """The tenant route and the --all-tenants job each write suggestions
    for the right tenant only."""
    from collector.risk_suggestions import _run_cli

    event = {
        "vendor": "openai",
        "model": "gpt-4o",
        "use_case_name": "resume-screening",
        "business_unit": "HR",
        "detected_pii_types": ["email"],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        for key in (KEY_A, KEY_B):
            h = {"Authorization": f"Bearer {key}"}
            resp = await c.post("/ingest/events", headers=h, json={"events": [event]})
            assert resp.status_code == 200, resp.text
        resp = await c.post(
            "/api/v1/admin/risk-suggestions/run",
            headers={"Authorization": f"Bearer {KEY_A}"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["created"] > 0

    async def suggested() -> dict:
        async with rls_db["admin"]() as s:
            rows = (
                await s.execute(
                    select(RiskMapping.tenant_id, RiskMapping.asset_id).where(
                        RiskMapping.rule_id.is_not(None)
                    )
                )
            ).all()
        return {t: {a for tt, a in rows if tt == t} for t, _ in rows}

    assert set(await suggested()) == {rls_db["a"]}
    await _run_cli(None, rls_db["engine"].url.render_as_string(hide_password=False))
    by_tenant = await suggested()
    assert set(by_tenant) == {rls_db["a"], rls_db["b"]}
    async with rls_db["admin"]() as s:
        for tenant, assets in by_tenant.items():
            owners = set(
                (await s.execute(select(AIAsset.tenant_id).where(AIAsset.id.in_(assets))))
                .scalars()
            )
            assert owners == {tenant}


async def test_servicenow_sync_runs_as_its_tenant_under_rls(rls_db, monkeypatch):
    """The ServiceNow operator routes are scoped to the target tenant (no
    bypass). A sync scoped the same way reads only that tenant's registry
    through the Partner API, and a partner key of another tenant is refused
    before ServiceNow is called."""
    from collector import app as app_module
    from collector import servicenow as sn

    b = rls_db["b"]
    monkeypatch.setenv("PS_ADMIN_TOKEN", TOKEN)
    monkeypatch.delenv("PS_SERVICENOW", raising=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        op = {"Authorization": f"Bearer {TOKEN}"}
        resp = await c.post(
            "/api/v1/admin/connectors/servicenow/sync",
            headers=op,
            json={"tenant_id": str(b)},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "not_configured"
        resp = await c.get(
            "/api/v1/admin/connectors/servicenow/status",
            headers=op,
            params={"tenant_id": str(b)},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["configured"] is False

    # The in-process Partner API keeps loaded rows after commit, as in production.
    monkeypatch.setattr(app_module, "SessionLocal", rls_db["plain"])
    payloads: list[dict] = []

    def servicenow(r: httpx.Request) -> httpx.Response:
        payload = json.loads(r.content)
        payloads.append(payload)
        items = [
            {"className": i["className"], "operation": "INSERT", "sysId": "a" * 32}
            for i in payload["items"]
        ]
        return httpx.Response(200, json={"result": {"items": items}})

    async def public(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    async def sync(partner_key: str) -> dict:
        conn = {
            "instance_host": "acme.service-now.com",
            "username": "ps",
            "password": "pw",
            "partner_api": {"base_url": "https://collector.test", "api_key": partner_key},
        }
        async with rls_db["plain"]() as s:
            await rls.set_tenant(s, b)
            return await sn.sync_servicenow(
                s,
                b,
                settings=sn.ServiceNowSettings(servicenow={str(b): conn}),
                partner_transport=ASGITransport(app=app),
                servicenow_transport=httpx.MockTransport(servicenow),
                resolver=public,
            )

    out = await sync(PARTNER_KEY_B)
    assert out["status"] == "ok", out
    vendors = {
        i["values"]["name"]
        for i in payloads[0]["items"]
        if i["className"] == "cmdb_ci_service"
    }
    assert vendors == {"vendor-b"}

    payloads.clear()
    out = await sync(PARTNER_KEY_A)
    assert out["status"] == "error"
    assert "does not belong to the configured tenant" in out["error"]
    assert payloads == []
    async with rls_db["admin"]() as s:
        state = (await s.get(Tenant, b)).settings["connectors"]["servicenow"]
    assert state["last_status"] == "error" and state["cursor"]


async def test_audit_trail_under_rls(rls_db, monkeypatch):
    """A tenant context appends to and reads only its own chain; the system
    chain is invisible to tenants; the operator verify endpoint sees every
    chain through its logged bypass."""
    a, b = rls_db["a"], rls_db["b"]
    audit_trail.auth_failure_limiter.reset()
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        row = await audit_trail.record(
            s, tenant_id=a, action="test.action", actor=audit_trail.system_actor("t")
        )
        await s.commit()
        assert row.seq == 2  # after the seeded row
        assert set(await _tenant_ids(s, "audit_events")) == {a}
        assert (await audit_trail.verify_chain(s, b)).rows == 0  # not visible

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        with pytest.raises(DBAPIError, match="row-level security"):
            await audit_trail.record(
                s, tenant_id=b, action="evil", actor=audit_trail.system_actor("t")
            )

    monkeypatch.setattr(settings, "admin_token", TOKEN)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(
            "/api/v1/operator/retention/purge",
            headers={"Authorization": "Bearer wrong"},
            json={},
        )
        assert resp.status_code == 401
        resp = await c.get(
            "/api/v1/operator/audit/verify", headers={"Authorization": f"Bearer {TOKEN}"}
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
    assert body["ok"] is True
    chains = {r["tenant_id"]: r for r in body["data"]}
    assert set(chains) == {str(a), str(b), str(audit_chain.SYSTEM_TENANT_ID)}
    assert chains[str(a)]["rows"] == 2

    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, a)
        actions = (await s.execute(select(AuditEvent.action))).scalars().all()
    assert "auth.failure" not in actions  # on the system chain, not tenant a's


async def test_sentinel_export_runs_per_tenant_under_rls(rls_db):
    """`--all-tenants` exports each configured tenant in a session scoped
    to it (no bypass): each upload holds only that tenant's calls and
    audit rows, and each tenant's cursor lands in its own settings."""
    from collector import sentinel_export as se

    a, b = rls_db["a"], rls_db["b"]
    uploads: list[list[dict]] = []

    def azure(r: httpx.Request) -> httpx.Response:
        if r.headers["host"] == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        uploads.append(json.loads(r.content))
        return httpx.Response(204)

    async def public(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    def conn(dcr: str) -> dict:
        return {
            "entra_tenant_id": "22222222-2222-2222-2222-222222222222",
            "client_id": "33333333-3333-3333-3333-333333333333",
            "client_secret": "s",
            "ingestion_endpoint": "https://x.westeurope-1.ingest.monitor.azure.com",
            "dcr_immutable_id": "dcr-" + dcr * 32,
        }

    results = await se.export_all_tenants(
        rls_db["plain"],
        settings=se.SentinelSettings(sentinel_export={str(a): conn("a"), str(b): conn("b")}),
        transport=httpx.MockTransport(azure),
        resolver=public,
        # Past the settle time of the seeded call made "now".
        now=datetime.now(UTC) + timedelta(hours=1),
    )
    assert [r["status"] for r in results] == ["ok", "ok"], results
    for r in results:
        assert r["calls"] == 2 and r["audit"] == 1, r
    for batch in uploads:
        assert len({row["PsTenantId"] for row in batch}) == 1
    assert {row["PsTenantId"] for batch in uploads for row in batch} == {str(a), str(b)}
    async with rls_db["admin"]() as s:
        for t in (a, b):
            state = (await s.get(Tenant, t)).settings["connectors"]["sentinel"]
            assert state["audit_seq"] == 1 and state["calls_cursor"]


async def test_sentinel_export_tenant_failure_does_not_stop_the_others(rls_db, caplog):
    """An unexpected exception in one tenant's export (B) is recorded in
    B's own status without its message, and A and C are still exported,
    each under its own RLS context."""
    from collector import sentinel_export as se

    async with rls_db["admin"]() as s:
        c = Tenant(name="Third Corp", settings={})
        s.add(c)
        await s.commit()
        c = c.id
    await _seed(rls_db["admin"], c, "c", "ps-pk-ardoq-tenant-c-key")
    # Sorted the way the job walks them; the middle one fails.
    first, failing, last = sorted((rls_db["a"], rls_db["b"], c), key=str)
    dcr = {first: "a", failing: "b", last: "c"}
    leak = "upstream-body client_secret=hunter2"
    uploads: dict[str, list[dict]] = {}

    def azure(r: httpx.Request) -> httpx.Response:
        if r.headers["host"] == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if "/dcr-" + "b" * 32 + "/" in r.url.path:
            raise RuntimeError(leak)
        rows = json.loads(r.content)
        uploads.setdefault(rows[0]["PsTenantId"], []).extend(rows)
        return httpx.Response(204)

    async def public(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    def conn(tid) -> dict:
        return {
            "entra_tenant_id": "22222222-2222-2222-2222-222222222222",
            "client_id": "33333333-3333-3333-3333-333333333333",
            "client_secret": "s",
            "ingestion_endpoint": "https://x.westeurope-1.ingest.monitor.azure.com",
            "dcr_immutable_id": "dcr-" + dcr[tid] * 32,
        }

    with caplog.at_level(logging.INFO):
        results = await se.export_all_tenants(
            rls_db["plain"],
            settings=se.SentinelSettings(sentinel_export={str(t): conn(t) for t in dcr}),
            transport=httpx.MockTransport(azure),
            resolver=public,
            now=datetime.now(UTC) + timedelta(hours=1),
        )
    by_tenant = {r["tenant_id"]: r for r in results}
    assert [r["tenant_id"] for r in results] == [str(first), str(failing), str(last)]
    assert by_tenant[str(failing)] == {
        "tenant_id": str(failing),
        "status": "error",
        "error": "unexpected error (RuntimeError)",
    }
    for t in (first, last):
        assert by_tenant[str(t)]["status"] == "ok", results
        assert by_tenant[str(t)]["calls"] == 2 and by_tenant[str(t)]["audit"] == 1
    assert set(uploads) == {str(first), str(last)}
    assert leak not in caplog.text and leak not in json.dumps(results)

    async with rls_db["admin"]() as s:
        for t in (first, last):
            state = (await s.get(Tenant, t)).settings["connectors"]["sentinel"]
            assert state["last_status"] == "ok" and state["calls_cursor"]
        state = (await s.get(Tenant, failing)).settings["connectors"]["sentinel"]
    assert state["last_status"] == "error"
    assert state["last_error"] == "unexpected error (RuntimeError)"
    assert "calls_cursor" not in state  # nothing accepted, nothing skipped
    assert leak not in json.dumps(state)
    assert "3 tenants, 2 ok, 1 failed: " + str(failing) in se.summarize(results)


async def test_servicenow_business_units_and_risks_stay_in_tenant_under_rls(
    rls_db, monkeypatch
):
    """With business units and risk mappings enabled, a sync scoped to
    tenant B pushes only B's business unit and B's confirmed risk
    mappings, read through the Partner API under RLS."""
    from collector import app as app_module
    from collector import servicenow as sn

    a, b = rls_db["a"], rls_db["b"]
    async with rls_db["admin"]() as s:
        for tenant, bu, category in ((a, "BU of A", "a_only"), (b, "BU of B", "b_only")):
            asset = (
                await s.execute(select(AIAsset).where(AIAsset.tenant_id == tenant))
            ).scalar_one()
            asset.business_unit = bu
            s.add(
                RiskMapping(
                    tenant_id=tenant,
                    asset_id=asset.id,
                    risk_category=category,
                    risk_level="critical",
                    framework="EU_AI_ACT",
                )
            )
            # Suggestions stay out: the connector reads confirmed ones only.
            s.add(
                RiskMapping(
                    tenant_id=tenant,
                    asset_id=asset.id,
                    risk_category=f"{category}_suggested",
                    risk_level="low",
                    status="suggested",
                    source="rules",
                )
            )
        await s.commit()

    monkeypatch.setattr(app_module, "SessionLocal", rls_db["plain"])
    payloads: list[dict] = []

    def servicenow(r: httpx.Request) -> httpx.Response:
        payload = json.loads(r.content)
        payloads.append(payload)
        items = [
            {"className": i["className"], "operation": "INSERT", "sysId": "a" * 32}
            for i in payload["items"]
        ]
        return httpx.Response(200, json={"result": {"items": items}})

    async def public(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    conn = {
        "instance_host": "acme.service-now.com",
        "username": "ps",
        "password": "pw",
        "business_unit_table": "cmn_department",
        "push_risk_mappings": True,
        "partner_api": {"base_url": "https://collector.test", "api_key": PARTNER_KEY_B},
    }
    async with rls_db["plain"]() as s:
        await rls.set_tenant(s, b)
        out = await sn.sync_servicenow(
            s,
            b,
            settings=sn.ServiceNowSettings(servicenow={str(b): conn}),
            partner_transport=ASGITransport(app=app),
            servicenow_transport=httpx.MockTransport(servicenow),
            resolver=public,
        )
    assert out["status"] == "ok", out
    assert out["business_units"] == 1 and out["risk_entries"] == 2
    (payload,) = payloads
    depts = [i["values"]["name"] for i in payload["items"] if i["className"] == "cmn_department"]
    assert depts == ["BU of B"]
    (asset_ci,) = [i for i in payload["items"] if "related" in i]
    keys = {e["values"]["key"]: e["values"]["value"] for e in asset_ci["related"]}
    assert keys == {
        "promptshields:risk:EU_AI_ACT:b_only": "critical",
        "promptshields:risk:custom:pii": "high",
    }
    assert payload["referenceItems"] == [
        {
            "referencedBy": asset_ci["internal_id"],
            "referenced": "promptshields:business-unit:BU of B",
            "referenceField": "department",
        }
    ]
    assert "a_only" not in json.dumps(payload) and "BU of A" not in json.dumps(payload)
