"""Per-project payload logging settings and refused calls (#352) against a
real PostgreSQL database (PS_TEST_DATABASE_URL) with row-level security
enforced: a project's own setting (full needs an owner, every change
audited, tenant isolation), applied at ingest to the call's project and
carried to gateways in the policy bundle; calls the gateway refused before
they ran stored as metadata only, never with content (storage scanned),
covered by retention, tenant erasure and erasure by end user."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from collector import payload_logging, retention
from db.models import CallPayload, PartnerCredential, Project
from sqlalchemy import select, text, update

from tests.test_payload_logging_db import (  # noqa: F401 - fixtures and helpers
    A,
    H,
    _actions,
    _bootstrap,
    _ingest,
    _member_token,
    _rows,
    _set,
    _settings,
    client,
)
from tests.test_rls_db import (  # noqa: F401 - fixture and keys
    KEY_A,
    KEY_B,
    PARTNER_KEY_A,
    rls_db,
)


async def _project(c, token, name=None) -> str:
    team = await c.post(f"{A}/teams", headers=H(token), json={"name": f"t-{uuid.uuid4().hex[:6]}"})
    assert team.status_code == 201, team.text
    proj = await c.post(
        f"{A}/projects",
        headers=H(token),
        json={"team_id": team.json()["id"], "name": name or f"p-{uuid.uuid4().hex[:6]}"},
    )
    assert proj.status_code == 201, proj.text
    return proj.json()["id"]


async def _gateway_key(c, token) -> str:
    """A key as the gateway holds it: ingest and virtual-key resolution."""
    resp = await c.post(
        f"{A}/api-keys",
        headers=H(token),
        json={"name": f"gw-{uuid.uuid4().hex[:6]}", "scopes": ["ingest:write", "virtual-keys:resolve"]},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["key"]


def _url(project_id: str) -> str:
    return f"{A}/projects/{project_id}/payload-logging"


async def _set_project(c, token, project_id, status=200, **body) -> dict:
    resp = await c.put(_url(project_id), headers=H(token), json=body)
    assert resp.status_code == status, resp.text
    return resp.json()


async def test_project_setting_owner_rules_audit_and_isolation(rls_db, client):  # noqa: F811
    c, a, b = client, rls_db["a"], rls_db["b"]
    boot = await _bootstrap(c, a)
    owner = await _member_token(c, boot, "owner")
    admin = await _member_token(c, boot, "admin")
    pid = await _project(c, boot)

    # No setting of its own: the tenant's, inherited.
    got = await c.get(_url(pid), headers=H(KEY_A))
    assert got.status_code == 200
    assert got.json() == {
        "project_id": pid, "inherited": True, "mode": "off", "sample_rate": 1.0,
        "on_error_only": False, "routes": [],
    }
    # Full needs an owner, here as for the tenant.
    await _set_project(c, admin, pid, 403, mode="full")
    await _set_project(c, KEY_A, pid, 403, mode="full")
    out = await _set_project(c, admin, pid, mode="metadata", sample_rate=0.5, routes=["/v1/*"])
    assert out == {
        "project_id": pid, "inherited": False, "mode": "metadata", "sample_rate": 0.5,
        "on_error_only": False, "routes": ["/v1/*"],
    }
    assert (await _set_project(c, owner, pid, mode="full"))["mode"] == "full"
    # No retention per project; validation as for the tenant.
    await _set_project(c, owner, pid, 422, mode="metadata", retention_days=3)
    await _set_project(c, owner, pid, 422, mode="loud")
    assert (await _set_project(c, admin, pid, mode="off"))["mode"] == "off"

    # While the tenant logs in full, inheriting it is an owner's decision.
    await _set(c, owner, mode="full")
    resp = await c.delete(_url(pid), headers=H(admin))
    assert resp.status_code == 403, resp.text
    resp = await c.delete(_url(pid), headers=H(owner))
    assert resp.status_code == 200 and resp.json()["inherited"] is True
    assert resp.json()["mode"] == "full"
    # Deleting again changes nothing and writes no audit row.
    assert (await c.delete(_url(pid), headers=H(admin))).status_code == 200

    rows = [
        r for r in await _actions(rls_db["plain"], a, payload_logging.SET_ACTION)
        if r.target_type == "project"
    ]
    assert [(r.details["previous_mode"], r.details["mode"]) for r in rows] == [
        ("inherit", "metadata"), ("metadata", "full"), ("full", "off"), ("off", "inherit"),
    ]
    assert {r.target_id for r in rows} == {pid}
    assert rows[-1].details["effective_mode"] == "full"
    assert "effective_mode" not in rows[0].details

    # Another tenant's project, and an unknown one, are 404.
    other_boot = await _bootstrap(c, b)
    other = await _project(c, other_boot)
    for token, project in ((boot, other), (boot, str(uuid.uuid4())), (other_boot, pid)):
        assert (await c.get(_url(project), headers=H(token))).status_code == 404
        resp = await c.put(_url(project), headers=H(token), json={"mode": "metadata"})
        assert resp.status_code == 404
        assert (await c.delete(_url(project), headers=H(token))).status_code == 404

    # The projects API cannot set it: the field is not part of a project.
    resp = await c.patch(f"{A}/projects/{pid}", headers=H(boot), json={"payload_logging": {}})
    assert resp.status_code == 422


async def test_ingest_applies_the_calls_project_setting(rls_db, client):  # noqa: F811
    c, a = client, rls_db["a"]
    boot = await _bootstrap(c, a)
    logged = await _project(c, boot)
    silent = await _project(c, boot)
    plain = await _project(c, boot)
    await _set(c, boot, mode="metadata")
    await _set_project(c, boot, logged, mode="full")
    await _set_project(c, boot, silent, mode="off")
    gw = await _gateway_key(c, boot)

    # The gateway's key (it resolves virtual-key bindings) applies a project
    # setting wider than the tenant's.
    out = await _ingest(c, gw, "p-full", project_id=logged)
    assert out["stored"] and out["mode"] == "full" and out["project_id"] == logged
    # Any other ingest key does not: the tenant's setting applies.
    out = await _ingest(c, KEY_A, "p-widen", project_id=logged)
    assert out["stored"] and out["mode"] == "metadata" and out["project_id"] is None
    # A narrower project setting applies for every sender.
    out = await _ingest(c, KEY_A, "p-off", project_id=silent)
    assert not out["stored"] and out["reason"] == "off" and out["project_id"] == silent
    # A project without its own setting, an unknown one and none: the tenant's.
    for call, project in (("p-plain", plain), ("p-unknown", str(uuid.uuid4())), ("p-none", None)):
        out = await _ingest(c, KEY_A, call, project_id=project)
        assert out["stored"] and out["mode"] == "metadata" and out["project_id"] is None
    # Another tenant's project is not one of this tenant's.
    other = await _project(c, await _bootstrap(c, rls_db["b"]))
    await _set_project(c, await _bootstrap(c, rls_db["b"]), other, mode="full")
    out = await _ingest(c, KEY_A, "p-foreign", project_id=other)
    assert out["mode"] == "metadata" and out["project_id"] is None
    await _ingest(c, KEY_A, "p-bad", 400, project_id="not-a-uuid")
    await _ingest(c, KEY_A, "p-bad", 400, project_id=7)

    rows = {r.call_id: r for r in await _rows(rls_db["plain"], a)}
    assert rows["p-full"].mode == "full" and rows["p-full"].ciphertext
    assert str(rows["p-full"].project_id) == logged
    assert rows["p-widen"].mode == "metadata" and rows["p-widen"].ciphertext is None
    assert str(rows["p-plain"].project_id) == plain and rows["p-plain"].ciphertext is None
    assert rows["p-unknown"].project_id is None and rows["p-foreign"].project_id is None
    assert "p-off" not in rows

    # Turning the project's setting off stops its writes at once.
    await _set_project(c, boot, logged, mode="off")
    assert (await _ingest(c, gw, "p-full-2", project_id=logged))["reason"] == "off"


async def test_untrusted_senders_get_only_narrower_project_settings(rls_db, client):  # noqa: F811
    """A tenant logging ``redacted``: an ingest key that is not the gateway's
    can name a ``full`` project but never gets unredacted content stored;
    narrower project settings (lower mode, smaller sample, fewer routes)
    apply to it."""
    c, a = client, rls_db["a"]
    boot = await _bootstrap(c, a)
    await _set(c, boot, mode="redacted", routes=["/v1/*"])
    wide, narrow, more_routes = [await _project(c, boot) for _ in range(3)]
    await _set_project(c, boot, wide, mode="full")
    await _set_project(c, boot, narrow, mode="metadata", routes=["/v1/chat/*"])
    await _set_project(c, boot, more_routes, mode="redacted", routes=["/v2/*"])
    ingest_only = (
        await c.post(f"{A}/api-keys", headers=H(boot), json={"name": "otlp", "scopes": ["ingest:write"]})
    ).json()["key"]
    email = "jane.doe@example.com"
    for key, call in ((KEY_A, "u-legacy"), (ingest_only, "u-ingest")):
        out = await _ingest(c, key, call, project_id=wide, request={"q": email})
        assert out["mode"] == "redacted" and out["project_id"] is None
        out = await _ingest(c, key, call + "-n", project_id=narrow)
        assert out["mode"] == "metadata" and out["project_id"] == narrow
        out = await _ingest(c, key, call + "-r", project_id=more_routes, route="/v2/x")
        assert out["mode"] == "redacted" and out["reason"] == "route_not_logged"
    rows = {r.call_id: r for r in await _rows(rls_db["plain"], a)}
    for call in ("u-legacy", "u-ingest"):
        assert rows[call].mode == "redacted" and rows[call].redactions == {"email": 1}
        assert rows[call + "-n"].mode == "metadata"
    async with rls_db["admin"]() as s:
        dump = (
            await s.execute(text("SELECT string_agg(t::text, ' ') FROM call_payloads t"))
        ).scalar_one()
    assert "jane.doe" not in dump

    # The gateway's key gets the project's full setting.
    gw = await _gateway_key(c, boot)
    out = await _ingest(c, gw, "u-gw", project_id=wide)
    assert out["mode"] == "full" and out["project_id"] == wide


async def test_refused_calls_are_metadata_only_never_content(rls_db, client):  # noqa: F811
    c, a = client, rls_db["a"]
    boot = await _bootstrap(c, a)
    pid = await _project(c, boot)
    secret = "jane.doe@example.com 4111 1111 1111 1111"

    # Off: nothing.
    out = await _ingest(c, KEY_A, "r-off", refused_by="guardrails", request=None, response=None)
    assert out["reason"] == "off"

    await _set(c, boot, mode="full")
    resp = await c.post(
        "/ingest/payloads",
        headers=H(KEY_A),
        json={
            "call_id": "r-1", "route": "/v1/chat/completions", "status_code": 446,
            "error": True, "user_id": "alice", "refused_by": "guardrails",
            # A sender that sends the blocked content anyway: discarded unread.
            "request": {"messages": [{"role": "user", "content": secret}]},
            "response": {"error": {"message": secret}},
        },
    )
    assert resp.status_code == 202, resp.text
    assert resp.headers["x-ps-logging"] == "full"
    assert resp.json()["stored"] and resp.json()["redactions"] == {}
    for call, refusal in (("r-2", "budget"), ("r-3", "rate_limit")):
        out = await _ingest(
            c, KEY_A, call, refused_by=refusal, status_code=429, request=None,
            response=None, request_bytes=321, project_id=pid,
        )
        assert out["stored"]
    await _ingest(c, KEY_A, "r-bad", 400, refused_by="policy")

    rows = {r.call_id: r for r in await _rows(rls_db["plain"], a)}
    assert rows["r-1"].mode == "metadata" and rows["r-1"].refused_by == "guardrails"
    assert rows["r-1"].ciphertext is None and rows["r-1"].object_key is None
    assert rows["r-1"].key_id is None and rows["r-1"].is_error
    assert rows["r-1"].user_id_hash and rows["r-1"].request_bytes > 0
    assert (rows["r-2"].refused_by, rows["r-2"].request_bytes) == ("budget", 321)
    assert str(rows["r-3"].project_id) == pid and rows["r-3"].refused_by == "rate_limit"

    # Storage scan: the blocked content is nowhere in the table.
    async with rls_db["admin"]() as s:
        dump = (
            await s.execute(text("SELECT string_agg(t::text, ' ') FROM call_payloads t"))
        ).scalar_one()
    for needle in ("jane.doe", "example.com", "4111"):
        assert needle not in dump

    # The database refuses a refused row with content.
    async with rls_db["admin"]() as s:
        try:
            await s.execute(
                update(CallPayload)
                .where(CallPayload.call_id == "r-1")
                .values(ciphertext="x")
            )
            await s.commit()
            raised = False
        except Exception:  # noqa: BLE001 - the check constraint
            await s.rollback()
            raised = True
    assert raised

    # The partner read shows the refusal and no content.
    async with rls_db["admin"]() as s:
        await s.execute(update(PartnerCredential).values(scopes=["logs:read"]))
        await s.commit()
    r = await c.get("/partner/v1/calls/r-1", headers=H(PARTNER_KEY_A))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["refused_by"] == "guardrails" and body["mode"] == "metadata"
    assert body["request"] is None and body["response"] is None
    assert body["status_code"] == 446 and body["error"] is True
    r = await c.get("/partner/v1/calls/r-3", headers=H(PARTNER_KEY_A))
    assert r.json()["project_id"] == pid


async def test_refused_rows_follow_retention_and_erasure(rls_db, client):  # noqa: F811
    c, a, b = client, rls_db["a"], rls_db["b"]
    for tenant in (a, b):
        await _set(c, await _bootstrap(c, tenant), mode="metadata", retention_days=5)
    await _ingest(c, KEY_A, "rr-old", refused_by="budget", request=None, response=None)
    await _ingest(c, KEY_A, "rr-alice", refused_by="rate_limit", user_id="alice", request=None,
                  response=None)
    await _ingest(c, KEY_A, "rr-bob", refused_by="guardrails", user_id="bob", request=None,
                  response=None)
    await _ingest(c, KEY_B, "rr-b", refused_by="budget", user_id="alice", request=None,
                  response=None)
    async with rls_db["admin"]() as s:
        await s.execute(
            update(CallPayload)
            .where(CallPayload.call_id == "rr-old")
            .values(received_at=datetime.now(UTC) - timedelta(days=6))
        )
        await s.commit()
        purged = await retention.purge_tenant_events(s, a)
    assert purged.payloads_deleted == 1

    resp = await c.post(f"{A}/users/erase", headers=H(KEY_A), json={"user_id": "alice"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["rows_erased"]["call_payloads"] == 1
    assert [r.call_id for r in await _rows(rls_db["plain"], a)] == ["rr-bob"]
    assert [r.call_id for r in await _rows(rls_db["plain"], b)] == ["rr-b"]

    async with rls_db["admin"]() as s:
        await retention.erase_tenant(s, b)
        left = (await s.execute(select(CallPayload.id).where(CallPayload.tenant_id == b))).all()
    assert left == []


async def test_policy_bundle_carries_project_settings(rls_db, client):  # noqa: F811
    c, a = client, rls_db["a"]
    boot = await _bootstrap(c, a)
    key = (
        await c.post(f"{A}/api-keys", headers=H(boot), json={"name": "gw", "scopes": ["policy:read"]})
    ).json()["key"]
    pid = await _project(c, boot)
    quiet = await _project(c, boot)

    before = await c.get("/api/v1/policy/effective", headers=H(key))
    assert "payload_logging_projects" not in before.json()

    await _set_project(c, boot, pid, mode="full", sample_rate=0.2, routes=["/v1/chat/*"])
    await _set_project(c, boot, quiet, mode="off")
    on = await c.get("/api/v1/policy/effective", headers=H(key))
    assert on.headers["etag"] != before.headers["etag"]
    body = on.json()
    # The tenant is off: no tenant setting, the projects' own only.
    assert "payload_logging" not in body
    assert body["payload_logging_projects"] == {
        pid: {
            "mode": "full", "sample_rate": 0.2, "on_error_only": False,
            "routes": ["/v1/chat/*"], "sample_key": str(a),
        },
        quiet: {"mode": "off"},
    }
    for project in (pid, quiet):
        assert (await c.delete(_url(project), headers=H(boot))).status_code == 200
    again = await c.get("/api/v1/policy/effective", headers=H(key))
    assert "payload_logging_projects" not in again.json()
    assert again.headers["etag"] == before.headers["etag"]

    # Deleting a project deletes its setting with it.
    await _set_project(c, boot, pid, mode="metadata")
    assert (await c.delete(f"{A}/projects/{pid}", headers=H(boot))).status_code == 204
    async with rls_db["admin"]() as s:
        assert (await s.execute(select(Project.id).where(Project.id == pid))).first() is None
    gone = await c.get("/api/v1/policy/effective", headers=H(key))
    assert "payload_logging_projects" not in gone.json()
