"""Re-stamping a virtual key's pinned cost tags at ingest (#347), without a
database: the merge rule (kept equal to the gateway's,
gateway/src/middlewares/psVirtualKeys/tags.ts), the setting, trust, and the
per-process cache. The ingest route against PostgreSQL is in
test_virtual_key_tag_restamp_db.py.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from collector import cost_attribution as ca
from collector import virtual_key_tag_restamp as rs
from collector.config import settings
from collector.ingest import REPORTED_FIELDS, IngestEvent

TENANT = uuid.uuid4()
KEY = uuid.uuid4()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(settings, "virtual_key_tag_restamp_cache_seconds", 30)
    rs.invalidate()
    yield
    rs.invalidate()


def P(tags, allow=True):
    return rs.PinnedTags(tags=tags, allow_caller_tags=allow)


# ── the merge rule ───────────────────────────────────────────────────


def test_replace_when_caller_tags_are_not_allowed():
    pinned = P({"cost-center": "CC 42"}, allow=False)
    assert rs.expected_tags(pinned, {"cost-center": "CC 7", "feature": "x"}) == {
        "cost-center": "CC 42"
    }
    assert rs.expected_tags(pinned, None) == {"cost-center": "CC 42"}
    # A key pinning nothing that refuses caller tags leaves none.
    assert rs.expected_tags(P(None, allow=False), {"feature": "x"}) is None


def test_merge_pinned_keys_win_when_caller_tags_are_allowed():
    pinned = P({"cost-center": "CC 42", "env": "prod"})
    got = rs.expected_tags(pinned, {"cost-center": "CC 7", "feature": "search"})
    assert got == {"cost-center": "CC 42", "env": "prod", "feature": "search"}
    # Pinned tags first, as the gateway sends them.
    assert list(got) == ["cost-center", "env", "feature"]


def test_a_key_without_tags_that_allows_caller_tags_changes_nothing():
    assert rs.expected_tags(P(None), {"feature": "x"}) == {"feature": "x"}
    assert rs.expected_tags(P(None), None) is None


def test_merge_is_capped_and_never_pushes_out_pinned_tags():
    pinned = P({f"p{i}": "v" for i in range(ca.MAX_TAGS - 1)})
    caller = {f"c{i}": "v" for i in range(5)}
    got = rs.expected_tags(pinned, caller)
    assert len(got) == ca.MAX_TAGS
    assert all(f"p{i}" in got for i in range(ca.MAX_TAGS - 1))
    assert "c0" in got and "c1" not in got


def test_merge_keeps_within_the_header_length():
    # The longest valid tags: 20 of them still fit the header the collector
    # accepts, so the length check (kept for parity) never drops one.
    long_value = "v" * 128
    pinned = P({f"p{i:02d}" + "k" * 60: long_value for i in range(ca.MAX_TAGS - 1)})
    got = rs.expected_tags(pinned, {"x" * 63: long_value})
    merged = ",".join(f"{k}={v}" for k, v in got.items())
    assert len(got) == ca.MAX_TAGS
    assert len(merged) <= ca.MAX_TAGS_HEADER_LENGTH
    assert ca.parse_tags(merged) == got


def test_an_already_correct_event_is_a_fixed_point():
    pinned = P({"cost-center": "CC 42"})
    once = rs.expected_tags(pinned, {"feature": "x"})
    assert rs.expected_tags(pinned, once) == once


# ── the setting ──────────────────────────────────────────────────────


def test_setting_is_a_boolean_and_off_by_default():
    assert rs.settings_errors(None) == []
    assert rs.settings_errors(True) == [] and rs.settings_errors(False) == []
    for bad in ("true", 1, {}, []):
        assert rs.settings_errors(bad), bad
    assert rs.enabled_from(None) is False
    assert rs.enabled_from({}) is False
    assert rs.enabled_from({rs.SETTINGS_KEY: "true"}) is False
    assert rs.enabled_from({rs.SETTINGS_KEY: True}) is True


# ── restamp with a fake session ──────────────────────────────────────


class FakeDB:
    """Answers the setting read, then key reads, counting the queries.
    ``fail``: every read raises, as a broken connection would."""

    def __init__(self, enabled: bool, keys: dict, fail: bool = False):
        self.enabled = enabled
        self.keys = keys
        self.fail = fail
        self.setting_reads = 0
        self.key_reads = 0
        self.savepoints = 0
        self.asked: list = []

    def begin_nested(self):
        db = self

        class _Savepoint:
            async def __aenter__(self):
                db.savepoints += 1

            async def __aexit__(self, *exc):
                return False

        return _Savepoint()

    async def execute(self, stmt):
        if self.fail:
            raise ConnectionError("connection lost")
        text = str(stmt)
        if "FROM tenants" in text:
            self.setting_reads += 1
            rows = [({rs.SETTINGS_KEY: self.enabled},)]
            return SimpleNamespace(all=lambda: rows)
        self.key_reads += 1
        ids = list(stmt.compile().params.values())[-1]
        self.asked.append(sorted(map(str, ids)))
        rows = [
            SimpleNamespace(id=k, tags=t, allow_caller_tags=a)
            for k, (t, a) in self.keys.items()
            if k in ids
        ]
        return SimpleNamespace(all=lambda: rows)


def ev(key=KEY, tags=None):
    return IngestEvent(vendor="openai", virtual_key_id=key and str(key), tags=tags)


async def test_off_reads_nothing_more_and_changes_nothing():
    db = FakeDB(False, {KEY: ({"env": "prod"}, False)})
    events = [ev(tags={"env": "dev"})]
    out = await rs.restamp(db, TENANT, events, trusted=True)
    assert out.loss_counts() == {}
    assert events[0].tags == {"env": "dev"}
    assert db.key_reads == 0


async def test_no_event_names_a_key_reads_nothing():
    db = FakeDB(True, {})
    out = await rs.restamp(db, TENANT, [ev(key=None, tags={"a": "b"})], trusted=True)
    assert out.loss_counts() == {} and db.setting_reads == 0


async def test_replace_merge_unknown_and_untrusted():
    other, ghost = uuid.uuid4(), uuid.uuid4()
    db = FakeDB(
        True,
        {KEY: ({"env": "prod"}, False), other: ({"cost-center": "CC 42"}, True)},
    )
    events = [
        ev(KEY, {"env": "dev", "feature": "x"}),
        ev(other, {"cost-center": "CC 7", "feature": "x"}),
        ev(other, {"cost-center": "CC 42", "feature": "x"}),  # already right
        ev(ghost, {"env": "dev"}),
        ev(None, {"env": "dev"}),
    ]
    out = await rs.restamp(db, TENANT, events, trusted=True)
    assert [e.tags for e in events] == [
        {"env": "prod"},
        {"cost-center": "CC 42", "feature": "x"},
        {"cost-center": "CC 42", "feature": "x"},
        {"env": "dev"},
        {"env": "dev"},
    ]
    assert out.loss_counts() == {rs.RESTAMPED: 2, rs.UNKNOWN: 1}
    # One query for the batch's distinct keys.
    assert db.key_reads == 1 and len(db.asked[0]) == 3


@pytest.mark.parametrize("enabled", [True, False])
async def test_untrusted_ingest_key_cannot_name_a_key(enabled):
    db = FakeDB(enabled, {KEY: ({"env": "prod"}, False)})
    events = [ev(KEY, {"env": "dev"}), ev(KEY, None)]
    out = await rs.restamp(db, TENANT, events, trusted=False)
    assert [e.tags for e in events] == [{"env": "dev"}, None]
    # Counted the same whether the setting is on or off, and nothing is
    # read, so the counts do not reveal the setting.
    assert out.loss_counts() == {rs.UNTRUSTED: 2}
    assert db.key_reads == 0 and db.setting_reads == 0


async def test_a_database_error_keeps_the_tags_as_sent(caplog):
    db = FakeDB(True, {KEY: ({"env": "prod"}, False)}, fail=True)
    events = [ev(KEY, {"env": "dev"}), ev(None, {"env": "dev"})]
    out = await rs.restamp(db, TENANT, events, trusted=True)
    assert [e.tags for e in events] == [{"env": "dev"}, {"env": "dev"}]
    assert out.loss_counts() == {rs.FAILED: 1}
    assert out.outcomes()["restamp_failed"] == 1
    # Reads run in a savepoint; the log names neither keys nor tags.
    assert db.savepoints == 1
    assert str(KEY) not in caplog.text and "prod" not in caplog.text


async def test_lookup_is_capped_per_batch(monkeypatch):
    monkeypatch.setattr(rs, "MAX_LOOKUP_IDS", 2)
    ids = [uuid.uuid4() for _ in range(3)]
    db = FakeDB(True, {k: ({"env": "prod"}, False) for k in ids})
    events = [ev(k, {"env": "dev"}) for k in ids] + [ev(ids[0], {"env": "dev"})]
    out = await rs.restamp(db, TENANT, events, trusted=True)
    assert db.key_reads == 1 and len(db.asked[0]) == 2
    assert out.loss_counts() == {rs.RESTAMPED: 3, rs.UNKNOWN: 1}
    assert events[2].tags == {"env": "dev"}


async def test_key_cache_is_per_tenant_and_evicts_one_at_a_time(monkeypatch):
    monkeypatch.setattr(rs, "MAX_CACHED_KEYS_PER_TENANT", 2)
    monkeypatch.setattr(rs, "MAX_CACHED_TENANTS", 2)
    a, b, c = (uuid.uuid4() for _ in range(3))
    other = uuid.uuid4()
    db = FakeDB(True, {k: ({"env": "prod"}, False) for k in (a, b, c)})
    await rs.restamp(db, other, [ev(a)], trusted=True)
    await rs.restamp(db, TENANT, [ev(a), ev(b)], trusted=True)
    await rs.restamp(db, TENANT, [ev(c)], trusted=True)
    # TENANT's oldest key went; the other tenant's cache is untouched.
    assert list(rs._key_cache[TENANT]) == [b, c]
    assert list(rs._key_cache[other]) == [a]
    reads = db.key_reads
    await rs.restamp(db, other, [ev(a)], trusted=True)
    await rs.restamp(db, TENANT, [ev(b), ev(c)], trusted=True)
    assert db.key_reads == reads
    # A third tenant drops the least recently used tenant only.
    await rs.restamp(db, uuid.uuid4(), [ev(a)], trusted=True)
    assert other not in rs._key_cache and TENANT in rs._key_cache


async def test_key_lookups_and_misses_are_cached_per_tenant():
    ghost = uuid.uuid4()
    db = FakeDB(True, {KEY: ({"env": "prod"}, False)})
    for _ in range(3):
        await rs.restamp(db, TENANT, [ev(KEY, {"env": "dev"}), ev(ghost)], trusted=True)
    assert db.setting_reads == 1 and db.key_reads == 1
    # Another tenant never sees this tenant's cached keys.
    await rs.restamp(db, uuid.uuid4(), [ev(KEY, {"env": "dev"})], trusted=True)
    assert db.key_reads == 2
    rs.invalidate(TENANT)
    await rs.restamp(db, TENANT, [ev(KEY, {"env": "dev"})], trusted=True)
    assert db.setting_reads == 3 and db.key_reads == 3


async def test_cache_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(settings, "virtual_key_tag_restamp_cache_seconds", 0)
    db = FakeDB(True, {KEY: ({"env": "prod"}, False)})
    for _ in range(2):
        await rs.restamp(db, TENANT, [ev(KEY, {"env": "dev"})], trusted=True)
    assert db.setting_reads == 2 and db.key_reads == 2


# ── the ingest field ─────────────────────────────────────────────────


def test_virtual_key_id_is_lenient_and_reported_when_invalid():
    assert IngestEvent(vendor="x", virtual_key_id=f" {KEY} ").virtual_key_id == KEY
    for bad in ("vk-1", 7, "x" * 100, {"id": str(KEY)}):
        assert IngestEvent(vendor="x", virtual_key_id=bad).virtual_key_id is None
    assert "virtual_key_id" in REPORTED_FIELDS


def _total():
    return sum(len(k) for k in rs._key_cache.values())


async def test_key_cache_has_a_global_cap(monkeypatch):
    monkeypatch.setattr(rs, "MAX_CACHED_KEYS", 3)
    monkeypatch.setattr(rs, "MAX_CACHED_KEYS_PER_TENANT", 10)
    a1, a2, b1, b2, c1 = (uuid.uuid4() for _ in range(5))
    ta, tb, tc = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    db = FakeDB(True, {})
    await rs.restamp(db, ta, [ev(a1), ev(a2)], trusted=True)
    await rs.restamp(db, tb, [ev(b1), ev(b2)], trusted=True)
    # Past 3 in all, the least recently used tenant's oldest key went.
    assert list(rs._key_cache[ta]) == [a2]
    assert list(rs._key_cache[tb]) == [b1, b2]
    assert rs._key_count == _total() == 3
    await rs.restamp(db, tc, [ev(c1)], trusted=True)
    # Tenant A emptied and dropped; B and C fill the cap.
    assert ta not in rs._key_cache
    assert rs._key_count == _total() == 3
    rs.invalidate(tb)
    assert rs._key_count == _total() == 1
    rs.invalidate()
    assert rs._key_count == 0 and rs._key_cache == {}


async def test_global_count_follows_tenant_eviction(monkeypatch):
    monkeypatch.setattr(rs, "MAX_CACHED_TENANTS", 1)
    db = FakeDB(True, {})
    await rs.restamp(
        db, uuid.uuid4(), [ev(uuid.uuid4()), ev(uuid.uuid4())], trusted=True
    )
    await rs.restamp(db, uuid.uuid4(), [ev(uuid.uuid4())], trusted=True)
    assert len(rs._key_cache) == 1 and rs._key_count == _total() == 1
