"""Budget alerts and spend digests on allocated spend (#347,
collector.budget_basis) against PostgreSQL (PS_TEST_DATABASE_URL).

Fixtures and helpers are those of test_budget_alerts_db.py; allocation rules
are written straight into ``cost_allocation_rules`` (their API is covered in
test_cost_allocation_db.py).
"""

from __future__ import annotations

from datetime import UTC, datetime

from collector import webhooks
from collector.config import settings
from db.models import BudgetNotification, CostAllocationRule, Tenant, UsageRollupState
from sqlalchemy import select, update

from tests.test_budget_alerts_db import (  # noqa: F401 - fixtures and helpers
    _budgets,
    _client,
    _config,
    _events,
    _policy,
    _principal,
    _run,
    _spend,
    _subscribe,
    env,
)

OCT = datetime(2026, 10, 15, tzinfo=UTC)
NOV1 = datetime(2026, 11, 1, 7, tzinfo=UTC)


async def _basis(env, value):  # noqa: F811
    async with env["factory"]() as s:
        t = await s.get(Tenant, env["a"])
        t.settings = {**(t.settings or {}), "budget_spend_basis": value}
        await s.commit()


async def _rule(env, *, source, targets, name="shared", starts=None, ends=None,  # noqa: F811
                target_type="team", method="fixed", basis=None):
    async with env["factory"]() as s:
        r = CostAllocationRule(tenant_id=env["a"], name=name, source=source, method=method,
                               basis=basis, target_type=target_type, targets=targets,
                               starts=starts, ends=ends, created_by="test")
        s.add(r)
        await s.commit()
        return r.id


async def _enable(env, rule_id, enabled):  # noqa: F811
    async with env["factory"]() as s:
        await s.execute(update(CostAllocationRule).where(CostAllocationRule.id == rule_id)
                        .values(enabled=enabled))
        await s.commit()


def _to_data(env, percent="100"):  # noqa: F811
    return [{"id": str(env["data"]), "percent": percent}]


async def test_off_by_default_then_allocated_team_budget(env):  # noqa: F811
    await _subscribe(env, "budget.threshold_crossed")
    await _policy(env, _budgets({"id": "teams", "scope": "team", "subject": "*",
                                 "window": "month", "limit_usd": 100, "mode": "warn"}))
    await _rule(env, source={"type": "unallocated"}, targets=_to_data(env))
    await _spend(env, 85)  # unattributed, allocated to data by the rule
    await _spend(env, 10, team=env["data"])

    run = await _run(env)
    assert run["spend_basis"] == "attributed" and run["crossings"] == 0

    await _basis(env, "allocated")
    run = await _run(env)
    assert run["spend_basis"] == "allocated" and run["crossings"] == 1
    (event,) = await _events(env)
    data = event["data"]
    assert (data["subject"], data["subject_name"], data["threshold"], data["spent"],
            data["basis"]) == (str(env["data"]), "data", "warn", 95.0, "allocated")


async def test_only_month_usd_team_project_budgets_are_allocated(env):  # noqa: F811
    await _subscribe(env, "budget.threshold_crossed")
    await _basis(env, "allocated")
    await _rule(env, source={"type": "unallocated"}, targets=_to_data(env))
    await _policy(env, _budgets(
        # A day window stays attributed (data's own 10 crosses 5).
        {"id": "daily", "scope": "team", "subject": "data", "window": "day",
         "limit_usd": 5, "mode": "warn", "warn_at": 1},
        # A token limit stays attributed (tokens are not moved).
        {"id": "tokens", "scope": "team", "subject": "data", "window": "month",
         "limit_tokens": 100, "mode": "warn", "warn_at": 1},
        # Other scopes stay attributed: unattributed spend has no service.
        {"id": "svc", "scope": "service", "subject": "*", "window": "month",
         "limit_usd": 1, "mode": "warn", "warn_at": 1},
    ))
    # The team's own policy: its whole spend, allocated.
    await _policy(env, _budgets({"id": "cap", "scope": "global", "window": "month",
                                 "limit_usd": 90, "mode": "block", "warn_at": 1}),
                  scope="team", team_id=env["data"])
    await _spend(env, 85)
    await _spend(env, 10, team=env["data"], service="etl", tokens=150)

    await _run(env)
    got = sorted((e["data"]["budget_id"], e["data"]["basis"], e["data"]["spent"])
                 for e in await _events(env))
    assert got == [
        ("cap", "allocated", 95.0),
        ("daily", "attributed", 10.0),
        ("svc", "attributed", 10.0),
        ("tokens", "attributed", 150.0),
    ]


