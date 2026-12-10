"""Shared-cost allocation rules (#347).

A tenant splits shared spend across its teams or projects with rules kept
in ``cost_allocation_rules`` (managed with ``/api/v1/admin/cost-allocation-
rules``, collector/cost_allocation_api.py). The rules are applied when the
monthly showback (collector/cost_attribution.py) and the FOCUS export
(collector/focus_export.py) are read. Nothing is rewritten at ingest: the
events and rollups keep the spend where it was attributed, so a changed or
deleted rule restates every month it covers, and ``allocation=none`` on
either report shows the spend as attributed.

A rule has

* a **source**, the spend it moves: ``team`` (a team's spend, e.g. a shared
  platform team), ``project``, ``unallocated`` (spend with no team),
  ``service`` (a calling service) or ``tag`` (a cost tag ``key=value``; the
  key must be one the rollups keep, ``settings.cost_tag_keys``, so showback
  and the export see the same spend). A shared virtual key is selected
  through its team, its project or a cost tag: events do not record the
  key itself;
* **targets** of one ``target_type``, ``team`` or ``project``;
* a **method**: ``fixed`` (each target's ``percent``; they add up to exactly
  100) or ``proportional`` (to each target's own ``cost``, ``requests`` or
  ``tokens`` in the same UTC month, the ``basis``). A proportional rule
  without targets splits over every team or project of its type that has
  usage of its own that month, except the source;
* an optional ``starts`` / ``ends`` month (inclusive), and a ``position``.

Each rollup row (or FOCUS row) is moved by at most one rule: the first
enabled rule, by ``position`` then creation, whose source matches it. What
a target receives is not moved again (no chains). A target's own usage for
a proportional basis is its spend that no rule moves, from the daily
rollups of the month, so showback and the export use the same ratios.

Amounts are split in whole micro-dollars (the cost columns' scale) with the
largest-remainder method, so the allocated parts of a row add up to the row
exactly, and showback's groups plus unallocated still equal the tenant's
total to the cent. Request and token counts stay where they were in
showback; in the export they are split with the cost so every summable
column of the allocated rows adds up to the origin row (FOCUS split cost
allocation).
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from db.models import CostAllocationRule, Project, Team, UsageRollupDaily
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from collector import cost_attribution

MAX_RULES = 50
MAX_TARGETS = 100
MAX_SERVICE_LENGTH = 256  # collector.ingest.MAX_SERVICE_NAME_LENGTH

SOURCE_TYPES = ("team", "project", "unallocated", "service", "tag")
METHODS = ("fixed", "proportional")
BASES = ("cost", "requests", "tokens")
TARGET_TYPES = ("team", "project")
MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"
_MONTH_RE = re.compile(MONTH_PATTERN)

# Percentages carry at most 4 decimals: weights are percent * 10^4.
PERCENT_DECIMALS = 4
PERCENT_SCALE = 10**PERCENT_DECIMALS
HUNDRED_PERCENT = 100 * PERCENT_SCALE
MICRO = 10**6
MICRO_Q = Decimal("0.000001")
# AllocatedRatio decimals (they add up to exactly 1 per origin row).
RATIO_UNITS = 10**6

METHOD_ID_PREFIX = "ps:allocation-rule:"
USAGE_UNITS = {"cost": "USD", "requests": "Requests", "tokens": "Tokens"}

# Showback rule statuses.
APPLIED = "applied"
NO_SOURCE_SPEND = "no_source_spend"
NO_BASIS = "no_basis"
NOT_APPLICABLE = "not_applicable"
TAG_KEY_NOT_KEPT = "tag_key_not_kept"


# ──────────────────────────────────────────────────────────────────────
# Rules
# ──────────────────────────────────────────────────────────────────────


def percent_units(value: Any) -> int | None:
    """A percentage as weight units (percent * 10^4), None when it is not a
    positive number of at most 100 with at most 4 decimals."""
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d <= 0 or d > 100:
        return None
    units = d * PERCENT_SCALE
    if units != units.to_integral_value():
        return None
    return int(units)


def format_percent(units: int) -> str:
    return format((Decimal(units) / PERCENT_SCALE).normalize(), "f")


@dataclass(frozen=True)
class Rule:
    id: UUID
    name: str
    source: Mapping[str, Any]
    method: str
    basis: str | None
    target_type: str
    # (target id, percent units or None)
    targets: tuple[tuple[UUID, int | None], ...]
    starts: str | None = None
    ends: str | None = None

    @classmethod
    def from_row(cls, row: CostAllocationRule) -> Rule:
        targets = []
        for t in row.targets or []:
            pct = t.get("percent")
            targets.append((UUID(str(t["id"])), percent_units(pct) if pct is not None else None))
        return cls(
            id=row.id,
            name=row.name,
            source=dict(row.source or {}),
            method=row.method,
            basis=row.basis,
            target_type=row.target_type,
            targets=tuple(targets),
            starts=row.starts,
            ends=row.ends,
        )

    @property
    def method_id(self) -> str:
        return f"{METHOD_ID_PREFIX}{self.id}"

    def active_in(self, month: str) -> bool:
        return (self.starts is None or self.starts <= month) and (
            self.ends is None or month <= self.ends
        )

    def usable(self, tag_keys: Sequence[str]) -> bool:
        return self.source.get("type") != "tag" or self.source.get("key") in tag_keys

    def source_id(self) -> UUID | None:
        raw = self.source.get("id")
        return UUID(str(raw)) if raw else None

    def matches(
        self,
        team_id: UUID | None,
        project_id: UUID | None,
        service: str | None,
        tags: Mapping[str, Any] | None,
    ) -> bool:
        kind = self.source.get("type")
        if kind == "team":
            return team_id is not None and team_id == self.source_id()
        if kind == "project":
            return project_id is not None and project_id == self.source_id()
        if kind == "unallocated":
            return team_id is None
        if kind == "service":
            return service is not None and service == self.source.get("value")
        if kind == "tag":
            return bool(tags) and tags.get(self.source.get("key")) == self.source.get("value")
        return False


async def load_rules(db: AsyncSession, tenant_id: UUID) -> list[Rule]:
    """The tenant's enabled rules in the order they apply."""
    rows = (
        (
            await db.execute(
                select(CostAllocationRule)
                .where(
                    CostAllocationRule.tenant_id == tenant_id,
                    CostAllocationRule.enabled.is_(True),
                )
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
    return [Rule.from_row(r) for r in rows]


async def referencing_rules(db: AsyncSession, tenant_id: UUID, kind: str, ref: UUID) -> list[str]:
    """Names of the tenant's rules whose source or targets name the team or
    project ``ref`` (rbac_admin refuses to delete it while there are any)."""
    rows = (
        await db.execute(
            select(CostAllocationRule.name).where(
                CostAllocationRule.tenant_id == tenant_id,
                or_(
                    (CostAllocationRule.source["type"].astext == kind)
                    & (CostAllocationRule.source["id"].astext == str(ref)),
                    (CostAllocationRule.target_type == kind)
                    & CostAllocationRule.targets.contains([{"id": str(ref)}]),
                ),
            )
        )
    ).scalars()
    return sorted(rows)


def month_of(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return f"{moment.astimezone(UTC):%Y-%m}"


def active_rules(rules: Iterable[Rule], month: str) -> list[Rule]:
    return [r for r in rules if r.active_in(month)]


# ──────────────────────────────────────────────────────────────────────
# Splitting
# ──────────────────────────────────────────────────────────────────────


def split(amount: int, weights: Sequence[int]) -> list[int]:
    """``amount`` in whole units over positive ``weights``: each part gets
    its floor, and the units left go to the largest remainders (ties to the
    earlier part). The parts add up to ``amount`` exactly; a negative
    amount (a credit) is split like its absolute value."""
    if not weights:
        return []
    if amount < 0:
        return [-p for p in split(-amount, weights)]
    total = sum(weights)
    parts = [amount * w // total for w in weights]
    rems = [amount * w % total for w in weights]
    left = amount - sum(parts)
    for i in sorted(range(len(weights)), key=lambda i: (-rems[i], i))[:left]:
        parts[i] += 1
    return parts


def to_micro(value: Decimal | float | None) -> int:
    if value is None:
        return 0
    return int((Decimal(str(value)) * MICRO).to_integral_value())


def from_micro(units: int) -> Decimal:
    return (Decimal(units) / MICRO).quantize(MICRO_Q)


# ──────────────────────────────────────────────────────────────────────
# Monthly basis (daily rollups)
# ──────────────────────────────────────────────────────────────────────


@dataclass
class Cell:
    """The month's daily rollups summed per team, project, calling service
    and kept cost tags."""

    team_id: UUID | None
    project_id: UUID | None
    service: str | None
    tags: Mapping[str, Any] | None
    cost: int  # micro-dollars
    requests: int = 0
    cost_requests: int = 0
    tokens_in: int = 0
    tokens_out: int = 0

    def basis(self, basis: str | None) -> int:
        if basis == "requests":
            return self.requests
        if basis == "tokens":
            return self.tokens_in + self.tokens_out
        return self.cost


async def month_cells(
    db: AsyncSession,
    tenant_id: UUID,
    start: datetime,
    end: datetime,
    team_id: UUID | None = None,
) -> dict[str, list[Cell]]:
    """{YYYY-MM: cells} for the daily rollups in [start, end)."""
    t = UsageRollupDaily.__table__
    month = func.to_char(func.timezone("UTC", t.c.bucket_start), "YYYY-MM").label("month")
    keys = [month, t.c.team_id, t.c.project_id, t.c.calling_service, t.c.tags]
    stmt = (
        select(
            *keys,
            func.sum(t.c.cost).label("cost"),
            func.sum(t.c.requests).label("requests"),
            func.sum(t.c.cost_requests).label("cost_requests"),
            func.sum(t.c.tokens_in).label("tokens_in"),
            func.sum(t.c.tokens_out).label("tokens_out"),
        )
        .where(t.c.tenant_id == tenant_id, t.c.bucket_start >= start, t.c.bucket_start < end)
        .group_by(*keys)
    )
    if team_id is not None:
        stmt = stmt.where(t.c.team_id == team_id)
    out: dict[str, list[Cell]] = defaultdict(list)
    for r in (await db.execute(stmt)).mappings().all():
        out[r["month"]].append(
            Cell(
                team_id=r["team_id"],
                project_id=r["project_id"],
                service=r["calling_service"],
                tags=r["tags"] if isinstance(r["tags"], dict) else None,
                cost=to_micro(r["cost"]),
                requests=int(r["requests"] or 0),
                cost_requests=int(r["cost_requests"] or 0),
                tokens_in=int(r["tokens_in"] or 0),
                tokens_out=int(r["tokens_out"] or 0),
            )
        )
    return dict(out)


@dataclass
class Share:
    target_id: UUID
    weight: int
    # The target's own usage in the basis unit (proportional), or None.
    quantity: int | None = None


@dataclass
class RulePlan:
    rule: Rule
    status: str
    shares: list[Share] = field(default_factory=list)
    # AllocatedRatio units per share (add up to RATIO_UNITS).
    ratios: list[int] = field(default_factory=list)


@dataclass
class MonthPlan:
    month: str
    # Rules that may claim a row, in order (active, usable).
    rules: list[Rule]
    plans: dict[UUID, RulePlan]

    def claim(
        self,
        team_id: UUID | None,
        project_id: UUID | None,
        service: str | None,
        tags: Mapping[str, Any] | None,
    ) -> Rule | None:
        for rule in self.rules:
            if rule.matches(team_id, project_id, service, tags):
                return rule
        return None


def plan_month(
    month: str, rules: Sequence[Rule], cells: Sequence[Cell], tag_keys: Sequence[str]
) -> MonthPlan:
    """How each rule active in ``month`` splits: its shares and ratios."""
    active = active_rules(rules, month)
    usable = [r for r in active if r.usable(tag_keys)]
    plan = MonthPlan(month=month, rules=usable, plans={})
    # Usage no rule moves, per team and project and basis.
    own: dict[tuple[str, str], dict[UUID, int]] = defaultdict(lambda: defaultdict(int))
    for cell in cells:
        if plan.claim(cell.team_id, cell.project_id, cell.service, cell.tags) is not None:
            continue
        for basis in BASES:
            value = cell.basis(basis)
            if cell.team_id is not None:
                own[("team", basis)][cell.team_id] += value
            if cell.project_id is not None:
                own[("project", basis)][cell.project_id] += value
    for rule in active:
        if rule not in usable:
            plan.plans[rule.id] = RulePlan(rule, TAG_KEY_NOT_KEPT)
            continue
        if rule.method == "fixed":
            shares = [Share(tid, pct) for tid, pct in rule.targets if pct]
        else:
            usage = own[(rule.target_type, rule.basis or "cost")]
            if rule.targets:
                ids = [tid for tid, _ in rule.targets]
            else:
                excluded = rule.source_id() if rule.source.get("type") == rule.target_type else None
                ids = sorted((i for i in usage if i != excluded), key=str)
            shares = [Share(i, usage.get(i, 0), usage.get(i, 0)) for i in ids]
            shares = [s for s in shares if s.weight > 0]
        if not shares:
            plan.plans[rule.id] = RulePlan(rule, NO_BASIS)
            continue
        ratios = split(RATIO_UNITS, [s.weight for s in shares])
        plan.plans[rule.id] = RulePlan(rule, APPLIED, shares, ratios)
    return plan


async def project_teams(db: AsyncSession, tenant_id: UUID, ids: Iterable[UUID]) -> dict[UUID, tuple[str, UUID, str]]:
    """{project id: (name, team id, team name)}."""
    ids = list(set(ids))
    if not ids:
        return {}
    rows = (
        await db.execute(
            select(Project.id, Project.name, Project.team_id, Team.name.label("team_name"))
            .join(Team, Team.id == Project.team_id)
            .where(Project.tenant_id == tenant_id, Project.id.in_(ids))
        )
    ).all()
    return {r.id: (r.name, r.team_id, r.team_name) for r in rows}


async def team_names(db: AsyncSession, tenant_id: UUID, ids: Iterable[UUID]) -> dict[UUID, str]:
    ids = list(set(ids))
    if not ids:
        return {}
    rows = (
        await db.execute(select(Team.id, Team.name).where(Team.tenant_id == tenant_id, Team.id.in_(ids)))
    ).all()
    return {r.id: r.name for r in rows}


# ──────────────────────────────────────────────────────────────────────
# Showback
# ──────────────────────────────────────────────────────────────────────

SUMS = ("requests", "cost_requests", "tokens_in", "tokens_out")


@dataclass
class ShowbackAllocation:
    # {key (team or project id as text, None = unallocated): amounts}
    groups: dict[str | None, dict[str, int]]
    rules: list[dict]


async def allocate_showback(
    db: AsyncSession,
    tenant_id: UUID,
    rules: Sequence[Rule],
    *,
    dimension: str,
    start: datetime,
    end: datetime,
    tag_keys: Sequence[str],
) -> ShowbackAllocation:
    """Per group of ``dimension`` (team or project): the month's own usage,
    the cost (micro-dollars) after the rules, and what the rules moved in
    and out. The groups' costs add up to the month's total exactly."""
    month = month_of(start)
    cells = (await month_cells(db, tenant_id, start, end)).get(month, [])
    plan = plan_month(month, rules, cells, tag_keys)

    def blank() -> dict[str, int]:
        return {"cost": 0, "allocated_in": 0, "allocated_out": 0, **dict.fromkeys(SUMS, 0)}

    groups: dict[str | None, dict[str, int]] = defaultdict(blank)

    def key_of(team_id: UUID | None, project_id: UUID | None) -> str | None:
        value = team_id if dimension == "team" else project_id
        return str(value) if value is not None else None

    project_ids = {
        s.target_id
        for p in plan.plans.values()
        if p.rule.target_type == "project"
        for s in p.shares
    }
    projects = await project_teams(db, tenant_id, project_ids) if dimension == "team" else {}

    def target_key(rule: Rule, target: UUID) -> str | None:
        if rule.target_type == dimension:
            return str(target)
        # Team view, project target: the project's current team.
        info = projects.get(target)
        return str(info[1]) if info else None

    pools: dict[UUID, int] = defaultdict(int)
    for cell in cells:
        key = key_of(cell.team_id, cell.project_id)
        g = groups[key]
        for name in SUMS:
            g[name] += getattr(cell, name)
        rule = plan.claim(cell.team_id, cell.project_id, cell.service, cell.tags)
        rp = plan.plans.get(rule.id) if rule is not None else None
        movable = rp is not None and rp.shares and (
            rule.target_type == dimension or dimension == "team"
        )
        if not movable:
            g["cost"] += cell.cost
            continue
        g["allocated_out"] += cell.cost
        pools[rule.id] += cell.cost

    reports = []
    for rule in active_rules(rules, month):
        rp = plan.plans[rule.id]
        pool = pools.get(rule.id, 0)
        if not rp.shares:
            status = rp.status
        elif rule.target_type != dimension and dimension != "team":
            status = NOT_APPLICABLE
        elif rule.id not in pools:
            status = NO_SOURCE_SPEND
        else:
            status = APPLIED
            parts = split(pool, [s.weight for s in rp.shares])
            for share, part in zip(rp.shares, parts, strict=True):
                g = groups[target_key(rule, share.target_id)]
                g["cost"] += part
                g["allocated_in"] += part
        reports.append(
            {
                "id": str(rule.id),
                "name": rule.name,
                "method": rule.method,
                "basis": rule.basis,
                "target_type": rule.target_type,
                "status": status,
                "allocated_usd": format(from_micro(pool if status == APPLIED else 0), "f"),
            }
        )
    return ShowbackAllocation(groups=dict(groups), rules=reports)


# ──────────────────────────────────────────────────────────────────────
# FOCUS export
# ──────────────────────────────────────────────────────────────────────

# Summable FOCUS columns split as micro-dollars.
MONEY_COLUMNS = ("BilledCost", "EffectiveCost", "ListCost", "ContractedCost", "x_EstimatedCost")


class ExportAllocator:
    """Splits FOCUS rows (collector.focus_export) by the rules of the month
    each row's charge falls in."""

    def __init__(
        self,
        plans: dict[str, MonthPlan],
        teams: Mapping[UUID, str],
        projects: Mapping[UUID, tuple[str, UUID, str]],
    ) -> None:
        self.plans = plans
        self.teams = teams
        self.projects = projects

    def _target(self, rule: Rule, target: UUID) -> tuple[str, dict[str, str]]:
        tid = str(target)
        if rule.target_type == "team":
            name = self.teams.get(target) or tid
            return name, {"ps:allocated_team_id": tid, "ps:allocated_team": name}
        info = self.projects.get(target)
        name = info[0] if info else tid
        tags = {"ps:allocated_project_id": tid, "ps:allocated_project": name}
        if info:
            tags |= {"ps:allocated_team_id": str(info[1]), "ps:allocated_team": info[2]}
        return name, tags

    def split_row(self, focus: dict[str, Any], raw: Mapping[str, Any]) -> list[dict[str, Any]]:
        """``focus`` as it is, or its allocated parts when a rule moves it.
        Dimensions are the origin's; summable columns are split so the parts
        add up to the origin exactly."""
        plan = self.plans.get(month_of(raw["bucket"]))
        if plan is None:
            return [focus]
        tags = raw.get("tags") if isinstance(raw.get("tags"), dict) else None
        rule = plan.claim(raw.get("team_id"), raw.get("project_id"), raw.get("calling_service"), tags)
        rp = plan.plans.get(rule.id) if rule is not None else None
        if rp is None or not rp.shares:
            return [focus]
        weights = [s.weight for s in rp.shares]
        n = len(weights)
        money = {
            c: split(to_micro(focus[c]), weights) for c in MONEY_COLUMNS if focus[c] is not None
        }
        counts = {
            c: split(int(focus[c]), weights)
            for c in ("x_RequestCount", "x_InputTokens", "x_OutputTokens")
            if focus[c] is not None
        }
        quantity = focus["PricingQuantity"]
        if quantity is not None and "x_InputTokens" in counts and "x_OutputTokens" in counts:
            quantities = [
                Decimal(counts["x_InputTokens"][i] + counts["x_OutputTokens"][i]) for i in range(n)
            ]
        elif quantity is not None:
            quantities = [Decimal(q) for q in split(int(quantity), weights)]
        else:
            quantities = [None] * n
        rule_name = rp.rule.name
        out = []
        for i, share in enumerate(rp.shares):
            row = dict(focus)
            for c, parts in money.items():
                row[c] = from_micro(parts[i])
            for c, parts in counts.items():
                row[c] = parts[i]
            row["PricingQuantity"] = quantities[i]
            row["ConsumedQuantity"] = quantities[i]
            element: dict[str, Any] = {"AllocatedRatio": float(Decimal(rp.ratios[i]) / RATIO_UNITS)}
            if rp.rule.method == "proportional":
                basis = rp.rule.basis or "cost"
                element["UsageUnit"] = USAGE_UNITS[basis]
                element["UsageQuantity"] = (
                    float(from_micro(share.quantity or 0)) if basis == "cost" else share.quantity
                )
            else:
                element["x_Percent"] = float(Decimal(share.weight) / PERCENT_SCALE)
            name, allocated_tags = self._target(rp.rule, share.target_id)
            row["AllocatedMethodId"] = rp.rule.method_id
            row["AllocatedMethodDetails"] = {
                "Elements": [element],
                "x_RuleId": str(rp.rule.id),
                "x_RuleName": rule_name,
                "x_Method": rp.rule.method,
                "x_Basis": rp.rule.basis,
                "x_Period": plan.month,
            }
            row["AllocatedResourceId"] = str(share.target_id)
            row["AllocatedResourceName"] = name
            row["AllocatedTags"] = allocated_tags
            out.append(row)
        return out


async def export_allocator(
    db: AsyncSession,
    tenant_id: UUID,
    start: datetime,
    end: datetime,
    tenant_settings: Mapping[str, Any] | None,
) -> ExportAllocator | None:
    """The allocator for an export of [start, end), or None without rules.
    Proportional ratios come from the whole months the window touches."""
    rules = await load_rules(db, tenant_id)
    if not rules:
        return None
    first, _ = cost_attribution.month_window(month_of(start))
    _, last = cost_attribution.month_window(month_of(end))
    cells = await month_cells(db, tenant_id, first, last)
    tag_keys = cost_attribution.rollup_tag_keys(tenant_settings)
    plans: dict[str, MonthPlan] = {}
    cursor = first
    while cursor < last:
        month = month_of(cursor)
        plans[month] = plan_month(month, rules, cells.get(month, []), tag_keys)
        cursor = cost_attribution.month_window(month)[1]
    teams: set[UUID] = set()
    projects: set[UUID] = set()
    for plan in plans.values():
        for rp in plan.plans.values():
            for s in rp.shares:
                (teams if rp.rule.target_type == "team" else projects).add(s.target_id)
    return ExportAllocator(
        plans,
        await team_names(db, tenant_id, teams),
        await project_teams(db, tenant_id, projects),
    )
