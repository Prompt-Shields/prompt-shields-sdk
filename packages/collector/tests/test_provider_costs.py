"""Provider cost report pull (#348). HTTP is mocked with recorded-shape
responses (tests/fixtures/provider_costs/); no network, no DB.

Fixtures (identifiers made up):

- ``openai_costs_page1.json``, ``openai_costs_page2.json``: two pages of
  ``GET /v1/organization/costs`` (``bucket_width=1d``,
  ``group_by=project_id,line_item``); ``amount.value`` is USD.
- ``anthropic_cost_report.json``: ``GET /v1/organizations/cost_report``
  (``group_by[]=workspace_id,description``); ``amount`` is a decimal string
  in cents.
"""

import json
import logging
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from collector import provider_costs as pc
from collector import provider_usage as pu
from db.models import AIAsset, ProviderCost
from pydantic import SecretStr

from tests.test_provider_usage import FakeSession, _no_sleep, _openai_handler, _settings

FIXTURES = Path(__file__).parent / "fixtures" / "provider_costs"
TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
OPENAI_KEY = "sk-admin-openai-SECRET"
ANTHROPIC_KEY = "sk-ant-admin01-SECRET"
START = datetime(2026, 10, 1, tzinfo=UTC)
END = datetime(2026, 11, 2, tzinfo=UTC)


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def openai_costs_handler(calls: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.url.path == "/v1/organization/costs"
        page = request.url.params.get("page")
        if page is None:
            return httpx.Response(200, json=fixture("openai_costs_page1.json"))
        assert page == "page_AAAAAGdGxdEiJdKOAAAAAGcqsYA="
        return httpx.Response(200, json=fixture("openai_costs_page2.json"))

    return handler


def anthropic_costs_handler(calls: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.url.path == "/v1/organizations/cost_report"
        return httpx.Response(200, json=fixture("anthropic_cost_report.json"))

    return handler


async def test_openai_costs_paginate_and_parse_line_items():
    calls: list[httpx.Request] = []
    records = await pc.fetch_openai_costs(
        SecretStr(OPENAI_KEY),
        START,
        END,
        transport=httpx.MockTransport(openai_costs_handler(calls)),
        sleep=_no_sleep,
    )
    assert len(calls) == 2
    first = calls[0]
    assert first.url.host == "api.openai.com"
    assert first.headers["authorization"] == f"Bearer {OPENAI_KEY}"
    assert first.url.params.get_list("group_by") == ["project_id", "line_item"]
    assert first.url.params["bucket_width"] == "1d"
    assert first.url.params["start_time"] == str(int(START.timestamp()))

    assert len(records) == 10
    web = next(r for r in records if r.line_item == "web search tool calls")
    assert web.model is None and web.cost_type == "other"
    cached = next(r for r in records if r.line_item.endswith("cached input"))
    assert cached.model == "gpt-4o-mini-2024-07-18" and cached.cost_type == "tokens"
    # Amounts parsed from the JSON text, not via binary floats.
    assert cached.amount == Decimal("0.1") and cached.currency == "usd"
    assert {r.day for r in records} == {
        date(2026, 10, 3), date(2026, 10, 4), date(2026, 10, 5), date(2026, 11, 1)
    }
    october = sum(r.amount for r in records if r.day.month == 10)
    assert october == Decimal("10.75")


async def test_anthropic_cost_report_amounts_are_cents():
    calls: list[httpx.Request] = []
    records = await pc.fetch_anthropic_costs(
        SecretStr(ANTHROPIC_KEY),
        START,
        END,
        transport=httpx.MockTransport(anthropic_costs_handler(calls)),
        sleep=_no_sleep,
    )
    (req,) = calls
    assert req.url.host == "api.anthropic.com"
    assert req.headers["x-api-key"] == ANTHROPIC_KEY
    assert req.headers["anthropic-version"] == pu.ANTHROPIC_VERSION
    assert req.url.params.get_list("group_by[]") == ["workspace_id", "description"]
    assert req.url.params["starting_at"] == "2026-10-01T00:00:00Z"
    by_item = {r.line_item: r for r in records}
    assert by_item["Claude Sonnet 4 Usage - Input Tokens"].amount == Decimal(3)
    assert by_item["Claude Sonnet 4 Usage - Output Tokens"].amount == Decimal(15)
    assert by_item["Claude Sonnet 4 Usage - Output Tokens"].model == "claude-sonnet-4-20250514"
    web = by_item["Web Search Usage"]
    assert (web.model, web.cost_type, web.amount) == (None, "web_search", Decimal(1))
    assert {r.day for r in records} == {date(2026, 10, 7)}
    assert {r.currency for r in records} == {"usd"}


@pytest.mark.parametrize(
    ("line_item", "model"),
    [
        ("gpt-4o-2024-08-06, input", "gpt-4o-2024-08-06"),
        ("gpt-4o-mini, cached input", "gpt-4o-mini"),
        ("gpt-4o-audio-preview, audio output", "gpt-4o-audio-preview"),
        ("o3, input (batch)", "o3"),
        ("text-embedding-3-small, input tokens", "text-embedding-3-small"),
        ("web search tool calls", None),
        ("ft-gpt-4o-mini training", None),
        ("file search storage, gb-day", None),
        (", input", None),
        (None, None),
    ],
)
def test_openai_line_item_model(line_item, model):
    assert pc.openai_line_item_model(line_item) == model


async def test_store_costs_is_idempotent_and_replaces_amounts():
    db = FakeSession()
    rec = pc.CostRecord("openai", date(2026, 10, 3), "p", "gpt-4o, input", "gpt-4o",
                        "tokens", Decimal("1.5"), "usd")
    first = await pc.store_costs(db, TENANT, [rec, rec])
    assert first == {"cost_rows_created": 1, "cost_rows_updated": 0}
    (row,) = db.of(ProviderCost)
    assert row.amount == Decimal("3.0")
    # A later pull of the same day (the report settled) replaces it.
    second = await pc.store_costs(db, TENANT, [pc.CostRecord(
        "openai", date(2026, 10, 3), "p", "gpt-4o, input", "gpt-4o", "tokens",
        Decimal("3.25"), "usd")])
    assert second == {"cost_rows_created": 0, "cost_rows_updated": 1}
    (row,) = db.of(ProviderCost)
    assert row.amount == Decimal("3.25") and row.tenant_id == TENANT
    other = uuid.UUID("22222222-2222-2222-2222-222222222222")
    assert pc.cost_id_for(TENANT, rec) != pc.cost_id_for(other, rec)


async def test_pull_also_pulls_costs_and_a_cost_failure_keeps_the_usage(caplog):
    usage_calls: list[httpx.Request] = []
    usage = _openai_handler(usage_calls)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/organization/costs":
            return httpx.Response(403, json={"error": {"message": "missing scope"}})
        if request.url.path == "/v1/organizations/cost_report":
            return anthropic_costs_handler([])(request)
        if request.url.path.startswith("/v1/organizations/usage_report"):
            return httpx.Response(200, json={"data": [], "has_more": False})
        return usage(request)

    db = FakeSession()
    caplog.set_level(logging.DEBUG)
    result = await pu.pull_provider_usage(
        db,
        TENANT,
        start=START,
        end=END,
        settings=_settings(openai=OPENAI_KEY, anthropic=ANTHROPIC_KEY),
        transport=httpx.MockTransport(handler),
        sleep=_no_sleep,
    )
    openai = result["providers"]["openai"]
    assert openai["status"] == "ok" and openai["events_created"] == 2
    assert openai["costs"] == {"status": "error", "error": "openai: cost API returned HTTP 403"}
    assert len(db.of(AIAsset)) == 1
    anthropic = result["providers"]["anthropic"]
    assert anthropic["costs"]["status"] == "ok" and anthropic["costs"]["records"] == 3
    assert {r.provider for r in db.of(ProviderCost)} == {"anthropic"}
    blob = repr(result) + caplog.text
    assert OPENAI_KEY not in blob and ANTHROPIC_KEY not in blob

    db = FakeSession()
    skipped = await pu.pull_provider_usage(
        db, TENANT, start=START, end=END, settings=_settings(anthropic=ANTHROPIC_KEY),
        transport=httpx.MockTransport(handler), sleep=_no_sleep, costs=False)
    assert "costs" not in skipped["providers"]["anthropic"]
    assert db.of(ProviderCost) == []


async def test_bad_amount_is_an_error_without_the_key():
    def handler(request: httpx.Request) -> httpx.Response:
        body = fixture("anthropic_cost_report.json")
        body["data"][0]["results"][0]["amount"] = "NaN"
        return httpx.Response(200, json=body)

    with pytest.raises(pu.ProviderUsageError) as err:
        await pc.fetch_anthropic_costs(
            SecretStr(ANTHROPIC_KEY), START, END,
            transport=httpx.MockTransport(handler), sleep=_no_sleep)
    assert ANTHROPIC_KEY not in str(err.value)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b["data"][0].pop("starting_at"),  # KeyError
        lambda b: b["data"][0].update(results=None) or b.update(data=7),  # TypeError
        lambda b: b["data"][0].update(starting_at="not a date"),  # ValueError
        lambda b: b["data"][0].update(results=[["x"]]),  # AttributeError
    ],
)
async def test_malformed_cost_report_is_an_error_not_a_raise(mutate):
    def handler(request: httpx.Request) -> httpx.Response:
        body = fixture("anthropic_cost_report.json")
        mutate(body)
        return httpx.Response(200, json=body)

    result = await pc.pull_costs(
        FakeSession(), TENANT, "anthropic", SecretStr(ANTHROPIC_KEY), START, END,
        transport=httpx.MockTransport(handler), sleep=_no_sleep)
    assert result["status"] == "error"
    assert result["error"].startswith("anthropic: ")
    assert ANTHROPIC_KEY not in repr(result)


