"""The ``budget_alerts`` policy section and the budget alert job's pure parts
(#347). Database behaviour is in test_budget_alerts_db.py."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from collector import budget_alerts, policy_doc, webhooks


def _doc(body: dict) -> dict:
    return {"schema": "ps-policy.v1", "sections": {"budget_alerts": {"version": 1, **body}}}


def _problems(body: dict, scope: str | None = None) -> list[str]:
    try:
        policy_doc.validate_document(_doc(body), scope)
    except policy_doc.PolicyDocumentError as exc:
        return exc.problems
    return []


def test_section_is_known_and_tenant_only():
    assert "budget_alerts" in policy_doc.SECTIONS
    assert "budget_alerts" not in policy_doc.RESERVED_SECTIONS
    assert "budget_alerts" in policy_doc.TENANT_ONLY_SECTIONS
    # Not a section a gateway must enforce.
    assert "budget_alerts" not in policy_doc.REQUIRED_WHEN
    assert any("only a tenant-scope policy" in p for p in _problems({"alerts": []}, "team"))


def test_valid_alerts():
    body = {
        "include_budgets": False,
        "alerts": [
            {"id": "all", "scope": "global", "window": "month", "limit_usd": 1000},
            {"id": "eng", "scope": "team", "subject": "platform", "window": "week",
             "limit_usd": 50.5, "thresholds": [0.5, 0.9, 1, 1.5]},
            {"id": "env", "scope": "tag:env", "subject": "*", "window": "day",
             "limit_tokens": 1_000_000},
            {"id": "cc", "scope": "tag:cost-center/eu", "subject": "42", "window": "day",
             "limit_usd": 3},
            {"id": "own", "scope": "owner", "subject": "lead@example.com", "window": "month",
             "limit_usd": 3},
            {"id": "usr", "scope": "user", "subject": "*", "window": "day", "limit_usd": 3},
        ],
    }
    assert _problems(body, "tenant") == []
    assert _problems({}) == []  # no alerts: only include_budgets applies


@pytest.mark.parametrize(
    "alert, fragment",
    [
        ({"id": "x", "scope": "tenant", "subject": "u", "window": "day", "limit_usd": 1},
         ".scope must be one of"),
        ({"id": "x", "scope": "tag:", "subject": "u", "window": "day", "limit_usd": 1},
         ".scope must be one of"),
        ({"id": "x", "scope": "tag:ps:asset", "subject": "u", "window": "day", "limit_usd": 1},
         ".scope must be one of"),
        ({"id": "x", "scope": "tag:Env", "subject": "u", "window": "day", "limit_usd": 1},
         ".scope must be one of"),
        ({"id": "x", "scope": "global", "subject": "u", "window": "day", "limit_usd": 1},
         "a global alert has no subject"),
        ({"id": "x", "scope": "team", "window": "day", "limit_usd": 1},
         ".subject is required"),
        ({"id": "x", "scope": "global", "window": "year", "limit_usd": 1},
         ".window must be one of"),
        ({"id": "x", "scope": "global", "window": "day"}, "exactly one of limit_usd"),
        ({"id": "x", "scope": "global", "window": "day", "limit_usd": 1, "limit_tokens": 1},
         "exactly one of limit_usd"),
        ({"id": "x", "scope": "global", "window": "day", "limit_usd": 0}, "limit_usd must be"),
        ({"id": "x", "scope": "global", "window": "day", "limit_tokens": 1.5},
         "limit_tokens must be"),
        ({"id": "x", "scope": "global", "window": "day", "limit_usd": 1, "thresholds": []},
         ".thresholds must be"),
        ({"id": "x", "scope": "global", "window": "day", "limit_usd": 1, "thresholds": [0]},
         ".thresholds must be"),
        ({"id": "x", "scope": "global", "window": "day", "limit_usd": 1, "thresholds": [11]},
         ".thresholds must be"),
        ({"id": "x", "scope": "global", "window": "day", "limit_usd": 1,
          "thresholds": [0.5, 0.5]}, "lists a share twice"),
        ({"id": "X", "scope": "global", "window": "day", "limit_usd": 1}, ".id must match"),
        ({"id": "x", "scope": "global", "window": "day", "limit_usd": 1, "mode": "block"},
         "unknown keys ['mode']"),
    ],
)
def test_invalid_alert(alert, fragment):
    problems = _problems({"alerts": [alert]})
    assert any(fragment in p for p in problems), problems


def test_section_level_problems():
    assert any("include_budgets must be" in p for p in _problems({"include_budgets": "yes"}))
    assert any("unknown keys ['extra']" in p for p in _problems({"extra": 1}))
    assert any("alerts must be an array" in p for p in _problems({"alerts": {}}))
    dup = {"id": "x", "scope": "global", "window": "day", "limit_usd": 1}
    assert any("is used twice" in p for p in _problems({"alerts": [dup, dup]}))


def test_window_bounds():
    now = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)  # a Thursday
    assert budget_alerts.window_bounds("day", now) == (
        datetime(2026, 12, 31, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC), "2026-12-31"
    )
    # ISO week 53 of 2026 starts Monday 2026-12-28.
    assert budget_alerts.window_bounds("week", now) == (
        datetime(2026, 12, 28, tzinfo=UTC), datetime(2027, 1, 4, tzinfo=UTC), "2026-W53"
    )
    assert budget_alerts.window_bounds("month", now) == (
        datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC), "2026-12"
    )
    # Week-numbering year differs from the calendar year.
    assert budget_alerts.window_bounds("week", datetime(2027, 1, 2, tzinfo=UTC))[2] == "2026-W53"
    assert budget_alerts.previous_month(datetime(2027, 1, 1, 6, tzinfo=UTC)) == "2026-12"


def test_rules_from_sections():
    sections = {
        "budgets": {"version": 1, "budgets": [
            {"id": "t", "scope": "team", "subject": "*", "window": "month",
             "limit_usd": 100, "mode": "block"},
            {"id": "w", "scope": "global", "window": "day", "limit_tokens": 10,
             "mode": "warn", "warn_at": 1},
            {"id": "u", "scope": "user", "subject": "*", "window": "day",
             "limit_usd": 1, "mode": "warn"},
            {"id": "o", "scope": "owner", "subject": "lead@example.com", "window": "day",
             "limit_usd": 1, "mode": "warn"},
            {"id": "tg", "scope": "tag:env", "subject": "prod", "window": "day",
             "limit_usd": 1, "mode": "block"},
            {"id": "bad", "scope": "galaxy", "subject": "x", "window": "day",
             "limit_usd": 1, "mode": "warn"},
        ]},
        "budget_alerts": {"version": 1, "alerts": [
            {"id": "env", "scope": "tag:env", "subject": "prod", "window": "week",
             "limit_usd": 5, "thresholds": [1.2, 0.5]},
        ]},
    }
    rules, skipped = budget_alerts.rules_from_sections("tenant", None, sections, include_budgets=True)
    by_id = {r.id: r for r in rules}
    assert set(by_id) == {"t", "w", "u", "o", "tg", "env"}
    assert by_id["u"].dimension == "user" and by_id["o"].dimension == "owner"
    assert (by_id["tg"].dimension, by_id["tg"].tag_key) == ("tag", "env")
    assert by_id["t"].marks == (("warn", 0.8), ("exceeded", 1.0))
    assert by_id["t"].mode == "block" and by_id["t"].unit == "usd"
    assert by_id["w"].marks == (("exceeded", 1.0),) and by_id["w"].unit == "tokens"
    assert by_id["env"].marks == (("warn", 0.5), ("exceeded", 1.2))
    assert (by_id["env"].dimension, by_id["env"].tag_key) == ("tag", "env")
    assert [(s.id, s.source) for s in skipped] == [("bad", "budgets")]

    rules, _ = budget_alerts.rules_from_sections("tenant", None, sections, include_budgets=False)
    assert [r.id for r in rules] == ["env"]
    # A team policy's budget_alerts section is never read (tenant only).
    rules, _ = budget_alerts.rules_from_sections("team", "t1", sections, include_budgets=True)
    assert {r.id for r in rules} == {"t", "w", "u", "o", "tg"}
    assert {r.level for r in rules} == {"team"}


def test_event_types_and_scopes():
    assert webhooks.BUDGET_THRESHOLD_CROSSED in webhooks.SUBSCRIBABLE_EVENT_TYPES
    assert webhooks.SPEND_DIGEST in webhooks.SUBSCRIBABLE_EVENT_TYPES
    # Neither is a default for a new subscription.
    assert webhooks.BUDGET_THRESHOLD_CROSSED not in webhooks.EVENT_TYPES
    assert webhooks.SPEND_DIGEST not in webhooks.EVENT_TYPES
    assert webhooks.required_scope(webhooks.BUDGET_THRESHOLD_CROSSED) == "spend-alerts:read"
    assert webhooks.required_scope(webhooks.SPEND_DIGEST) == "usage:read"
    assert webhooks.SPEND_TEAM_DIGEST in webhooks.SUBSCRIBABLE_EVENT_TYPES
    assert webhooks.SPEND_TEAM_DIGEST not in webhooks.EVENT_TYPES
    assert webhooks.required_scope(webhooks.SPEND_TEAM_DIGEST) == "usage:read"


def test_dedupe_key_is_a_hash():
    key = budget_alerts.dedupe_key("budget_alerts", "tenant", None, "env", "tag:env", "alice", 1.0)
    assert len(key) == 64 and "alice" not in key
    assert key != budget_alerts.dedupe_key("budget_alerts", "tenant", None, "env", "tag:env", "bob", 1.0)
