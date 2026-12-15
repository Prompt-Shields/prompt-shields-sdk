"""Re-stamp a virtual key's pinned cost tags at ingest (#347).

A virtual key can pin cost tags (collector/virtual_keys.py, migration 080)
and the gateway applies them to X-PS-Tags for every call made with the key
(gateway/src/middlewares/psVirtualKeys/tags.ts). A gateway older than #455
ignores pinned tags, and a gateway's resolution cache keeps a key's old
tags for up to 30 s after an edit, so usage events can arrive with tags
that do not match the key. With this opt-in tenant setting the collector
applies the key's *current* pinned tags again at ingest, with the
gateway's own rule:

* ``allow_caller_tags`` false: the key's tags replace the event's tags
  (none when the key pins none);
* ``allow_caller_tags`` true: the key's tags first, then the event's tags
  whose keys the key does not pin, at most ``MAX_TAGS`` in all and within
  the header length the collector accepts. A key without pinned tags
  leaves the event as it is.

Setting: ``tenants.settings["virtual_key_tag_restamp"]``, a boolean set with
the operator tenant API; off by default. Only events ingested while it is on
are re-stamped. Stored events are never rewritten.

Which key. The event's ``virtual_key_id`` (the gateway reports the key that
served the call) is trusted only when the ingest key that sent the batch
holds ``ingest:gateway-attested`` (``tenant_keys.GATEWAY_ATTESTED_SCOPES``:
a scope that grants no route and only marks the gateway's telemetry key) or
``virtual-keys:resolve`` (the resolver key, for gateways that send telemetry
with it), and only for a key of that same tenant. Any other ingest key (an
SDK's ``ingest:write``) cannot name a key: its ids are ignored and counted
as untrusted whether or not the setting is on, before anything is read, so
the counts do not reveal the setting. A key id the tenant does not have
(deleted, another tenant's, made up) changes nothing. A revoked or expired
key's tags still apply: the call was made while it was valid. Gateways older
than this release do not report ``virtual_key_id``, so their events cannot
be re-stamped. Within the gateways' 30 s cache after an edit, a pin the
admin removed is still sent by the gateway; with ``allow_caller_tags`` true
it then looks like a caller tag and is kept.

Recording. Per batch, the ingest route adds to the sending client's
``/telemetry/loss`` row (collector/loss_accounting.py, keyed on the
gateway's client id, so a stale or misconfigured gateway can be found):
``tags:restamped`` (events whose tags changed), ``virtual_key_id:untrusted``
(ids from a key that is not trusted), ``virtual_key_id:unknown`` (ids of no
key of the tenant, and ids past ``MAX_LOOKUP_IDS`` distinct ones in a batch)
and ``virtual_key_id:restamp_failed`` (the database could not be read: the
batch is stored with its tags as sent), and counts them in
``ps_collector_virtual_key_tag_restamps_total{outcome}``. An event whose
tags already match is not counted.

Caching. The setting and each key's ``(tags, allow_caller_tags)`` are cached
per process for ``PS_VIRTUAL_KEY_TAG_RESTAMP_CACHE_SECONDS`` (default 30,
the gateways' own resolution cache; 0 disables), unknown ids included, so a
batch costs at most one query for the keys it names that are not cached.
Keys are cached per tenant, at most ``MAX_CACHED_KEYS_PER_TENANT`` each,
``MAX_CACHED_TENANTS`` tenants and ``MAX_CACHED_KEYS`` keys in all; past
any of them, the least recently used entry
is dropped (one at a time), so one tenant cannot flush another's cache.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from db.models import Tenant, VirtualKey
from sqlalchemy import select

from collector import cost_attribution as ca
from collector.config import settings

SETTINGS_KEY = "virtual_key_tag_restamp"

# /telemetry/loss keys (loss_accounting "ignored" counts).
RESTAMPED = "tags:restamped"
UNTRUSTED = "virtual_key_id:untrusted"
UNKNOWN = "virtual_key_id:unknown"
FAILED = "virtual_key_id:restamp_failed"

# Distinct key ids looked up per batch (asyncpg takes at most 32767 bind
# parameters); ids past it count as unknown.
MAX_LOOKUP_IDS = 1000
MAX_CACHED_TENANTS = 10_000
MAX_CACHED_KEYS_PER_TENANT = 1000
# Keys cached in all, across tenants: past it, the least recently used
# tenant's least recently used key goes first.
MAX_CACHED_KEYS = 50_000

logger = logging.getLogger("collector.virtual_key_tag_restamp")


@dataclass(frozen=True)
class PinnedTags:
    tags: dict[str, str] | None
    allow_caller_tags: bool


@dataclass
class RestampResult:
    restamped: int = 0
    untrusted: int = 0
    unknown: int = 0
    failed: int = 0

    def outcomes(self) -> dict[str, int]:
        """Metric outcome -> count."""
        return {
            "restamped": self.restamped,
            "untrusted": self.untrusted,
            "unknown": self.unknown,
            "restamp_failed": self.failed,
        }

    def loss_counts(self) -> dict[str, int]:
        return {
            k: n
            for k, n in (
                (RESTAMPED, self.restamped),
                (UNTRUSTED, self.untrusted),
                (UNKNOWN, self.unknown),
                (FAILED, self.failed),
            )
            if n
        }


class _Event(Protocol):
    virtual_key_id: UUID | None
    tags: dict[str, str] | None


# tenant -> (expires, enabled); tenant -> key -> (expires, PinnedTags | None).
# Least recently used first.
_setting_cache: OrderedDict[UUID, tuple[float, bool]] = OrderedDict()
_key_cache: OrderedDict[UUID, OrderedDict[UUID, tuple[float, PinnedTags | None]]] = (
    OrderedDict()
)
# Entries in all the tenants' key caches (kept in step by every change).
_key_count = 0


def settings_errors(value: Any) -> list[str]:
    """Problems with a ``settings.virtual_key_tag_restamp`` value (None
    removes it, which is off)."""
    if value is None or isinstance(value, bool):
        return []
    return [f"settings.{SETTINGS_KEY} must be a boolean"]


def enabled_from(tenant_settings: Mapping[str, Any] | None) -> bool:
    return (tenant_settings or {}).get(SETTINGS_KEY) is True


def invalidate(tenant_id: UUID | None = None) -> None:
    """Drop this process's cached setting and keys for one tenant, or all."""
    global _key_count
    if tenant_id is None:
        _setting_cache.clear()
        _key_cache.clear()
        _key_count = 0
        return
    _setting_cache.pop(tenant_id, None)
    _key_count -= len(_key_cache.pop(tenant_id, None) or ())


