"""Collector budget threshold alerts and monthly spend digests (#347)
against PostgreSQL (PS_TEST_DATABASE_URL).

Spend is written straight into ``usage_rollup_daily`` (the rollup job is
covered in its own tests) and the job runs with an explicit ``now``, so
nothing depends on the wall clock. Row-level security is covered in
test_rls_db.py.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from collector import budget_alerts, user_identity, webhooks
from collector.app import app
from collector.config import settings
from collector.partner_auth import hash_secret
from db.models import (
    AIAsset,
    BudgetNotification,
    Membership,
    PartnerCredential,
    Policy,
    PolicyVersion,
    Principal,
    Project,
    Team,
    Tenant,
    TenantSecret,
    UsageRollupDaily,
    UsageRollupState,
    WebhookDelivery,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

H_A = {"Authorization": "Bearer ps-test-key-12345"}  # tenant from seeded_db
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
URL = "https://hooks.partner.example/budgets"


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(settings, "webhook_secret_key", "s" * 40)
    monkeypatch.setattr(settings, "webhook_secret_keys", "")
    monkeypatch.setattr(settings, "rate_limit_per_minute", 0)

    async def public(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(webhooks, "_resolve_host", public)


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def env(seeded_db):
    """Tenant A with teams platform (project api) and data, a support
    asset, cost tag key ``env`` kept in the rollups, and a partner holding
    both event scopes."""
    factory = async_sessionmaker(seeded_db, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        a = (await s.execute(select(Tenant))).scalar_one()
        a.settings = {"cost_tag_keys": ["env"]}
        platform = Team(tenant_id=a.id, name="platform")
        data = Team(tenant_id=a.id, name="data")
        s.add_all([platform, data])
        await s.flush()
        api = Project(tenant_id=a.id, team_id=platform.id, name="api")
        asset = AIAsset(tenant_id=a.id, vendor="openai", model="gpt-4o",
                        use_case_name="support", business_unit="cx",
                        owner_email="lead@example.com", discovery_source=["sdk"])
        partner = PartnerCredential(tenant_id=a.id, partner_name="finops",
                                    client_id="finops-client",
                                    client_secret_hash=hash_secret("x"),
                                    scopes=["spend-alerts:read", "usage:read"],
                                    is_active="true")
        s.add_all([api, asset, partner])
        s.add(UsageRollupState(tenant_id=a.id, watermark=NOW))
        await s.commit()
    return {
        "factory": factory,
        "a": a.id,
        "platform": platform.id,
        "data": data.id,
        "api": api.id,
        "asset": asset.id,
        "partner": partner.id,
    }


async def _spend(env, cost, *, day=NOW, team=None, project=None, tags=None,
                 service=None, model="gpt-4o", tokens=0, asset=True, user_hash=None):
    async with env["factory"]() as s:
        s.add(UsageRollupDaily(
            tenant_id=env["a"],
            bucket_start=datetime(day.year, day.month, day.day, tzinfo=UTC),
            asset_id=env["asset"] if asset else None,
            model=model,
            team_id=team,
            project_id=project,
            calling_service=service,
            tags=tags,
            user_id_hash=user_hash,
            requests=1,
            tokens_in=tokens,
            cost=Decimal(str(cost)),
            cost_requests=1,
        ))
        await s.commit()


async def _policy(env, sections, *, scope="tenant", team_id=None, project_id=None):
    async with env["factory"]() as s:
        pol = Policy(tenant_id=env["a"], name=f"p-{uuid.uuid4().hex[:8]}", scope=scope,
                     team_id=team_id, project_id=project_id, active_version=1,
                     created_by="test")
        s.add(pol)
        await s.flush()
        s.add(PolicyVersion(tenant_id=env["a"], policy_id=pol.id, version=1,
                            document={"schema": "ps-policy.v1", "sections": sections},
                            sha256="x", created_by="test"))
        await s.commit()


async def _drop_policies(env):
    async with env["factory"]() as s:
        await s.execute(update(Policy).values(deleted_at=NOW))
        await s.commit()


async def _subscribe(env, *event_types):
    async with _client() as c:
        resp = await c.post("/api/v1/admin/webhooks/subscriptions", headers=H_A, json={
            "partner_id": str(env["partner"]), "url": URL, "event_types": list(event_types)})
        assert resp.status_code == 201, resp.text


async def _run(env, now=NOW, **kw):
    out = await budget_alerts.run_all_tenants(
        env["factory"], now=now, list_factory=env["factory"], **kw
    )
    return out["tenants"][str(env["a"])]


async def _events(env, event_type=webhooks.BUDGET_THRESHOLD_CROSSED) -> list[dict]:
    async with env["factory"]() as s:
        rows = (await s.execute(
            select(WebhookDelivery).where(WebhookDelivery.event_type == event_type)
            .order_by(WebhookDelivery.created_at, WebhookDelivery.id)
        )).scalars().all()
    return [r.payload for r in rows]


def _budgets(*budgets):
    return {"budgets": {"version": 1, "budgets": list(budgets)}}


def _alerts(*alerts, **extra):
    return {"budget_alerts": {"version": 1, "alerts": list(alerts), **extra}}


async def test_no_subscriber_no_work(env):
    await _policy(env, _budgets({"id": "all", "scope": "global", "window": "day",
                                 "limit_usd": 1, "mode": "warn"}))
    await _spend(env, 5)
    run = await _run(env)
    assert run["thresholds"] == "no subscribers" and run["digest"] == "no subscribers"
    async with env["factory"]() as s:
        assert (await s.execute(select(BudgetNotification))).scalars().all() == []


async def test_budget_section_warn_then_exceeded_once_each(env):
    await _subscribe(env, "budget.threshold_crossed")
    await _policy(env, _budgets({"id": "teams", "scope": "team", "subject": "*",
                                 "window": "month", "limit_usd": 100, "mode": "block"}))
    await _spend(env, 85, team=env["platform"])
    await _spend(env, 10, team=env["data"])
    await _spend(env, 500)  # unattributed: no team budget applies
    # Last month's spend is another window.
    await _spend(env, 500, team=env["data"], day=NOW - timedelta(days=30))

    run = await _run(env)
    assert (run["rules_checked"], run["crossings"], run["webhooks_queued"]) == (1, 1, 1)
    (event,) = await _events(env)
    assert event["type"] == "budget.threshold_crossed" and event["tenant_id"] == str(env["a"])
    data = event["data"]
    assert data == {
        "evaluated_by": "collector",
        "source": "budgets",
        "level": "tenant",
        "level_id": None,
        "budget_id": "teams",
        "threshold": "warn",
        "share": 0.8,
        "scope": "team",
        "subject": str(env["platform"]),
        "subject_name": "platform",
        "window": "month",
        "period": "2026-11",
        "period_start": "2026-11-01T00:00:00Z",
        "period_end": "2026-12-01T00:00:00Z",
        "unit": "usd",
        "limit": 100.0,
        "spent": 85.0,
        "basis": "attributed",
        "mode": "block",
        "rolled_up_at": "2026-11-20T12:00:00Z",
    }

    # Nothing new: no second event.
    assert (await _run(env))["crossings"] == 0
    await _spend(env, 20, team=env["platform"])
    assert (await _run(env))["crossings"] == 1
    events = sorted(await _events(env), key=lambda e: e["data"]["spent"])
    assert [e["data"]["threshold"] for e in events] == ["warn", "exceeded"]
    assert events[1]["data"]["spent"] == 105.0
    async with env["factory"]() as s:
        rows = (await s.execute(select(BudgetNotification))).scalars().all()
    assert len(rows) == 2 and {r.period for r in rows} == {"2026-11"}
    # Only a hash of the subject is stored.
    assert all(str(env["platform"]) not in r.dedupe_key for r in rows)


async def test_named_subject_and_limit_change_rearms(env):
    await _subscribe(env, "budget.threshold_crossed")
    await _policy(env, _budgets({"id": "plat", "scope": "team", "subject": "platform",
                                 "window": "day", "limit_usd": 10, "mode": "warn",
                                 "warn_at": 1}))
    await _spend(env, 12, team=env["platform"])
    run = await _run(env)
    assert run["crossings"] == 1
    (event,) = await _events(env)
    assert event["data"]["subject"] == str(env["platform"])
    assert event["data"]["threshold"] == "exceeded" and event["data"]["period"] == "2026-11-20"

    # Raising the limit re-arms the threshold.
    await _drop_policies(env)
    await _policy(env, _budgets({"id": "plat", "scope": "team", "subject": "platform",
                                 "window": "day", "limit_usd": 11, "mode": "warn",
                                 "warn_at": 1}))
    assert (await _run(env))["crossings"] == 1


async def test_team_policy_budgets_count_only_that_team(env):
    await _subscribe(env, "budget.threshold_crossed")
    await _policy(env, _budgets({"id": "cap", "scope": "global", "window": "day",
                                 "limit_usd": 50, "mode": "block"}),
                  scope="team", team_id=env["platform"])
    await _policy(env, _budgets({"id": "proj", "scope": "service", "subject": "*",
                                 "window": "day", "limit_usd": 5, "mode": "warn"}),
                  scope="project", project_id=env["api"])
    await _spend(env, 30, team=env["data"])  # another team
    await _spend(env, 38, team=env["platform"])
    await _spend(env, 4.5, team=env["platform"], project=env["api"], service="billing")
    await _spend(env, 300)  # unattributed
    run = await _run(env)
    assert run["rules_checked"] == 2
    events = sorted(await _events(env), key=lambda e: e["data"]["budget_id"])
    assert [(e["data"]["budget_id"], e["data"]["level"], e["data"]["threshold"],
             e["data"]["spent"]) for e in events] == [
        ("cap", "team", "warn", 42.5),
        ("proj", "project", "warn", 4.5),
    ]
    assert events[0]["data"]["level_id"] == str(env["platform"])
    assert events[1]["data"]["level_id"] == str(env["api"])
    assert events[1]["data"]["subject"] == "billing"


async def test_tag_alert_and_skips(env):
    await _subscribe(env, "budget.threshold_crossed")
    await _policy(env, {
        **_budgets(
            {"id": "u", "scope": "user", "subject": "*", "window": "day", "limit_usd": 1,
             "mode": "warn"},
            {"id": "all", "scope": "global", "window": "day", "limit_usd": 1, "mode": "warn"},
        ),
        **_alerts(
            {"id": "env", "scope": "tag:env", "subject": "*", "window": "week",
             "limit_usd": 20, "thresholds": [0.5, 1, 2]},
            {"id": "cc", "scope": "tag:cost-center", "subject": "*", "window": "week",
             "limit_usd": 1},
            {"id": "toks", "scope": "use_case", "subject": "support", "window": "month",
             "limit_tokens": 1000},
            {"id": "bu", "scope": "business_unit", "subject": "cx", "window": "month",
             "limit_usd": 1000},
            include_budgets=False,
        ),
    })
    await _spend(env, 25, tags={"env": "prod"}, tokens=1500)
    await _spend(env, 4, tags={"env": "dev"})
    run = await _run(env)
    # include_budgets false: the budgets section is not checked (nor skipped).
    assert run["skipped"] == [
        {"id": "cc", "source": "budget_alerts",
         "reason": "tag key 'cost-center' is not in settings.cost_tag_keys"},
    ]
    assert run["rules_checked"] == 3
    got = sorted((e["data"]["budget_id"], e["data"]["subject"], e["data"]["share"])
                 for e in await _events(env))
    assert got == [
        ("env", "prod", 0.5), ("env", "prod", 1.0),
        ("toks", "support", 0.8), ("toks", "support", 1.0),
    ]
    toks = next(e for e in await _events(env)
                if e["data"]["budget_id"] == "toks" and e["data"]["share"] == 1.0)
    assert toks["data"]["unit"] == "tokens" and toks["data"]["spent"] == 1500.0
    assert toks["data"]["mode"] is None and toks["data"]["source"] == "budget_alerts"

    # With include_budgets back on (no budget_alerts section), the user
    # budget is checked too (no user spend here) and the global one fires.
    await _drop_policies(env)
    await _policy(env, _budgets(
        {"id": "u", "scope": "user", "subject": "*", "window": "day", "limit_usd": 1,
         "mode": "warn"},
        {"id": "all", "scope": "global", "window": "day", "limit_usd": 1, "mode": "warn"},
    ))
    run = await _run(env)
    assert run["skipped"] == [] and run["rules_checked"] == 2
    assert run["crossings"] == 2  # warn and exceeded at once


async def test_owner_user_and_tag_budgets_from_budgets_sections(env):
    """owner, user and tag:<key> budgets of a budgets section are checked
    (#347), not skipped."""
    await _subscribe(env, "budget.threshold_crossed")
    salt = "pepper-" + "x" * 20
    async with env["factory"]() as s:
        s.add(TenantSecret(tenant_id=env["a"], user_id_salt=salt))
        await s.commit()
    alice = "a" * 32  # the user id as sent: the gateway's OIDC subject hash
    bob = "b" * 32
    stored = {u: user_identity.hash_user_id(salt, u) for u in (alice, bob)}
    await _policy(env, _budgets(
        {"id": "own", "scope": "owner", "subject": "lead@example.com", "window": "day",
         "limit_usd": 20, "mode": "warn", "warn_at": 1},
        {"id": "alice", "scope": "user", "subject": alice, "window": "day",
         "limit_usd": 5, "mode": "block", "warn_at": 1},
        {"id": "per-user", "scope": "user", "subject": "*", "window": "day",
         "limit_usd": 6, "mode": "warn", "warn_at": 1},
        {"id": "prod", "scope": "tag:env", "subject": "prod", "window": "day",
         "limit_usd": 10, "mode": "block", "warn_at": 1},
        {"id": "cc", "scope": "tag:cost-center", "subject": "*", "window": "day",
         "limit_usd": 1, "mode": "warn"},
    ))
    await _spend(env, 5.5, user_hash=stored[alice], tags={"env": "prod"})
    await _spend(env, 7, user_hash=stored[bob], tags={"env": "prod"})
    await _spend(env, 9, asset=False, tags={"env": "dev"})  # no asset, so no owner
    run = await _run(env)
    assert run["skipped"] == [
        {"id": "cc", "source": "budgets",
         "reason": "tag key 'cost-center' is not in settings.cost_tag_keys"},
    ]
    got = sorted((e["data"]["budget_id"], e["data"]["subject"], e["data"]["spent"])
                 for e in await _events(env))
    assert got == sorted([
        ("alice", alice, 5.5),  # reported under the subject as configured
        ("per-user", stored[bob], 7.0),  # each user under the stored hash
        ("prod", "prod", 12.5),
    ])
    # The owner is the asset's: 12.5 of spend on it, under the 20 limit.
    before = {e["id"] for e in await _events(env)}
    await _spend(env, 8, user_hash=stored[bob])
    run = await _run(env)
    new = [(e["data"]["budget_id"], e["data"]["subject"]) for e in await _events(env)
           if e["id"] not in before]
    assert new == [("own", "lead@example.com")]
    assert not any(salt in str(e) for e in await _events(env))


async def test_user_budget_without_salt_sees_no_spend(env):
    await _subscribe(env, "budget.threshold_crossed")
    await _policy(env, _budgets({"id": "u", "scope": "user", "subject": "a" * 32,
                                 "window": "day", "limit_usd": 1, "mode": "warn"}))
    await _spend(env, 5, user_hash="f" * 64)
    run = await _run(env)
    assert run["rules_checked"] == 1 and run["crossings"] == 0


async def _principal(env, email, *, team=None, project=None, role="owner", disabled=False):
    async with env["factory"]() as s:
        p = Principal(tenant_id=env["a"], kind="user", email=email,
                      display_name=email.split("@")[0],
                      disabled_at=NOW if disabled else None)
        s.add(p)
        await s.flush()
        s.add(Membership(tenant_id=env["a"], principal_id=p.id, team_id=team,
                         project_id=project, role=role, created_by="test"))
        await s.commit()
        return p.id


async def test_team_digests_one_per_team_for_its_owners(env):
    await _subscribe(env, "spend.digest", "spend.team_digest")
    lead = await _principal(env, "lead@example.com", team=env["platform"])
    await _principal(env, "gone@example.com", team=env["platform"], disabled=True)
    await _principal(env, "dev@example.com", team=env["platform"], role="developer")
    await _principal(env, "pm@example.com", team=env["platform"], project=env["api"])
    oct_day = datetime(2026, 10, 15, tzinfo=UTC)
    await _spend(env, 7.005, day=oct_day, team=env["platform"], project=env["api"],
                 service="billing")
    await _spend(env, 3.004, day=oct_day, team=env["platform"])
    await _spend(env, 5.00, day=oct_day, team=env["data"], service="etl")
    await _spend(env, 1.01, day=oct_day)  # no team: no team digest
    nov = datetime(2026, 11, 1, 7, tzinfo=UTC)
    async with env["factory"]() as s:
        await s.execute(update(UsageRollupState).values(watermark=nov))
        await s.commit()
    run = await _run(env, now=nov)
    assert run["digest"] == "sent"
    assert (run["team_digests"], run["team_digests_sent"]) == ("sent", 2)
    tenant = (await _events(env, webhooks.SPEND_DIGEST))[0]["data"]
    in_tenant = {x["key"]: x["cost_cents"] for x in tenant["groups"]["team"]["data"]}
    events = {e["data"]["team"]["name"]: e["data"]
              for e in await _events(env, webhooks.SPEND_TEAM_DIGEST)}
    assert set(events) == {"platform", "data"}
    platform = events["platform"]
    assert platform["team"]["id"] == str(env["platform"]) and platform["period"] == "2026-10"
    assert platform["owners"] == [
        {"principal_id": str(lead), "email": "lead@example.com", "display_name": "lead"}
    ]
    assert platform["total"]["cost_usd"] == "10.009000"
    assert platform["total"]["cost_cents"] == 1001
    assert platform["cost_cents_in_tenant_digest"] == in_tenant[str(env["platform"])]
    for g in platform["groups"].values():
        assert (sum(x["cost_cents"] for x in g["data"]) + g["unallocated"]["cost_cents"]
                == platform["total"]["cost_cents"])
    assert [(x["name"], x["cost_cents"]) for x in platform["groups"]["project"]["data"]] == [
        ("api", 701)]
    assert platform["groups"]["project"]["unallocated"]["cost_cents"] == 300
    assert [x["key"] for x in platform["groups"]["service"]["data"]] == ["billing"]
    assert events["data"]["owners"] == []
    assert events["data"]["total"]["cost_cents"] == 500

    again = await _run(env, now=nov + timedelta(hours=1))
    assert (again["team_digests"], again["team_digests_sent"]) == ("already sent", 0)
    assert len(await _events(env, webhooks.SPEND_TEAM_DIGEST)) == 2


async def test_team_digests_need_their_own_subscription(env):
    await _subscribe(env, "spend.digest")
    await _spend(env, 5, day=datetime(2026, 10, 15, tzinfo=UTC), team=env["data"])
    run = await _run(env, now=datetime(2026, 11, 2, tzinfo=UTC))
    assert run["digest"] == "sent" and run["team_digests"] == "no subscribers"
    assert await _events(env, webhooks.SPEND_TEAM_DIGEST) == []


async def test_team_digests_without_team_spend(env):
    await _subscribe(env, "spend.team_digest")
    await _spend(env, 5, day=datetime(2026, 10, 15, tzinfo=UTC))
    run = await _run(env, now=datetime(2026, 11, 2, tzinfo=UTC))
    assert run["digest"] == "no subscribers" and run["team_digests"] == "no team spend"
    assert (await _run(env, now=datetime(2026, 11, 1, 1, tzinfo=UTC)))["team_digests"] == "not due"


async def test_partner_without_scope_gets_nothing(env):
    await _subscribe(env, "budget.threshold_crossed")
    async with env["factory"]() as s:
        await s.execute(update(PartnerCredential).values(scopes=["changes:read"]))
        await s.commit()
    await _policy(env, _alerts({"id": "all", "scope": "global", "window": "day",
                                "limit_usd": 1}))
    await _spend(env, 5)
    assert (await _run(env))["thresholds"] == "no subscribers"


async def test_monthly_digest(env):
    await _subscribe(env, "spend.digest")
    oct_day = datetime(2026, 10, 15, tzinfo=UTC)
    await _spend(env, 10.00, day=oct_day, team=env["platform"], project=env["api"],
                 service="billing", tags={"env": "prod"})
    await _spend(env, 5.00, day=oct_day, team=env["data"], tags={"env": "dev"})
    await _spend(env, 1.01, day=oct_day)
    await _spend(env, 99, day=datetime(2026, 11, 1, tzinfo=UTC))  # next month

    nov1 = datetime(2026, 11, 1, 3, tzinfo=UTC)
    assert (await _run(env, now=nov1))["digest"] == "not due"
    async with env["factory"]() as s:
        await s.execute(update(UsageRollupState).values(watermark=datetime(2026, 10, 31, 23, tzinfo=UTC)))
        await s.commit()
    nov1_late = datetime(2026, 11, 1, 7, tzinfo=UTC)
    assert (await _run(env, now=nov1_late))["digest"] == "rollups behind"
    async with env["factory"]() as s:
        await s.execute(update(UsageRollupState).values(watermark=nov1_late))
        await s.commit()
    run = await _run(env, now=nov1_late)
    assert run["digest"] == "sent" and run["webhooks_queued"] == 1
    assert run["thresholds"] == "no subscribers"
    (event,) = await _events(env, webhooks.SPEND_DIGEST)
    data = event["data"]
    assert (data["period"], data["from"], data["to"]) == (
        "2026-10", "2026-10-01T00:00:00Z", "2026-11-01T00:00:00Z")
    assert set(data["groups"]) == {"team", "project", "service", "tag:env"}
    assert data["total"]["cost_cents"] == 1601
    for g in data["groups"].values():
        assert sum(x["cost_cents"] for x in g["data"]) + g["unallocated"]["cost_cents"] == 1601
        assert g["other"] is None
    teams = {x["name"]: x["cost_cents"] for x in data["groups"]["team"]["data"]}
    assert teams == {"platform": 1000, "data": 500}
    assert {x["key"] for x in data["groups"]["tag:env"]["data"]} == {"prod", "dev"}
    # Default basis: attributed, labelled, no allocation details.
    assert data["basis"] == "attributed" and run["spend_basis"] == "attributed"
    assert {g["basis"] for g in data["groups"].values()} == {"attributed"}
    assert not any("allocation" in g for g in data["groups"].values())

    again = await _run(env, now=nov1_late + timedelta(hours=1))
    assert again["digest"] == "already sent"
    assert len(await _events(env, webhooks.SPEND_DIGEST)) == 1


async def test_digest_caps_groups(env, monkeypatch):
    monkeypatch.setattr(budget_alerts, "MAX_DIGEST_GROUPS", 2)
    await _subscribe(env, "spend.digest")
    oct_day = datetime(2026, 10, 15, tzinfo=UTC)
    for i, cost in enumerate((5, 4, 3, 2)):
        await _spend(env, cost, day=oct_day, service=f"svc-{i}")
    run = await _run(env, now=datetime(2026, 11, 2, tzinfo=UTC))
    assert run["digest"] == "sent"
    (event,) = await _events(env, webhooks.SPEND_DIGEST)
    svc = event["data"]["groups"]["service"]
    assert [x["key"] for x in svc["data"]] == ["svc-0", "svc-1"]
    assert svc["other"] == {"groups": 2, "cost_usd": "5.000000", "cost_cents": 500, "requests": 2}


async def test_old_notifications_are_purged(env):
    async with env["factory"]() as s:
        s.add(BudgetNotification(tenant_id=env["a"], kind="threshold", dedupe_key="old",
                                 period="2025-01", event_id=env["asset"],
                                 created_at=NOW - timedelta(days=500)))
        await s.commit()
    run = await _run(env)
    assert run["notifications_purged"] == 1
