"""The "Agent traces" Grafana dashboard (deploy/grafana/dashboards, shipped
by the Helm chart) against the trace query API it reads (#385).

Static checks: the dashboard is well formed (unique panel ids, a grid that
fits, every query on the Infinity data source variable, every variable it
uses defined), every URL is a documented ``traces:read`` route with only
documented query parameters, the status picker's values are ones the API
accepts, every column it selects is a field the API returns, and the
waterfall has the fields Grafana's traces visualization needs.

Against the API (PostgreSQL with RLS): the dashboard's URLs, filled in the
way Grafana fills them (empty filters, ``status=all``), return the stored
trace for the partner key's tenant only.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlsplit

import pytest
from collector import traces as tr
from collector.app import app
from httpx import ASGITransport, AsyncClient

from tests.test_rls_db import PARTNER_KEY_A, PARTNER_KEY_B, rls_db  # noqa: F401
from tests.test_traces_db import (
    KEY_B,
    SDK_SPANS,
    TRACE,
    URL,
    _grant,
    _head,
    _ingest,
    _payload,
)

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[3]
DASHBOARD = ROOT / "deploy" / "grafana" / "dashboards" / "prompt-shields-agent-traces.json"
CHART_COPY = ROOT / "charts" / "prompt-shields" / "files" / "dashboards" / DASHBOARD.name
SPEC = yaml.safe_load((ROOT / "docs" / "openapi.yaml").read_text())
INFINITY = "yesoreyeram-infinity-datasource"
DS_REF = {"type": INFINITY, "uid": "${datasource}"}
# Built-in variables Grafana fills in itself.
BUILTINS = {"__from", "__to", "__url_time_range", "__data"}
# Fields Grafana's traces visualization reads from a data frame.
TRACE_FRAME_FIELDS = {
    "traceID", "spanID", "parentSpanID", "operationName", "serviceName", "startTime", "duration",
}
SUMMARY_FIELDS = set(
    tr.summarize(TRACE, [])  # the list endpoint's item keys
)
SPAN_KEYS = set(tr.SPAN_FIELDS) | {"start_time", "end_time"}


def _dashboard() -> dict:
    return json.loads(DASHBOARD.read_text())


def _targets(dash: dict):
    for panel in dash["panels"]:
        for target in panel.get("targets", []):
            yield panel, target


def _route(url: str) -> tuple[str, dict[str, str]]:
    """``(OpenAPI path, query params)`` of a dashboard URL."""
    parts = urlsplit(url)
    path = parts.path
    if re.fullmatch(r"/partner/v1/traces/\$\{trace_id(:[a-z]+)?\}", path):
        path = "/partner/v1/traces/{trace_id}"
    return path, dict(parse_qsl(parts.query, keep_blank_values=True))


def _fill(url: str, values: dict[str, str]) -> str:
    """Interpolate a dashboard URL the way Grafana does (``:percentencode``
    URL-encodes; the time range becomes ISO 8601)."""

    def sub(m: re.Match) -> str:
        name, fmt = m.group(1), m.group(2)
        if name == "__from":
            return "2000-01-01T00:00:00.000Z"
        if name == "__to":
            return "2100-01-01T00:00:00.000Z"
        value = values[name]
        return quote(value, safe="") if fmt == "percentencode" else value

    return re.sub(r"\$\{([A-Za-z_]+)(?::([a-z:]+))?\}", sub, url)


def test_dashboard_is_well_formed_and_matches_the_chart_copy():
    dash = _dashboard()
    assert dash["uid"] == "ps-agent-traces"
    assert "prompt-shields" in dash["tags"]
    assert CHART_COPY.read_bytes() == DASHBOARD.read_bytes()
    uids = {json.loads(p.read_text())["uid"] for p in DASHBOARD.parent.glob("*.json")}
    assert len(uids) == len(list(DASHBOARD.parent.glob("*.json")))
    ids = [p["id"] for p in dash["panels"]]
    assert len(ids) == len(set(ids))
    for p in dash["panels"]:
        g = p["gridPos"]
        assert g["x"] >= 0 and g["w"] > 0 and g["x"] + g["w"] <= 24, p["title"]
        assert p["datasource"] == DS_REF, p["title"]
        assert p.get("description"), p["title"]
        assert p["targets"], p["title"]
    variables = {v["name"]: v for v in dash["templating"]["list"]}
    assert variables["datasource"]["type"] == "datasource"
    assert variables["datasource"]["query"] == INFINITY
    used = set(re.findall(r"\$\{([A-Za-z_]+)", DASHBOARD.read_text()))
    assert used - BUILTINS <= set(variables), used - BUILTINS - set(variables)


def test_every_query_is_a_documented_traces_read_route():
    for panel, target in _targets(_dashboard()):
        assert target["datasource"] == DS_REF
        assert target["type"] == "json" and target["source"] == "url"
        assert target["parser"] == "backend", panel["title"]  # JSONata selectors
        path, params = _route(target["url"])
        op = SPEC["paths"][path]["get"]
        assert {"OAuth2": [tr.SCOPE]} in op["security"]
        documented = {p["name"] for p in op.get("parameters", []) if p["in"] == "query"}
        assert set(params) <= documented, (panel["title"], set(params) - documented)
        if path == "/partner/v1/traces":
            # The newest traces in the dashboard's time range, all filters.
            assert set(params) == {
                "since", "until", "status", "session_id", "user_id_hash", "limit"
            }
            assert int(params["limit"]) <= tr.MAX_LIMIT


def test_status_picker_values_are_accepted_by_the_api():
    variables = {v["name"]: v for v in _dashboard()["templating"]["list"]}
    status = variables["status"]
    values = [opt.split(" : ")[1] for opt in status["query"].split(",")]
    params = SPEC["paths"]["/partner/v1/traces"]["get"]["parameters"]
    enum = next(p for p in params if p["name"] == "status")["schema"]["enum"]
    assert values and set(values) <= set(enum)
    assert status["current"]["value"] in values
    assert {"error", "ok"} <= set(values)


def test_columns_are_fields_the_api_returns():
    for panel, target in _targets(_dashboard()):
        path, _ = _route(target["url"])
        selectors = {c["selector"] for c in target["columns"]}
        root = target["root_selector"]
        if root == "data":
            assert path == "/partner/v1/traces"
            assert selectors <= SUMMARY_FIELDS, (panel["title"], selectors - SUMMARY_FIELDS)
        elif root == "spans":
            assert path == "/partner/v1/traces/{trace_id}"
            assert selectors <= SPAN_KEYS, (panel["title"], selectors - SPAN_KEYS)
        else:
            # The waterfall: a JSONata $map over the spans into a trace frame.
            assert panel["type"] == "traces"
            assert path == "/partner/v1/traces/{trace_id}"
            assert root.startswith("$map(spans, function($s)")
            read = set(re.findall(r"\$s\.([a-z_]+)", root))
            assert read <= SPAN_KEYS, read - SPAN_KEYS
            assert "$$.trace_id" in root  # the trace id is on the trace, not the span
            built = set(re.findall(r'"([a-z_]+)":', root))
            assert selectors <= built, selectors - built
            assert TRACE_FRAME_FIELDS <= {c["text"] for c in target["columns"]}


def test_trace_link_sets_the_trace_variable():
    table = next(p for p in _dashboard()["panels"] if p["type"] == "table"
                 and p["targets"][0]["root_selector"] == "data")
    links = [
        link
        for o in table["fieldConfig"]["overrides"]
        for prop in o["properties"] if prop["id"] == "links"
        for link in prop["value"]
    ]
    assert links and all(link["url"].startswith("/d/ps-agent-traces/") for link in links)
    assert all("var-trace_id=${__data.fields" in link["url"] for link in links)


def _span_count(body: dict) -> int:
    """Spans of TRACE in a list page (its summary) or a trace detail."""
    if "data" in body:
        return next(t["span_count"] for t in body["data"] if t["trace_id"] == TRACE)
    assert body["trace_id"] == TRACE
    return len(body["spans"])


async def test_dashboard_urls_read_the_tenants_traces(rls_db):  # noqa: F811
    dash = _dashboard()
    variables = {v["name"]: v["current"]["value"] for v in dash["templating"]["list"]
                 if v["name"] != "datasource"}
    variables["trace_id"] = TRACE
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await _ingest(c)
        await c.post(URL, json=_payload(SDK_SPANS[:2], "b-agent"), headers=_head(KEY_B))
        await _grant(rls_db)
        for panel, target in _targets(dash):
            url = _fill(target["url"], variables)
            r = await c.get(url, headers=_head(PARTNER_KEY_A))
            assert r.status_code == 200, (panel["title"], url, r.text)
            assert _span_count(r.json()) == 10
            # The other tenant's key sees only its own copy of the trace.
            r = await c.get(url, headers=_head(PARTNER_KEY_B))
            assert r.status_code == 200, r.text
            assert _span_count(r.json()) == 2

        # The status picker's other values filter.
        list_url = dash["panels"][0]["targets"][0]["url"]
        for status, listed in (("error", True), ("ok", False)):
            url = _fill(list_url, {**variables, "status": status})
            r = await c.get(url, headers=_head(PARTNER_KEY_A))
            assert (TRACE in [t["trace_id"] for t in r.json()["data"]]) is listed
        # A session typed into the Session box (URL-encoded).
        url = _fill(list_url, {**variables, "session_id": "sess 1/x"})
        r = await c.get(url, headers=_head(PARTNER_KEY_A))
        assert r.status_code == 200 and r.json()["data"] == []
        url = _fill(list_url, {**variables, "session_id": "sess-1"})
        r = await c.get(url, headers=_head(PARTNER_KEY_A))
        assert [t["trace_id"] for t in r.json()["data"]] == [TRACE]
