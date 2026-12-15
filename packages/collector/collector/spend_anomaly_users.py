"""Spend anomalies per end user (#347), used by collector.spend_anomalies.

A user is the salted hash stored on usage events (``user_id_hash``, see
collector.user_identity), never the id as sent: ``user_id_raw`` is not read
here, even for tenants that store it. Events without a hash are not grouped.

Cost is bounded per tenant and per day judged: one query finds the users
whose spend that day reaches the floor, keeps the ``limit`` biggest
(ties broken by hash, so a re-run picks the same users), and only their
history is read. Users past the cap are counted, not judged.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from db.models import AIAsset, AIUsageEvent
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

GROUP_BY = "user"


def _day_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def _where(tenant_id: UUID, start: date, end: date) -> list:
    ev = AIUsageEvent
    return [
        ev.tenant_id == tenant_id,
        AIAsset.tenant_id == tenant_id,
        ev.cost.is_not(None),
        ev.user_id_hash.is_not(None),
        ev.timestamp >= _day_start(start),
        ev.timestamp < _day_start(end + timedelta(days=1)),
    ]


async def daily_spend(
    db: AsyncSession,
    tenant_id: UUID,
    start: date,
    day: date,
    *,
    floor: float,
    limit: int,
) -> tuple[dict[str, dict[date, float]], int]:
    """({user hash: {UTC day: summed cost}} for days in [start, day], users
    over the floor on ``day`` but past the cap).

    Only the ``limit`` users with the most spend on ``day`` (at least
    ``floor`` and more than zero) are returned."""
    ev = AIUsageEvent
    cost = func.sum(ev.cost)
    over_floor = (
        select(ev.user_id_hash.label("u"), cost.label("c"))
        .select_from(ev)
        .join(AIAsset, AIAsset.id == ev.asset_id)
        .where(*_where(tenant_id, day, day))
        .group_by(ev.user_id_hash)
        .having(cost > 0, cost >= floor)
    )
    top = (
        await db.execute(over_floor.order_by(cost.desc(), ev.user_id_hash).limit(limit))
    ).all()
    users = [u for u, _ in top]
    capped = 0
    if len(users) == limit:
        total = (
            await db.execute(select(func.count()).select_from(over_floor.subquery()))
        ).scalar_one()
        capped = max(0, int(total) - limit)
    if not users:
        return {}, capped
    d = func.date(func.timezone("UTC", ev.timestamp))
    rows = (
        await db.execute(
            select(ev.user_id_hash, d.label("d"), cost.label("c"))
            .select_from(ev)
            .join(AIAsset, AIAsset.id == ev.asset_id)
            .where(*_where(tenant_id, start, day), ev.user_id_hash.in_(users))
            .group_by(ev.user_id_hash, "d")
        )
    ).all()
    out: dict[str, dict[date, float]] = {}
    for u, d_, c in rows:
        out.setdefault(u, {})[d_] = float(c or 0)
    return out, capped


async def user_teams(
    db: AsyncSession, tenant_id: UUID, users: Sequence[str], day: date
) -> dict[str, str]:
    """{user hash: team id} for the team that most of each user's spend on
    ``day`` was attributed to (users whose spend names no team are left
    out)."""
    if not users:
        return {}
    ev = AIUsageEvent
    cost = func.sum(ev.cost)
    rows = (
        await db.execute(
            select(ev.user_id_hash, ev.team_id, cost.label("c"))
            .where(
                ev.tenant_id == tenant_id,
                ev.user_id_hash.in_(list(users)),
                ev.team_id.is_not(None),
                ev.cost.is_not(None),
                ev.timestamp >= _day_start(day),
                ev.timestamp < _day_start(day + timedelta(days=1)),
            )
            .group_by(ev.user_id_hash, ev.team_id)
            .order_by(ev.user_id_hash, cost.desc(), ev.team_id)
        )
    ).all()
    out: dict[str, str] = {}
    for user, team_id, _ in rows:
        out.setdefault(user, str(team_id))
    return out
