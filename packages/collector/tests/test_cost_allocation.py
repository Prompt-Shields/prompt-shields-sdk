"""Shared-cost allocation rules (#347) without a database: the exact split,
percentages, the monthly plan (claims, proportional weights, statuses), the
FOCUS row split (summable columns add up to the origin, Allocated* columns
as FOCUS 1.3+ defines them) and rule body validation."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from collector import cost_allocation as ca
from collector import focus_export as fx
from collector.cost_allocation_api import RuleBody
from pydantic import ValidationError

PLATFORM = uuid.UUID("00000000-0000-0000-0000-00000000000a")
PAY = uuid.UUID("00000000-0000-0000-0000-00000000000b")
SEARCH = uuid.UUID("00000000-0000-0000-0000-00000000000c")
CHECKOUT = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
MONTH = "2026-11"


def _rule(
    *,
    source,
    method="fixed",
    basis=None,
    target_type="team",
    targets=(),
    starts=None,
    ends=None,
    name="r",
) -> ca.Rule:
    return ca.Rule(
        id=uuid.uuid4(),
        name=name,
        source=source,
        method=method,
        basis=basis,
        target_type=target_type,
        targets=tuple(targets),
        starts=starts,
        ends=ends,
    )


def _cell(team=None, project=None, cost="0", requests=0, tokens=0, service=None, tags=None):
    return ca.Cell(
        team_id=team,
        project_id=project,
        service=service,
        tags=tags,
        cost=ca.to_micro(Decimal(cost)),
        requests=requests,
        tokens_in=tokens,
    )


def test_split_is_exact_and_deterministic():
    assert ca.split(100, [1, 1, 1]) == [34, 33, 33]
    assert ca.split(-100, [1, 1, 1]) == [-34, -33, -33]
    assert ca.split(1, [600_000, 400_000]) == [1, 0]
    assert ca.split(0, [5, 5]) == [0, 0]
    assert ca.split(7, []) == []
    for amount in (0, 1, 999_999, 123_456_789):
        assert sum(ca.split(amount, [3, 7, 11, 13])) == amount


def test_percent_units():
    assert ca.percent_units("33.3333") == 333_333
    assert ca.percent_units(100) == ca.HUNDRED_PERCENT
    for bad in ("0", "-1", "100.0001", "1.00001", "abc", "NaN", "Infinity"):
        assert ca.percent_units(bad) is None, bad
    assert ca.format_percent(250_000) == "25"
    assert ca.format_percent(333_333) == "33.3333"


def test_rule_matching_and_months():
    tag = _rule(source={"type": "tag", "key": "env", "value": "shared"}, starts="2026-10", ends="2026-11")
    assert tag.matches(None, None, None, {"env": "shared"})
    assert not tag.matches(None, None, None, {"env": "prod"})
    assert not tag.matches(None, None, None, None)
    assert tag.active_in("2026-10") and tag.active_in("2026-11")
    assert not tag.active_in("2026-09") and not tag.active_in("2026-12")
    assert not tag.usable([]) and tag.usable(["env"])
    un = _rule(source={"type": "unallocated"})
    assert un.matches(None, None, None, None) and not un.matches(PAY, None, None, None)
    svc = _rule(source={"type": "service", "value": "batch"})
    assert svc.matches(PAY, None, "batch", None) and not svc.matches(PAY, None, "api", None)
    team = _rule(source={"type": "team", "id": str(PLATFORM)})
    assert team.matches(PLATFORM, None, None, None) and not team.matches(PAY, None, None, None)
    proj = _rule(source={"type": "project", "id": str(CHECKOUT)})
    assert proj.matches(PAY, CHECKOUT, None, None) and not proj.matches(PAY, None, None, None)


def test_plan_fixed_and_proportional_weights_exclude_moved_spend():
    platform = _rule(
        source={"type": "team", "id": str(PLATFORM)},
        method="proportional",
        basis="requests",
    )
    cells = [
        _cell(PLATFORM, cost="9", requests=500),  # the source: claimed
        _cell(PAY, cost="1", requests=30),
        _cell(SEARCH, cost="1", requests=10),
        _cell(None, cost="2", requests=99),  # no team: no weight
    ]
    plan = ca.plan_month(MONTH, [platform], cells, [])
    rp = plan.plans[platform.id]
    assert rp.status == ca.APPLIED
    assert [(s.target_id, s.weight) for s in rp.shares] == [(PAY, 30), (SEARCH, 10)]
    assert rp.ratios == [750_000, 250_000]
    assert sum(rp.ratios) == ca.RATIO_UNITS

    fixed = _rule(
        source={"type": "unallocated"},
        targets=[(PAY, 333_333), (SEARCH, 666_667)],
    )
    plan = ca.plan_month(MONTH, [fixed], cells, [])
    assert [s.weight for s in plan.plans[fixed.id].shares] == [333_333, 666_667]


def test_plan_statuses():
    no_basis = _rule(
        source={"type": "team", "id": str(PLATFORM)},
        method="proportional",
        basis="tokens",
        targets=[(PAY, None)],
    )
    tag = _rule(source={"type": "tag", "key": "env", "value": "x"}, targets=[(PAY, ca.HUNDRED_PERCENT)])
    later = _rule(source={"type": "unallocated"}, targets=[(PAY, ca.HUNDRED_PERCENT)], starts="2027-01")
    plan = ca.plan_month(MONTH, [no_basis, tag, later], [_cell(PAY, cost="1")], [])
    assert plan.plans[no_basis.id].status == ca.NO_BASIS
    assert plan.plans[tag.id].status == ca.TAG_KEY_NOT_KEPT
    assert later.id not in plan.plans
    # A tag rule whose key is not kept never claims a row.
    assert plan.claim(None, None, None, {"env": "x"}) is None


def test_first_matching_rule_claims_a_row_once():
    first = _rule(source={"type": "tag", "key": "env", "value": "shared"}, targets=[(PAY, ca.HUNDRED_PERCENT)])
    second = _rule(source={"type": "team", "id": str(PLATFORM)}, targets=[(SEARCH, ca.HUNDRED_PERCENT)])
    plan = ca.plan_month(MONTH, [first, second], [], ["env"])
    assert plan.claim(PLATFORM, None, None, {"env": "shared"}) is first
    assert plan.claim(PLATFORM, None, None, {"env": "prod"}) is second


def _focus(**over):
    agg = {
        "bucket": datetime(2026, 11, 5),
        "asset_id": uuid.uuid4(),
        "vendor": "openai",
        "use_case_name": "support",
        "business_unit": "ops",
        "environment": "prod",
        "region": None,
        "model": "gpt-4o",
        "provider": "openai",
        "requests": 7,
        "cost": Decimal("0.100001"),
        "list_cost": Decimal("0.200003"),
        "tokens_in": 1001,
        "tokens_out": 333,
        "tokens_reported": 14,
        "team_id": PLATFORM,
        "team_name": "platform",
        "project_id": None,
        "project_name": None,
        "calling_service": "api",
        "tags": {"env": "prod"},
    }
    agg.update(over)
    row = fx.focus_row(
        agg,
        tenant_id=uuid.uuid4(),
        tenant_name="Acme",
        window_start=datetime(2026, 11, 1, tzinfo=UTC),
        window_end=datetime(2026, 12, 1, tzinfo=UTC),
        granularity="day",
        cost_mode="estimated",
    )
    return row, agg


SUMMABLE = (
    "BilledCost",
    "EffectiveCost",
    "ListCost",
    "ContractedCost",
    "x_EstimatedCost",
    "PricingQuantity",
    "ConsumedQuantity",
    "x_RequestCount",
    "x_InputTokens",
    "x_OutputTokens",
)


def test_export_split_adds_up_and_fills_allocated_columns():
    rule = _rule(
        name="platform share",
        source={"type": "team", "id": str(PLATFORM)},
        targets=[(PAY, 333_333), (SEARCH, 333_333), (CHECKOUT, 333_334)],
        target_type="project",
    )
    plan = ca.plan_month(MONTH, [rule], [], [])
    allocator = ca.ExportAllocator(
        {MONTH: plan},
        {},
        {PAY: ("pay-api", PLATFORM, "platform"), SEARCH: ("search-ui", PLATFORM, "platform")},
    )
    origin, raw = _focus()
    parts = allocator.split_row(origin, raw)
    assert len(parts) == 3
    for col in SUMMABLE:
        assert sum(p[col] for p in parts) == origin[col], col
    for p in parts:
        assert list(p) == list(fx.COLUMNS)
        assert p["PricingQuantity"] == p["x_InputTokens"] + p["x_OutputTokens"]
        # Dimensions are the origin's.
        for col in ("SubAccountId", "ResourceId", "SkuId", "Tags", "ChargeDescription"):
            assert p[col] == origin[col]
        assert p["AllocatedMethodId"] == f"ps:allocation-rule:{rule.id}"
        details = p["AllocatedMethodDetails"]
        assert details["x_RuleName"] == "platform share"
        assert details["x_Method"] == "fixed" and details["x_Period"] == MONTH
        assert set(p["AllocatedTags"]) & set(p["Tags"]) == set()
    assert sum(Decimal(str(p["AllocatedMethodDetails"]["Elements"][0]["AllocatedRatio"])) for p in parts) == 1
    by_id = {p["AllocatedResourceId"]: p for p in parts}
    assert by_id[str(PAY)]["AllocatedResourceName"] == "pay-api"
    assert by_id[str(PAY)]["AllocatedTags"] == {
        "ps:allocated_project_id": str(PAY),
        "ps:allocated_project": "pay-api",
        "ps:allocated_team_id": str(PLATFORM),
        "ps:allocated_team": "platform",
    }
    # A target without a name any more is named by its id.
    assert by_id[str(CHECKOUT)]["AllocatedResourceName"] == str(CHECKOUT)
    # The CSV and JSON Lines forms serialize the JSON columns.
    line = json.loads(fx.serialize_jsonl(parts[:1]))
    assert line["AllocatedMethodDetails"]["Elements"][0]["AllocatedRatio"] == 0.333333
    assert "ps:allocated_project" in fx.serialize_csv(parts[:1], header=False)


def test_export_proportional_details_and_rows_left_alone():
    rule = _rule(source={"type": "team", "id": str(PLATFORM)}, method="proportional", basis="cost")
    cells = [_cell(PAY, cost="3"), _cell(SEARCH, cost="1")]
    allocator = ca.ExportAllocator({MONTH: ca.plan_month(MONTH, [rule], cells, [])}, {PAY: "payments"}, {})
    origin, raw = _focus()
    parts = allocator.split_row(origin, raw)
    element = parts[0]["AllocatedMethodDetails"]["Elements"][0]
    assert element == {"AllocatedRatio": 0.75, "UsageUnit": "USD", "UsageQuantity": 3.0}
    assert parts[0]["AllocatedTags"] == {"ps:allocated_team_id": str(PAY), "ps:allocated_team": "payments"}
    assert sum(p["BilledCost"] for p in parts) == origin["BilledCost"]
    # Another team's row, and a row in a month without a plan, are unchanged.
    other, other_raw = _focus(team_id=PAY)
    assert allocator.split_row(other, other_raw) == [other]
    late, late_raw = _focus(bucket=datetime(2026, 12, 1))
    assert allocator.split_row(late, late_raw) == [late]


def _body(**over):
    body = {
        "name": "platform",
        "source": {"type": "team", "id": str(PLATFORM)},
        "method": "fixed",
        "target_type": "team",
        "targets": [{"id": str(PAY), "percent": 60}, {"id": str(SEARCH), "percent": "40"}],
    }
    body.update(over)
    return body


def test_rule_body_validation():
    ok = RuleBody.model_validate(_body())
    assert ok.stored_targets() == [{"id": str(PAY), "percent": "60"}, {"id": str(SEARCH), "percent": "40"}]
    prop = RuleBody.model_validate(_body(method="proportional", targets=[]))
    assert prop.basis == "cost"
    bad = [
        _body(targets=[{"id": str(PAY), "percent": 60}]),  # not 100
        _body(targets=[{"id": str(PAY), "percent": "60.00001"}, {"id": str(SEARCH), "percent": "39.99999"}]),
        _body(targets=[{"id": str(PAY), "percent": 50}, {"id": str(PAY), "percent": 50}]),
        _body(targets=[]),
        _body(basis="cost"),
        _body(method="proportional"),  # percent on a proportional rule
        _body(targets=[{"id": str(PLATFORM), "percent": 100}]),  # its own source
        _body(source={"type": "team"}),
        _body(source={"type": "unallocated", "id": str(PAY)}),
        _body(source={"type": "tag", "key": "ps:x", "value": "y"}),
        _body(source={"type": "tag", "key": "env", "value": "a,b"}),
        _body(source={"type": "service", "value": " "}),
        _body(starts="2026-12", ends="2026-11"),
        _body(starts="2026-13"),
        _body(extra=1),
    ]
    for body in bad:
        with pytest.raises(ValidationError):
            RuleBody.model_validate(body)
