"""Cost tags pinned on a virtual key (#347) against a real PostgreSQL
database (PS_TEST_DATABASE_URL): issued, returned, patched, audited and
handed to the gateway with the resolution; invalid tags refused with the
caller-tag rules. The gateway's merge with the caller's X-PS-Tags is tested
in gateway/src/middlewares/psVirtualKeys/tags.test.ts.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from collector import cost_attribution as ca
from collector import virtual_keys as vk
from db.models import AuditEvent, VirtualKey
from sqlalchemy import select

from tests.test_virtual_keys_db import (  # noqa: F401 - fixtures
    BASE,
    H,
    _issue,
    _resolve,
    _settings,
    env,
)

pytestmark = pytest.mark.scoped_admin_default


async def test_tags_on_the_key_are_returned_patched_audited_and_resolved(env):  # noqa: F811
    c, tok, f = env["c"], env["tok"], env["f"]
    out = await _issue(env, tags={" Cost-Center ": " CC 42 ", "env": "prod"})
    assert out["tags"] == {"cost-center": "CC 42", "env": "prod"}
    assert out["allow_caller_tags"] is True
    res = await _resolve(c, env["resolver"], out["key"])
    assert res["virtual_key"]["tags"] == {"cost-center": "CC 42", "env": "prod"}
    assert res["virtual_key"]["allow_caller_tags"] is True
    # What the key stores is exactly what parse_tags reads back, so the
    # gateway's header and the collector's rollups agree.
    assert ca.parse_tags(res["virtual_key"]["tags"]) == res["virtual_key"]["tags"]

    one = f"{BASE}/{out['id']}"
    resp = await c.patch(
        one, headers=H(tok), json={"tags": {" COST-CENTER": "CC 7 "}, "allow_caller_tags": False}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["tags"] == {"cost-center": "CC 7"}
    assert resp.json()["allow_caller_tags"] is False
    vk.credential_cache().clear()
    res = await _resolve(c, env["resolver"], out["key"])
    assert res["virtual_key"]["tags"] == {"cost-center": "CC 7"}
    assert res["virtual_key"]["allow_caller_tags"] is False

    # {} clears; a patch without the fields keeps them.
    resp = await c.patch(one, headers=H(tok), json={"tags": {}})
    assert resp.status_code == 200 and resp.json()["tags"] is None
    resp = await c.patch(one, headers=H(tok), json={"name": "renamed"})
    assert resp.json()["allow_caller_tags"] is False

    async with f() as s:
        updates = [
            r.details
            for r in (
                await s.execute(
                    select(AuditEvent)
                    .where(AuditEvent.action == "virtual_key.update")
                    .order_by(AuditEvent.seq)
                )
            ).scalars()
        ]
        created = (
            await s.execute(select(AuditEvent).where(AuditEvent.action == "virtual_key.create"))
        ).scalar_one()
    # Successful changes record the tags as stored, not as sent.
    assert created.details["tags"] == {"cost-center": "CC 42", "env": "prod"}
    assert updates[0]["tags"] == {"cost-center": "CC 7"}
    assert updates[1]["tags"] is None
    assert updates[0]["allow_caller_tags"] is False
    assert "tags" not in updates[2]


async def test_invalid_tags_are_refused_not_dropped(env):  # noqa: F811
    c, tok = env["c"], env["tok"]
    out = await _issue(env)
    assert out["tags"] is None
    one = f"{BASE}/{out['id']}"
    for tags in (
        {"ps:asset": "x"},
        {"bad key": "1"},
        {"env": ""},
        {"env": "a=b"},
        {"env": "a,b"},
        {"env": "été"},
        {"Env": "prod", "env": "dev"},
        {f"k{i}": "v" for i in range(ca.MAX_TAGS + 1)},
    ):
        resp = await c.patch(one, headers=H(tok), json={"tags": tags})
        assert resp.status_code == 400, (tags, resp.text)
    for patch in ({"tags": {"env": 1}}, {"tags": ["env=prod"]}, {"allow_caller_tags": "no"}):
        resp = await c.patch(one, headers=H(tok), json=patch)
        assert resp.status_code == 422, (patch, resp.text)
    resp = await c.patch(one, headers=H(tok), json={"allow_caller_tags": None})
    assert resp.status_code == 400
    await _issue(env, name="bad-tags", tags={"ps:x": "1"}, status=400)
    # A refusal records the raw input that was tried.
    async with env["f"]() as s:
        refused = {
            r.action: r.details
            for r in (
                await s.execute(
                    select(AuditEvent)
                    .where(AuditEvent.outcome == "failure")
                    .order_by(AuditEvent.seq.desc())
                )
            ).scalars()
        }
    assert refused["virtual_key.create"]["tags"] == {"ps:x": "1"}
    first_update = await _first_refused_update(env)
    assert first_update["tags"] == {"ps:asset": "x"}


async def _first_refused_update(e) -> dict:
    async with e["f"]() as s:
        return (
            (
                await s.execute(
                    select(AuditEvent)
                    .where(
                        AuditEvent.outcome == "failure",
                        AuditEvent.action == "virtual_key.update",
                    )
                    .order_by(AuditEvent.seq)
                )
            )
            .scalars()
            .first()
            .details
        )


def test_migration_080_adds_the_tag_columns():
    pytest.importorskip("alembic")
    path = (
        Path(__file__).resolve().parents[2] / "db" / "alembic" / "versions" / "080_virtual_key_tags.py"
    )
    spec = importlib.util.spec_from_file_location("m080", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "080" and module.TABLE == VirtualKey.__tablename__
    assert {"tags", "allow_caller_tags"} <= set(VirtualKey.__table__.columns.keys())
