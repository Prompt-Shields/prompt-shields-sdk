"""The shared vectors of the opt-in PII detector (schemas/pii-extended/vectors.v1.json).

The gateway's port (#351, gateway/src/middlewares/router/piiExtended.ts) runs
the same file: the same word lists, and the same categories on the
hand-written cases and on every benchmark example. If a change to the rules
is intended, regenerate the file (benchmarks/pii/gen_extended_vectors.py) and
update the gateway port in the same PR.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from prompt_shields.pii_extended import detect_pii_categories_extended

ROOT = Path(__file__).resolve().parents[3]
BENCH = ROOT / "benchmarks" / "pii"
VECTORS = json.loads(
    (ROOT / "schemas" / "pii-extended" / "vectors.v1.json").read_text(encoding="utf-8")
)


def _generator():
    spec = importlib.util.spec_from_file_location(
        "pii_gen_extended_vectors", BENCH / "gen_extended_vectors.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_vectors_match_generator():
    assert _generator().main(["--check"]) == 0, "run benchmarks/pii/gen_extended_vectors.py"


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_extended_vectors(case):
    assert detect_pii_categories_extended(case["text"], **case["options"]) == case["expected"]


@pytest.mark.parametrize("name", sorted(VECTORS["datasets"]))
def test_extended_vectors_datasets(name):
    with (BENCH / name).open(encoding="utf-8") as f:
        records = [json.loads(line) for line in f if line.strip()]
    expected = VECTORS["datasets"][name]
    assert len(expected) == len(records)
    diff = [r["id"] for r in records
            if detect_pii_categories_extended(r["text"]) != expected[r["id"]]]
    assert diff == []
