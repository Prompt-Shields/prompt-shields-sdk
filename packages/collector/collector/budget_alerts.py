"""Budget threshold alerts and monthly spend digests from the collector (#347).

The gateway and the SDK enforce budgets on their own counters and can each
POST a ``budget.threshold_crossed`` event to one URL (the gateway's
PS_BUDGET_WEBHOOK_URL). This job gives a tenant the same events through the
collector's partner webhooks instead (collector.webhooks: the outbox,
signing, retries, dead letters), computed from the collector's own usage
rollups, so nothing has to be configured on any gateway; and it sends the
month's spend digest.

Threshold alerts (``budget.threshold_crossed``)
    What is checked, from the tenant's active policies (collector/policy_doc.py):

    * the tenant policy's ``budget_alerts`` section: alert-only budgets,
      evaluated here only, with the scopes ``global``, ``team``,
      ``project``, ``service``, ``model``, ``use_case``,
      ``business_unit``, ``owner``, ``user`` and ``tag:<key>``, and
      thresholds as shares of the limit (default 0.8 and 1);
    * unless that section sets ``include_budgets: false``, every
      ``budgets`` section (tenant, team and project policies), with the same
      scopes: each budget's warn share (``warn_at``, default 0.8) and its
      limit. A team's or project's budgets count only that team's or
      project's spend, as the gateway applies them.

    How a scope's subject is found in the rollups:

    * ``tag:<key>``: the rollups' cost tag ``<key>``; the key must be in the
      tenant's ``settings.cost_tag_keys`` (only those tags are kept in the
      rollups), else the rule is skipped and reported in the run's result.
    * ``owner``: the owner of the asset the spend is on (``X-PS-Owner`` /
      the SDK's ``owner``, kept on the asset). A gateway with OIDC keys its
      own ``owner`` budgets on the caller's subject hash instead, which
      the asset does not hold.
    * ``user``: the user id as sent with the events (the gateway's OIDC
      subject hash; the SDK's ``ps_metadata.user_id``), matched through the
      tenant's user id salt (collector/user_identity.py: the rollups hold
      only the salted hash). A ``user`` budget's subject is the hash the
      gateway and the SDK key it on, so it matches the gateway's spend and
      the SDK's when its ``user_id`` already is a hex hash (the SDK hashes
      other ids before keying a budget, but sends them as given). With
      ``subject: "*"`` each user is reported under the stored salted hash.

    Spend for a budget's current window (UTC day, ISO week or month) is
    summed from ``usage_rollup_daily``: ``cost`` for USD limits, input
    plus output tokens for token limits. A threshold counts as crossed once
    spend reaches it (and is above 0); each (budget, subject, threshold,
    limit, window) is reported once, recorded in ``budget_notifications``
    (unique, so overlapping runs never send twice; changing the limit
    re-arms it). ``subject: "*"`` reports each value on its own.

    The collector's numbers are what it has ingested and rolled up: they
    trail the gateway's counter by the ingest and rollup delay, use the
    stored cost (negotiated prices applied), take ``model`` as the served
    model (the gateway's model budgets use the requested one), and count no
    reservations. The gateway's own notifications stay as they are; a
    tenant using both receives both.

Monthly digest (``spend.digest``)
    Once a UTC month has ended (``digest_delay`` after midnight on the 1st,
    and only once the rollups have run since then), one event with the
    month's showback (collector.cost_attribution.showback) per team,
    project, calling service and each of the tenant's cost tag keys: each
    group's cents, the ``unallocated`` bucket and the total, which add up
    to the cent. At most `MAX_DIGEST_GROUPS` entries per dimension; the rest
    are summed into ``other``.

Team digests (``spend.team_digest``)
    At the same time, one event per team with spend in the month, for its
    owners: the team (id, name), its owners (the principals holding the
    ``owner`` role on the team: id, email, display name), the team's spend
    per project and per calling service (each with ``unallocated`` and the
    team's total, which add up to the cent) and the cents the tenant digest
    gave the team. A receiver sends each to the owners it names. Once per
    team and month.

Spend basis (``settings.budget_spend_basis``, collector.budget_basis)
    ``attributed`` (the default): spend as attributed at ingest.
    ``allocated``: team and project month USD budgets, and the digests'
    team and project groups, use spend after the tenant's shared-cost
    allocation rules, as showback with ``allocation=apply``. Events say
    which (``basis``).

The events are only computed for tenants with an active subscription that
names them (and a partner holding the event's scope), so the job costs
nothing for others. A subscription created mid-window receives the
crossings already reached in that window on the next run.

Running it (there is no scheduler in the collector)::

    python -m collector.budget_alerts --all-tenants
    python -m collector.budget_alerts --tenant <uuid> --no-digest

Run it every few minutes to every hour (Helm: ``cronJobs.jobs.budgetAlerts``).
Each tenant runs in its own session under its RLS context; tenants are
listed through a logged RLS bypass. Rows older than `NOTIFICATION_RETENTION`
are deleted by the run.

No personal data in ``budget_notifications``: it stores a hash of what
identifies the notification, never the subject. Events carry ids, names of
teams and projects, the subject value and numbers; team digests also carry
the team owners' email addresses and display names (whom to send them to).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from db.models import (
    AIAsset,
    BudgetNotification,
    Membership,
    PartnerCredential,
    Policy,
    PolicyVersion,
    Principal,
    Project,
    Team,
    Tenant,
    TenantSecret,
    UsageRollupDaily,
    WebhookSubscription,
)
from sqlalchemy import Text, and_, delete, func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from collector import (
    budget_basis,
    cost_attribution,
    policy_doc,
    rls,
    usage_rollups,
    user_identity,
    webhooks,
)
from collector.partner_scopes import expand_scopes

logger = logging.getLogger(__name__)

LIST_BYPASS_REASON = "budget-alert-job"
SECTION = "budget_alerts"
BUDGETS_SECTION = "budgets"
# Scopes the rollups can attribute spend to (plus tag:<key>).
EVALUATED_BUDGET_SCOPES = frozenset(
    {"global", "team", "project", "service", "model", "use_case", "business_unit",
     "owner", "user"}
)
# Dimensions read through the spend's asset.
ASSET_DIMENSIONS = frozenset({"use_case", "business_unit", "owner"})
OWNER_ROLE = "owner"
GLOBAL_SUBJECT = "_"
DEFAULT_WARN_AT = 0.8
DIGEST_DELAY = timedelta(hours=6)
DIGEST_DIMENSIONS = ("team", "project", "service")
MAX_DIGEST_GROUPS = 100
NOTIFICATION_RETENTION = timedelta(days=400)


def _utcnow() -> datetime:
    return datetime.now(UTC)


# ──────────────────────────────────────────────────────────────────────
# Windows
# ──────────────────────────────────────────────────────────────────────


def window_bounds(window: str, now: datetime) -> tuple[datetime, datetime, str]:
    """[start, end) and the budget.v1 period label of the UTC window holding
    ``now``: day ``YYYY-MM-DD``, ISO week ``YYYY-Www``, month ``YYYY-MM``."""
    now = now.astimezone(UTC)
    day = datetime(now.year, now.month, now.day, tzinfo=UTC)
    if window == "day":
        return day, day + timedelta(days=1), f"{day:%Y-%m-%d}"
    if window == "week":
        start = day - timedelta(days=day.weekday())
        iso = start.isocalendar()
        return start, start + timedelta(days=7), f"{iso.year}-W{iso.week:02d}"
    if window == "month":
        start, end = cost_attribution.month_window(f"{now:%Y-%m}")
        return start, end, f"{now:%Y-%m}"
    raise ValueError(f"unknown window {window!r}")


def previous_month(now: datetime) -> str:
    now = now.astimezone(UTC)
    first = datetime(now.year, now.month, 1, tzinfo=UTC)
    return f"{first - timedelta(days=1):%Y-%m}"


# ──────────────────────────────────────────────────────────────────────
# Rules: what to check
# ──────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Rule:
    source: str  # "budgets" or "budget_alerts"
    level: str  # "tenant", "team" or "project": whose spend
    level_id: str | None
    id: str
    scope: str  # as written ("tag:<key>" for a tag)
    subject: str | None
    window: str
    unit: str  # "usd" or "tokens"
    limit: float
    marks: tuple[tuple[str, float], ...]  # (threshold name, share of the limit)
    mode: str | None = None

    @property
    def dimension(self) -> str:
        return "tag" if self.tag_key else self.scope

    @property
    def tag_key(self) -> str | None:
        return policy_doc.budget_alert_tag_key(self.scope)


def _marks(shares: Iterable[float]) -> tuple[tuple[str, float], ...]:
    return tuple(
        ("exceeded" if s >= 1 else "warn", float(s)) for s in sorted(set(shares))
    )


@dataclass
class Skipped:
    id: str
    source: str
    reason: str


def rules_from_sections(
    level: str, level_id: str | None, sections: Mapping[str, Any], *, include_budgets: bool
) -> tuple[list[Rule], list[Skipped]]:
    """The rules of one active policy's sections (already validated when
    stored; anything unexpected is skipped, never raised)."""
    rules: list[Rule] = []
    skipped: list[Skipped] = []
    budgets = sections.get(BUDGETS_SECTION) if include_budgets else None
    for b in (budgets or {}).get("budgets") or []:
        if not isinstance(b, dict) or not isinstance(b.get("id"), str):
            continue
        if (
            b.get("scope") not in EVALUATED_BUDGET_SCOPES
            and policy_doc.budget_alert_tag_key(b.get("scope")) is None
        ):
            skipped.append(
                Skipped(b["id"], BUDGETS_SECTION, f"scope {b.get('scope')!r} is not in the rollups")
            )
            continue
        unit = "usd" if "limit_usd" in b else "tokens"
        warn_at = b.get("warn_at", DEFAULT_WARN_AT)
        shares = [1.0] if warn_at >= 1 else [warn_at, 1.0]
        rules.append(
            Rule(
                source=BUDGETS_SECTION,
                level=level,
                level_id=level_id,
                id=b["id"],
                scope=b["scope"],
                subject=b.get("subject"),
                window=b["window"],
                unit=unit,
                limit=float(b["limit_usd"] if unit == "usd" else b["limit_tokens"]),
                marks=_marks(shares),
                mode=b.get("mode"),
            )
        )
    if level == "tenant":
        for a in (sections.get(SECTION) or {}).get("alerts") or []:
            if not isinstance(a, dict) or not isinstance(a.get("id"), str):
                continue
            unit = "usd" if "limit_usd" in a else "tokens"
            rules.append(
                Rule(
                    source=SECTION,
                    level="tenant",
                    level_id=None,
                    id=a["id"],
                    scope=a["scope"],
                    subject=a.get("subject"),
                    window=a["window"],
                    unit=unit,
                    limit=float(a["limit_usd"] if unit == "usd" else a["limit_tokens"]),
                    marks=_marks(a.get("thresholds") or policy_doc.BUDGET_ALERT_DEFAULT_THRESHOLDS),
                )
            )
    return rules, skipped


async def load_rules(db: AsyncSession, tenant_id: UUID) -> tuple[list[Rule], list[Skipped]]:
    """Rules from the tenant's live, active policies."""
    rows = (
        await db.execute(
            select(Policy.scope, Policy.team_id, Policy.project_id, PolicyVersion.document)
            .join(
                PolicyVersion,
                and_(
                    PolicyVersion.policy_id == Policy.id,
                    PolicyVersion.version == Policy.active_version,
                ),
            )
            .where(Policy.tenant_id == tenant_id, Policy.deleted_at.is_(None))
        )
    ).all()
    by_level: list[tuple[str, str | None, Mapping[str, Any]]] = []
    include_budgets = True
    for r in rows:
        sections = (r.document or {}).get("sections") or {}
        if r.scope == "tenant":
            include_budgets = (sections.get(SECTION) or {}).get("include_budgets", True) is not False
            by_level.insert(0, ("tenant", None, sections))
        elif r.scope == "team" and r.team_id is not None:
            by_level.append(("team", str(r.team_id), sections))
        elif r.scope == "project" and r.project_id is not None:
            by_level.append(("project", str(r.project_id), sections))
    rules: list[Rule] = []
    skipped: list[Skipped] = []
    for level, level_id, sections in by_level:
        r, s = rules_from_sections(level, level_id, sections, include_budgets=include_budgets)
        rules += r
        skipped += s
    return rules, skipped


