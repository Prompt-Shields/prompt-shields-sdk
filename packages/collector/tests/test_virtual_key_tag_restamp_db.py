"""Re-stamping a virtual key's pinned cost tags at ingest (#347) through
POST /ingest/events against a real PostgreSQL database
(PS_TEST_DATABASE_URL): opt-in per tenant, only from the gateway's ingest
key (``virtual-keys:resolve``), only for the tenant's own keys, recorded per
client in the telemetry loss stats. The merge rule and the cache are in
test_virtual_key_tag_restamp.py.
"""

from __future__ import annotations

import uuid

import pytest
from collector import virtual_key_tag_restamp as rs
from db.models import AIUsageEvent, TelemetryClientStats
from sqlalchemy import select

from tests.test_virtual_keys_db import (  # noqa: F401 - fixtures
    BASE,
    KEY_B,
    OP_TOKEN,
    H,
    _add_tenant_b,
    _issue,
    _resolver_key,
    _settings,
    env,
)

pytestmark = pytest.mark.scoped_admin_default

INGEST = "/ingest/events"


@pytest.fixture(autouse=True)
def _fresh_cache():
    rs.invalidate()
    yield
    rs.invalidate()


async def _set(env, value) -> None:  # noqa: F811
    resp = await env["c"].patch(
        f"/api/v1/operator/tenants/{env['tid']}",
        headers=H(OP_TOKEN),
        json={"settings": {rs.SETTINGS_KEY: value}},
    )
    assert resp.status_code == 200, resp.text


async def _send(env, key, events, client="gw-1") -> None:  # noqa: F811
    body = {"events": events, "metadata": {"client_id": client, "sdk": "gateway"}}
    resp = await env["c"].post(INGEST, headers=H(key), json=body)
    assert resp.status_code == 200, resp.text


async def _tags(env) -> list:  # noqa: F811
    async with env["f"]() as s:
        rows = (
            await s.execute(
                select(AIUsageEvent.tags, AIUsageEvent.requested_model)
                .where(AIUsageEvent.tenant_id == env["tid"])
                .order_by(AIUsageEvent.requested_model)
            )
        ).all()
    return [(r.requested_model, r.tags) for r in rows]


async def _ignored(env, client="gw-1") -> dict:  # noqa: F811
    async with env["f"]() as s:
        row = (
            await s.execute(
                select(TelemetryClientStats.ignored_fields).where(
                    TelemetryClientStats.tenant_id == env["tid"],
                    TelemetryClientStats.client_id == client,
                )
            )
        ).scalar_one()
    return dict(row or {})


def _ev(model, vk_id, tags):
    return {
        "vendor": "openai",
        "model": "gpt-4o",
        "requested_model": model,
        "virtual_key_id": vk_id,
        "tags": tags,
    }


async def test_restamp_replaces_or_merges_from_the_gateway_key_only(env):  # noqa: F811
    c, tok = env["c"], env["tok"]
    gateway = await _resolver_key(
        c, tok, scopes=("virtual-keys:resolve", "ingest:write")
    )
    sdk = await _resolver_key(c, tok, scopes=("ingest:write",))
    strict = await _issue(
        env, name="strict", tags={"env": "prod"}, allow_caller_tags=False
    )
    merged = await _issue(env, name="merged", tags={"cost-center": "CC 42"})
    plain = await _issue(env, name="plain")

    # Off by default: events are stored as sent.
    await _send(env, gateway, [_ev("m0-off", strict["id"], "env=dev,feature=x")])

    await _set(env, True)
    await _send(
        env,
        gateway,
        [
            _ev("m1-strict", strict["id"], "env=dev,feature=x"),
            _ev("m2-merged", merged["id"], "cost-center=CC 7,feature=x"),
            _ev("m3-right", merged["id"], "cost-center=CC 42,feature=x"),
            _ev("m4-plain", plain["id"], "feature=x"),
            _ev("m5-ghost", str(uuid.uuid4()), "env=dev"),
            _ev("m6-none", None, "env=dev"),
        ],
    )
    # An SDK-only ingest key cannot name a virtual key.
    await _send(env, sdk, [_ev("m7-sdk", strict["id"], "env=dev")], client="sdk-1")

    assert await _tags(env) == [
        ("m0-off", {"env": "dev", "feature": "x"}),
        ("m1-strict", {"env": "prod"}),
        ("m2-merged", {"cost-center": "CC 42", "feature": "x"}),
        ("m3-right", {"cost-center": "CC 42", "feature": "x"}),
        ("m4-plain", {"feature": "x"}),
        ("m5-ghost", {"env": "dev"}),
        ("m6-none", {"env": "dev"}),
        ("m7-sdk", {"env": "dev"}),
    ]
    gw = await _ignored(env)
    assert gw[rs.RESTAMPED] == 2 and gw[rs.UNKNOWN] == 1
    # A tag removed by the re-stamp is not reported as invalid.
    assert "tags:invalid" not in gw and "virtual_key_id" not in gw
    assert (await _ignored(env, "sdk-1"))[rs.UNTRUSTED] == 1


