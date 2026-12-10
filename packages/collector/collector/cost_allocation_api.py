"""Shared-cost allocation rules API (#347; rules: collector/cost_allocation.py).

Tenant admin routes, mounted at /api/v1/admin, scope ``admin:costs`` (GETs
also take ``admin:read``):

  GET    /cost-allocation-rules         the tenant's rules, in the order
                                        they apply
  POST   /cost-allocation-rules         create a rule
  GET    /cost-allocation-rules/{id}    read a rule
  PUT    /cost-allocation-rules/{id}    replace a rule
  DELETE /cost-allocation-rules/{id}    delete a rule

Partner route, mounted at /partner/v1, scope ``usage:read``:

  GET    /cost/allocation-rules         the rules, for the methods the
                                        FOCUS export's AllocatedMethodId
                                        names (``ps:allocation-rule:<id>``)

Why a table and an API rather than a section of the central policy
(collector/policy_doc.py): the rules are read only by the collector's
reports, never enforced on traffic, so nothing outside the collector pulls
them and a change should not version every gateway's policy; and they name
the tenant's teams and projects, which are checked on every write (and a
team or project cannot be deleted while a rule names it).

Every write is checked against the tenant's own teams and projects and its
``settings.cost_tag_keys`` (a ``tag`` source must use a kept key), and
writes a hash-chained audit trail row (``cost_allocation_rule.create``,
``.update``, ``.delete``) with ids, names and the method; no spend.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from db.models import CostAllocationRule, Project, Team, Tenant
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from collector import cost_allocation as ca
from collector import cost_attribution
from collector.admin_auth import AdminPrincipal, add_audit, created_by, require_admin
from collector.partner_auth import PartnerPrincipal, require_scope
from collector.partner_registry import _audit, _enforce_rate_limit
from collector.sanitize import BoundedJsonRoute, StorableStr

ADMIN_SCOPE = "admin:costs"
READ_SCOPE = "usage:read"
PATH = "/cost-allocation-rules"

admin_router = APIRouter(prefix="/api/v1/admin", tags=["Admin"], route_class=BoundedJsonRoute)
partner_router = APIRouter(
    prefix="/partner/v1", tags=["Partner API"], route_class=BoundedJsonRoute
)
_ADMIN = Depends(require_admin(ADMIN_SCOPE))
_READ = Depends(require_scope(READ_SCOPE))

NAME = Field(..., min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._ -]*$")
MONTH = Field(default=None, pattern=ca.MONTH_PATTERN, description="YYYY-MM (UTC), inclusive")


def _problem(status: int, title: str, detail: str) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"type": "about:blank", "title": title, "status": status, "detail": detail},
    )


def _invalid(detail: str) -> HTTPException:
    return _problem(422, "Unprocessable Entity", detail)


# ──────────────────────────────────────────────────────────────────────
# Bodies
# ──────────────────────────────────────────────────────────────────────


class SourceBody(BaseModel):
    """The spend a rule moves. ``team`` / ``project``: ``id``;
    ``unallocated``: nothing else; ``service``: ``value``, the calling
    service; ``tag``: ``key`` and ``value``."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["team", "project", "unallocated", "service", "tag"]
    id: UUID | None = None
    key: str | None = Field(default=None, max_length=63)
    value: StorableStr | None = Field(default=None, max_length=ca.MAX_SERVICE_LENGTH)

    @model_validator(mode="after")
    def _shape(self) -> SourceBody:
        wants = {
            "team": {"id"},
            "project": {"id"},
            "unallocated": set(),
            "service": {"value"},
            "tag": {"key", "value"},
        }[self.type]
        given = {f for f in ("id", "key", "value") if getattr(self, f) is not None}
        if given != wants:
            need = ", ".join(sorted(wants)) or "no other field"
            raise ValueError(f"a {self.type} source takes {need}")
        if self.type == "tag":
            if not cost_attribution.TAG_KEY_RE.fullmatch(self.key or "") or (
                self.key or ""
            ).startswith(cost_attribution.RESERVED_TAG_PREFIX):
                raise ValueError("source.key is not a cost tag key")
            if not cost_attribution.TAG_VALUE_RE.fullmatch(self.value or ""):
                raise ValueError("source.value is not a cost tag value")
        if self.type == "service" and not (self.value or "").strip():
            raise ValueError("source.value must name a calling service")
        return self

    def stored(self) -> dict:
        out: dict = {"type": self.type}
        if self.id is not None:
            out["id"] = str(self.id)
        if self.key is not None:
            out["key"] = self.key
        if self.value is not None:
            out["value"] = self.value
        return out


class TargetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    percent: Decimal | None = Field(
        default=None,
        description="Fixed rules only: more than 0, at most 100, at most 4 decimals",
    )