# ──────────────────────────────────────────────────────────────────────
# Spend from the rollups
# ──────────────────────────────────────────────────────────────────────


def _key_expr(dimension: str, tag_key: str | None):
    t = UsageRollupDaily.__table__
    if dimension == "global":
        return literal(GLOBAL_SUBJECT)
    if dimension == "team":
        return t.c.team_id.cast(Text)
    if dimension == "project":
        return t.c.project_id.cast(Text)
    if dimension == "service":
        return t.c.calling_service
    if dimension == "model":
        return t.c.model
    if dimension == "use_case":
        return AIAsset.use_case_name
    if dimension == "business_unit":
        return AIAsset.business_unit
    if dimension == "owner":
        return AIAsset.owner_email
    if dimension == "user":
        return t.c.user_id_hash
    if dimension == "tag":
        return t.c.tags[tag_key].astext
    raise ValueError(dimension)


async def spend_by(
    db: AsyncSession,
    tenant_id: UUID,
    *,
    dimension: str,
    tag_key: str | None,
    start: datetime,
    end: datetime,
    level: str = "tenant",
    level_id: str | None = None,
) -> dict[str, tuple[Decimal, int]]:
    """{subject: (cost USD, input + output tokens)} of [start, end) from the
    daily rollups, for spend that has the dimension (None keys dropped)."""
    t = UsageRollupDaily.__table__
    key = _key_expr(dimension, tag_key).label("key")
    stmt = select(
        key,
        func.coalesce(func.sum(t.c.cost), 0).label("cost"),
        func.coalesce(func.sum(t.c.tokens_in + t.c.tokens_out), 0).label("tokens"),
    ).where(t.c.tenant_id == tenant_id, t.c.bucket_start >= start, t.c.bucket_start < end)
    if dimension in ASSET_DIMENSIONS:
        stmt = stmt.select_from(
            t.outerjoin(
                AIAsset, and_(AIAsset.id == t.c.asset_id, AIAsset.tenant_id == tenant_id)
            )
        )
    if level == "team":
        stmt = stmt.where(t.c.team_id == UUID(level_id))
    elif level == "project":
        stmt = stmt.where(t.c.project_id == UUID(level_id))
    stmt = stmt.group_by(key)
    out: dict[str, tuple[Decimal, int]] = {}
    for r in (await db.execute(stmt)).all():
        if r.key is None:
            continue
        out[str(r.key)] = (Decimal(r.cost), int(r.tokens))
    return out