async def test_current_tags_apply_and_stored_events_are_not_rewritten(env):  # noqa: F811
    c, tok = env["c"], env["tok"]
    gateway = await _resolver_key(
        c, tok, scopes=("virtual-keys:resolve", "ingest:write")
    )
    key = await _issue(env, name="k", tags={"env": "prod"}, allow_caller_tags=False)
    await _set(env, True)
    await _send(env, gateway, [_ev("m1", key["id"], "env=dev")])

    resp = await c.patch(
        f"{BASE}/{key['id']}", headers=H(tok), json={"tags": {"env": "stage"}}
    )
    assert resp.status_code == 200, resp.text
    rs.invalidate()  # another process would see it after the cache TTL
    await _send(env, gateway, [_ev("m2", key["id"], "env=prod")])
    # Revoked: the call was made while the key was valid, so its tags apply.
    resp = await c.post(f"{BASE}/{key['id']}/revoke", headers=H(tok))
    assert resp.status_code == 200, resp.text
    await _send(env, gateway, [_ev("m3", key["id"], None)])

    assert await _tags(env) == [
        ("m1", {"env": "prod"}),
        ("m2", {"env": "stage"}),
        ("m3", {"env": "stage"}),
    ]

    await _set(env, None)  # removing the setting turns it off
    await _send(env, gateway, [_ev("m4", key["id"], "env=dev")])
    assert (await _tags(env))[-1] == ("m4", {"env": "dev"})


async def test_another_tenants_key_is_unknown(env):  # noqa: F811
    c, tok = env["c"], env["tok"]
    await _add_tenant_b(env["engine"])
    gateway = await _resolver_key(
        c, tok, scopes=("virtual-keys:resolve", "ingest:write")
    )
    mine = await _issue(env, name="mine", tags={"env": "prod"}, allow_caller_tags=False)
    await _set(env, True)
    # Tenant B (a full legacy key) names tenant A's key: nothing changes for
    # B, and A's key is never read for B.
    resp = await c.post(
        INGEST,
        headers=H(KEY_B),
        json={"events": [_ev("b1", mine["id"], "env=dev")]},
    )
    assert resp.status_code == 200, resp.text
    async with env["f"]() as s:
        b_tags = (
            await s.execute(
                select(AIUsageEvent.tags).where(AIUsageEvent.requested_model == "b1")
            )
        ).scalar_one()
    assert b_tags == {"env": "dev"}
    await _send(env, gateway, [_ev("a1", mine["id"], "env=dev")])
    assert await _tags(env) == [("a1", {"env": "prod"})]


async def test_setting_must_be_a_boolean(env):  # noqa: F811
    resp = await env["c"].patch(
        f"/api/v1/operator/tenants/{env['tid']}",
        headers=H(OP_TOKEN),
        json={"settings": {rs.SETTINGS_KEY: "yes"}},
    )
    assert resp.status_code == 400
    assert rs.SETTINGS_KEY in resp.text