async def test_bad_json_and_huge_amounts_are_errors():
    def bad_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{not json")

    result = await pc.pull_costs(
        FakeSession(), TENANT, "openai", SecretStr(OPENAI_KEY), START, END,
        transport=httpx.MockTransport(bad_json), sleep=_no_sleep)
    assert result == {"status": "error", "error": "openai: malformed cost report"}

    def huge(request: httpx.Request) -> httpx.Response:
        body = fixture("anthropic_cost_report.json")
        body["data"][0]["results"][0]["amount"] = "1e20"
        return httpx.Response(200, json=body)

    db = FakeSession()
    result = await pc.pull_costs(
        db, TENANT, "anthropic", SecretStr(ANTHROPIC_KEY), START, END,
        transport=httpx.MockTransport(huge), sleep=_no_sleep)
    assert result["status"] == "error" and "out-of-range" in result["error"]
    assert db.of(ProviderCost) == []


async def test_failed_cost_write_is_rolled_back():
    from sqlalchemy.exc import DBAPIError

    class FailingFlush(FakeSession):
        rolled_back = False

        async def flush(self):
            raise DBAPIError("INSERT", {}, Exception("numeric field overflow"))

        async def rollback(self):
            self.rolled_back = True

    db = FailingFlush()
    result = await pc.pull_costs(
        db, TENANT, "anthropic", SecretStr(ANTHROPIC_KEY), START, END,
        transport=httpx.MockTransport(anthropic_costs_handler([])), sleep=_no_sleep)
    assert result == {"status": "error", "error": "anthropic: cost report could not be stored"}
    assert db.rolled_back
