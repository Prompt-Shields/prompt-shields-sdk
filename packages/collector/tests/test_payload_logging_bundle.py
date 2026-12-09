"""The payload logging setting in the central policy bundle (#352), as the
gateway reads it (gateway/src/middlewares/psPayloadLogging/config.ts)."""

from __future__ import annotations

from uuid import UUID

from collector import payload_policy, policy_doc
from collector.policies_api import (
    gateway_payload_logging,
    gateway_project_payload_logging,
)

TENANT = UUID("0b9e2f6c-5a7d-4c1e-9f00-123456789abc")


def test_absent_while_off_so_the_bundle_is_unchanged():
    before = policy_doc.build_bundle(None, {}, {})
    assert "payload_logging" not in before
    assert gateway_payload_logging(TENANT, {}) is None
    assert gateway_payload_logging(TENANT, {"payload_logging": {"mode": "off"}}) is None
    # An invalid setting is off, as on ingest.
    assert gateway_payload_logging(TENANT, {"payload_logging": {"mode": "x"}}) is None
    assert policy_doc.build_bundle(None, {}, {}, None) == before
    assert policy_doc.build_bundle(None, {}, {}, {"mode": "off"}) == before
    assert policy_doc.digest(before) == policy_doc.digest(policy_doc.build_bundle(None, {}, {}))


def test_present_while_on_without_retention():
    settings = {
        "payload_logging": {
            "mode": "full",
            "sample_rate": 0.25,
            "on_error_only": True,
            "routes": ["/v1/responses*"],
            "retention_days": 9,
        }
    }
    setting = gateway_payload_logging(TENANT, settings)
    assert setting == {
        "mode": "full",
        "sample_rate": 0.25,
        "on_error_only": True,
        "routes": ["/v1/responses*"],
        "sample_key": str(TENANT),
    }
    bundle = policy_doc.build_bundle(None, {}, {}, setting)
    assert bundle["payload_logging"] == setting
    assert bundle["schema"] == policy_doc.BUNDLE_SCHEMA


def test_sampling_vectors_shared_with_the_gateway():
    # The same values are asserted in the gateway's payloadLogging.test.ts.
    vectors = {
        "call-1": 0.9806671254279362,
        "call-2": 0.44514692863348015,
        "call-3": 0.2645600888596565,
        "call-4": 0.1908210278943548,
    }
    for call, v in vectors.items():
        assert payload_policy.sampled(TENANT, call, v + 1e-12)
        assert not payload_policy.sampled(TENANT, call, v - 1e-12)
    assert sum(payload_policy.sampled(TENANT, f"c{i}", 0.1) for i in range(10_000)) == 991


def test_project_settings_only_for_projects_that_have_one():
    p1, p2, p3 = (str(UUID(int=i)) for i in (1, 2, 3))
    assert gateway_project_payload_logging(TENANT, {p1: None}) is None
    out = gateway_project_payload_logging(
        TENANT,
        {
            p1: None,  # inherits: left out
            p2: {"mode": "off"},
            p3: {"mode": "metadata", "sample_rate": 0.5, "routes": ["/v1/*"],
                 "retention_days": 3},
            "bad": {"mode": "loud"},  # invalid: off, never wider
        },
    )
    assert out == {
        p2: {"mode": "off"},
        p3: {"mode": "metadata", "sample_rate": 0.5, "on_error_only": False,
             "routes": ["/v1/*"], "sample_key": str(TENANT)},
        "bad": {"mode": "off"},
    }
    bundle = policy_doc.build_bundle(None, {}, {}, None, out)
    assert bundle["payload_logging_projects"] == out
    assert "payload_logging" not in bundle
    assert policy_doc.build_bundle(None, {}, {}, None, None) == policy_doc.build_bundle(
        None, {}, {}
    )


def test_narrower_or_equal():
    C = payload_policy.PayloadLoggingConfig
    nar = payload_policy.narrower_or_equal
    tenant = C(mode="redacted", sample_rate=0.5, on_error_only=True, routes=("/v1/*",))
    assert nar(C(mode="off"), tenant) and nar(C(mode="off"), C())
    assert nar(tenant, tenant)
    assert nar(C("metadata", 0.1, True, ("/v1/chat/*", "/v1/embeddings")), tenant)
    assert not nar(C("full", 0.1, True, ("/v1/*",)), tenant)  # higher mode
    assert not nar(C("redacted", 0.6, True, ("/v1/*",)), tenant)  # larger sample
    assert not nar(C("redacted", 0.5, False, ("/v1/*",)), tenant)  # drops on_error_only
    assert not nar(C("redacted", 0.5, True, ()), tenant)  # every route
    assert not nar(C("redacted", 0.5, True, ("/v2/*",)), tenant)
    assert not nar(C("metadata"), C())  # tenant off
    exact = C(mode="full", routes=("/v1/chat/completions",))
    assert nar(C(mode="full", routes=("/v1/chat/completions",)), exact)
    assert not nar(C(mode="full", routes=("/v1/chat/*",)), exact)