def _ttl() -> int:
    return max(0, int(settings.virtual_key_tag_restamp_cache_seconds))


def _cached(cache: OrderedDict, key, now: float):
    """(True, value) for a live entry (now most recently used), else
    (False, None)."""
    hit = cache.get(key)
    if hit is None or hit[0] <= now:
        return False, None
    cache.move_to_end(key)
    return True, hit[1]


def _put(cache: OrderedDict, key, value, now: float, cap: int) -> None:
    ttl = _ttl()
    if ttl <= 0:
        return
    cache[key] = (now + ttl, value)
    cache.move_to_end(key)
    while len(cache) > cap:
        cache.popitem(last=False)


def _tenant_keys(tenant_id: UUID) -> OrderedDict:
    global _key_count
    keys = _key_cache.get(tenant_id)
    if keys is None:
        keys = _key_cache[tenant_id] = OrderedDict()
        while len(_key_cache) > MAX_CACHED_TENANTS:
            _key_count -= len(_key_cache.popitem(last=False)[1])
    else:
        _key_cache.move_to_end(tenant_id)
    return keys


def _put_key(
    tenant_id: UUID, keys: OrderedDict, key_id: UUID, value, now: float
) -> None:
    """Cache one key for its tenant within the per-tenant and global caps,
    dropping least recently used entries one at a time."""
    global _key_count
    ttl = _ttl()
    if ttl <= 0:
        return
    if key_id not in keys:
        _key_count += 1
    keys[key_id] = (now + ttl, value)
    keys.move_to_end(key_id)
    while len(keys) > MAX_CACHED_KEYS_PER_TENANT:
        keys.popitem(last=False)
        _key_count -= 1
    while _key_count > MAX_CACHED_KEYS and _key_cache:
        oldest_tenant, oldest = next(iter(_key_cache.items()))
        if oldest:
            oldest.popitem(last=False)
            _key_count -= 1
        if not oldest and oldest_tenant != tenant_id:
            del _key_cache[oldest_tenant]
        elif not oldest:
            break