async def _names(db: AsyncSession, tenant_id: UUID) -> dict[str, dict[str, str]]:
    """{"team"|"project": {id: name}} of the tenant."""
    teams = (await db.execute(select(Team.id, Team.name).where(Team.tenant_id == tenant_id))).all()
    projects = (
        await db.execute(select(Project.id, Project.name).where(Project.tenant_id == tenant_id))
    ).all()
    return {
        "team": {str(r.id): r.name for r in teams},
        "project": {str(r.id): r.name for r in projects},
    }


async def _user_salt(db: AsyncSession, tenant_id: UUID) -> str | None:
    """The tenant's user id salt (collector/user_identity.py), None before
    the first event with a user id. Only used to hash a budget's subject
    here; never logged or sent."""
    return (
        await db.execute(
            select(TenantSecret.user_id_salt).where(TenantSecret.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()


def _subjects(
    rule: Rule,
    spend: Mapping[str, tuple[Decimal, int]],
    names: Mapping[str, Mapping[str, str]],
    user_salt: str | None = None,
) -> list[tuple[str, tuple[Decimal, int]]]:
    """(subject, spend) pairs a rule applies to."""
    if rule.dimension == "global":
        return [(GLOBAL_SUBJECT, spend.get(GLOBAL_SUBJECT, (Decimal(0), 0)))]
    if rule.subject == "*":
        return sorted(spend.items())
    subject = rule.subject or ""
    if rule.dimension == "user":
        # The rollups hold the salted hash of the user id as sent.
        stored = user_identity.hash_user_id(user_salt, subject) if user_salt else None
        return [(subject, spend.get(stored, (Decimal(0), 0)) if stored else (Decimal(0), 0))]
    if rule.dimension in ("team", "project"):
        # The gateway compares X-PS-Team / X-PS-Project as sent (an id or a
        # name); the rollups hold the resolved id.
        by_name = {v: k for k, v in names[rule.dimension].items()}
        ref = cost_attribution.parse_ref(subject)
        subject = ref if ref in names[rule.dimension] else by_name.get(subject, subject)
    return [(subject, spend.get(subject, (Decimal(0), 0)))]


# ──────────────────────────────────────────────────────────────────────
# Running
# ──────────────────────────────────────────────────────────────────────


@dataclass
class TenantRun:
    tenant_id: str
    rules_checked: int = 0
    crossings: int = 0
    webhooks_queued: int = 0
    thresholds: str = "checked"
    digest: str = "not run"
    team_digests: str = "not run"
    team_digests_sent: int = 0
    spend_basis: str = budget_basis.ATTRIBUTED
    skipped: list[dict] = field(default_factory=list)
    notifications_purged: int = 0


async def has_subscribers(db: AsyncSession, tenant_id: UUID, event_type: str, now: datetime) -> bool:
    """Whether an active subscription of the tenant names ``event_type`` and
    its partner may receive it."""
    rows = (
        await db.execute(
            select(WebhookSubscription.event_types, PartnerCredential.scopes)
            .join(PartnerCredential, PartnerCredential.id == WebhookSubscription.partner_id)
            .where(
                WebhookSubscription.tenant_id == tenant_id,
                WebhookSubscription.is_active.is_(True),
                PartnerCredential.tenant_id == tenant_id,
                PartnerCredential.is_active == "true",
                or_(PartnerCredential.expires_at.is_(None), PartnerCredential.expires_at > now),
            )
        )
    ).all()
    scope = webhooks.required_scope(event_type)
    return any(event_type in r.event_types and scope in expand_scopes(r.scopes) for r in rows)


def dedupe_key(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


async def _record(
    db: AsyncSession, tenant_id: UUID, kind: str, key: str, period: str, now: datetime
) -> UUID | None:
    """A new notification's event id, or None when it was already sent."""
    event_id = uuid4()
    inserted = (
        await db.execute(
            pg_insert(BudgetNotification)
            .values(
                id=uuid4(),
                tenant_id=tenant_id,
                kind=kind,
                dedupe_key=key,
                period=period,
                event_id=event_id,
                created_at=now,
            )
            .on_conflict_do_nothing(constraint="ux_budget_notifications_key")
            .returning(BudgetNotification.event_id)
        )
    ).scalar_one_or_none()
    return inserted


def _iso(v: datetime | None) -> str | None:
    return v.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if v else None


async def check_thresholds(
    db: AsyncSession,
    tenant_id: UUID,
    result: TenantRun,
    tenant_settings: Mapping[str, Any] | None,
    now: datetime,
) -> None:
    rules, skipped = await load_rules(db, tenant_id)
    result.skipped += [asdict(s) for s in skipped]
    tag_keys = set(cost_attribution.rollup_tag_keys(tenant_settings))
    names = await _names(db, tenant_id)
    user_salt = (
        await _user_salt(db, tenant_id) if any(r.dimension == "user" for r in rules) else None
    )
    mark = await usage_rollups.watermark(db, tenant_id)
    # settings.budget_spend_basis "allocated": team/project month budgets
    # on spend after the allocation rules (collector.budget_basis).
    allocated = await budget_basis.AllocatedSpend.load(db, tenant_id, tenant_settings)
    cache: dict[tuple, dict[str, tuple[Decimal, int]]] = {}
    for rule in rules:
        if rule.tag_key is not None and rule.tag_key not in tag_keys:
            result.skipped.append(
                asdict(
                    Skipped(
                        rule.id,
                        rule.source,
                        f"tag key {rule.tag_key!r} is not in settings.{cost_attribution.SETTINGS_KEY}",
                    )
                )
            )
            continue
        start, end, period = window_bounds(rule.window, now)
        alloc_dim = budget_basis.allocated_dimension(rule) if allocated else None
        ck = (rule.dimension, rule.tag_key, start, rule.level, rule.level_id, alloc_dim)
        if ck not in cache and alloc_dim:
            cache[ck] = await allocated.for_rule(rule, alloc_dim, start, end, GLOBAL_SUBJECT)
        if ck not in cache:
            cache[ck] = await spend_by(
                db,
                tenant_id,
                dimension=rule.dimension,
                tag_key=rule.tag_key,
                start=start,
                end=end,
                level=rule.level,
                level_id=rule.level_id,
            )
        result.rules_checked += 1
        for subject, (cost, tokens) in _subjects(rule, cache[ck], names, user_salt):
            spent = float(cost) if rule.unit == "usd" else float(tokens)
            if spent <= 0:
                continue
            for threshold, share in rule.marks:
                if spent < share * rule.limit:
                    continue
                key = dedupe_key(
                    rule.source, rule.level, rule.level_id, rule.id, rule.scope,
                    subject, share, rule.unit, rule.limit,
                )
                event_id = await _record(db, tenant_id, "threshold", key, period, now)
                if event_id is None:
                    continue
                result.crossings += 1
                data = {
                    "evaluated_by": "collector",
                    "source": rule.source,
                    "level": rule.level,
                    "level_id": rule.level_id,
                    "budget_id": rule.id,
                    "threshold": threshold,
                    "share": share,
                    "scope": rule.scope,
                    "subject": subject,
                    "subject_name": names.get(rule.dimension, {}).get(subject),
                    "window": rule.window,
                    "period": period,
                    "period_start": _iso(start),
                    "period_end": _iso(end),
                    "unit": rule.unit,
                    "limit": rule.limit,
                    "spent": round(spent, 6),
                    "basis": budget_basis.ALLOCATED if alloc_dim else budget_basis.ATTRIBUTED,
                    "mode": rule.mode,
                    "rolled_up_at": _iso(mark),
                }
                result.webhooks_queued += await webhooks.enqueue_tenant_event(
                    db, tenant_id, webhooks.BUDGET_THRESHOLD_CROSSED, event_id, data, now
                )


def _cap(body: dict) -> dict:
    """At most MAX_DIGEST_GROUPS entries; the rest summed into ``other``."""
    data = body["data"]
    keep, rest = data[:MAX_DIGEST_GROUPS], data[MAX_DIGEST_GROUPS:]
    out = {"data": keep, "unallocated": body["unallocated"], "other": None}
    if rest:
        cost = sum((Decimal(r["cost_usd"]) for r in rest), Decimal(0))
        out["other"] = {
            "groups": len(rest),
            "cost_usd": format(cost.quantize(Decimal("0.000001")), "f"),
            "cost_cents": sum(r["cost_cents"] for r in rest),
            "requests": sum(r["requests"] for r in rest),
        }
    return out


async def _digest_due(
    db: AsyncSession, tenant_id: UUID, now: datetime, delay: timedelta
) -> tuple[str | None, datetime | None]:
    """(None, rollup watermark) once last month's digests are due, else
    (why not, None)."""
    now = now.astimezone(UTC)
    month_start = datetime(now.year, now.month, 1, tzinfo=UTC)
    if now < month_start + delay:
        return "not due", None
    mark = await usage_rollups.watermark(db, tenant_id)
    if mark is None or mark < month_start:
        return "rollups behind", None
    return None, mark


async def _sent(db: AsyncSession, tenant_id: UUID, kind: str, key: str, period: str) -> bool:
    return (
        await db.execute(
            select(BudgetNotification.id).where(
                BudgetNotification.tenant_id == tenant_id,
                BudgetNotification.kind == kind,
                BudgetNotification.dedupe_key == key,
                BudgetNotification.period == period,
            )
        )
    ).scalar_one_or_none() is not None


async def team_owners(
    db: AsyncSession, tenant_id: UUID, team_ids: Iterable[str]
) -> dict[str, list[dict]]:
    """{team id: [{principal_id, email, display_name}]} of the enabled
    principals holding the owner role on each team (not on one of its
    projects), ordered by principal id."""
    ids = [UUID(t) for t in team_ids]
    if not ids:
        return {}
    rows = (
        await db.execute(
            select(Membership.team_id, Principal.id, Principal.email, Principal.display_name)
            .join(Principal, Principal.id == Membership.principal_id)
            .where(
                Membership.tenant_id == tenant_id,
                Principal.tenant_id == tenant_id,
                Membership.team_id.in_(ids),
                Membership.project_id.is_(None),
                Membership.role == OWNER_ROLE,
                Principal.disabled_at.is_(None),
            )
            .order_by(Principal.id)
        )
    ).all()
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(str(r.team_id), []).append(
            {"principal_id": str(r.id), "email": r.email, "display_name": r.display_name}
        )
    return out


async def send_team_digests(
    db: AsyncSession,
    tenant_id: UUID,
    result: TenantRun,
    now: datetime,
    delay: timedelta = DIGEST_DELAY,
    tenant_settings: Mapping[str, Any] | None = None,
) -> None:
    """One ``spend.team_digest`` event per team with spend last month (see
    the module docstring), each once."""
    status, mark = await _digest_due(db, tenant_id, now, delay)
    if status is not None:
        result.team_digests = status
        return
    period = previous_month(now)
    start, end = cost_attribution.month_window(period)
    alloc_rules = await budget_basis.digest_rules(db, tenant_id, tenant_settings)
    tenant_teams = await cost_attribution.showback(
        db, tenant_id, dimension="team", tag_key=None, start=start, end=end,
        allocation_rules=alloc_rules, tenant_settings=tenant_settings,
    )
    if not tenant_teams["data"]:
        result.team_digests = "no team spend"
        return
    pending = [
        t for t in tenant_teams["data"]
        if not await _sent(db, tenant_id, "digest", dedupe_key("team", t["key"]), period)
    ]
    owners = await team_owners(db, tenant_id, [t["key"] for t in pending])
    for team in pending:
        team_id = UUID(team["key"])
        groups = {}
        total = None
        for dimension in ("project", "service"):
            body = await cost_attribution.showback(
                db, tenant_id, dimension=dimension, tag_key=None, start=start, end=end,
                team_id=team_id,
            )
            total = body["total"]
            groups[dimension] = _cap(body)
        event_id = await _record(db, tenant_id, "digest", dedupe_key("team", team["key"]), period, now)
        if event_id is None:
            continue
        data = {
            "period": period,
            "from": _iso(start),
            "to": _iso(end),
            "currency": "USD",
            "team": {"id": team["key"], "name": team["name"]},
            "owners": owners.get(team["key"], []),
            "total": total,
            "cost_cents_in_tenant_digest": team["cost_cents"],
            "groups": groups,
            "basis": budget_basis.basis_for(tenant_settings),
            "rolled_up_at": _iso(mark),
        }
        if alloc_rules is not None:
            data["allocated"] = budget_basis.team_allocated(team)
        result.webhooks_queued += await webhooks.enqueue_tenant_event(
            db, tenant_id, webhooks.SPEND_TEAM_DIGEST, event_id, data, now
        )
        result.team_digests_sent += 1
    result.team_digests = "sent" if result.team_digests_sent else "already sent"


async def send_digest(
    db: AsyncSession,
    tenant_id: UUID,
    result: TenantRun,
    tenant_settings: Mapping[str, Any] | None,
    now: datetime,
    delay: timedelta = DIGEST_DELAY,
) -> None:
    status, mark = await _digest_due(db, tenant_id, now, delay)
    if status is not None:
        result.digest = status
        return
    period = previous_month(now)
    key = dedupe_key("monthly")
    if await _sent(db, tenant_id, "digest", key, period):
        result.digest = "already sent"
        return
    start, end = cost_attribution.month_window(period)
    groups: dict[str, dict] = {}
    total = None
    dims = [(d, None) for d in DIGEST_DIMENSIONS] + [
        ("tag", k) for k in cost_attribution.rollup_tag_keys(tenant_settings)
    ]
    alloc_rules = await budget_basis.digest_rules(db, tenant_id, tenant_settings)
    for dimension, tag_key in dims:
        allocate = alloc_rules is not None and dimension in budget_basis.ALLOCATED_DIMENSIONS
        body = await cost_attribution.showback(
            db, tenant_id, dimension=dimension, tag_key=tag_key, start=start, end=end,
            allocation_rules=alloc_rules if allocate else None, tenant_settings=tenant_settings,
        )
        total = body["total"]
        name = f"{cost_attribution.TAG_GROUP_PREFIX}{tag_key}" if tag_key else dimension
        groups[name] = budget_basis.label_group(_cap(body), body, allocate)
    event_id = await _record(db, tenant_id, "digest", key, period, now)
    if event_id is None:
        result.digest = "already sent"
        return
    data = {
        "period": period,
        "from": _iso(start),
        "to": _iso(end),
        "currency": "USD",
        "total": total,
        "groups": groups,
        "basis": budget_basis.basis_for(tenant_settings),
        "rolled_up_at": _iso(mark),
    }
    result.webhooks_queued += await webhooks.enqueue_tenant_event(
        db, tenant_id, webhooks.SPEND_DIGEST, event_id, data, now
    )
    result.digest = "sent"


async def run_tenant(
    db: AsyncSession,
    tenant_id: UUID,
    *,
    tenant_settings: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    thresholds: bool = True,
    digest: bool = True,
    digest_delay: timedelta = DIGEST_DELAY,
) -> TenantRun:
    """One tenant's run, in ``db`` (already under the tenant's RLS context).
    Commits."""
    now = now or _utcnow()
    if tenant_settings is None:
        tenant_settings = (
            await db.execute(select(Tenant.settings).where(Tenant.id == tenant_id))
        ).scalar_one_or_none()
    result = TenantRun(
        tenant_id=str(tenant_id), spend_basis=budget_basis.basis_for(tenant_settings)
    )
    if not thresholds:
        result.thresholds = "not run"
    elif not await has_subscribers(db, tenant_id, webhooks.BUDGET_THRESHOLD_CROSSED, now):
        result.thresholds = "no subscribers"
    else:
        await check_thresholds(db, tenant_id, result, tenant_settings, now)
    if digest:
        if await has_subscribers(db, tenant_id, webhooks.SPEND_DIGEST, now):
            await send_digest(db, tenant_id, result, tenant_settings, now, digest_delay)
        else:
            result.digest = "no subscribers"
        if await has_subscribers(db, tenant_id, webhooks.SPEND_TEAM_DIGEST, now):
            await send_team_digests(db, tenant_id, result, now, digest_delay, tenant_settings)
        else:
            result.team_digests = "no subscribers"
    result.notifications_purged = (
        await db.execute(
            delete(BudgetNotification).where(
                BudgetNotification.tenant_id == tenant_id,
                BudgetNotification.created_at < now - NOTIFICATION_RETENTION,
            )
        )
    ).rowcount or 0
    await db.commit()
    return result


def list_session_factory(session_factory):
    """Sessions that bypass RLS, used only to list tenants. Logged once."""
    info = rls.bypass_info(LIST_BYPASS_REASON)
    return lambda: session_factory(info=info)


async def run_all_tenants(
    session_factory,
    *,
    list_factory=None,
    now: datetime | None = None,
    thresholds: bool = True,
    digest: bool = True,
    digest_delay: timedelta = DIGEST_DELAY,
) -> dict:
    """Every enabled tenant, each in its own session under its own RLS
    context. A tenant that fails is reported and does not stop the others."""
    now = now or _utcnow()
    list_factory = list_factory or list_session_factory(session_factory)
    async with list_factory() as db:
        tenants = (
            await db.execute(select(Tenant.id, Tenant.settings).where(Tenant.disabled_at.is_(None)))
        ).all()
    results: dict[str, dict] = {}
    for tenant_id, tenant_settings in sorted(tenants, key=lambda t: str(t[0])):
        try:
            async with session_factory() as db:
                await rls.set_tenant(db, tenant_id)
                run = await run_tenant(
                    db,
                    tenant_id,
                    tenant_settings=tenant_settings or {},
                    now=now,
                    thresholds=thresholds,
                    digest=digest,
                    digest_delay=digest_delay,
                )
                results[str(tenant_id)] = asdict(run)
        except Exception as exc:  # noqa: BLE001 - one tenant must not stop the rest
            logger.error("budget alert run failed for tenant %s: %s", tenant_id, type(exc).__name__)
            results[str(tenant_id)] = {"tenant_id": str(tenant_id), "error": type(exc).__name__}
    return {"at": _iso(now), "tenants": results}


# ──────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────


async def _main(tenant: UUID | None, thresholds: bool, digest: bool, delay: timedelta) -> dict:
    from collector.app import SessionLocal, engine

    try:
        if tenant is None:
            return await run_all_tenants(
                SessionLocal, thresholds=thresholds, digest=digest, digest_delay=delay
            )
        async with SessionLocal() as db:
            await rls.set_tenant(db, tenant)
            run = await run_tenant(
                db, tenant, thresholds=thresholds, digest=digest, digest_delay=delay
            )
            return {"at": _iso(_utcnow()), "tenants": {str(tenant): asdict(run)}}
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--tenant", type=UUID)
    target.add_argument("--all-tenants", action="store_true")
    parser.add_argument("--no-thresholds", action="store_true", help="skip threshold alerts")
    parser.add_argument(
        "--no-digest", action="store_true", help="skip the monthly digest and team digests"
    )
    parser.add_argument(
        "--digest-delay-hours",
        type=float,
        default=DIGEST_DELAY.total_seconds() / 3600,
        help="hours after the month ends before its digest is sent (default 6)",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.digest_delay_hours <= 27 * 24:
        parser.error("--digest-delay-hours must be between 0 and 648")
    logging.basicConfig(level=logging.INFO)
    result = asyncio.run(
        _main(
            args.tenant,
            not args.no_thresholds,
            not args.no_digest,
            timedelta(hours=args.digest_delay_hours),
        )
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