class RuleBody(BaseModel):
    """A whole rule (create, and replace with PUT)."""

    model_config = ConfigDict(extra="forbid")

    name: str = NAME
    description: StorableStr | None = Field(default=None, max_length=1000)
    enabled: bool = True
    position: int = Field(default=0, ge=0, le=10_000)
    source: SourceBody
    method: Literal["fixed", "proportional"]
    basis: Literal["cost", "requests", "tokens"] | None = None
    target_type: Literal["team", "project"]
    targets: list[TargetBody] = Field(default_factory=list, max_length=ca.MAX_TARGETS)
    starts: str | None = MONTH
    ends: str | None = MONTH

    @model_validator(mode="after")
    def _consistent(self) -> RuleBody:
        ids = [t.id for t in self.targets]
        if len(set(ids)) != len(ids):
            raise ValueError("targets name the same id twice")
        if self.method == "fixed":
            if self.basis is not None:
                raise ValueError("basis is for proportional rules")
            if not self.targets:
                raise ValueError("a fixed rule needs targets with a percent each")
            units = [ca.percent_units(t.percent) if t.percent is not None else None for t in self.targets]
            if any(u is None for u in units):
                raise ValueError(
                    "every target of a fixed rule needs a percent: more than 0, "
                    f"at most 100, at most {ca.PERCENT_DECIMALS} decimals"
                )
            if sum(units) != ca.HUNDRED_PERCENT:  # type: ignore[arg-type]
                raise ValueError("the percents of a fixed rule must add up to exactly 100")
        else:
            if any(t.percent is not None for t in self.targets):
                raise ValueError("percent is for fixed rules")
            if self.basis is None:
                self.basis = "cost"
        if self.source.type == self.target_type and self.source.id in ids:
            raise ValueError("a rule cannot allocate to its own source")
        if self.starts and self.ends and self.ends < self.starts:
            raise ValueError("ends is before starts")
        return self

    def stored_targets(self) -> list[dict]:
        out = []
        for t in self.targets:
            item: dict = {"id": str(t.id)}
            if t.percent is not None:
                item["percent"] = ca.format_percent(ca.percent_units(t.percent) or 0)
            out.append(item)
        return out


# ──────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────


