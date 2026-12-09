"""Golden usage vectors shared with the gateway (#71).

`schemas/pricing/usage-vectors.v1.json` holds raw provider responses and the
usage and cost both sides must derive from them: the SDK through its
provider adapters (here), the gateway through ps-telemetry
(gateway/src/middlewares/psUsageVectors.test.ts). Together with the cost
vectors this checks that the gateway and the SDK compute the same cost for
the same provider usage object, not only for the same normalised usage.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from prompt_shields.instrumentation import _extract_responses
from prompt_shields.pricing import add_usage_detail_fields, usage_cost
from prompt_shields.providers import AnthropicAdapter, OpenAIAdapter

PRICING_DIR = Path(__file__).resolve().parents[3] / "schemas" / "pricing"
DOC = json.loads((PRICING_DIR / "usage-vectors.v1.json").read_text())
VECTORS = DOC["vectors"]

USAGE_FIELDS = (
    "tokens_in", "tokens_out", "tokens_cached", "tokens_cache_write",
    "tokens_cache_write_1h", "tokens_reasoning", "tokens_audio_in",
    "tokens_audio_out", "web_search_requests", "service_tier", "provider_cost",
)


def _sdk_object(value):
    """A vendor SDK-style response object (attributes) from raw JSON."""
    if isinstance(value, dict):
        return SimpleNamespace(**{k: _sdk_object(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_sdk_object(v) for v in value]
    return value


def _extract(api: str, body: dict) -> tuple[dict, object]:
    response = _sdk_object(body)
    if api == "chat_completions":
        return OpenAIAdapter().extract(response), OpenAIAdapter()
    if api == "anthropic_messages":
        return AnthropicAdapter().extract(response), AnthropicAdapter()
    if api == "responses":
        return _extract_responses(response), OpenAIAdapter()
    raise AssertionError(api)


def test_vectors_match_schema():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((PRICING_DIR / "usage-vectors.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(DOC)


def test_every_api_has_a_vector():
    assert {v["api"] for v in VECTORS} == {"chat_completions", "responses", "anthropic_messages"}


@pytest.mark.parametrize("vector", VECTORS, ids=[v["id"] for v in VECTORS])
def test_usage_vector(vector):
    fields, adapter = _extract(vector["api"], vector["body"])
    usage = {k: fields[k] for k in USAGE_FIELDS if fields.get(k) is not None}
    assert usage == vector["expected_usage"]

    model = adapter.pricing_model(vector["model"], fields.get("served_model"))
    cost = usage_cost(vector["vendor"], model, fields)
    if vector["expected_cost"] is None:
        assert cost is None
    else:
        assert cost == pytest.approx(vector["expected_cost"], abs=1e-9)
    if "expected_cost_source" in vector:
        event = {"cost": cost}
        add_usage_detail_fields(event, fields)
        assert event["cost_source"] == vector["expected_cost_source"]
