"""Spend anomalies per team and per project (#347) against PostgreSQL.

Tenant A has two teams: ``platform`` (projects ``api`` and ``web``) and
``data`` (projects ``etl`` and ``tiny``). On DAY, ``api`` spikes (which
also lifts ``platform``), ``data`` spikes on spend that names the team but
no project, and ``tiny`` jumps tenfold but stays under the spend floor.
Spend that names no team is steady and never grouped.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from collector import spend_anomalies, webhooks
from collector.app import app
from collector.config import settings
from collector.partner_auth import hash_secret, issue_access_token
from db.models import (
    AIAsset,
    AIUsageEvent,
    Membership,
    PartnerCredential,
    Principal,
    Project,
    SpendAlert,
    Team,
    Tenant,
    WebhookDelivery,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

H_A = {"Authorization": "Bearer ps-test-key-12345"}
DAY = date(2026, 3, 15)
NOW = datetime(2026, 3, 16, 2, 0, tzinfo=UTC)
URL = "https://hooks.partner.example/spend"
TOKEN = "op-secret-token"
SCOPES = ["spend-alerts:read"]
ON = {"spend_anomaly": {"team_project": True}}


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(settings, "webhook_secret_key", "s" * 40)
    monkeypatch.setattr(settings, "webhook_secret_keys", "")
    monkeypatch.setattr(settings, "rate_limit_per_minute", 0)

    async def public(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(webhooks, "_resolve_host", public)


def _at(day: date, hour: int = 12) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


@pytest.fixture
async def env(seeded_db):
    factory = async_sessionmaker(seeded_db, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        a = (await s.execute(select(Tenant))).scalar_one()
        platform = Team(tenant_id=a.id, name="platform")
        data = Team(tenant_id=a.id, name="data")
        s.add_all([platform, data])
        await s.flush()
        api = Project(tenant_id=a.id, team_id=platform.id, name="api")
        web = Project(tenant_id=a.id, team_id=platform.id, name="web")
        etl = Project(tenant_id=a.id, team_id=data.id, name="etl")
        tiny = Project(tenant_id=a.id, team_id=data.id, name="tiny")
        asset = AIAsset(tenant_id=a.id, vendor="openai", model="gpt-4o",
                        use_case_name="svc", discovery_source=["sdk"])
        s.add_all([api, web, etl, tiny, asset])
        await s.flush()

        def ev(day, cost, team=None, project=None, hour=12):
            return AIUsageEvent(
                tenant_id=a.id, asset_id=asset.id, source="sdk", timestamp=_at(day, hour),
                cost=Decimal(str(cost)), team_id=team.id if team else None,
                project_id=project.id if project else None,
            )

        rows = []
        for i in range(1, 29):
            d = DAY - timedelta(days=i)
            jitter = (i % 3) * 0.5
            rows += [
                ev(d, 20 + jitter, platform, api),
                ev(d, 15, platform, web),
                ev(d, 30 - jitter, data, etl),
                ev(d, 0.5, data, tiny),
                ev(d, 10, data),  # the team, no project
                ev(d, 50),  # unattributed
            ]
        rows += [
            ev(DAY, 80, platform, api),
            ev(DAY, 15, platform, web),
            ev(DAY, 30, data, etl),
            ev(DAY, 5, data, tiny),
            ev(DAY, 100, data),
            ev(DAY, 50),
        ]
        s.add_all(rows)

        pa = PartnerCredential(tenant_id=a.id, partner_name="pa", client_id="pa-client",
                               client_secret_hash=hash_secret("x"), scopes=SCOPES,
                               is_active="true")
        s.add(pa)
        await s.flush()

        async def principal(email, *, team=None, project=None, role="owner", disabled=False):
            p = Principal(tenant_id=a.id, kind="user", email=email,
                          display_name=email.split("@")[0],
                          disabled_at=NOW if disabled else None)
            s.add(p)
            await s.flush()
            s.add(Membership(tenant_id=a.id, principal_id=p.id, team_id=team,
                             project_id=project, role=role, created_by="test"))
            return p.id

        lead = await principal("lead@example.com", team=platform.id)
        await principal("dev@example.com", team=platform.id, role="member")
        await principal("gone@example.com", team=platform.id, disabled=True)
        await principal("api-owner@example.com", team=platform.id, project=api.id)
        data_lead = await principal("data-lead@example.com", team=data.id)
        await s.commit()

    token, _ = issue_access_token(a.id, pa.id, pa.client_id, SCOPES)
    return {
        "factory": factory, "a": a.id, "pa": pa.id,
        "h_pa": {"Authorization": f"Bearer {token}"},
        "platform": platform.id, "data": data.id,
        "api": api.id, "web": web.id, "etl": etl.id, "tiny": tiny.id,
        "lead": lead, "data_lead": data_lead,
    }


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _settings(env, value):
    async with env["factory"]() as s:
        await s.execute(update(Tenant).where(Tenant.id == env["a"]).values(settings=value))
        await s.commit()


async def _run(env):
    summary = await spend_anomalies.run_all_tenants(
        env["factory"], day=DAY, now=NOW, list_factory=env["factory"]
    )
    (run,) = summary["tenants"][str(env["a"])]
    return run


async def _alerts(env) -> dict[str, SpendAlert]:
    async with env["factory"]() as s:
        rows = (await s.execute(select(SpendAlert))).scalars().all()
    by_group = {r.group_by: r for r in rows}
    assert len(by_group) == len(rows)  # at most one alert per grouping here
    return by_group


async def _subscribe(env):
    async with _client() as c:
        resp = await c.post("/api/v1/admin/webhooks/subscriptions", headers=H_A, json={
            "partner_id": str(env["pa"]), "url": URL, "event_types": ["spend.anomaly"]})
        assert resp.status_code == 201, resp.text
        return resp.json()["secret"]


async def test_off_by_default(env):
    run = await _run(env)
    assert run["group_bys"] == ["use_case"] and run["alerts_suppressed"] == 0
    alerts = await _alerts(env)
    assert list(alerts) == ["use_case"]
    assert (alerts["use_case"].team_id, alerts["use_case"].project_id) == (None, None)


async def test_team_and_project_alerts(env):
    await _settings(env, ON)
    run = await _run(env)
    assert run["group_bys"] == ["use_case", "project", "team"]
    # svc; api, web, etl (tiny is under the floor); platform, data.
    assert run["groups_checked"] == 6
    assert (run["alerts_created"], run["alerts_suppressed"]) == (3, 1)

    alerts = await _alerts(env)
    assert set(alerts) == {"use_case", "project", "team"}
    project = alerts["project"]
    assert project.group_key == str(env["api"])
    assert (project.project_id, project.team_id) == (env["api"], env["platform"])
    assert project.observed_cost == Decimal("80.000000")
    # platform's spike is api's: not raised again for the team. data's is
    # not a project's, so it is.
    team = alerts["team"]
    assert (team.group_key, team.team_id, team.project_id) == (str(env["data"]), env["data"], None)
    assert team.observed_cost == Decimal("135.000000")


async def test_rerun_is_idempotent_and_suppresses_the_same(env):
    await _settings(env, ON)
    await _subscribe(env)
    first = await _run(env)
    second = await _run(env)
    assert first["webhooks_queued"] == 3
    assert (second["alerts_created"], second["webhooks_queued"]) == (0, 0)
    assert second["alerts_suppressed"] == 1
    async with env["factory"]() as s:
        assert len((await s.execute(select(SpendAlert))).scalars().all()) == 3
        assert len((await s.execute(select(WebhookDelivery))).scalars().all()) == 3


async def test_spend_floor(env):
    await _settings(env, {"spend_anomaly": {"team_project": True,
                                            "team_project_min_spend_usd": 0}})
    await _run(env)
    async with env["factory"]() as s:
        keys = set((await s.execute(
            select(SpendAlert.group_key).where(SpendAlert.group_by == "project"))).scalars())
    assert keys == {str(env["api"]), str(env["tiny"])}


async def test_webhook_names_the_team_project_and_owners(env):
    await _settings(env, ON)
    secret = await _subscribe(env)
    await _run(env)
    requests: list[httpx.Request] = []

    def handler(request):
        requests.append(request)
        return httpx.Response(204)

    run = await webhooks.deliver_due(env["factory"], transport=httpx.MockTransport(handler))
    assert run.succeeded == 3
    by_group = {}
    for req in requests:
        assert webhooks.verify_signature(secret, req.content,
                                         req.headers[webhooks.SIGNATURE_HEADER])
        data = json.loads(req.content)["data"]
        by_group[data["alert"]["group_by"]] = data

    api = by_group["project"]
    assert api["alert"]["project_id"] == str(env["api"])
    assert api["alert"]["team_id"] == str(env["platform"])
    assert api["project"] == {"id": str(env["api"]), "name": "api"}
    assert api["team"] == {"id": str(env["platform"]), "name": "platform"}
    # The team's enabled owners only: not members, not disabled
    # principals, not a project's owners.
    assert api["owners"] == [{"principal_id": str(env["lead"]), "email": "lead@example.com",
                              "display_name": "lead"}]

    data_team = by_group["team"]
    assert data_team["project"] is None
    assert data_team["team"] == {"id": str(env["data"]), "name": "data"}
    assert [o["email"] for o in data_team["owners"]] == ["data-lead@example.com"]

    use_case = by_group["use_case"]
    assert (use_case["team"], use_case["project"], use_case["owners"]) == (None, None, [])
    assert use_case["alert"]["team_id"] is None


async def test_partner_filters(env):
    await _settings(env, ON)
    await _run(env)

    async def ids(**params):
        async with _client() as c:
            resp = await c.get("/partner/v1/spend-alerts", headers=env["h_pa"],
                               params={k: str(v) for k, v in params.items()})
            assert resp.status_code == 200, resp.text
            return [(a["group_by"], a["group_key"]) for a in resp.json()["data"]]

    assert await ids(group_by="project") == [("project", str(env["api"]))]
    assert await ids(team_id=env["platform"]) == [("project", str(env["api"]))]
    assert await ids(team_id=env["data"]) == [("team", str(env["data"]))]
    assert await ids(project_id=env["api"]) == [("project", str(env["api"]))]
    assert await ids(project_id=env["web"]) == []
    assert len(await ids()) == 3
    async with _client() as c:
        bad = await c.get("/partner/v1/spend-alerts", headers=env["h_pa"],
                          params={"group_by": "service"})
        assert bad.status_code == 422


async def test_operator_validates_the_new_fields(env, monkeypatch):
    monkeypatch.setattr(settings, "admin_token", TOKEN)
    op = {"Authorization": f"Bearer {TOKEN}"}
    async with _client() as c:
        for bad in ({"team_project": "yes"}, {"team_project_min_spend_usd": -1}):
            resp = await c.patch(f"/api/v1/operator/tenants/{env['a']}", headers=op,
                                 json={"settings": {"spend_anomaly": bad}})
            assert resp.status_code == 400, resp.text
        ok = await c.patch(f"/api/v1/operator/tenants/{env['a']}", headers=op,
                           json={"settings": ON})
        assert ok.status_code == 200, ok.text
        assert ok.json()["settings"]["spend_anomaly"] == {"team_project": True}