def serialize(row: CostAllocationRule) -> dict:
    return {
        "id": str(row.id),
        "name": row.name,
        "description": row.description,
        "enabled": row.enabled,
        "position": row.position,
        "source": row.source,
        "method": row.method,
        "basis": row.basis,
        "target_type": row.target_type,
        "targets": row.targets or [],
        "starts": row.starts,
        "ends": row.ends,
        "allocated_method_id": f"{ca.METHOD_ID_PREFIX}{row.id}",
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _now() -> datetime:
    return datetime.now(UTC)


async def _rows(db: AsyncSession, tenant_id: UUID) -> list[CostAllocationRule]:
    return list(
        (
            await db.execute(
                select(CostAllocationRule)
                .where(CostAllocationRule.tenant_id == tenant_id)
                .order_by(
                    CostAllocationRule.position,
                    CostAllocationRule.created_at,
                    CostAllocationRule.id,
                )
            )
        )
        .scalars()
        .all()
    )


async def _get(db: AsyncSession, tenant_id: UUID, rule_id: UUID) -> CostAllocationRule:
    row = (
        await db.execute(
            select(CostAllocationRule).where(
                CostAllocationRule.id == rule_id, CostAllocationRule.tenant_id == tenant_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise _problem(404, "Not Found", "Cost allocation rule not found")
    return row


async def _existing(db: AsyncSession, model, tenant_id: UUID, ids: set[UUID]) -> set[UUID]:
    if not ids:
        return set()
    return set(
        (
            await db.execute(
                select(model.id).where(model.tenant_id == tenant_id, model.id.in_(ids))
            )
        )
        .scalars()
        .all()
    )


async def _check_refs(db: AsyncSession, tenant_id: UUID, body: RuleBody) -> None:
    """The source and targets name the tenant's own teams and projects (by
    tenant_id explicitly, not only row-level security); a tag source uses a
    key the rollups keep."""
    wanted: dict[str, set[UUID]] = {"team": set(), "project": set()}
    if body.source.type in wanted and body.source.id is not None:
        wanted[body.source.type].add(body.source.id)
    wanted[body.target_type] |= {t.id for t in body.targets}
    for kind, model in (("team", Team), ("project", Project)):
        missing = wanted[kind] - await _existing(db, model, tenant_id, wanted[kind])
        if missing:
            raise _invalid(f"unknown {kind}: " + ", ".join(sorted(map(str, missing))))
    if body.source.type == "tag":
        tenant_settings = (
            await db.execute(select(Tenant.settings).where(Tenant.id == tenant_id))
        ).scalar_one_or_none()
        if body.source.key not in cost_attribution.rollup_tag_keys(tenant_settings):
            raise _invalid(
                f"source.key '{body.source.key}' must be in the tenant's "
                f"settings.{cost_attribution.SETTINGS_KEY} (only those tag keys are kept "
                "in the usage rollups that showback reads)"
            )


async def _name_taken(
    db: AsyncSession, tenant_id: UUID, name: str, exclude: UUID | None = None
) -> bool:
    stmt = select(CostAllocationRule.id).where(
        CostAllocationRule.tenant_id == tenant_id, CostAllocationRule.name == name
    )
    if exclude is not None:
        stmt = stmt.where(CostAllocationRule.id != exclude)
    return (await db.execute(stmt)).first() is not None


def _apply(row: CostAllocationRule, body: RuleBody) -> None:
    row.name = body.name
    row.description = body.description
    row.enabled = body.enabled
    row.position = body.position
    row.source = body.source.stored()
    row.method = body.method
    row.basis = body.basis
    row.target_type = body.target_type
    row.targets = body.stored_targets()
    row.starts = body.starts
    row.ends = body.ends


# ──────────────────────────────────────────────────────────────────────
# Admin routes
# ──────────────────────────────────────────────────────────────────────


@admin_router.get(PATH, summary="List the tenant's cost allocation rules")
async def list_rules(request: Request, principal: AdminPrincipal = _ADMIN) -> dict:
    return {"data": [serialize(r) for r in await _rows(request.state.db, principal.tenant_id)]}


@admin_router.post(PATH, status_code=201, summary="Create a cost allocation rule")
async def create_rule(
    body: RuleBody, request: Request, principal: AdminPrincipal = _ADMIN
) -> dict:
    db = request.state.db
    count = (
        await db.execute(
            select(func.count())
            .select_from(CostAllocationRule)
            .where(CostAllocationRule.tenant_id == principal.tenant_id)
        )
    ).scalar_one()
    if count >= ca.MAX_RULES:
        raise _problem(409, "Conflict", f"A tenant may have at most {ca.MAX_RULES} rules")
    if await _name_taken(db, principal.tenant_id, body.name):
        raise _problem(409, "Conflict", "A rule with this name already exists")
    await _check_refs(db, principal.tenant_id, body)
    row = CostAllocationRule(
        tenant_id=principal.tenant_id,
        created_by=created_by(request, principal),
        created_at=_now(),
    )
    _apply(row, body)
    db.add(row)
    await db.flush()
    await add_audit(
        request,
        db,
        tenant_id=principal.tenant_id,
        status_code=201,
        action="cost_allocation_rule.create",
        principal=principal,
        target_type="cost_allocation_rule",
        target_id=row.id,
        name=row.name,
        method=row.method,
        source_type=row.source["type"],
        allocates_to=row.target_type,
        targets=len(row.targets),
    )
    out = serialize(row)
    await db.commit()
    return out


@admin_router.get(PATH + "/{rule_id}", summary="Get a cost allocation rule")
async def get_rule(rule_id: UUID, request: Request, principal: AdminPrincipal = _ADMIN) -> dict:
    return serialize(await _get(request.state.db, principal.tenant_id, rule_id))


@admin_router.put(PATH + "/{rule_id}", summary="Replace a cost allocation rule")
async def replace_rule(
    rule_id: UUID, body: RuleBody, request: Request, principal: AdminPrincipal = _ADMIN
) -> dict:
    """The rule applies, as replaced, to every month it covers the next time
    showback or the FOCUS export is read."""
    db = request.state.db
    row = await _get(db, principal.tenant_id, rule_id)
    if await _name_taken(db, principal.tenant_id, body.name, exclude=row.id):
        raise _problem(409, "Conflict", "A rule with this name already exists")
    await _check_refs(db, principal.tenant_id, body)
    before = row.name
    _apply(row, body)
    row.updated_at = _now()
    await db.flush()
    await add_audit(
        request,
        db,
        tenant_id=principal.tenant_id,
        status_code=200,
        action="cost_allocation_rule.update",
        principal=principal,
        target_type="cost_allocation_rule",
        target_id=row.id,
        name=row.name,
        previous_name=before,
        method=row.method,
        enabled=row.enabled,
    )
    out = serialize(row)
    await db.commit()
    return out


@admin_router.delete(
    PATH + "/{rule_id}", status_code=204, summary="Delete a cost allocation rule"
)
async def delete_rule(
    rule_id: UUID, request: Request, principal: AdminPrincipal = _ADMIN
) -> Response:
    db = request.state.db
    row = await _get(db, principal.tenant_id, rule_id)
    name = row.name
    await db.delete(row)
    await db.flush()
    await add_audit(
        request,
        db,
        tenant_id=principal.tenant_id,
        status_code=204,
        action="cost_allocation_rule.delete",
        principal=principal,
        target_type="cost_allocation_rule",
        target_id=rule_id,
        name=name,
    )
    await db.commit()
    return Response(status_code=204)


# ──────────────────────────────────────────────────────────────────────
# Partner route
# ──────────────────────────────────────────────────────────────────────


@partner_router.get(
    "/cost/allocation-rules", summary="List the tenant's shared-cost allocation rules"
)
async def partner_list_rules(
    request: Request, response: Response, principal: PartnerPrincipal = _READ
) -> dict:
    """Every rule, enabled or not, in the order they apply; each rule's
    ``allocated_method_id`` is the FOCUS export's ``AllocatedMethodId``."""
    await _enforce_rate_limit(request, response, principal)
    data = [serialize(r) for r in await _rows(request.state.db, principal.tenant_id)]
    await _audit(request, principal, "/partner/v1/cost/allocation-rules", "GET", 200, len(data))
    return {"data": data}
