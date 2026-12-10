"""Validation of cost tags pinned on a virtual key (#347): the caller-tag
rules (collector/cost_attribution.py, schemas/budget/vectors/tags.json),
but strict: an invalid or repeated tag is an error."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from collector import cost_attribution as ca
from collector import virtual_keys as vk

VECTORS = Path(__file__).resolve().parents[3] / "schemas" / "budget" / "vectors" / "tags.json"


def test_valid_tags_are_normalised_like_caller_tags():
    assert vk.validate_tags(None) is None
    assert vk.validate_tags({}) is None
    assert vk.validate_tags({" Env ": " Prod ", "cost/center:id": "CC 42/a@b+c"}) == {
        "env": "Prod",
        "cost/center:id": "CC 42/a@b+c",
    }
    full = {f"k{i}": "v" * 128 for i in range(ca.MAX_TAGS)}
    assert vk.validate_tags(full) == full
    # The longest tags still fit the X-PS-Tags header the gateway sends.
    widest = {f"{i:02d}" + "k" * 61: "v" * 128 for i in range(ca.MAX_TAGS)}
    stored = vk.validate_tags(widest)
    header = ",".join(f"{k}={v}" for k, v in stored.items())
    assert len(header) <= ca.MAX_TAGS_HEADER_LENGTH
    assert ca.parse_tags(header) == stored


@pytest.mark.parametrize(
    "bad",
    [
        ["env=prod"],
        {"env": 1},
        {1: "x"},
        {"ps:asset": "x"},
        {"PS:asset": "x"},
        {"": "x"},
        {"-env": "x"},
        {"k" * 64: "x"},
        {"env": ""},
        {"env": "   "},
        {"env": "v" * 129},
        {"env": "a,b"},
        {"env": "a=b"},
        {"env": "été"},
        {"Env": "a", "env": "b"},
        {f"k{i}": "v" for i in range(ca.MAX_TAGS + 1)},
    ],
)
def test_invalid_tags_raise(bad):
    with pytest.raises(ValueError):
        vk.validate_tags(bad)


def test_accepted_tags_round_trip_through_parse_tags():
    """Object vectors whose tags parse_tags keeps in full are accepted, and
    what validate_tags stores parses back unchanged, also in the header
    form the gateway sends."""
    vectors = json.loads(VECTORS.read_text())["vectors"]
    checked = 0
    for v in vectors:
        if not isinstance(v["input"], dict) or v["expected"] is None:
            continue
        clean = {k: x for k, x in v["input"].items() if isinstance(x, str)}
        if ca.parse_tags(clean) != {k.strip().lower(): x.strip() for k, x in clean.items()}:
            continue
        stored = vk.validate_tags(clean)
        assert ca.parse_tags(stored) == stored
        header = ",".join(f"{k}={x}" for k, x in stored.items())
        assert ca.parse_tags(header) == stored
        checked += 1
    assert checked
