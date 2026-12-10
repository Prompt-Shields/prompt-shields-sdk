"""docs/openapi.yaml against the collector's routes and serializers.

Covers the Partner API, every tenant admin route (/api/v1/admin), every
operator route (/api/v1/operator), the SSO login routes (/api/v1/sso) and
SCIM (/scim/v2): every documented operation exists in
the app (and the reverse for those prefixes), each admin operation's
security and ``x-admin-scope`` match the route's dependency, and the
documented schemas have exactly the keys the serializers and request
bodies use.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from collector import (
    admin_api,
    audit_trail,
    cloud_inventory,
    cloud_inventory_import,
    cost_allocation_api,
    cost_reconciliation,
    credential_vault_api,
    idp_sync,
    leanix,
    learner,
    lifecycle,
    mcp_usage,
    oidc,
    operator_admin,
    operator_auth,
    partner_admin,
    payload_logging,
    policies_api,
    provider_credentials_api,
    provider_usage_admin,
    rbac,
    rbac_admin,
    risk_reviews,
    risk_suggestions,
    scim,
    security_events,
    sentinel_export,
    servicenow,
    siem_export,
    sso_admin,
    tenant_keys,
    tenant_limits,
    traces,
    user_erasure,
    virtual_keys_api,
    webhook_admin,
    webhooks,
)
from collector import credential_vault as cv
from collector import provider_credentials as pc
from collector import virtual_keys as vk
from collector.admin_auth import ADMIN_SCOPES, serialize_token
from collector.app import app
from fastapi.routing import APIRoute

yaml = pytest.importorskip("yaml")

SPEC = yaml.safe_load(
    (Path(__file__).resolve().parents[3] / "docs" / "openapi.yaml").read_text()
)
SCHEMAS = SPEC["components"]["schemas"]
METHODS = ("get", "post", "put", "patch", "delete")

# Route prefixes the spec documents in full.
DOCUMENTED_PREFIXES = (
    "/partner/v1/",
    "/api/v1/admin/",
    "/api/v1/operator/",
    "/api/v1/sso/",
    "/scim/v2/",
)


def _props(name: str) -> set[str]:
    schema = SCHEMAS[name]
    out = set(schema.get("properties", {}))
    for part in schema.get("allOf", []):
        ref = part.get("$ref")
        out |= (
            _props(ref.rsplit("/", 1)[-1]) if ref else set(part.get("properties", {}))
        )
    return out


def test_documented_operations_match_the_app():
    spec_ops = {
        (method.upper(), path)
        for path, item in SPEC["paths"].items()
        if path.startswith(DOCUMENTED_PREFIXES)
        for method in METHODS
        if method in item
    }
    # The app's own generated schema lists every mounted route.
    app_ops = {
        (method.upper(), path)
        for path, item in app.openapi()["paths"].items()
        if path.startswith(DOCUMENTED_PREFIXES)
        for method in METHODS
        if method in item
    }
    assert app_ops, "no routes found"
    assert sorted(spec_ops - app_ops) == [], "documented but not served"
    assert sorted(app_ops - spec_ops) == [], "served but not documented"


def test_webhook_schemas_match_serializers():
    now = datetime.now(UTC)
    sub = SimpleNamespace(
        id=uuid.uuid4(),
        partner_id=uuid.uuid4(),
        url="https://example.com/h",
        event_types=list(webhooks.EVENT_TYPES),
        description=None,
        is_active=True,
        previous_secret_ciphertext=None,
        previous_secret_expires_at=None,
        created_at=now,
        updated_at=now,
    )
    sub_keys = set(webhook_admin._subscription_dict(sub))
    assert _props("WebhookSubscription") == sub_keys
    assert set(SCHEMAS["WebhookSubscription"]["required"]) == sub_keys
    assert _props("WebhookSubscriptionWithSecret") == sub_keys | {"secret", "warning"}

    delivery = SimpleNamespace(
        id=uuid.uuid4(),
        subscription_id=uuid.uuid4(),
        event_id=uuid.uuid4(),
        event_type="asset.created",
        asset_id=None,
        status="dead",
        attempts=8,
        last_status_code=500,
        last_error="HTTP 500",
        next_attempt_at=None,
        last_attempt_at=now,
        delivered_at=None,
        created_at=now,
    )
    delivery_keys = set(webhook_admin._delivery_dict(delivery))
    assert _props("WebhookDelivery") == delivery_keys
    assert set(SCHEMAS["WebhookDelivery"]["required"]) == delivery_keys

    assert SCHEMAS["WebhookEventType"]["enum"] == list(webhooks.SUBSCRIBABLE_EVENT_TYPES)


@pytest.mark.parametrize(
    ("schema", "model"),
    [
        ("CreateWebhookSubscriptionRequest", webhook_admin.CreateSubscriptionBody),
        ("UpdateWebhookSubscriptionRequest", webhook_admin.UpdateSubscriptionBody),
        ("RotateWebhookSecretRequest", webhook_admin.RotateSecretBody),
        ("AdminKeyRequest", provider_credentials_api.AdminKeyBody),
        ("FingerprintRequest", provider_credentials_api.FingerprintBody),
        ("CreateAdminTokenRequest", admin_api.CreateAdminTokenBody),
        ("CreateTenantApiKeyRequest", admin_api.CreateApiKeyBody),
        ("RotateTenantApiKeyRequest", admin_api.RotateApiKeyBody),
        ("IssuePartnerCredentialRequest", partner_admin.IssuePartnerCredentialBody),
        ("UpdatePartnerCredentialRequest", partner_admin.UpdatePartnerCredentialBody),
        ("CreateTenantRequest", operator_admin.CreateTenantBody),
        ("UpdateTenantRequest", operator_admin.UpdateTenantBody),
        ("BootstrapAdminTokenRequest", operator_admin.BootstrapAdminTokenBody),
        ("CreateOperatorTokenRequest", operator_admin.CreateOperatorTokenBody),
        ("RiskReviewRequest", risk_reviews.ReviewBody),
        ("LearnerReviewRequest", learner.LearnerReviewBody),
        ("EraseUserRequest", user_erasure.EraseUserBody),
        ("CreatePrincipalRequest", rbac_admin.CreatePrincipalBody),
        ("UpdatePrincipalRequest", rbac_admin.UpdatePrincipalBody),
        ("CreateTeamRequest", rbac_admin.CreateTeamBody),
        ("UpdateTeamRequest", rbac_admin.UpdateTeamBody),
        ("CreateProjectRequest", rbac_admin.CreateProjectBody),
        ("UpdateProjectRequest", rbac_admin.UpdateProjectBody),
        ("CreateMembershipRequest", rbac_admin.CreateMembershipBody),
        ("UpdateMembershipRequest", rbac_admin.UpdateMembershipBody),
        (
            "CreateInferenceCredentialRequest",
            credential_vault_api.CreateInferenceCredentialBody,
        ),
        (
            "RotateInferenceCredentialRequest",
            credential_vault_api.RotateInferenceCredentialBody,
        ),
        (
            "UpdateInferenceCredentialRequest",
            credential_vault_api.UpdateInferenceCredentialBody,
        ),
        ("PutOidcConfigRequest", sso_admin.OidcConfigBody),
        ("CreateScimTokenRequest", sso_admin.CreateScimTokenBody),
        ("PutIdpGroupRolesRequest", sso_admin.GroupRolesBody),
        ("CreatePolicyRequest", policies_api.CreatePolicyBody),
        ("UpdatePolicyRequest", policies_api.UpdatePolicyBody),
        ("CreatePolicyVersionRequest", policies_api.CreateVersionBody),
        ("ActivatePolicyRequest", policies_api.ActivateBody),
        ("PutPayloadLoggingRequest", payload_logging.PayloadLoggingBody),
        ("PutProjectPayloadLoggingRequest", payload_logging.ProjectPayloadLoggingBody),
        ("PutLegalHoldRequest", payload_logging.LegalHoldBody),
        ("CreateVirtualKeyRequest", virtual_keys_api.CreateVirtualKeyBody),
        ("UpdateVirtualKeyRequest", virtual_keys_api.UpdateVirtualKeyBody),
        ("ResolveVirtualKeyRequest", virtual_keys_api.ResolveVirtualKeyBody),
        ("VirtualKeyRateLimits", virtual_keys_api.VirtualKeyRateLimitsBody),
        ("VirtualKeyBudget", virtual_keys_api.VirtualKeyBudgetBody),
        ("CostAllocationRuleRequest", cost_allocation_api.RuleBody),
        ("CostAllocationSource", cost_allocation_api.SourceBody),
        ("CostAllocationTarget", cost_allocation_api.TargetBody),
    ],
)
def test_request_bodies_match_models(schema, model):
    assert _props(schema) == set(model.model_fields)
    required = {n for n, f in model.model_fields.items() if f.is_required()}
    assert set(SCHEMAS[schema].get("required", [])) == required


def test_risk_review_schemas_match_serializers():
    now = datetime.now(UTC)
    mapping = SimpleNamespace(
        id=uuid.uuid4(),
        risk_category="employment",
        risk_level="high",
        framework="EU_AI_ACT",
        status="confirmed",
        source="rules",
        rule_id="r",
        ruleset_version="1",
        framework_ref="Annex III",
        confidence="high",
        evidence=None,
        reviewed_at=now,
        reviewed_by="dpo@example.com",
        review_comment="ok",
    )
    assert _props("RiskMapping") == set(risk_suggestions.risk_dict(mapping))
    review = SimpleNamespace(
        id=uuid.uuid4(),
        risk_mapping_id=uuid.uuid4(),
        asset_id=uuid.uuid4(),
        status="rejected",
        previous_status="suggested",
        comment="not in scope",
        reviewed_by="dpo@example.com",
        created_at=now,
        actor_type="partner",
        partner_id=uuid.uuid4(),
        snapshot={},
    )
    keys = set(risk_reviews.serialize_review(review))
    assert _props("RiskMappingReview") == keys
    assert set(SCHEMAS["RiskMappingReview"]["required"]) == keys


def test_learner_schemas_match_serializers():
    now = datetime.now(UTC)
    snap = SimpleNamespace(
        id=uuid.uuid4(),
        learner_version="lv1-0123456789abcdef",
        parent_version=None,
        mode="recommend",
        algorithm="linear-thompson.v1",
        feature_schema="ps-prompt-features.v1",
        policy_version=None,
        data_fingerprint="0" * 64,
        training_rows=1,
        scored_rows=1,
        snapshot={"recommendations": []},
        created_at=now,
    )
    summary = set(learner.serialize_snapshot(snap))
    assert _props("LearnerSnapshotSummary") == summary
    assert set(SCHEMAS["LearnerSnapshotSummary"]["required"]) == summary
    assert _props("LearnerSnapshot") == set(learner.serialize_snapshot(snap, full=True))
    rec = SimpleNamespace(
        id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        learner_version="lv1-0123456789abcdef",
        use_case="support",
        sensitivity_level="internal",
        current_model="openai:gpt-4o",
        recommended_model="mistral:mistral-small",
        candidates=["mistral:mistral-small"],
        projection={},
        status="accepted",
        reviewed_by="a@example.com",
        reviewed_at=now,
        review_comment=None,
        reviewer_actor_type="partner",
        created_at=now,
    )
    keys = set(learner.serialize_recommendation(rec))
    assert _props("LearnerRecommendation") == keys
    assert set(SCHEMAS["LearnerRecommendation"]["required"]) == keys
    realised_keys = set(SCHEMAS["LearnerRealised"]["required"])
    assert _props("LearnerRealised") == realised_keys


def test_provider_credential_schemas_match_serializers():
    now = datetime.now(UTC)
    cred = SimpleNamespace(
        provider="openai",
        key_hint="****abcd",
        secret_ciphertext="not-a-token",
        wrapped_dek=None,
        kek_ref=None,
        created_at=now,
        rotated_at=None,
    )
    assert _props("ProviderCredential") == set(pc.serialize_credential(cred))
    link = SimpleNamespace(
        provider="openai",
        api_key_id="key_a",
        api_key_fingerprint="0" * 16,
        created_at=now,
    )
    assert _props("ProviderKeyFingerprintLink") == set(pc.serialize_link(link))
    assert SCHEMAS["ProviderCredential"]["properties"]["provider"]["enum"] == list(
        pc.PROVIDERS
    )
    # The admin key is documented as write-only and never in a response.
    assert SCHEMAS["AdminKeyRequest"]["properties"]["admin_key"]["writeOnly"] is True
    assert "admin_key" not in _props("ProviderCredential")


def test_inference_credential_schema_matches_serializer():
    now = datetime.now(UTC)
    row = SimpleNamespace(
        id=uuid.uuid4(),
        provider="openai",
        label="prod",
        key_hint="****abcd",
        key_fingerprint="0" * 16,
        kek_ref="local:k1",
        sealed_key="v1.x",
        wrapped_dek="x",
        expires_at=None,
        disabled_at=None,
        created_at=now,
        updated_at=None,
        rotated_at=None,
        rewrapped_at=None,
        last_used_at=None,
    )
    keys = set(cv.serialize(row))
    assert _props("InferenceCredential") == keys
    assert set(SCHEMAS["InferenceCredential"]["required"]) == keys
    for secret in ("sealed_key", "wrapped_dek", "api_key"):
        assert secret not in keys
    assert SCHEMAS["InferenceCredential"]["properties"]["status"]["enum"] == [
        cv.ACTIVE,
        cv.DISABLED,
        cv.EXPIRED,
    ]
    for name in ("CreateInferenceCredentialRequest", "RotateInferenceCredentialRequest"):
        assert SCHEMAS[name]["properties"]["api_key"]["writeOnly"] is True
    assert SCHEMAS["InferenceCredential"]["properties"]["kek_provider"]["enum"] == list(
        cv.kms.PROVIDERS
    )


def test_credential_expiring_webhook_is_documented():
    from collector import partner_scopes

    scopes = SPEC["components"]["securitySchemes"]["OAuth2"]["flows"]["clientCredentials"]["scopes"]
    assert "credential-alerts:read" in scopes and "credential-alerts:read" in partner_scopes.SCOPES
    assert "credential.expiring" in SCHEMAS["WebhookEventType"]["enum"]
    description = SCHEMAS["WebhookEventType"]["description"]
    for field in ("id", "provider", "label", "expires_at", "days_remaining", "notice_days"):
        assert f"`{field}`" in description


def test_virtual_key_schemas_match_serializer():
    now = datetime.now(UTC)
    row = SimpleNamespace(
        id=uuid.uuid4(),
        name="svc",
        key_hint="abcd",
        key_hash="0" * 64,
        team_id=None,
        project_id=None,
        principal_id=None,
        allowed_models=None,
        strategy=vk.ROUND_ROBIN,
        rate_limits={"rpm": 60},
        budget={"window": "month", "limit_usd": 10, "mode": "block"},
        tags={"cost-center": "CC 42"},
        allow_caller_tags=True,
        created_by="operator",
        expires_at=None,
        revoked_at=None,
        created_at=now,
        updated_at=None,
        last_resolved_at=None,
    )
    cred = SimpleNamespace(
        id=uuid.uuid4(),
        provider="openai",
        label="prod",
        key_fingerprint="0" * 16,
        expires_at=None,
        disabled_at=None,
    )
    out = vk.serialize(row, [cred])
    keys = set(out)
    assert _props("VirtualKey") == keys == set(SCHEMAS["VirtualKey"]["required"])
    assert "key_hash" not in keys and "key" not in keys
    pool_item = SCHEMAS["VirtualKey"]["properties"]["credentials"]["items"]
    assert set(pool_item["properties"]) == set(out["credentials"][0]) == set(
        pool_item["required"]
    )
    assert SCHEMAS["VirtualKey"]["properties"]["status"]["enum"] == [
        vk.ACTIVE,
        vk.REVOKED,
        vk.EXPIRED,
    ]
    assert SCHEMAS["VirtualKey"]["properties"]["strategy"]["enum"] == list(vk.STRATEGIES)
    assert set(SCHEMAS["VirtualKeyRateLimits"]["properties"]) == set(vk.RATE_LIMIT_KINDS)
    budget = SCHEMAS["VirtualKeyBudget"]["properties"]
    assert budget["window"]["enum"] == list(vk.BUDGET_WINDOWS)
    assert budget["mode"]["enum"] == list(vk.BUDGET_MODES)
    assert out["rate_limits"] == {"rpm": 60} and out["budget"]["limit_usd"] == 10
    resolved_key = SCHEMAS["VirtualKeyResolution"]["properties"]["virtual_key"]
    assert {"rate_limits", "budget"} <= set(resolved_key["required"])
    assert _props("VirtualKeyWithSecret") == keys | {"key", "warning"}
    assert SCHEMAS["ResolveVirtualKeyRequest"]["properties"]["key"]["writeOnly"] is True
    resolution = SCHEMAS["VirtualKeyResolution"]
    assert set(resolution["properties"]) == {
        "active",
        "reason",
        "cache_ttl_seconds",
        "virtual_key",
        "credentials",
        "unavailable_credentials",
    }
    op = SPEC["paths"]["/api/v1/virtual-keys/resolve"]["post"]
    assert op["security"] == [{"TenantApiKey": []}]


def test_provider_credential_partner_routes_need_the_scope():
    for path, item in SPEC["paths"].items():
        if not path.startswith("/partner/v1/provider-"):
            continue
        for method in METHODS:
            if method in item:
                assert item[method]["security"][0] == {
                    "OAuth2": ["provider-credentials:manage"]
                }, (method, path)


def test_mcp_schemas_match_serializers():
    now = datetime.now(UTC)
    asset = {"x": ("id", "owner")}
    usage = SimpleNamespace(
        server_name="x", tool_name="t", source="gateway", calling_service="",
        environment="", transport=None, call_count=1, error_count=0,
        blocked_count=0, user_hash="", user_group="", latency_ms_total=0,
        latency_count=0, first_seen=now, last_seen=now,
    )
    assert _props("McpTool") == set(mcp_usage._with_asset(mcp_usage._usage_dict(usage), asset))
    daily = SimpleNamespace(
        day=now.date(), source="gateway", server_name="x", tool_name="t",
        call_count=1, error_count=0, blocked_count=0, latency_ms_total=0,
        latency_count=0, request_bytes=0, response_bytes=0, bytes_count=0,
    )
    assert _props("McpUsageDay") == set(mcp_usage._with_asset(mcp_usage._daily_dict(daily), asset))
    # The serializers always emit every key (null when unknown), so the
    # spec lists them all as required; the TypeScript SDK relies on it.
    for name in ("McpTool", "McpUsageDay"):
        assert set(SCHEMAS[name]["required"]) == _props(name), name
    for name in ("McpToolPage", "McpUsagePage"):
        assert set(SCHEMAS[name]["required"]) == {"data", "meta"}, name
    assert set(SCHEMAS["McpUsagePage"]["properties"]["meta"]["allOf"][1]["required"]) == {"since", "until"}
    for path in ("/partner/v1/mcp/tools", "/partner/v1/mcp/usage"):
        assert SPEC["paths"][path]["get"]["security"][0] == {"OAuth2": ["mcp:read"]}
    assert "/api/v1/registry/mcp-tools" in SPEC["paths"]


# ──────────────────────────────────────────────────────────────────────
# Tenant admin and operator routes
# ──────────────────────────────────────────────────────────────────────


# Every router mounted under /api/v1/admin or /api/v1/operator. A router
# missing here fails the test below with a KeyError on its paths.
ADMIN_ROUTERS = (
    admin_api.router,
    partner_admin.router,
    webhook_admin.router,
    provider_credentials_api.tenant_router,
    lifecycle.router,
    risk_suggestions.router,
    risk_reviews.admin_router,
    provider_usage_admin.router,
    cloud_inventory.router,
    cloud_inventory_import.router,
    leanix.router,
    servicenow.router,
    sentinel_export.router,
    rbac_admin.router,
    siem_export.router,
    operator_admin.router,
    user_erasure.router,
    credential_vault_api.router,
    sso_admin.router,
    policies_api.router,
    payload_logging.admin_router,
    virtual_keys_api.router,
    cost_reconciliation.admin_router,
    cost_allocation_api.admin_router,
)


def _route_scopes(attr: str) -> dict[tuple[str, str], str | None]:
    """(METHOD, path) -> the scope its dependency declares in ``attr``
    (``admin_scope``: require_admin; ``operator_scope``: an operator route,
    collector.operator_auth), or None for a route without one."""
    out = {}
    for route in (r for router in ADMIN_ROUTERS for r in router.routes):
        if not isinstance(route, APIRoute):
            continue
        scopes = {
            getattr(dep.call, attr, None) for dep in route.dependant.dependencies
        } - {None}
        assert len(scopes) <= 1, route.path
        for method in route.methods:
            out[(method, route.path)] = next(iter(scopes), None)
    return out


def _route_admin_scopes() -> dict[tuple[str, str], str | None]:
    return _route_scopes("admin_scope")


def test_admin_operations_document_their_scope_and_security():
    scopes = _route_admin_scopes()
    operator_scopes = _route_scopes("operator_scope")
    assert scopes
    for path, item in SPEC["paths"].items():
        if not path.startswith(("/api/v1/admin/", "/api/v1/operator/")):
            continue
        for method in METHODS:
            if method not in item:
                continue
            op = item[method]
            scope = scopes[(method.upper(), path)]
            if scope is None:
                # Operator routes take an operator token (named, or
                # PS_ADMIN_TOKEN as break-glass), never a tenant credential.
                assert op["security"] == [{"OperatorToken": []}], (method, path)
                assert "x-admin-scope" not in op, (method, path)
                operator_scope = operator_scopes[(method.upper(), path)]
                assert operator_scope, (method, path)
                assert op["x-operator-scope"] == operator_scope, (method, path)
                assert op["responses"]["403"] == {
                    "$ref": "#/components/responses/OperatorForbidden"
                }, (method, path)
            else:
                assert op["security"] == [{"TenantApiKey": []}, {"AdminToken": []}], (
                    method,
                    path,
                )
                assert op["x-admin-scope"] == scope, (method, path)
                assert op["responses"]["403"] == {
                    "$ref": "#/components/responses/AdminForbidden"
                }, (method, path)


def test_admin_scope_enum_matches_code():
    assert SCHEMAS["AdminScope"]["enum"] == list(ADMIN_SCOPES)


def test_operator_and_ingest_key_scope_enums_match_code():
    assert SCHEMAS["OperatorScope"]["enum"] == list(operator_auth.OPERATOR_SCOPES)
    assert SCHEMAS["TenantApiKeyScope"]["enum"] == list(tenant_keys.KEY_SCOPES)


def test_operator_token_schema_matches_serializer():
    now = datetime.now(UTC)
    row = SimpleNamespace(
        id=uuid.uuid4(),
        name="ci-deploy",
        scopes=["operator:read"],
        token_hint="abcd",
        created_by="operator",
        created_at=now,
        rotated_at=None,
        expires_at=None,
        revoked_at=None,
    )
    keys = set(operator_auth.serialize_token(row))
    assert (
        _props("OperatorTokenRecord")
        == keys
        == set(SCHEMAS["OperatorTokenRecord"]["required"])
    )
    assert _props("OperatorTokenWithSecret") == keys | {"token", "warning"}


def test_admin_credential_schemas_match_serializers():
    now = datetime.now(UTC)
    token = SimpleNamespace(
        id=uuid.uuid4(),
        name="terraform",
        scopes=["admin:read"],
        token_hint="abcd",
        principal_id=None,
        created_by="operator",
        created_at=now,
        expires_at=None,
        revoked_at=None,
    )
    keys = set(serialize_token(token))
    assert _props("AdminToken") == keys == set(SCHEMAS["AdminToken"]["required"])
    assert _props("AdminTokenWithSecret") == keys | {"token", "warning"}

    key = SimpleNamespace(
        id=uuid.uuid4(),
        name="gateway",
        key_hint="abcd",
        origin="api",
        scopes=["ingest:write"],
        previous_key_hash=None,
        previous_expires_at=None,
        created_at=now,
        rotated_at=None,
        expires_at=None,
        revoked_at=None,
    )
    keys = set(tenant_keys.serialize_key(key))
    assert _props("TenantApiKey") == keys == set(SCHEMAS["TenantApiKey"]["required"])
    assert _props("TenantApiKeyWithSecret") == keys | {"key", "warning"}
    assert SCHEMAS["CredentialStatus"]["enum"] == list(tenant_keys.STATUSES)


def test_partner_credential_schemas_match_serializers():
    cred = SimpleNamespace(
        id=uuid.uuid4(),
        partner_name="ardoq",
        client_id="ps-client-ardoq",
        scopes=["assets:read"],
        rate_limit=None,
        rate_limit_tier="standard",
        is_active="true",
        api_key_hash=None,
        expires_at=None,
        created_at=datetime.now(UTC),
        principal_id=uuid.uuid4(),
    )
    keys = set(partner_admin._credential_dict(cred))
    assert _props("PartnerCredential") == keys == set(SCHEMAS["PartnerCredential"]["required"])
    issued = set(partner_admin.IssuePartnerCredentialResponse.model_fields)
    assert _props("PartnerCredentialWithSecrets") == issued


def test_tenant_schema_matches_serializer():
    tenant = SimpleNamespace(
        id=uuid.uuid4(),
        name="Nordbank",
        domain=None,
        settings={},
        disabled_at=None,
        created_at=datetime.now(UTC),
    )
    keys = set(operator_admin._tenant_dict(tenant))
    assert _props("Tenant") == keys == set(SCHEMAS["Tenant"]["required"])
    assert _props("TenantCreated") == keys | {"api_key", "warning"}


def test_focus_cost_row_schema_matches_the_export_columns():
    from collector import focus_export

    assert list(SCHEMAS["FocusCostRow"]["properties"]) == list(focus_export.COLUMNS)
    assert SCHEMAS["FocusCostRow"]["required"] == list(focus_export.COLUMNS)
    op = SPEC["paths"]["/partner/v1/usage/focus-export"]["get"]
    assert op["security"][0] == {"OAuth2": ["usage:export"]}
    params = {p["name"]: p["schema"] for p in op["parameters"]}
    assert params["format"]["enum"] == ["csv", "jsonl"]
    assert params["granularity"]["enum"] == ["hour", "day"]
    assert params["cost_mode"]["enum"] == ["estimated", "merge_safe"]
    assert set(focus_export.MEDIA_TYPES) == set(params["format"]["enum"])


def _assert_group_by(schema: dict, values) -> None:
    """A group_by parameter: the fixed values plus tag:<key>, as a pattern."""
    import re

    from collector import cost_attribution

    assert schema["x-group-by-values"] == list(values)
    pattern = re.compile(schema["pattern"])
    for value in values:
        assert pattern.fullmatch(value)
    assert pattern.fullmatch("tag:env")
    assert not pattern.fullmatch("tag:Bad Key")
    assert not pattern.fullmatch("nope")
    assert cost_attribution.TAG_KEY_RE.pattern in schema["pattern"]


def test_cost_showback_schema_matches_the_report():
    from decimal import Decimal

    from collector import cost_attribution

    op = SPEC["paths"]["/partner/v1/cost/showback"]["get"]
    assert op["security"][0] == {"OAuth2": ["usage:read"]}
    params = {p["name"]: p["schema"] for p in op["parameters"]}
    _assert_group_by(params["group_by"], cost_attribution.SHOWBACK_GROUP_BY)
    report = SCHEMAS["ShowbackReport"]
    assert set(report["properties"]) == set(report["required"])
    meta = report["properties"]["meta"]
    assert set(meta["properties"]) == set(meta["required"])
    amounts = set(SCHEMAS["ShowbackAmounts"]["required"])
    assert amounts == set(SCHEMAS["ShowbackAmounts"]["properties"])
    assert _props("ShowbackGroup") == amounts | {"key", "name", "team_id", "team_name"}
    assert cost_attribution.allocate_cents([Decimal("0.005")]) == [1]


def test_cost_allocation_rule_schemas_match_the_serializer():
    from collector import cost_allocation

    now = datetime.now(UTC)
    row = SimpleNamespace(
        id=uuid.uuid4(), name="r", description=None, enabled=True, position=0,
        source={"type": "unallocated"}, method="fixed", basis=None, target_type="team",
        targets=[{"id": str(uuid.uuid4()), "percent": "100"}], starts=None, ends=None,
        created_at=now, updated_at=None,
    )
    keys = set(cost_allocation_api.serialize(row))
    assert _props("CostAllocationRule") == keys
    assert set(SCHEMAS["CostAllocationRule"]["required"]) == keys
    request = SCHEMAS["CostAllocationRuleRequest"]["properties"]
    assert request["method"]["enum"] == list(cost_allocation.METHODS)
    assert request["basis"]["enum"] == list(cost_allocation.BASES)
    assert request["target_type"]["enum"] == list(cost_allocation.TARGET_TYPES)
    assert SCHEMAS["CostAllocationSource"]["properties"]["type"]["enum"] == list(
        cost_allocation.SOURCE_TYPES
    )
    rule = SCHEMAS["ShowbackAllocation"]["properties"]["rules"]["items"]
    assert set(rule["properties"]) == set(rule["required"])
    assert set(rule["properties"]["status"]["enum"]) == {
        cost_allocation.APPLIED,
        cost_allocation.NO_SOURCE_SPEND,
        cost_allocation.NO_BASIS,
        cost_allocation.NOT_APPLICABLE,
        cost_allocation.TAG_KEY_NOT_KEPT,
    }
    op = SPEC["paths"]["/partner/v1/cost/allocation-rules"]["get"]
    assert op["security"][0] == {"OAuth2": ["usage:read"]}
    for path in ("/partner/v1/cost/showback", "/partner/v1/usage/focus-export"):
        params = {p["name"]: p["schema"] for p in SPEC["paths"][path]["get"]["parameters"]}
        assert params["allocation"]["enum"] == ["apply", "none"]


def test_usage_series_schemas_match_the_serializer():
    from typing import get_args

    from collector import usage_rollups

    row = {c: 0 for c in usage_rollups.SUM_COLUMNS} | {
        "bucket_start": datetime(2026, 10, 1, tzinfo=UTC),
        "key": None,
    }
    point = usage_rollups.series_point(row)
    assert list(point) == list(usage_rollups.SERIES_COLUMNS)
    assert list(SCHEMAS["UsageSeriesPoint"]["properties"]) == list(point)
    assert SCHEMAS["UsageSeriesPoint"]["required"] == list(point)
    meta = SCHEMAS["UsageSeries"]["properties"]["meta"]
    assert set(meta["properties"]) == set(meta["required"])
    assert meta["properties"]["granularity"]["enum"] == list(
        get_args(usage_rollups.Granularity)
    )
    for path, scope in (
        ("/partner/v1/usage/series", "usage:read"),
        ("/partner/v1/usage/series/export", "usage:export"),
    ):
        op = SPEC["paths"][path]["get"]
        assert op["security"][0] == {"OAuth2": [scope]}
        params = {p["name"]: p["schema"] for p in op["parameters"]}
        _assert_group_by(params["group_by"], usage_rollups.GROUP_BY_VALUES)
        assert params["granularity"]["enum"] == list(get_args(usage_rollups.Granularity))
    export = SPEC["paths"]["/partner/v1/usage/series/export"]["get"]
    fmt = {p["name"]: p["schema"] for p in export["parameters"]}["format"]
    assert fmt["enum"] == list(get_args(usage_rollups.ExportFormat))


async def test_usage_series_meta_matches_the_schema(monkeypatch):
    from collector import usage_rollups

    class _Rows:
        def mappings(self):
            return self

        def all(self):
            return []

    class _Db:
        async def execute(self, *_a, **_k):
            return _Rows()

    async def no_mark(db, tenant_id):
        return None

    monkeypatch.setattr(usage_rollups, "watermark", no_mark)
    window = usage_rollups.Window(datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 2, tzinfo=UTC))
    body = await usage_rollups.series_page(
        _Db(), uuid.uuid4(), group_by="none", granularity="day", window=window,
        limit=10, offset=0,
    )
    meta = SCHEMAS["UsageSeries"]["properties"]["meta"]
    assert set(body["meta"]) == set(meta["properties"])
    assert set(body) == set(SCHEMAS["UsageSeries"]["required"])


def test_user_erasure_and_audit_schemas_match_serializers():
    result = user_erasure.UserEraseResult(user_id_hash=None, input="user_id")
    keys = set(result.as_dict())
    assert _props("UserErasureResult") == keys
    assert set(SCHEMAS["UserErasureResult"]["required"]) == keys

    row = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        seq=1,
        created_at=datetime.now(UTC),
        action="user.erase",
        outcome="success",
        actor_type="tenant_key",
        actor_id="abc",
        target_type="user",
        target_id="0" * 64,
        request_id=None,
        status_code=200,
        details={},
        prev_hash="0" * 64,
        row_hash="1" * 64,
    )
    payload = audit_trail.audit_payload(row)
    assert _props("AuditTrailEvent") == set(payload)
    assert set(SCHEMAS["AuditTrailEvent"]["required"]) == set(payload)
    assert _props("AuditTrailActor") == set(payload["actor"])
    assert _props("AuditTrailTarget") == set(payload["target"])


def test_rbac_schemas_match_serializers():
    now = datetime.now(UTC)
    principal = SimpleNamespace(
        id=uuid.uuid4(),
        kind="user",
        external_id="oidc|1",
        email="a@example.com",
        display_name="A",
        created_at=now,
        updated_at=None,
        disabled_at=None,
    )
    keys = set(rbac_admin.serialize_principal(principal))
    assert _props("Principal") == keys == set(SCHEMAS["Principal"]["required"])
    assert _props("PrincipalWithMemberships") == keys | {"memberships"}
    team = SimpleNamespace(
        id=uuid.uuid4(), name="t", description=None, created_at=now, updated_at=None
    )
    keys = set(rbac_admin.serialize_team(team))
    assert _props("Team") == keys == set(SCHEMAS["Team"]["required"])
    project = SimpleNamespace(**vars(team), team_id=uuid.uuid4())
    keys = set(rbac_admin.serialize_project(project))
    assert _props("Project") == keys == set(SCHEMAS["Project"]["required"])
    membership = SimpleNamespace(
        id=uuid.uuid4(),
        principal_id=uuid.uuid4(),
        team_id=None,
        project_id=None,
        role="viewer",
        created_by="token:abc",
        created_at=now,
        updated_at=None,
    )
    keys = set(rbac_admin.serialize_membership(membership))
    assert _props("Membership") == keys == set(SCHEMAS["Membership"]["required"])
    assert SCHEMAS["Role"]["enum"] == list(rbac.ROLES)


def test_partner_member_routes_need_members_read():
    for path in ("/partner/v1/teams", "/partner/v1/projects"):
        assert SPEC["paths"][path]["get"]["security"][0] == {"OAuth2": ["members:read"]}
    scopes = SPEC["components"]["securitySchemes"]["OAuth2"]["flows"]["clientCredentials"]["scopes"]
    assert "members:read" in scopes


def test_security_event_schemas_match_serializers():
    row = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        event_id="e-1",
        name="injection.detected",
        occurred_at=datetime.now(UTC),
        received_at=datetime.now(UTC),
        status_code=None,
        attributes={},
        **dict.fromkeys(security_events.STRING_COLUMNS.values()),
    )
    payload = security_events.security_event_payload(row)
    assert _props("SecurityEventRow") == set(payload)
    assert set(SCHEMAS["SecurityEventRow"]["required"]) == set(payload)
    result = security_events.IngestResult().as_dict()
    assert _props("SecurityEventIngestResult") == set(result)
    assert set(SCHEMAS["SecurityEventIngestResult"]["required"]) == set(result)
    op = SPEC["paths"]["/partner/v1/security-events"]["get"]
    assert op["security"][0] == {"OAuth2": ["security-events:read"]}
    for path in ("/ingest/security-events", "/ingest/otel/v1/logs"):
        assert SPEC["paths"][path]["post"]["security"] == [{"TenantApiKey": []}]


def test_sso_and_scim_schemas_match_serializers():
    now = datetime.now(UTC)
    cfg = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        issuer="https://idp.example.com",
        client_id="c",
        client_secret_ciphertext=None,
        redirect_uri="https://c.example.com/api/v1/sso/callback",
        audience=None,
        algorithms=["RS256"],
        subject_claim="sub",
        session_ttl_seconds=3600,
        enabled=True,
        created_by="operator",
        created_at=now,
        updated_at=None,
    )
    keys = set(sso_admin.serialize_oidc_config(cfg))
    assert _props("OidcConfig") == keys == set(SCHEMAS["OidcConfig"]["required"])
    token = SimpleNamespace(
        id=uuid.uuid4(),
        name="okta",
        scopes=["scim:users"],
        token_hint="abcd",
        created_by="token:x",
        created_at=now,
        expires_at=None,
        revoked_at=None,
    )
    keys = set(scim.serialize_token(token))
    assert _props("ScimToken") == keys == set(SCHEMAS["ScimToken"]["required"])
    assert _props("ScimTokenWithSecret") == keys | {"token", "warning"}
    roles = SimpleNamespace(
        team_id=uuid.uuid4(),
        member_role="viewer",
        tenant_role=None,
        created_by="operator",
        created_at=now,
        updated_at=None,
    )
    keys = set(sso_admin.serialize_group_roles(roles))
    assert _props("IdpGroupRoles") == keys == set(SCHEMAS["IdpGroupRoles"]["required"])
    assert SCHEMAS["OidcAlgorithm"]["enum"] == list(oidc.ASYMMETRIC_ALGORITHMS)
    assert SCHEMAS["ScimTokenScope"]["enum"] == list(scim.SCIM_SCOPES)
    assert set(SCHEMAS["GroupRole"]["enum"]) == set(idp_sync.GROUP_ROLES)
    assert "owner" not in SCHEMAS["GroupRole"]["enum"]
    request = SimpleNamespace(base_url="https://c.example.com/")
    principal = SimpleNamespace(
        id=uuid.uuid4(),
        user_name="u",
        email="u@example.com",
        external_id="e",
        display_name="U",
        disabled_at=None,
        created_at=now,
        updated_at=None,
    )
    user = scim.user_resource(request, principal, [])
    assert set(user) <= _props("ScimUser")
    assert set(SCHEMAS["ScimUser"]["required"]) <= set(user)
    team = SimpleNamespace(id=uuid.uuid4(), name="t", external_id="g", created_at=now, updated_at=None)
    group = scim.group_resource(request, team, [principal])
    assert set(group) <= _props("ScimGroup")
    assert set(SCHEMAS["ScimGroup"]["required"]) <= set(group)
    assert set(user["meta"]) == _props("ScimMeta")


def test_scim_operations_document_their_scope_and_security():
    routes = {}
    for route in scim.router.routes:
        if isinstance(route, APIRoute):
            scopes = {getattr(d.call, "scim_scope", None) for d in route.dependant.dependencies} - {None}
            for method in route.methods:
                routes[(method, route.path)] = next(iter(scopes))
    assert routes
    for (method, path), scope in routes.items():
        op = SPEC["paths"][path][method.lower()]
        assert op["security"] == [{"ScimToken": []}], (method, path)
        assert op["x-scim-scope"] == scope, (method, path)
    for path in ("/api/v1/sso/{tenant_id}/login", "/api/v1/sso/callback"):
        assert SPEC["paths"][path]["get"]["security"] == []


def test_policy_schemas_match_serializers():
    now = datetime.now(UTC)
    policy = SimpleNamespace(
        id=uuid.uuid4(),
        name="default",
        description=None,
        scope="tenant",
        team_id=None,
        project_id=None,
        active_version=1,
        created_by="token:abc",
        created_at=now,
        updated_at=None,
        deleted_at=None,
    )
    keys = set(policies_api.serialize_policy(policy))
    assert _props("Policy") == keys == set(SCHEMAS["Policy"]["required"])
    assert _props("PolicyWithDocument") == keys | {"active_document"}
    version = SimpleNamespace(
        policy_id=uuid.uuid4(),
        version=1,
        sha256="0" * 64,
        document={"schema": "ps-policy.v1", "sections": {}},
        comment=None,
        created_by="token:abc",
        created_at=now,
    )
    keys = set(policies_api.serialize_version_summary(version))
    assert _props("PolicyVersionSummary") == keys == set(
        SCHEMAS["PolicyVersionSummary"]["required"]
    )
    assert _props("PolicyVersion") == set(policies_api.serialize_version(version))
    bundle = policies_api.policy_doc.build_bundle(None, {}, {})
    assert set(SCHEMAS["PolicyBundle"]["required"]) == set(bundle)
    assert set(SCHEMAS["EffectivePolicy"]["required"]) == set(bundle["tenant"])
    assert SCHEMAS["PolicyBundle"]["properties"]["schema"]["const"] == bundle["schema"]


def test_otel_traces_ingest_documents_its_rate_limit():
    op = SPEC["paths"]["/ingest/otel/v1/traces"]["post"]
    assert op["security"] == [{"TenantApiKey": []}]
    assert "Retry-After" in op["responses"]["429"]["headers"]
    limits = SCHEMAS["IngestRateLimitSettings"]["properties"]
    assert set(limits) == set(tenant_limits.ENV_DEFAULTS)


def test_user_erasure_routes_document_their_rate_limit():
    from collector import user_erasure
    from collector.partner_rate_limit import get_user_erasure_rate_limiter

    for path, method in (
        ("/api/v1/admin/users/erase", "post"),
        ("/api/v1/admin/users/{user_id_hash}/data", "delete"),
    ):
        op = SPEC["paths"][path][method]
        assert op["x-admin-scope"] == user_erasure.SCOPE
        assert "Retry-After" in op["responses"]["429"]["headers"]
        assert "PS_USER_ERASURE_RATE_LIMIT_PER_MINUTE" in op["responses"]["429"]["description"]
    # Both routes depend on the erasure limiter.
    routes = [r for r in user_erasure.router.routes if r.path.startswith("/api/v1/admin/users")]
    assert len(routes) == 2
    for route in routes:
        calls = {d.call for d in route.dependant.dependencies}
        assert get_user_erasure_rate_limiter in calls, route.path


def test_cost_reconciliation_schema_matches_serializer():
    from collector import cost_reconciliation

    row = SimpleNamespace(
        id=uuid.uuid4(),
        month=datetime(2026, 10, 1).date(),
        provider="openai",
        model="gpt-4o",
        estimated_tokens_in=1,
        estimated_tokens_out=1,
        estimated_cost=None,
        provider_tokens_in=1,
        provider_tokens_out=1,
        basis="price",
        estimated_value=1,
        provider_value=1,
        variance_pct=None,
        threshold_pct=5.0,
        invoiced_cost=None,
        invoice_variance_pct=None,
        invoice_flagged=False,
        flagged=False,
        flagged_at=None,
        acknowledged_at=None,
        acknowledged_by=None,
        updated_at=datetime.now(UTC),
    )
    keys = set(cost_reconciliation.serialize(row))
    assert _props("CostReconciliation") == keys == set(SCHEMAS["CostReconciliation"]["required"])


def test_cost_reconciliation_run_schema_matches_the_run_body():
    from collector import cost_reconciliation

    run = cost_reconciliation.TenantRun(tenant_id="t", month="2026-10")
    body = cost_reconciliation._run_body(run, [])
    run_schema = SCHEMAS["CostReconciliationRun"]
    assert set(run_schema["properties"]) == set(body) == set(run_schema["required"])
    partner = SPEC["paths"]["/partner/v1/cost-reconciliations/run"]["post"]["responses"]["200"]
    inline = partner["content"]["application/json"]["schema"]
    assert set(inline["properties"]) == set(body) == set(inline["required"])
    summary = {"status": "ok", "invoiced_usd": 1.0, "unattributed_usd": 0.0}
    invoices = SCHEMAS["CostReconciliationInvoices"]
    assert set(invoices["properties"]) == set(summary) == set(invoices["required"])


def test_price_section_schema_matches_the_validator():
    doc = policies_api.policy_doc
    assert _props("PriceOverride") == set(doc.PRICE_OVERRIDE_KEYS)
    assert _props("PriceSection") == {"version", "currency", "usd_per_unit", "overrides"}
    assert SCHEMAS["PriceSection"]["properties"]["overrides"]["maxItems"] == doc.MAX_PRICE_OVERRIDES


def test_cost_reconciliation_routes_need_their_scopes():
    from collector import cost_reconciliation

    paths = SPEC["paths"]
    assert paths["/partner/v1/cost-reconciliations"]["get"]["security"][0] == {
        "OAuth2": [cost_reconciliation.READ_SCOPE]
    }
    assert paths["/partner/v1/cost-reconciliations/run"]["post"]["security"][0] == {
        "OAuth2": [cost_reconciliation.RUN_SCOPE]
    }
    ack = paths["/partner/v1/cost-reconciliations/{reconciliation_id}/acknowledge"]["post"]
    assert ack["security"][0] == {"OAuth2": [cost_reconciliation.RUN_SCOPE]}


def test_cost_reconciliation_admin_schemas_match_the_api():
    from collector import cost_reconciliation

    run = cost_reconciliation.TenantRun(tenant_id="t", month="2026-10")
    assert _props("CostReconciliationRun") == set(cost_reconciliation._run_body(run, []))
    assert set(SCHEMAS["CostReconciliationRun"]["required"]) == _props("CostReconciliationRun")
    assert _props("RunCostReconciliationRequest") == set(
        cost_reconciliation.RunBody.model_fields
    )


def test_payload_logging_schemas_match_serializers():
    from collector import payload_policy

    settings_out = payload_policy.OFF.as_dict()
    assert _props("PayloadLoggingSettings") == set(settings_out)
    assert set(SCHEMAS["PayloadLoggingSettings"]["required"]) == set(settings_out)
    assert SCHEMAS["PayloadLoggingMode"]["enum"] == list(payload_policy.MODES)
    hold = payload_logging._legal_hold_dict({})
    assert _props("LegalHold") == set(hold) == set(SCHEMAS["LegalHold"]["required"])
    result = payload_logging.IngestResult(call_id="c").as_dict()
    assert _props("PayloadIngestResult") == set(result)
    assert set(SCHEMAS["PayloadIngestResult"]["required"]) == set(result)
    reasons = SCHEMAS["PayloadIngestResult"]["properties"]["reason"]["enum"]
    assert [r for r in reasons if r is not None] == list(payload_logging.Reason.__args__)
    row = SimpleNamespace(
        call_id="c", mode="full", received_at=datetime.now(UTC), route=None,
        status_code=200, is_error=False, request_bytes=1, response_bytes=2, redactions={},
        project_id=None, refused_by=None,
    )
    out = payload_logging.call_payload_dict(row, {"request": 1, "response": 2})
    assert _props("CallPayload") == set(out) == set(SCHEMAS["CallPayload"]["required"])
    refusals = SCHEMAS["CallPayload"]["properties"]["refused_by"]["enum"]
    assert [r for r in refusals if r is not None] == list(payload_policy.REFUSALS)
    assert _props("PayloadIngestRequest") == {
        "call_id", "route", "status_code", "error", "user_id", "request", "response",
        "request_bytes", "response_bytes", "project_id", "refused_by",
    }
    ingest_refusals = SCHEMAS["PayloadIngestRequest"]["properties"]["refused_by"]["enum"]
    assert ingest_refusals == list(payload_policy.REFUSALS)
    project = payload_logging.project_setting_dict(uuid.uuid4(), None, {})
    assert _props("ProjectPayloadLoggingSettings") == set(project)
    assert set(SCHEMAS["ProjectPayloadLoggingSettings"]["required"]) == set(project)
    op = SPEC["paths"]["/partner/v1/calls/{call_id}"]["get"]
    assert op["security"][0] == {"OAuth2": [payload_logging.READ_SCOPE]}
    assert "/ingest/payloads" in SPEC["paths"]


def test_trace_schemas_match_serializers():
    now = datetime.now(UTC)
    row = SimpleNamespace(
        **dict.fromkeys(traces.SPAN_FIELDS),
        start_time=now,
        end_time=now,
    )
    row.span_id, row.name, row.status = "00f067aa0ba902b7", "chat", "ok"
    span = traces.span_payload(row)
    assert _props("TraceSpan") == set(span) == set(SCHEMAS["TraceSpan"]["required"])
    summary = traces.summarize("4bf92f3577b34da6a3ce929d0e0e4736", [row])
    assert _props("TraceSummary") == set(summary) == set(SCHEMAS["TraceSummary"]["required"])
    trace = traces.trace_payload("4bf92f3577b34da6a3ce929d0e0e4736", [row])
    assert _props("Trace") == set(trace)
    for path in ("/partner/v1/traces", "/partner/v1/traces/{trace_id}"):
        assert SPEC["paths"][path]["get"]["security"][0] == {"OAuth2": ["traces:read"]}
    scopes = SPEC["components"]["securitySchemes"]["OAuth2"]["flows"]["clientCredentials"]["scopes"]
    assert "traces:read" in scopes
