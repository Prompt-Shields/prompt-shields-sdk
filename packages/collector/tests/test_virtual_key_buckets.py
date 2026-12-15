"""Validation of the storage buckets pinned on a virtual key (#343,
migration 084): one S3 / GCS bucket name per provider, for Bedrock and
Vertex AI only."""

from __future__ import annotations

import pytest
from collector import virtual_keys as vk


def test_valid_buckets_are_kept_as_given():
    assert vk.validate_storage_buckets(None) is None
    assert vk.validate_storage_buckets({}) is None
    assert vk.validate_storage_buckets({"bedrock": "team-a.batches"}) == {
        "bedrock": "team-a.batches"
    }
    both = {"bedrock": "abc", "vertex-ai": "team_a-batches"}
    assert vk.validate_storage_buckets(both) == both
    assert vk.validate_storage_buckets({"vertex-ai": "a" * 222}) == {"vertex-ai": "a" * 222}


@pytest.mark.parametrize(
    "bad",
    [
        ["bedrock"],
        {"openai": "bucket"},
        {"Bedrock": "bucket"},
        {"bedrock": 1},
        {"bedrock": None},
        {"bedrock": "ab"},
        {"bedrock": "a" * 64},
        {"bedrock": "has_underscore"},
        {"bedrock": "Upper"},
        {"bedrock": "-leading"},
        {"bedrock": "trailing."},
        {"bedrock": "double..dot"},
        {"bedrock": "192.168.0.1"},
        {"bedrock": "s3://bucket"},
        {"bedrock": "bucket/prefix"},
        {"bedrock": "bucket "},
        {"vertex-ai": "gs://bucket"},
        {"vertex-ai": "a" * 223},
        {"vertex-ai": "bucket*"},
        {"bedrock": "a.-b"},
        {"bedrock": "a-.b"},
        {"bedrock": "xn--bucket"},
        {"bedrock": "bucket-s3alias"},
        {"bedrock": "bucket--ol-s3"},
    ],
)
def test_invalid_buckets_are_refused(bad):
    with pytest.raises(ValueError, match="storage_buckets"):
        vk.validate_storage_buckets(bad)


def test_a_pool_key_cannot_carry_a_pin():
    vk.check_storage_buckets_scope("key", {"bedrock": "abc"})
    vk.check_storage_buckets_scope("pool", None)
    with pytest.raises(ValueError, match="object_scope pool"):
        vk.check_storage_buckets_scope("pool", {"bedrock": "abc"})
