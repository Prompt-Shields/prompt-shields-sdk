"""collector.budget_basis, the pure parts (#347). Database behaviour is in
test_budget_basis_db.py."""

from __future__ import annotations

from collector import budget_alerts, budget_basis


def _rule(scope="team", level="tenant", window="month", unit="usd"):
    return budget_alerts.Rule(
        source="budgets", level=level, level_id=None if level == "tenant" else "x",
        id="b", scope=scope, subject="*", window=window, unit=unit, limit=1.0,
        marks=(("exceeded", 1.0),),
    )


def test_setting_values():
    assert budget_basis.settings_errors(None) == []
    assert budget_basis.settings_errors("allocated") == []
    assert budget_basis.settings_errors("attributed") == []
    assert budget_basis.settings_errors("net") == [
        "settings.budget_spend_basis must be one of ['attributed', 'allocated']"
    ]
    assert budget_basis.settings_errors(True)
    assert budget_basis.basis_for(None) == "attributed"
    assert budget_basis.basis_for({}) == "attributed"
    assert budget_basis.basis_for({"budget_spend_basis": "bogus"}) == "attributed"
    assert budget_basis.basis_for({"budget_spend_basis": "allocated"}) == "allocated"


def test_which_budgets_are_allocated():
    dim = budget_basis.allocated_dimension
    assert dim(_rule("team")) == "team"
    assert dim(_rule("project")) == "project"
    assert dim(_rule("global", level="team")) == "team"
    assert dim(_rule("global", level="project")) == "project"
    # Not allocated: other scopes, scopes inside a team policy, the tenant
    # total, day and week windows, token limits.
    assert dim(_rule("global")) is None
    assert dim(_rule("service")) is None
    assert dim(_rule("tag:env")) is None
    assert dim(_rule("user")) is None
    assert dim(_rule("project", level="team")) is None
    assert dim(_rule("team", window="day")) is None
    assert dim(_rule("team", window="week")) is None
    assert dim(_rule("team", unit="tokens")) is None


def test_label_group():
    body = {"data": [], "unallocated": {}, "total": {}, "allocation": {"applied": False}}
    capped = {"data": [], "unallocated": {}, "other": None}
    assert budget_basis.label_group(capped, body, False) == {**capped, "basis": "attributed"}
    assert budget_basis.label_group(capped, body, True) == {
        **capped, "basis": "allocated", "allocation": {"applied": False}}
