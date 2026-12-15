"""Spend anomalies per end user (#347) against PostgreSQL.

Tenant A has team ``platform`` (project ``api``) and team ``data``
(project ``etl``). Users are the salted hashes on the events. On DAY,
``SPIKE`` (all in platform/api) jumps from about 20 to 80, which also
lifts ``api`` and ``platform``; ``NOTEAM`` (no team) jumps from 15 to 60;
``STEADY`` (data/etl) stays at 30; ``SMALL`` jumps tenfold but stays under
the spend floor. Spend without a user is steady and never grouped. The
spike's events also carry a raw id, which must never reach an alert.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from collector import audit_trail, spend_anomalies, user_erasure, webhooks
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
SPIKE, NOTEAM, STEADY, SMALL = ("a" * 64, "b" * 64, "c" * 64, "d" * 64)
RAW = "alice@example.com"
ON = {"spend_anomaly": {"per_user": True}}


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
        etl = Project(tenant_id=a.id, team_id=data.id, name="etl")
        asset = AIAsset(tenant_id=a.id, vendor="openai", model="gpt-4o",
                        use_case_name="svc", discovery_source=["sdk"])
        s.add_all([api, etl, asset])
        await s.flush()

        def ev(day, cost, user=None, team=None, project=None, raw=None):
            return AIUsageEvent(
                tenant_id=a.id, asset_id=asset.id, source="sdk", timestamp=_at(day),
                cost=Decimal(str(cost)), user_id_hash=user, user_id_raw=raw,
                team_id=team.id if team else None, project_id=project.id if project else None,
            )

        rows = []
        for i in range(1, 29):
            d = DAY - timedelta(days=i)
            jitter = (i % 3) * 0.5
            rows += [
                ev(d, 20 + jitter, SPIKE, platform, api, raw=RAW),
                ev(d, 15 - jitter, NOTEAM),
                ev(d, 30, STEADY, data, etl),
                ev(d, 0.5, SMALL, data, etl),
                ev(d, 50),  # no user
            ]
        rows += [
            ev(DAY, 80, SPIKE, platform, api, raw=RAW),
            ev(DAY, 60, NOTEAM),
            ev(DAY, 30, STEADY, data, etl),
            ev(DAY, 5, SMALL, data, etl),
            ev(DAY, 50),
        ]
        s.add_all(rows)

        pa = PartnerCredential(tenant_id=a.id, partner_name="pa", client_id="pa-client",
                               client_secret_hash=hash_secret("x"), scopes=SCOPES,
                               is_active="true")
        lead = Principal(tenant_id=a.id, kind="user", email="lead@example.com",
                         display_name="lead")
        s.add_all([pa, lead])
        await s.flush()
        s.add(Membership(tenant_id=a.id, principal_id=lead.id, team_id=platform.id,
                         role="owner", created_by="test"))
        await s.commit()

    token, _ = issue_access_token(a.id, pa.id, pa.client_id, SCOPES)
    return {
        "factory": factory, "a": a.id, "pa": pa.id,
        "h_pa": {"Authorization": f"Bearer {token}"},
        "platform": platform.id, "data": data.id, "api": api.id, "lead": lead.id,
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


async def _alerts(env, group_by=None) -> list[SpendAlert]:
    async with env["factory"]() as s:
        stmt = select(SpendAlert).order_by(SpendAlert.group_by, SpendAlert.group_key)
        if group_by:
            stmt = stmt.where(SpendAlert.group_by == group_by)
        return list((await s.execute(stmt)).scalars().all())


async def _subscribe(env):
    async with _client() as c:
        resp = await c.post("/api/v1/admin/webhooks/subscriptions", headers=H_A, json={
            "partner_id": str(env["pa"]), "url": URL, "event_types": ["spend.anomaly"]})
        assert resp.status_code == 201, resp.text
        return resp.json()["secret"]


async def test_off_by_default(env):
    run = await _run(env)
    assert run["group_bys"] == ["use_case"] and run["users_not_judged"] == 0
    assert [a.group_by for a in await _alerts(env)] == ["use_case"]


async def test_user_alerts_by_hash_with_the_users_team(env):
    await _settings(env, ON)
    run = await _run(env)
    assert run["group_bys"] == ["use_case", "user"]
    # svc; SPIKE, NOTEAM, STEADY (SMALL is under the floor).
    assert run["groups_checked"] == 4
    assert (run["alerts_created"], run["users_not_judged"]) == (3, 0)
    users = {a.group_key: a for a in await _alerts(env, "user")}
    assert set(users) == {SPIKE, NOTEAM}
    assert (users[SPIKE].team_id, users[SPIKE].project_id) == (env["platform"], None)
    assert users[SPIKE].observed_cost == Decimal("80.000000")
    assert users[NOTEAM].team_id is None
    # Never the id as sent.
    assert all(RAW not in (a.group_key or "") for a in await _alerts(env))


async def test_user_alert_is_not_suppressed_by_its_team_or_project(env):
    await _settings(env, {"spend_anomaly": {"per_user": True, "team_project": True}})
    run = await _run(env)
    assert run["group_bys"] == ["use_case", "project", "team", "user"]
    # platform's spike is api's (suppressed as before); SPIKE's user alert
    # is raised all the same.
    assert run["alerts_suppressed"] == 1
    by_group = {}
    for a in await _alerts(env):
        by_group.setdefault(a.group_by, []).append(a.group_key)
    assert by_group == {
        "use_case": ["svc"], "project": [str(env["api"])], "user": [SPIKE, NOTEAM],
    }


async def test_cap_on_users_judged(env):
    await _settings(env, {"spend_anomaly": {"per_user": True, "per_user_max_users": 1}})
    run = await _run(env)
    # Only the day's biggest spender (SPIKE, 80) is judged; NOTEAM (60) and
    # STEADY (30) are over the floor but past the cap.
    assert run["users_not_judged"] == 2
    assert [a.group_key for a in await _alerts(env, "user")] == [SPIKE]


async def test_spend_floor(env):
    await _settings(env, {"spend_anomaly": {"per_user": True, "per_user_min_spend_usd": 0}})
    await _run(env)
    assert {a.group_key for a in await _alerts(env, "user")} == {SPIKE, NOTEAM, SMALL}
    await _settings(env, {"spend_anomaly": {"per_user": True, "per_user_min_spend_usd": 70}})
    async with env["factory"]() as s:
        await s.execute(SpendAlert.__table__.delete())
        await s.commit()
    await _run(env)
    assert [a.group_key for a in await _alerts(env, "user")] == [SPIKE]


async def test_rerun_is_idempotent(env):
    await _settings(env, ON)
    await _subscribe(env)
    first = await _run(env)
    second = await _run(env)
    assert first["webhooks_queued"] == 3
    assert (second["alerts_created"], second["webhooks_queued"]) == (0, 0)
    async with env["factory"]() as s:
        assert len((await s.execute(select(WebhookDelivery))).scalars().all()) == 3


async def test_webhook_names_the_hash_and_the_team_owners(env):
    await _settings(env, ON)
    secret = await _subscribe(env)
    await _run(env)
    requests: list[httpx.Request] = []

    def handler(request):
        requests.append(request)
        return httpx.Response(204)

    run = await webhooks.deliver_due(env["factory"], transport=httpx.MockTransport(handler))
    assert run.succeeded == 3
    by_key = {}
    for req in requests:
        assert webhooks.verify_signature(secret, req.content,
                                         req.headers[webhooks.SIGNATURE_HEADER])
        assert RAW.encode() not in req.content
        data = json.loads(req.content)["data"]
        by_key[data["alert"]["group_key"]] = data
    spike = by_key[SPIKE]
    assert spike["alert"]["group_by"] == "user"
    assert spike["alert"]["user_id_hash"] == SPIKE
    assert spike["alert"]["team_id"] == str(env["platform"])
    assert spike["team"] == {"id": str(env["platform"]), "name": "platform"}
    assert spike["project"] is None
    assert [o["email"] for o in spike["owners"]] == ["lead@example.com"]
    noteam = by_key[NOTEAM]
    assert (noteam["team"], noteam["owners"]) == (None, [])
    assert by_key["svc"]["alert"]["user_id_hash"] is None


async def test_partner_filters(env):
    await _settings(env, ON)
    await _run(env)

    async def keys(**params):
        async with _client() as c:
            resp = await c.get("/partner/v1/spend-alerts", headers=env["h_pa"],
                               params={k: str(v) for k, v in params.items()})
            assert resp.status_code == 200, resp.text
            return sorted((a["group_by"], a["group_key"]) for a in resp.json()["data"])

    assert await keys(group_by="user") == [("user", SPIKE), ("user", NOTEAM)]
    assert await keys(user_id_hash=SPIKE) == [("user", SPIKE)]
    assert await keys(user_id_hash=STEADY) == []
    assert await keys(team_id=env["platform"]) == [("user", SPIKE)]
    async with _client() as c:
        for bad in ("A" * 64, "abc", RAW):
            resp = await c.get("/partner/v1/spend-alerts", headers=env["h_pa"],
                               params={"user_id_hash": bad})
            assert resp.status_code == 422, bad


async def test_erasing_the_user_deletes_their_alerts_and_outbox_rows(env):
    await _settings(env, ON)
    await _subscribe(env)
    await _run(env)
    async with env["factory"]() as s:
        result = await user_erasure.erase_user(
            s, env["a"], user_id_hash=SPIKE, actor=audit_trail.system_actor("test")
        )
    assert (result.rows_erased["spend_alerts"], result.rows_erased["webhook_deliveries"]) == (1, 1)
    remaining = sorted((a.group_by, a.group_key) for a in await _alerts(env))
    assert remaining == [("use_case", "svc"), ("user", NOTEAM)]
    async with env["factory"]() as s:
        payloads = (await s.execute(select(WebhookDelivery.payload))).scalars().all()
    assert len(payloads) == 2 and SPIKE not in json.dumps(payloads)


async def test_operator_validates_the_new_fields(env, monkeypatch):
    monkeypatch.setattr(settings, "admin_token", TOKEN)
    op = {"Authorization": f"Bearer {TOKEN}"}
    async with _client() as c:
        for bad in ({"per_user": "yes"}, {"per_user_min_spend_usd": -1},
                    {"per_user_max_users": 0}, {"per_user_max_users": 1001}):
            resp = await c.patch(f"/api/v1/operator/tenants/{env['a']}", headers=op,
                                 json={"settings": {"spend_anomaly": bad}})
            assert resp.status_code == 400, resp.text
        ok = await c.patch(f"/api/v1/operator/tenants/{env['a']}", headers=op,
                           json={"settings": ON})
        assert ok.status_code == 200, ok.text
        assert ok.json()["settings"]["spend_anomaly"] == {"per_user": True}
