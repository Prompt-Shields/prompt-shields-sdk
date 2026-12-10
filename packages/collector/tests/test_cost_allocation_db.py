"""Shared-cost allocation rules (#347) against PostgreSQL (PS_TEST_DATABASE_URL).

Covers: the admin routes (scope admin:costs, references checked against the
tenant's own teams and projects and its kept tag keys, names unique, the
audit trail), team and project deletion refused while a rule names them,
the partner list, showback with fixed and proportional rules (cost moved,
counts left in place, groups plus unallocated still the tenant total to
the cent, per-rule statuses, ``allocation=none``, the project view), and
the FOCUS export (origin rows replaced by allocated rows that add up to
them, Allocated* columns). Row-level security of the new table is covered
by test_rls_db.py's every-table check.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from collector import rls, usage_rollups
from collector.admin_auth import ADMIN_SCOPES
from collector.app import app
from collector.config import settings
from collector.partner_auth import hash_secret, issue_access_token
from db.models import AuditEvent, PartnerCredential, Project, Team, Tenant
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.scoped_admin_default

KEY = "ps-test-key-12345"
OP_TOKEN = "op-secret-token"
RULES = "/api/v1/admin/cost-allocation-rules"
SHOWBACK = "/partner/v1/cost/showback"
EXPORT = "/partner/v1/usage/focus-export"
NOW = datetime.now(UTC)
PERIOD = f"{NOW:%Y-%m}"


def H(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_minute", 0)
    monkeypatch.setattr(settings, "admin_token", OP_TOKEN)


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def _ev(**fields):
    base = {"vendor": "openai", "model": "gpt-4o", "use_case_name": "support", "source": "gateway"}
    return base | fields


@pytest.fixture
async def env(seeded_db):
    factory = async_sessionmaker(
        seeded_db, class_=AsyncSession, expire_on_commit=False, info=rls.bypass_info("test")
    )
    async with factory() as s:
        a = (await s.execute(select(Tenant))).scalar_one()
        a.settings = {"cost_tag_keys": ["env"]}
        b = Tenant(name="B", settings={})
        s.add(b)
        await s.flush()
        teams = {n: Team(tenant_id=a.id, name=n) for n in ("platform", "payments", "search")}
        foreign = Team(tenant_id=b.id, name="elsewhere")
        s.add_all([*teams.values(), foreign])
        await s.flush()
        checkout = Project(tenant_id=a.id, team_id=teams["payments"].id, name="checkout")
        ranking = Project(tenant_id=a.id, team_id=teams["search"].id, name="ranking")
        s.add_all([checkout, ranking])
        cred = PartnerCredential(
            tenant_id=a.id, partner_name="pa", client_id="pa-client",
            client_secret_hash=hash_secret("x"), scopes=["usage:read", "usage:export"],
            is_active="true",
        )
        s.add(cred)
        await s.commit()
    token, _ = issue_access_token(a.id, cred.id, cred.client_id, cred.scopes)
    async with _client() as c:
        r = await c.post(
            f"/api/v1/operator/tenants/{a.id}/admin-tokens",
            headers=H(OP_TOKEN),
            json={"name": "costs", "scopes": list(ADMIN_SCOPES)},
        )
        assert r.status_code == 201, r.text
        admin = r.json()["token"]
        r = await c.post(
            f"/api/v1/operator/tenants/{a.id}/admin-tokens",
            headers=H(OP_TOKEN),
            json={"name": "reader", "scopes": ["admin:read"]},
        )
        reader = r.json()["token"]
    return {
        "factory": factory,
        "a": a.id,
        **{n: t.id for n, t in teams.items()},
        "foreign": foreign.id,
        "checkout": checkout.id,
        "ranking": ranking.id,
        "partner": H(token),
        "admin": H(admin),
        "reader": H(reader),
    }


async def _ingest(events):
    async with _client() as c:
        r = await c.post("/ingest/events", headers=H(KEY), json={"events": events})
    assert r.status_code == 200, r.text


async def _refresh(env):
    async with env["factory"]() as db:
        await usage_rollups.refresh_tenant(db, env["a"])


async def _rule(c, env, status=201, **body):
    r = await c.post(RULES, headers=env["admin"], json=body)
    assert r.status_code == status, r.text
    return r.json()


async def test_admin_routes_validate_and_audit(env):
    async with _client() as c:
        fixed = await _rule(
            c, env,
            name="platform split",
            source={"type": "team", "id": str(env["platform"])},
            method="fixed",
            target_type="team",
            targets=[
                {"id": str(env["payments"]), "percent": "33.3333"},
                {"id": str(env["search"]), "percent": 66.6667},
            ],
        )
        assert fixed["targets"] == [
            {"id": str(env["payments"]), "percent": "33.3333"},
            {"id": str(env["search"]), "percent": "66.6667"},
        ]
        assert fixed["allocated_method_id"] == f"ps:allocation-rule:{fixed['id']}"
        assert fixed["basis"] is None and fixed["enabled"] is True

        # Unknown, other tenant's, not-kept tag key, duplicate name.
        await _rule(c, env, 422, name="x", source={"type": "unallocated"}, method="fixed",
                    target_type="team", targets=[{"id": str(uuid.uuid4()), "percent": 100}])
        r = await c.post(RULES, headers=env["admin"], json={
            "name": "x", "source": {"type": "team", "id": str(env["foreign"])},
            "method": "proportional", "target_type": "team"})
        assert r.status_code == 422 and "unknown team" in r.json()["detail"]["detail"]
        r = await c.post(RULES, headers=env["admin"], json={
            "name": "x", "source": {"type": "tag", "key": "owner", "value": "ana"},
            "method": "proportional", "target_type": "project"})
        assert r.status_code == 422 and "cost_tag_keys" in r.json()["detail"]["detail"]
        await _rule(c, env, 409, name="platform split", source={"type": "unallocated"},
                    method="proportional", target_type="team")
        await _rule(c, env, 422, name="y", source={"type": "unallocated"}, method="fixed",
                    target_type="team", targets=[{"id": str(env["payments"]), "percent": 99}])

        # Scope: admin:read lists, cannot write; the partner list has every rule.
        r = await c.get(RULES, headers=env["reader"])
        assert r.status_code == 200 and len(r.json()["data"]) == 1
        r = await c.post(RULES, headers=env["reader"], json={})
        assert r.status_code == 403
        r = await c.get("/partner/v1/cost/allocation-rules", headers=env["partner"])
        assert r.status_code == 200 and r.json()["data"][0]["id"] == fixed["id"]

        # Deleting a team or project a rule names is refused.
        r = await c.delete(f"/api/v1/admin/teams/{env['platform']}", headers=env["admin"])
        assert r.status_code == 409 and "platform split" in r.json()["detail"]["detail"]
        r = await c.delete(f"/api/v1/admin/teams/{env['search']}", headers=env["admin"])
        assert r.status_code == 409  # a target (it also still has a project)

        # Replace, then delete.
        r = await c.put(f"{RULES}/{fixed['id']}", headers=env["admin"], json={
            "name": "platform by requests", "source": {"type": "team", "id": str(env["platform"])},
            "method": "proportional", "basis": "requests", "target_type": "project",
            "targets": [{"id": str(env["checkout"])}], "enabled": False, "starts": "2026-01"})
        assert r.status_code == 200, r.text
        assert r.json()["target_type"] == "project" and r.json()["enabled"] is False
        r = await c.delete(f"/api/v1/admin/projects/{env['checkout']}", headers=env["admin"])
        assert r.status_code == 409
        r = await c.delete(f"{RULES}/{fixed['id']}", headers=env["admin"])
        assert r.status_code == 204
        r = await c.get(f"{RULES}/{fixed['id']}", headers=env["admin"])
        assert r.status_code == 404
        r = await c.delete(f"/api/v1/admin/teams/{env['platform']}", headers=env["admin"])
        assert r.status_code == 204, r.text

    async with env["factory"]() as db:
        actions = (
            await db.execute(
                select(AuditEvent.action).where(AuditEvent.action.like("cost_allocation_rule.%"))
            )
        ).scalars().all()
    assert sorted(actions) == [
        "cost_allocation_rule.create",
        "cost_allocation_rule.delete",
        "cost_allocation_rule.update",
    ]


async def _seed_spend(env):
    await _ingest([
        # Shared platform spend: 0.300003 over 3 calls.
        _ev(cost=0.100001, team="platform"),
        _ev(cost=0.100001, team="platform"),
        _ev(cost=0.100001, team="platform"),
        # Payments: 3 calls, search: 1 call (the request basis is 3:1).
        _ev(cost=0.2, project="checkout"),
        _ev(cost=0.2, project="checkout"),
        _ev(cost=0.2, team="payments"),
        _ev(cost=0.1, project="ranking", tags="env=prod"),
        # Unattributed spend.
        _ev(cost=0.050001),
    ])
    await _refresh(env)


async def _showback(c, env, **params):
    r = await c.get(SHOWBACK, params={"period": PERIOD, **params}, headers=env["partner"])
    assert r.status_code == 200, r.text
    body = r.json()
    cents = sum(g["cost_cents"] for g in body["data"]) + body["unallocated"]["cost_cents"]
    assert cents == body["total"]["cost_cents"]
    usd = sum(Decimal(g["cost_usd"]) for g in body["data"]) + Decimal(body["unallocated"]["cost_usd"])
    assert usd == Decimal(body["total"]["cost_usd"])
    return body


async def test_showback_applies_fixed_and_proportional_rules(env):
    await _seed_spend(env)
    async with _client() as c:
        before = await _showback(c, env, allocation="none")
        proportional = await _rule(
            c, env, name="platform", position=1,
            source={"type": "team", "id": str(env["platform"])},
            method="proportional", basis="requests", target_type="team",
        )
        fixed = await _rule(
            c, env, name="unallocated", position=2, source={"type": "unallocated"},
            method="fixed", target_type="team",
            targets=[{"id": str(env["payments"]), "percent": 50},
                     {"id": str(env["search"]), "percent": 50}],
        )
        # Disabled and out-of-range rules do nothing.
        await _rule(c, env, name="off", enabled=False, source={"type": "tag", "key": "env", "value": "prod"},
                    method="proportional", target_type="team")
        await _rule(c, env, name="future", starts="2999-01", source={"type": "service", "value": "x"},
                    method="proportional", target_type="team")
        after = await _showback(c, env)
        projects = await _showback(c, env, group_by="project")
        services = await _showback(c, env, group_by="service")

    assert before["meta"]["allocation"] == {"applied": False, "rules": []}
    assert after["total"] == before["total"] | {
        "allocated_in_usd": "0.350004", "allocated_out_usd": "0.350004"
    }
    groups = {g["key"]: g for g in after["data"]}
    pay, srch, plat = str(env["payments"]), str(env["search"]), str(env["platform"])
    # 0.300003 split 3:1 by requests, then 0.050001 split 50/50.
    assert groups[pay]["allocated_in_usd"] == "0.250003"  # 0.225002 + 0.025001
    assert groups[srch]["allocated_in_usd"] == "0.100001"  # 0.075001 + 0.025000
    assert groups[pay]["cost_usd"] == "0.850003"
    assert groups[srch]["cost_usd"] == "0.200001"
    assert groups[plat]["cost_usd"] == "0.000000"
    assert groups[plat]["allocated_out_usd"] == "0.300003"
    assert groups[plat]["requests"] == 3  # counts stay where they were
    assert after["unallocated"]["cost_usd"] == "0.000000"
    assert after["unallocated"]["allocated_out_usd"] == "0.050001"
    assert after["unallocated"]["requests"] == 1
    rules = {r["name"]: r for r in after["meta"]["allocation"]["rules"]}
    assert after["meta"]["allocation"]["applied"] is True
    assert set(rules) == {"platform", "unallocated"}
    assert rules["platform"] | {} == {
        "id": proportional["id"], "name": "platform", "method": "proportional",
        "basis": "requests", "target_type": "team", "status": "applied",
        "allocated_usd": "0.300003",
    }
    assert rules["unallocated"]["id"] == fixed["id"]
    assert rules["unallocated"]["allocated_usd"] == "0.050001"

    # Project view: team targets cannot be shown per project; nothing moves.
    assert {r["status"] for r in projects["meta"]["allocation"]["rules"]} == {"not_applicable"}
    assert projects["total"]["allocated_in_usd"] == "0.000000"
    # Other dimensions are never allocated.
    assert services["meta"]["allocation"] == {"applied": False, "rules": []}
    assert services["data"] == [] and services["unallocated"]["cost_usd"] == before["total"]["cost_usd"]


async def test_project_targets_in_both_views_and_statuses(env):
    await _seed_spend(env)
    async with _client() as c:
        await _rule(
            c, env, name="to projects",
            source={"type": "team", "id": str(env["platform"])},
            method="fixed", target_type="project",
            targets=[{"id": str(env["checkout"]), "percent": 25},
                     {"id": str(env["ranking"]), "percent": 75}],
        )
        await _rule(
            c, env, name="no basis",
            source={"type": "tag", "key": "env", "value": "prod"},
            method="proportional", basis="tokens", target_type="team",
        )
        teams = await _showback(c, env)
        projects = await _showback(c, env, group_by="project")
    by_team = {g["key"]: g for g in teams["data"]}
    # The project's team receives in the team view.
    assert by_team[str(env["payments"])]["allocated_in_usd"] == "0.075001"
    assert by_team[str(env["search"])]["allocated_in_usd"] == "0.225002"
    by_project = {g["key"]: g for g in projects["data"]}
    assert by_project[str(env["checkout"])]["allocated_in_usd"] == "0.075001"
    assert by_project[str(env["ranking"])]["allocated_in_usd"] == "0.225002"
    # In the project view the platform spend left the no-project bucket.
    assert projects["unallocated"]["allocated_out_usd"] == "0.300003"
    statuses = {r["name"]: r["status"] for r in teams["meta"]["allocation"]["rules"]}
    # No token counts were reported: the tag rule has no basis, and the
    # ranking call it claims stays in place.
    assert statuses == {"to projects": "applied", "no basis": "no_basis"}


async def _export(c, env, **params):
    start = (NOW - timedelta(days=1)).isoformat()
    end = (NOW + timedelta(hours=1)).isoformat()
    r = await c.get(
        EXPORT,
        params={"start": start, "end": end, "format": "jsonl", **params},
        headers=env["partner"],
    )
    assert r.status_code == 200, r.text
    return [json.loads(line) for line in r.text.splitlines()]


async def test_focus_export_splits_origin_rows(env):
    await _seed_spend(env)
    async with _client() as c:
        rule = await _rule(
            c, env, name="platform", source={"type": "team", "id": str(env["platform"])},
            method="proportional", basis="requests", target_type="team",
        )
        raw = await _export(c, env, allocation="none")
        rows = await _export(c, env)

    def total(rs, col):
        return sum(Decimal(str(r[col])) for r in rs)

    for col in ("BilledCost", "EffectiveCost", "ListCost", "x_EstimatedCost", "x_RequestCount"):
        assert total(rows, col) == total(raw, col), col
    plat = str(env["platform"])
    origin = [r for r in raw if r["SubAccountId"] == plat]
    allocated = [r for r in rows if r["AllocatedMethodId"]]
    assert len(origin) == 1 and len(allocated) == 2
    assert all(r["AllocatedMethodId"] is None for r in raw)
    # Every platform row in the export is an allocated row now.
    assert {r["SubAccountId"] for r in allocated} == {plat}
    assert [r for r in rows if r["SubAccountId"] == plat] == allocated
    assert total(allocated, "BilledCost") == Decimal(str(origin[0]["BilledCost"]))
    by_target = {r["AllocatedResourceId"]: r for r in allocated}
    pay = by_target[str(env["payments"])]
    assert pay["AllocatedResourceName"] == "payments"
    assert pay["AllocatedMethodId"] == f"ps:allocation-rule:{rule['id']}"
    assert pay["AllocatedMethodDetails"]["Elements"] == [
        {"AllocatedRatio": 0.75, "UsageUnit": "Requests", "UsageQuantity": 3}
    ]
    assert pay["AllocatedMethodDetails"]["x_Period"] == PERIOD
    assert pay["AllocatedTags"] == {
        "ps:allocated_team_id": str(env["payments"]), "ps:allocated_team": "payments"
    }
    assert Decimal(str(pay["BilledCost"])) == Decimal("0.225002")
    assert pay["x_RequestCount"] + by_target[str(env["search"])]["x_RequestCount"] == 3
