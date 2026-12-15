"""Provider object ownership for gateway virtual keys (#343, migration 081)
against a real PostgreSQL database (PS_TEST_DATABASE_URL).

Covers: the key's ``object_scope`` (issue, patch, audit, resolution), the
gateway routes (record: first writer wins, ids validated, a key of another
tenant refused; lookup), the resolution scope they need, the admin routes
(list, assign, reassign with an audit row naming the previous owner),
deleting a key forgetting its objects, and tenant isolation with row-level
security enforced.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path

import pytest
from collector import rls
from db.models import AuditEvent, VirtualKeyObject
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


async def test_deleting_a_key_forgets_its_objects(env):  # noqa: F811
    c, tok, f, ingest = env["c"], env["tok"], env["f"], env["resolver"]
    a = await _issue(env)
    await _record(c, ingest, a["id"], ["file-a1"])
    assert (await c.delete(f"{BASE}/{a['id']}", headers=H(tok))).status_code == 204
    assert (await _lookup(c, ingest, ["file-a1"]))["owners"] == {}
    async with f() as s:
        assert (await s.execute(select(func.count()).select_from(VirtualKeyObject))).scalar_one() == 0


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
    finally:
        async with engine.begin() as conn:
            await rls.disable(conn)
    assert KEY_B  # tenant B's ingest key exists (from the shared helpers)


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