async def _read(db, stmt):
    """Run one read in a savepoint, so a failure leaves the batch's
    transaction usable."""
    async with db.begin_nested():
        return (await db.execute(stmt)).all()


async def _enabled(db, tenant_id: UUID, now: float) -> bool:
    hit, value = _cached(_setting_cache, tenant_id, now)
    if hit:
        return value
    rows = await _read(db, select(Tenant.settings).where(Tenant.id == tenant_id))
    found = enabled_from(rows[0][0] if rows else None)
    _put(_setting_cache, tenant_id, found, now, MAX_CACHED_TENANTS)
    return found


async def _pinned(
    db, tenant_id: UUID, ids: Iterable[UUID], now: float
) -> dict[UUID, PinnedTags | None]:
    """The keys' pinned tags (None: no such key of the tenant), for at most
    MAX_LOOKUP_IDS distinct ids (the rest are left out)."""
    ids = list(dict.fromkeys(ids))[:MAX_LOOKUP_IDS]
    cached = _tenant_keys(tenant_id) if _ttl() > 0 else OrderedDict()
    out: dict[UUID, PinnedTags | None] = {}
    missing: list[UUID] = []
    for key_id in ids:
        hit, value = _cached(cached, key_id, now)
        if hit:
            out[key_id] = value
        else:
            missing.append(key_id)
    if missing:
        rows = await _read(
            db,
            select(VirtualKey.id, VirtualKey.tags, VirtualKey.allow_caller_tags).where(
                VirtualKey.tenant_id == tenant_id, VirtualKey.id.in_(missing)
            ),
        )
        found = {
            r.id: PinnedTags(
                # Stored by validate_tags, so parse_tags keeps them unchanged;
                # parsing again guards against a row edited by hand.
                tags=ca.parse_tags(r.tags) if r.tags else None,
                allow_caller_tags=r.allow_caller_tags is not False,
            )
            for r in rows
        }
        for key_id in missing:
            out[key_id] = found.get(key_id)
            _put_key(tenant_id, cached, key_id, out[key_id], now)
    return out


def expected_tags(
    pinned: PinnedTags, event_tags: Mapping[str, str] | None
) -> dict[str, str] | None:
    """The tags a call made with the key should carry, given the event's:
    the gateway's rule (psVirtualKeys/tags.ts ``virtualKeyTagsHeader``)."""
    if not pinned.tags and pinned.allow_caller_tags:
        return dict(event_tags) if event_tags else None
    out: dict[str, str] = dict(pinned.tags or {})
    length = sum(len(k) + len(v) + 1 for k, v in out.items()) + len(out) - 1
    if pinned.allow_caller_tags:
        for k, v in (event_tags or {}).items():
            if len(out) >= ca.MAX_TAGS:
                break
            if k in out:
                continue
            nxt = length + len(k) + len(v) + 2
            if nxt > ca.MAX_TAGS_HEADER_LENGTH:
                continue
            out[k] = v
            length = nxt
    return out or None


async def restamp(
    db, tenant_id: UUID, events: list[_Event], *, trusted: bool
) -> RestampResult:
    """Re-stamp ``events``' tags in place from their virtual keys' current
    pinned tags when the tenant's setting is on (module doc). ``trusted``:
    the ingest key holds a scope of ``tenant_keys.GATEWAY_ATTESTED_SCOPES``.
    Reads nothing when no event names a key, or the key is not trusted.
    Never raises for a database error: the events keep their tags."""
    result = RestampResult()
    named = [e for e in events if e.virtual_key_id is not None]
    if not named:
        return result
    if not trusted:
        result.untrusted = len(named)
        return result
    now = time.monotonic()
    try:
        if not await _enabled(db, tenant_id, now):
            return result
        pinned = await _pinned(db, tenant_id, (e.virtual_key_id for e in named), now)
    except Exception as exc:  # noqa: BLE001 - fail open: store the tags as sent
        logger.warning(
            "virtual key tag re-stamp skipped for tenant %s: %s",
            tenant_id,
            type(exc).__name__,
        )
        result.failed = len(named)
        return result
    for event in named:
        key = pinned.get(event.virtual_key_id)
        if key is None:
            result.unknown += 1
            continue
        want = expected_tags(key, event.tags)
        if (want or None) != (event.tags or None):
            event.tags = want
            result.restamped += 1
    return result