async def test_rule_edits_and_basis_switch_never_refire(env):  # noqa: F811
    await _subscribe(env, "budget.threshold_crossed")
    await _basis(env, "allocated")
    await _policy(env, _budgets({"id": "data", "scope": "team", "subject": "data",
                                 "window": "month", "limit_usd": 100, "mode": "warn"}))
    rule = await _rule(env, source={"type": "unallocated"}, targets=_to_data(env))
    await _spend(env, 75)
    await _spend(env, 10, team=env["data"])
    assert (await _run(env))["crossings"] == 1  # warn at 85

    # Disabling the rule lowers the allocated spend: the alert stays sent.
    await _enable(env, rule, False)
    assert (await _run(env))["crossings"] == 0
    # Re-enabling it, or going back to attributed spend, sends nothing again.
    await _enable(env, rule, True)
    assert (await _run(env))["crossings"] == 0
    await _basis(env, "attributed")
    await _spend(env, 75, team=env["data"])  # attributed 85: warn already sent
    assert (await _run(env))["crossings"] == 0
    # A new threshold is reported as usual.
    await _spend(env, 20, team=env["data"])
    assert (await _run(env))["crossings"] == 1
    assert sorted(e["data"]["threshold"] for e in await _events(env)) == ["exceeded", "warn"]
    async with env["factory"]() as s:
        assert len((await s.execute(select(BudgetNotification))).scalars().all()) == 2


async def test_month_boundaries(env):  # noqa: F811
    await _subscribe(env, "budget.threshold_crossed")
    await _basis(env, "allocated")
    await _policy(env, _budgets({"id": "data", "scope": "team", "subject": "data",
                                 "window": "month", "limit_usd": 100, "mode": "warn"}))
    # A rule that ended last month does not move this month's spend, and
    # last month's spend is not in this month's window.
    await _rule(env, source={"type": "unallocated"}, targets=_to_data(env), ends="2026-10")
    await _spend(env, 500, day=OCT)
    await _spend(env, 500)
    await _spend(env, 10, team=env["data"])
    assert (await _run(env))["crossings"] == 0
    # From the 1st of the next month the rule's months decide again.
    await _rule(env, name="from-dec", source={"type": "unallocated"},
                targets=_to_data(env), starts="2026-12")
    dec = datetime(2026, 12, 2, 12, tzinfo=UTC)
    await _spend(env, 90, day=dec)
    async with env["factory"]() as s:
        await s.execute(update(UsageRollupState).values(watermark=dec))
        await s.commit()
    run = await _run(env, now=dec)
    assert run["crossings"] == 1
    (event,) = await _events(env)
    assert (event["data"]["period"], event["data"]["spent"]) == ("2026-12", 90.0)


async def test_digests_on_allocated_spend(env):  # noqa: F811
    await _subscribe(env, "spend.digest", "spend.team_digest")
    await _basis(env, "allocated")
    await _principal(env, "lead@example.com", team=env["data"])
    await _rule(env, source={"type": "team", "id": str(env["platform"])},
                targets=[{"id": str(env["data"]), "percent": "50"},
                         {"id": str(env["platform"]), "percent": "50"}])
    await _spend(env, 10.00, day=OCT, team=env["platform"], project=env["api"],
                 service="billing")
    await _spend(env, 5.00, day=OCT, team=env["data"], service="etl")
    await _spend(env, 1.01, day=OCT)
    async with env["factory"]() as s:
        await s.execute(update(UsageRollupState).values(watermark=NOV1))
        await s.commit()
    run = await _run(env, now=NOV1)
    assert (run["digest"], run["team_digests_sent"]) == ("sent", 2)

    (tenant,) = await _events(env, webhooks.SPEND_DIGEST)
    data = tenant["data"]
    assert data["basis"] == "allocated"
    assert {k: g["basis"] for k, g in data["groups"].items()} == {
        "team": "allocated", "project": "allocated", "service": "attributed",
        "tag:env": "attributed"}
    team = data["groups"]["team"]
    assert team["allocation"]["applied"] is True
    teams = {x["name"]: (x["cost_cents"], x["allocated_in_usd"], x["allocated_out_usd"])
             for x in team["data"]}
    assert teams == {"platform": (500, "5.000000", "10.000000"),
                     "data": (1000, "5.000000", "0.000000")}
    for g in data["groups"].values():
        assert sum(x["cost_cents"] for x in g["data"]) + g["unallocated"]["cost_cents"] == 1601
    assert "allocation" not in data["groups"]["service"]

    events = {e["data"]["team"]["name"]: e["data"]
              for e in await _events(env, webhooks.SPEND_TEAM_DIGEST)}
    d = events["data"]
    assert d["basis"] == "allocated"
    assert d["allocated"] == {"cost_usd": "10.000000", "cost_cents": 1000,
                              "allocated_in_usd": "5.000000", "allocated_out_usd": "0.000000"}
    assert d["cost_cents_in_tenant_digest"] == 1000
    # The team's own breakdown stays attributed.
    assert d["total"]["cost_cents"] == 500
    assert events["platform"]["allocated"]["cost_cents"] == 500


async def test_operator_setting_is_validated(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "admin_token", "op-secret-token")
    monkeypatch.setattr(settings, "admin_require_scoped_tokens", False)
    op = {"Authorization": "Bearer op-secret-token"}
    url = f"/api/v1/operator/tenants/{env['a']}"
    async with _client() as c:
        bad = await c.patch(url, headers=op, json={"settings": {"budget_spend_basis": "net"}})
        assert bad.status_code == 400 and "budget_spend_basis" in bad.text
        ok = await c.patch(url, headers=op,
                           json={"settings": {"budget_spend_basis": "allocated"}})
        assert ok.status_code == 200, ok.text
        assert ok.json()["settings"]["budget_spend_basis"] == "allocated"

