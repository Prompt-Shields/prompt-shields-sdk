"""The ``pseudonymisation`` v1 section of ps-policy.v1 (#350).

The gateway parses the same section (gateway/src/middlewares/psPseudonymise/
config.ts); both refuse the same documents.
"""

import json
from pathlib import Path

import pytest
from collector import policy_doc


def _doc(section):
    return {"schema": "ps-policy.v1", "sections": {"pseudonymisation": section}}


@pytest.mark.parametrize(
    "section",
    [
        {"version": 1, "enabled": False},
        {"version": 1, "enabled": True},
        {
            "version": 1,
            "enabled": True,
            "categories": ["email", "national_id"],
            "on_unsupported": "passthrough",
        },
    ],
)
def test_valid_sections(section):
    assert policy_doc.validate_document(_doc(section)) == _doc(section)


@pytest.mark.parametrize(
    ("section", "problem"),
    [
        ({"version": 1}, "enabled must be true or false"),
        ({"version": 1, "enabled": "yes"}, "enabled must be true or false"),
        ({"version": 1, "enabled": True, "categories": []}, "non-empty array"),
        ({"version": 1, "enabled": True, "categories": ["person_name"]}, "unknown ['person_name']"),
        ({"version": 1, "enabled": True, "on_unsupported": "allow"}, "on_unsupported"),
        ({"version": 1, "enabled": True, "key": "x"}, "unknown keys ['key']"),
        ({"version": 2, "enabled": True}, "version must be one of [1]"),
    ],
)
def test_invalid_sections(section, problem):
    with pytest.raises(policy_doc.PolicyDocumentError) as err:
        policy_doc.validate_document(_doc(section))
    assert any(problem in p for p in err.value.problems), err.value.problems


def test_no_longer_reserved_and_categories_match_the_sdk():
    # prompt_shields.pii.SPAN_CATEGORIES (the SDK is not a collector dependency).
    sdk_span_categories = (
        "national_id", "email", "iban", "ssn", "credit_card", "ip_address", "phone",
    )
    assert "pseudonymisation" not in policy_doc.RESERVED_SECTIONS
    assert "pseudonymisation" in policy_doc.SECTIONS
    assert policy_doc.PSEUDONYMISATION_CATEGORIES == sdk_span_categories


def _active(sections, name="p", version=1):
    return policy_doc.ActivePolicy(name, version, sections)


def test_enabled_section_is_required_in_the_bundle():
    on = {"pseudonymisation": {"version": 1, "enabled": True}}
    off = {"pseudonymisation": {"version": 1, "enabled": False}}
    bundle = policy_doc.build_bundle(
        _active(on), {"t1": ("eng", _active({}, "team"))}, {"p1": ("app", "t1", None)}
    )
    assert bundle["tenant"]["required"] == ["pseudonymisation"]
    assert bundle["teams"]["t1"]["required"] == ["pseudonymisation"]
    assert bundle["projects"]["p1"]["required"] == ["pseudonymisation"]
    # Off (or absent): nothing is required, and the bundle is as before.
    assert "required" not in policy_doc.compile_effective([_active(off)])
    assert "required" not in policy_doc.compile_effective([_active({})])


SCOPED = policy_doc.SCOPED_PSEUDONYMISATION


