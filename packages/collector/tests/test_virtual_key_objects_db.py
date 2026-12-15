"""Provider object ownership for gateway virtual keys (#343, migration 081)
against a real PostgreSQL database (PS_TEST_DATABASE_URL).

Covers: the key's ``object_scope`` (issue, patch, audit, resolution), the
gateway routes (record: first writer wins, ids validated, a key of another
tenant refused; lookup), the resolution scope they need, the admin routes
(list, assign, reassign with an audit row naming the previous owner),
deleting a key keeping its objects (083), bulk reassignment (pool checks,
audit, on delete), the object retention setting, and tenant isolation
with row-level security enforced (cross-tenant moves refused).
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path

import pytest
from collector import rls
from db.models import AuditEvent, Tenant, VirtualKeyObject
from sqlalchemy import func, select

from tests.test_virtual_keys_db import (
    BASE,
    KEY_B,
    H,
    _add_tenant_b,
    _cred,
    _issue,
    _post,
    _resolve,
    _resolver_key,
    _settings,  # noqa: F401  (autouse fixture)
    _token,
    env,  # noqa: F401  (fixture)
)

pytestmark = pytest.mark.scoped_admin_default

OBJECTS = "/api/v1/virtual-keys/objects"
LOOKUP = OBJECTS + "/lookup"


async def _record(c, ingest, key_id, ids, status=200, object_type="file"):
    resp = await c.post(
        OBJECTS,
        headers=H(ingest),
        json={
            "virtual_key_id": key_id,
            "objects": [{"object_id": i, "object_type": object_type, "provider": "openai"} for i in ids],
        },
    )
    assert resp.status_code == status, resp.text
    return resp.json()


async def _lookup(c, ingest, ids, status=200):
    resp = await c.post(LOOKUP, headers=H(ingest), json={"object_ids": ids})
    assert resp.status_code == status, resp.text
    return resp.json()


async def test_object_scope_is_issued_patched_audited_and_resolved(env):  # noqa: F811
    c, tok, f = env["c"], env["tok"], env["f"]
    plain = await _issue(env)
    assert plain["object_scope"] == "key"
    assert (await _resolve(c, env["resolver"], plain["key"]))["virtual_key"]["object_scope"] == "key"
    admin = await _issue(env, name="pool-admin", object_scope="pool")
    assert admin["object_scope"] == "pool"
    assert (await _resolve(c, env["resolver"], admin["key"]))["virtual_key"]["object_scope"] == "pool"

    one = f"{BASE}/{plain['id']}"
    resp = await c.patch(one, headers=H(tok), json={"object_scope": "pool"})
    assert resp.status_code == 200 and resp.json()["object_scope"] == "pool"
    for bad in ({"object_scope": "tenant"}, {"object_scope": None}):
        assert (await c.patch(one, headers=H(tok), json=bad)).status_code == 400
    await _issue(env, name="bad-scope", object_scope="all", status=400)
    async with f() as s:
        details = [
            r.details
            for r in (
                await s.execute(
                    select(AuditEvent)
                    .where(AuditEvent.action == "virtual_key.update")
                    .order_by(AuditEvent.seq)
                )
            ).scalars()
        ]
    assert details[0]["object_scope"] == "pool"


async def test_record_and_lookup_first_writer_wins(env):  # noqa: F811
    c, ingest = env["c"], env["resolver"]
    a = await _issue(env, name="team-a")
    b = await _issue(env, name="team-b")
    out = await _record(c, ingest, a["id"], ["file-a1", "file-a2"])
    assert out == {"owners": {"file-a1": a["id"], "file-a2": a["id"]}}
    # B cannot take A's file; its new one is recorded.
    out = await _record(c, ingest, b["id"], ["file-a1", "file-b1"])
    assert out["owners"] == {"file-a1": a["id"], "file-b1": b["id"]}
    out = await _lookup(c, ingest, ["file-a1", "file-b1", "file-unknown"])
    assert out == {"owners": {"file-a1": a["id"], "file-b1": b["id"]}}
    # Bedrock batch ids are URL-encoded ARNs.
    arn = "arn%3Aaws%3Abedrock%3Aus-east-1%3A1%3Amodel-invocation-job%2Fabc"
    assert (await _record(c, ingest, a["id"], [arn], object_type="batch"))["owners"][arn] == a["id"]

    # Validation: ids, types, sizes, unknown key.
    await _record(c, ingest, a["id"], ["has space"], status=400)
    await _record(c, ingest, a["id"], ["x" * 513], status=422)
    await _record(c, ingest, a["id"], ["ok"], status=400, object_type="Bad Type")
    await _record(c, ingest, str(uuid.uuid4()), ["file-z"], status=404)
    await _lookup(c, ingest, ["x"] * 501, status=422)
    resp = await c.post(OBJECTS, headers=H(ingest), json={"virtual_key_id": a["id"], "objects": [], "extra": 1})
    assert resp.status_code == 422


async def test_gateway_routes_need_the_resolution_scope(env):  # noqa: F811
    c, tok = env["c"], env["tok"]
    a = await _issue(env)
    plain_ingest = await _resolver_key(c, tok, scopes=("ingest:write",))
    for path, body in (
        (OBJECTS, {"virtual_key_id": a["id"], "objects": []}),
        (LOOKUP, {"object_ids": ["file-1"]}),
    ):
        assert (await c.post(path, headers=H(plain_ingest), json=body)).status_code == 403
        assert (await c.post(path, headers=H(tok), json=body)).status_code in (401, 403)
        assert (await c.post(path, json=body)).status_code == 401


async def test_admin_list_assign_and_reassign(env):  # noqa: F811
    c, tok, f, ingest = env["c"], env["tok"], env["f"], env["resolver"]
    a = await _issue(env, name="team-a")
    b = await _issue(env, name="team-b")
    await _record(c, ingest, a["id"], ["file-a1"])

    listed = (await c.get(f"{BASE}/{a['id']}/objects", headers=H(tok))).json()["data"]
    assert [o["object_id"] for o in listed] == ["file-a1"]
    assert listed[0]["provider"] == "openai" and listed[0]["virtual_key_id"] == a["id"]
    assert (await c.get(f"{BASE}/{a['id']}/objects?limit=0", headers=H(tok))).status_code == 400

    # An object made outside the gateway: assigned (201).
    resp = await c.post(
        f"{BASE}/{b['id']}/objects",
        headers=H(tok),
        json={"object_id": "file-dashboard", "object_type": "file"},
    )
    assert resp.status_code == 201, resp.text
    # A's object: 409 without reassign, 200 with it.
    resp = await c.post(
        f"{BASE}/{b['id']}/objects", headers=H(tok), json={"object_id": "file-a1", "object_type": "file"}
    )
    assert resp.status_code == 409
    resp = await c.post(
        f"{BASE}/{b['id']}/objects",
        headers=H(tok),
        json={"object_id": "file-a1", "object_type": "file", "reassign": True},
    )
    assert resp.status_code == 200 and resp.json()["virtual_key_id"] == b["id"]
    assert (await _lookup(c, ingest, ["file-a1"]))["owners"]["file-a1"] == b["id"]
    async with f() as s:
        rows = [
            (r.outcome, r.details)
            for r in (
                await s.execute(
                    select(AuditEvent)
                    .where(AuditEvent.action == "virtual_key.object_assign")
                    .order_by(AuditEvent.seq)
                )
            ).scalars()
        ]
    assert [o for o, _ in rows] == ["success", "failure", "success"]
    assert rows[0][1]["previous_virtual_key_id"] is None
    assert rows[2][1]["previous_virtual_key_id"] == a["id"]
    assert (
        await c.post(
            f"{BASE}/{uuid.uuid4()}/objects", headers=H(tok), json={"object_id": "x", "object_type": "file"}
        )
    ).status_code == 404


async def test_deleting_a_key_keeps_its_objects_fail_closed(env):  # noqa: F811
    c, tok, f, ingest = env["c"], env["tok"], env["f"], env["resolver"]
    a = await _issue(env, name="team-a")
    b = await _issue(env, name="team-b")
    await _record(c, ingest, a["id"], ["file-a1", "file-a2"])
    assert (await c.delete(f"{BASE}/{a['id']}", headers=H(tok))).status_code == 204
    # The deleted key still owns them: no other key-scoped key reaches them
    # and the gateway cannot record them for another key.
    assert (await _lookup(c, ingest, ["file-a1"]))["owners"] == {"file-a1": a["id"]}
    out = await _record(c, ingest, b["id"], ["file-a1"])
    assert out["owners"] == {"file-a1": a["id"]}
    # An admin assignment without reassign is refused, as for a live owner.
    resp = await c.post(
        f"{BASE}/{b['id']}/objects", headers=H(tok), json={"object_id": "file-a1", "object_type": "file"}
    )
    assert resp.status_code == 409
    # The deleted key's records can still be listed.
    listed = (await c.get(f"{BASE}/{a['id']}/objects", headers=H(tok))).json()["data"]
    assert sorted(o["object_id"] for o in listed) == ["file-a1", "file-a2"]
    assert (await c.get(f"{BASE}/{uuid.uuid4()}/objects", headers=H(tok))).status_code == 404
    async with f() as s:
        assert (await s.execute(select(func.count()).select_from(VirtualKeyObject))).scalar_one() == 2
        row = (
            await s.execute(select(AuditEvent).where(AuditEvent.action == "virtual_key.delete"))
        ).scalar_one()
    assert row.details == {"objects_kept": 2}
    # ...and moved after the deletion.
    resp = await c.post(
        f"{BASE}/{a['id']}/objects/reassign", headers=H(tok), json={"to_virtual_key_id": b["id"]}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"from_virtual_key_id": a["id"], "to_virtual_key_id": b["id"], "reassigned": 2}
    assert (await _lookup(c, ingest, ["file-a1", "file-a2"]))["owners"] == {
        "file-a1": b["id"],
        "file-a2": b["id"],
    }


async def _record_with_cred(c, ingest, key_id, object_id, cred_id, provider="openai"):
    resp = await c.post(
        OBJECTS,
        headers=H(ingest),
        json={
            "virtual_key_id": key_id,
            "objects": [
                {"object_id": object_id, "object_type": "file", "provider": provider, "credential_id": cred_id}
            ],
        },
    )
    assert resp.status_code == 200, resp.text


async def test_bulk_reassign_checks_the_target_pool_and_is_audited(env):  # noqa: F811
    c, tok, f, ingest, creds = env["c"], env["tok"], env["f"], env["resolver"], env["creds"]
    old = await _issue(env, name="old", credential_ids=[creds["o1"], creds["a1"]])
    await _record_with_cred(c, ingest, old["id"], "file-o1", creds["o1"])
    await _record_with_cred(c, ingest, old["id"], "msgbatch_1", creds["a1"], provider="anthropic")
    await _record(c, ingest, old["id"], ["file-provider-only"])  # provider openai, no credential
    url = f"{BASE}/{old['id']}/objects/reassign"

    # A target whose pool lacks o1 and every anthropic credential: refused,
    # nothing moves (all or nothing).
    narrow = await _issue(env, name="narrow", credential_ids=[creds["o2"]])
    resp = await c.post(url, headers=H(tok), json={"to_virtual_key_id": narrow["id"]})
    assert resp.status_code == 409 and "2 object(s)" in resp.json()["detail"]["detail"]
    # match=provider: openai objects would do, the anthropic one still not.
    resp = await c.post(url, headers=H(tok), json={"to_virtual_key_id": narrow["id"], "match": "provider"})
    assert resp.status_code == 409 and "1 object(s)" in resp.json()["detail"]["detail"]
    assert set((await _lookup(c, ingest, ["file-o1", "msgbatch_1"]))["owners"].values()) == {old["id"]}

    # Bad input.
    resp = await c.post(url, headers=H(tok), json={"to_virtual_key_id": old["id"]})
    assert resp.status_code == 400
    resp = await c.post(url, headers=H(tok), json={"to_virtual_key_id": narrow["id"], "match": "any"})
    assert resp.status_code == 400
    resp = await c.post(url, headers=H(tok), json={"to_virtual_key_id": str(uuid.uuid4())})
    assert resp.status_code == 404
    resp = await c.post(
        f"{BASE}/{uuid.uuid4()}/objects/reassign", headers=H(tok), json={"to_virtual_key_id": narrow["id"]}
    )
    assert resp.status_code == 404
    # A revoked target: refused.
    gone = await _issue(env, name="gone", credential_ids=[creds["o1"], creds["a1"]])
    assert (await c.post(f"{BASE}/{gone['id']}/revoke", headers=H(tok))).status_code == 200
    resp = await c.post(url, headers=H(tok), json={"to_virtual_key_id": gone["id"]})
    assert resp.status_code == 409 and "revoked" in resp.json()["detail"]["detail"]

    # The rotated key (same pool): all three move.
    new = await _issue(env, name="new", credential_ids=[creds["a1"], creds["o1"]])
    resp = await c.post(url, headers=H(tok), json={"to_virtual_key_id": new["id"]})
    assert resp.status_code == 200 and resp.json()["reassigned"] == 3
    owners = (await _lookup(c, ingest, ["file-o1", "msgbatch_1", "file-provider-only"]))["owners"]
    assert set(owners.values()) == {new["id"]}
    # Nothing left: a second run moves nothing.
    resp = await c.post(url, headers=H(tok), json={"to_virtual_key_id": new["id"]})
    assert resp.status_code == 200 and resp.json()["reassigned"] == 0

    async with f() as s:
        rows = [
            (r.outcome, r.status_code, r.details)
            for r in (
                await s.execute(
                    select(AuditEvent)
                    .where(AuditEvent.action == "virtual_key.objects_reassign")
                    .order_by(AuditEvent.seq)
                )
            ).scalars()
        ]
    assert [(o, st) for o, st, _ in rows][:2] == [("failure", 409), ("failure", 409)]
    assert rows[-2] == (
        "success",
        200,
        {"to_virtual_key_id": new["id"], "match": "credential", "objects_reassigned": 3},
    )


async def test_delete_with_reassign_moves_the_objects_or_keeps_the_key(env):  # noqa: F811
    c, tok, f, ingest, creds = env["c"], env["tok"], env["f"], env["resolver"], env["creds"]
    old = await _issue(env, name="old", credential_ids=[creds["o1"]])
    await _record_with_cred(c, ingest, old["id"], "file-o1", creds["o1"])
    narrow = await _issue(env, name="narrow", credential_ids=[creds["a1"]])
    # A target that cannot reach them: the delete is refused and the key stays.
    resp = await c.delete(f"{BASE}/{old['id']}?reassign_objects_to={narrow['id']}", headers=H(tok))
    assert resp.status_code == 409
    assert (await c.get(f"{BASE}/{old['id']}", headers=H(tok))).status_code == 200
    new = await _issue(env, name="new", credential_ids=[creds["o1"]])
    resp = await c.delete(f"{BASE}/{old['id']}?reassign_objects_to={new['id']}", headers=H(tok))
    assert resp.status_code == 204
    assert (await _lookup(c, ingest, ["file-o1"]))["owners"] == {"file-o1": new["id"]}
    async with f() as s:
        rows = [
            (r.outcome, r.details)
            for r in (
                await s.execute(
                    select(AuditEvent).where(AuditEvent.action == "virtual_key.delete").order_by(AuditEvent.seq)
                )
            ).scalars()
        ]
    assert rows[0][0] == "failure"
    assert rows[1] == (
        "success",
        {"reassign_objects_to": new["id"], "match": "credential", "objects_reassigned": 1, "objects_kept": 0},
    )


async def test_reassign_ignores_disabled_target_credentials_and_bad_match(env):  # noqa: F811
    from datetime import UTC, datetime

    from db.models import InferenceCredential
    from sqlalchemy import update

    c, tok, f, ingest, creds = env["c"], env["tok"], env["f"], env["resolver"], env["creds"]
    old = await _issue(env, name="old", credential_ids=[creds["o1"]])
    await _record_with_cred(c, ingest, old["id"], "file-o1", creds["o1"])
    new = await _issue(env, name="new", credential_ids=[creds["o1"]])
    async with f() as s:
        await s.execute(
            update(InferenceCredential)
            .where(InferenceCredential.id == uuid.UUID(creds["o1"]))
            .values(disabled_at=datetime.now(UTC))
        )
        await s.commit()
    # The target's only openai credential is disabled: it cannot serve them.
    resp = await c.post(
        f"{BASE}/{old['id']}/objects/reassign", headers=H(tok), json={"to_virtual_key_id": new["id"]}
    )
    assert resp.status_code == 409
    assert (await _lookup(c, ingest, ["file-o1"]))["owners"] == {"file-o1": old["id"]}
    resp = await c.delete(f"{BASE}/{old['id']}?reassign_objects_to={new['id']}&match=any", headers=H(tok))
    assert resp.status_code == 422
    assert (await c.get(f"{BASE}/{old['id']}", headers=H(tok))).status_code == 200


async def test_crosswise_moves_do_not_deadlock(env):  # noqa: F811
    import asyncio

    c, tok, ingest = env["c"], env["tok"], env["resolver"]
    a = await _issue(env, name="cross-a")
    b = await _issue(env, name="cross-b")
    await _record(c, ingest, a["id"], [f"file-a{i}" for i in range(50)])
    await _record(c, ingest, b["id"], [f"file-b{i}" for i in range(50)])
    for _ in range(3):
        r1, r2 = await asyncio.gather(
            c.post(f"{BASE}/{a['id']}/objects/reassign", headers=H(tok), json={"to_virtual_key_id": b["id"]}),
            c.post(f"{BASE}/{b['id']}/objects/reassign", headers=H(tok), json={"to_virtual_key_id": a["id"]}),
        )
        assert {r1.status_code, r2.status_code} == {200}, (r1.text, r2.text)
    owners = (await _lookup(c, ingest, [f"file-a{i}" for i in range(50)] + [f"file-b{i}" for i in range(50)]))[
        "owners"
    ]
    assert len(owners) == 100 and set(owners.values()) <= {a["id"], b["id"]}


async def test_object_retention_put_waits_for_a_concurrent_settings_change(env):  # noqa: F811
    """PUT /object-retention locks the tenant row: a legal hold written by a
    concurrent transaction is kept, not overwritten with a stale copy."""
    import asyncio

    from sqlalchemy import text

    c, tok, f, engine = env["c"], env["tok"], env["f"], env["engine"]
    async with engine.connect() as conn:
        trans = await conn.begin()
        await conn.execute(text("SELECT 1 FROM tenants WHERE id = :t FOR UPDATE"), {"t": env["tid"]})
        put = asyncio.create_task(
            c.put(f"{BASE}/object-retention", headers=H(tok), json={"retention_days": 30})
        )
        await asyncio.sleep(0.5)
        assert not put.done()  # blocked on the row lock
        await conn.execute(
            text(
                "UPDATE tenants SET settings = coalesce(settings, '{}'::jsonb) || "
                "'{\"legal_hold\": {\"since\": \"2026-12-15T00:00:00Z\"}}'::jsonb WHERE id = :t"
            ),
            {"t": env["tid"]},
        )
        await trans.commit()
        resp = await put
    assert resp.status_code == 200, resp.text
    async with f() as s:
        tenant = await s.get(Tenant, env["tid"])
        assert tenant.settings["legal_hold"] == {"since": "2026-12-15T00:00:00Z"}
        assert tenant.settings["virtual_key_object_retention_days"] == 30


async def test_object_retention_setting(env, monkeypatch):  # noqa: F811
    from collector import retention
    from collector.config import settings

    monkeypatch.setattr(settings, "virtual_key_object_retention_days_default", 0)
    c, tok, f = env["c"], env["tok"], env["f"]
    url = f"{BASE}/object-retention"
    assert (await c.get(url, headers=H(tok))).json() == {
        "retention_days": None,
        "effective_retention_days": None,
    }
    resp = await c.put(url, headers=H(tok), json={"retention_days": 90})
    assert resp.status_code == 200 and resp.json() == {"retention_days": 90, "effective_retention_days": 90}
    for bad in ({"retention_days": -1}, {"retention_days": 36501}, {"retention_days": "9"}, {"x": 1}):
        assert (await c.put(url, headers=H(tok), json=bad)).status_code == 422
    resp = await c.put(url, headers=H(tok), json={"retention_days": 0})
    assert resp.json() == {"retention_days": 0, "effective_retention_days": None}
    resp = await c.put(url, headers=H(tok), json={"retention_days": None})
    assert resp.json() == {"retention_days": None, "effective_retention_days": None}
    async with f() as s:
        tenant = await s.get(Tenant, env["tid"])
        assert retention.OBJECT_RETENTION_SETTING_KEY not in (tenant.settings or {})
        rows = (
            await s.execute(
                select(AuditEvent.details)
                .where(AuditEvent.action == "virtual_key.object_retention_set")
                .order_by(AuditEvent.seq)
            )
        ).scalars().all()
    assert [r["retention_days"] for r in rows] == [90, 0, None]
    # Read-only tokens can read but not set.
    ro = await _token(c, env["tid"], scopes=["admin:read"])
    assert (await c.get(url, headers=H(ro))).status_code == 200
    assert (await c.put(url, headers=H(ro), json={"retention_days": 5})).status_code == 403


async def test_tenants_cannot_see_or_claim_each_others_objects_under_rls(env):  # noqa: F811
    c, engine, ingest = env["c"], env["engine"], env["resolver"]
    b_tenant = await _add_tenant_b(engine)
    tok_b = await _token(c, b_tenant)
    a = await _issue(env)
    await _record(c, ingest, a["id"], ["file-a1"])
    async with engine.begin() as conn:
        await rls.enable(conn)
    try:
        resolver_b = await _resolver_key(c, tok_b)
        cred_b = await _cred(c, tok_b, "openai", "b", "sk-proj-TENANT-B-0002")
        b_key = await _post(c, tok_b, BASE, {"name": "own", "credential_ids": [cred_b]})
        assert (await _lookup(c, resolver_b, ["file-a1"]))["owners"] == {}
        # B's gateway cannot record for A's key, and its own record of the
        # same id does not touch A's (one owner per tenant and id).
        await _record(c, resolver_b, a["id"], ["file-x"], status=404)
        out = await _record(c, resolver_b, b_key["id"], ["file-a1"])
        assert out["owners"] == {"file-a1": b_key["id"]}
        assert (await _lookup(c, ingest, ["file-a1"]))["owners"] == {"file-a1": a["id"]}
        assert (await c.get(f"{BASE}/{a['id']}/objects", headers=H(tok_b))).status_code == 404
        # Cross-tenant bulk moves: tenant B cannot move A's objects to its
        # key, nor its own objects to A's key; A's admin cannot take B's.
        tok_a = env["tok"]
        resp = await c.post(
            f"{BASE}/{a['id']}/objects/reassign", headers=H(tok_b), json={"to_virtual_key_id": b_key["id"]}
        )
        assert resp.status_code == 404
        resp = await c.post(
            f"{BASE}/{b_key['id']}/objects/reassign", headers=H(tok_b), json={"to_virtual_key_id": a["id"]}
        )
        assert resp.status_code == 404
        resp = await c.post(
            f"{BASE}/{b_key['id']}/objects/reassign", headers=H(tok_a), json={"to_virtual_key_id": a["id"]}
        )
        assert resp.status_code == 404
        resp = await c.delete(f"{BASE}/{b_key['id']}?reassign_objects_to={a['id']}", headers=H(tok_b))
        assert resp.status_code == 404
        assert (await _lookup(c, ingest, ["file-a1"]))["owners"] == {"file-a1": a["id"]}
        assert (await _lookup(c, resolver_b, ["file-a1"]))["owners"] == {"file-a1": b_key["id"]}
    finally:
        async with engine.begin() as conn:
            await rls.disable(conn)
    assert KEY_B  # tenant B's ingest key exists (from the shared helpers)


def test_migration_083_drops_the_cascade():
    path = Path(__file__).resolve().parents[2] / "db" / "alembic" / "versions" / "083_virtual_key_object_lifecycle.py"
    spec = importlib.util.spec_from_file_location("migration_083", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "083"
    assert not VirtualKeyObject.__table__.c.virtual_key_id.foreign_keys


def test_migration_081_and_rls_registration():
    pytest.importorskip("alembic")
    from db.rls import TENANT_TABLES

    path = Path(__file__).resolve().parents[2] / "db" / "alembic" / "versions" / "081_virtual_key_objects.py"
    spec = importlib.util.spec_from_file_location("migration_081", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "081"
    assert TENANT_TABLES["virtual_key_objects"] == "tenant_id"


async def test_storage_buckets_are_issued_patched_audited_and_resolved(env):  # noqa: F811
    c, tok, f = env["c"], env["tok"], env["f"]
    plain = await _issue(env, name="unpinned")
    assert plain["storage_buckets"] is None
    res = await _resolve(c, env["resolver"], plain["key"])
    assert res["virtual_key"]["storage_buckets"] is None
    pinned = await _issue(env, name="pinned", storage_buckets={"bedrock": "team-a-batches"})
    assert pinned["storage_buckets"] == {"bedrock": "team-a-batches"}
    res = await _resolve(c, env["resolver"], pinned["key"])
    assert res["virtual_key"]["storage_buckets"] == {"bedrock": "team-a-batches"}

    one = f"{BASE}/{plain['id']}"
    both = {"bedrock": "team-b", "vertex-ai": "team_b-gcs"}
    resp = await c.patch(one, headers=H(tok), json={"storage_buckets": both})
    assert resp.status_code == 200 and resp.json()["storage_buckets"] == both
    assert (await _resolve(c, env["resolver"], plain["key"]))["virtual_key"][
        "storage_buckets"
    ] == both
    for bad in ({"openai": "x-bucket"}, {"bedrock": "s3://x"}, {"bedrock": "A"}):
        resp = await c.patch(one, headers=H(tok), json={"storage_buckets": bad})
        assert resp.status_code == 400, resp.text
    await _issue(env, name="bad-bucket", storage_buckets={"bedrock": "a/b"}, status=400)
    # A pool key is never pinned: refused on issue and on a scope change.
    resp = await c.patch(one, headers=H(tok), json={"object_scope": "pool"})
    assert resp.status_code == 400, resp.text
    await _issue(
        env, name="pool-pinned", object_scope="pool", storage_buckets={"bedrock": "x-y-z"}, status=400
    )
    # Clearing unpins.
    resp = await c.patch(one, headers=H(tok), json={"storage_buckets": None})
    assert resp.status_code == 200 and resp.json()["storage_buckets"] is None

    async with f() as s:
        rows = (
            await s.execute(
                select(AuditEvent)
                .where(AuditEvent.action.in_(["virtual_key.create", "virtual_key.update"]))
                .order_by(AuditEvent.seq)
            )
        ).scalars().all()
    creates = [r for r in rows if r.action == "virtual_key.create" and r.outcome == "success"]
    assert {"bedrock": "team-a-batches"} in [r.details.get("storage_buckets") for r in creates]
    updates = [r.details for r in rows if r.action == "virtual_key.update"]
    assert updates[0]["storage_buckets"] == both
    # The refused changes are audited too (outcome failure), with the input.
    assert {"openai": "x-bucket"} in [u.get("storage_buckets") for u in updates]
    assert updates[-1]["storage_buckets"] is None


async def test_storage_buckets_need_the_virtual_keys_admin_scope(env):  # noqa: F811
    c = env["c"]
    key = await _issue(env, name="scoped")
    reader = await _token(c, env["tid"], scopes=["admin:read"])
    resp = await c.patch(
        f"{BASE}/{key['id']}", headers=H(reader), json={"storage_buckets": {"bedrock": "x-y-z"}}
    )
    assert resp.status_code == 403