def test_team_and_project_sections_add_to_the_tenants():
    tenant = _active({"pseudonymisation": {"version": 1, "enabled": True, "categories": ["email"]}})
    team = _active(
        {"pseudonymisation": {"version": 1, "enabled": True, "categories": ["phone", "email"],
                              "on_unsupported": "passthrough"}},
        "team",
    )
    project = _active({"pseudonymisation": {"version": 1, "enabled": True}}, "proj")
    eff = policy_doc.compile_effective([tenant, team])
    # Union of categories; refuse unless every enabled level says passthrough.
    assert eff["sections"]["pseudonymisation"] == {
        "version": 1, "enabled": True, "categories": ["email", "phone"], "on_unsupported": "refuse",
    }
    # A level that names no categories means all of them.
    eff = policy_doc.compile_effective([tenant, team, project])
    assert eff["sections"]["pseudonymisation"] == {
        "version": 1, "enabled": True, "on_unsupported": "refuse",
    }
    assert eff["required"] == ["pseudonymisation", SCOPED]
    # Tenant off: the team's section is the effective one.
    off = _active({"pseudonymisation": {"version": 1, "enabled": False}})
    eff = policy_doc.compile_effective([off, team])
    assert eff["sections"]["pseudonymisation"] == team.sections["pseudonymisation"]
    assert eff["required"] == ["pseudonymisation", SCOPED]
    # Both passthrough: passthrough.
    pt = _active({"pseudonymisation": {"version": 1, "enabled": True, "on_unsupported": "passthrough"}})
    eff = policy_doc.compile_effective([pt, team])
    assert eff["sections"]["pseudonymisation"]["on_unsupported"] == "passthrough"
    # Other sections are still replaced whole.
    a = _active({"rate_limits": {"version": 1, "rules": []}, "pseudonymisation": {"version": 1, "enabled": True}})
    b = _active({"rate_limits": {"version": 1, "on_store_error": "closed", "rules": []}}, "b")
    eff = policy_doc.compile_effective([a, b])
    assert eff["sections"]["rate_limits"] == b.sections["rate_limits"]
    assert eff["required"] == ["pseudonymisation"]  # b turns nothing on


def test_scoped_marker_in_team_and_project_entries_only():
    team = _active({"pseudonymisation": {"version": 1, "enabled": True}}, "team")
    bundle = policy_doc.build_bundle(
        None,
        {"t1": ("eng", team), "t2": ("ops", _active({}, "ops"))},
        {"p1": ("app", "t1", None), "p2": ("web", "t2", _active({}, "web"))},
    )
    assert "required" not in bundle["tenant"]
    assert bundle["teams"]["t1"]["required"] == ["pseudonymisation", SCOPED]
    assert bundle["projects"]["p1"]["required"] == ["pseudonymisation", SCOPED]
    assert "required" not in bundle["teams"]["t2"]
    assert "required" not in bundle["projects"]["p2"]


def test_team_and_project_policies_may_only_turn_it_on():
    on = _doc({"version": 1, "enabled": True, "categories": ["email"]})
    off = _doc({"version": 1, "enabled": False})
    for scope in ("tenant", "team", "project", None):
        assert policy_doc.tenant_only_problems(on, scope) == []
        assert policy_doc.validate_document(on, scope) == on
    assert policy_doc.tenant_only_problems(off, "tenant") == []
    for scope in ("team", "project"):
        [problem] = policy_doc.tenant_only_problems(off, scope)
        assert "$.sections.pseudonymisation" in problem and "only turn" in problem
        with pytest.raises(policy_doc.PolicyDocumentError):
            policy_doc.validate_document(off, scope)
    assert "pseudonymisation" not in policy_doc.TENANT_ONLY_SECTIONS
    assert policy_doc.tenant_only_problems({"sections": {}}, "team") == []
    assert policy_doc.tenant_only_problems(None, "team") == []


_VECTORS = json.loads(
    (Path(__file__).resolve().parents[3] / "schemas/pseudonymisation/merge.v1.json").read_text()
)["vectors"]


@pytest.mark.parametrize("vector", _VECTORS, ids=[v["name"] for v in _VECTORS])
def test_merge_vectors(vector):
    """The shared vectors the gateway runs too (combinePseudonymisation)."""
    layers = [
        None if s is None else _active({"pseudonymisation": s}, f"l{i}")
        for i, s in enumerate(vector["levels"])
    ]
    eff = policy_doc.compile_effective(layers)
    assert eff["sections"].get("pseudonymisation") == vector["effective"]
