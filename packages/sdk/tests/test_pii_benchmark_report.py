"""Checksum set and committed report of the PII benchmark (#35).

``benchmarks/pii/dataset.checksum.v1.jsonl`` holds valid and invalid
(broken check digit) Nordic personal identity numbers and IBANs;
``benchmarks/pii/report.py`` writes ``report.md`` / ``report.json`` for both
SDK detectors on every dataset. The gateway port runs the same checksum gate
in ``gateway/src/middlewares/router/piiBenchmark.test.ts``.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest
from prompt_shields.pii import detect_pii_categories
from prompt_shields.pii_extended import detect_pii_categories_extended

BENCH = Path(__file__).resolve().parents[3] / "benchmarks" / "pii"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"pii_bench_rep_{name}", BENCH / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


score_mod = _load("score")
report_mod = _load("report")
THRESHOLDS = score_mod.load_thresholds()
CHECKSUM = score_mod.load_dataset(score_mod.CHECKSUM_DATASET)
DETECTORS = {"default": detect_pii_categories, "opt_in": detect_pii_categories_extended}


def test_checksum_set_shape():
    assert {r["locale"] for r in CHECKSUM} == {"se", "no", "dk", "fi"}
    assert len({r["id"] for r in CHECKSUM}) == len(CHECKSUM)
    for r in CHECKSUM:
        assert set(r["labels"]) <= set(score_mod.CHECKSUM_CATEGORIES)
        assert bool(r["labels"]) == (r["kind"] == "positive"), r["id"]
        assert (r["check"].startswith("valid")) == (r["kind"] == "positive"), r["id"]
    for loc in ("se", "no", "dk", "fi"):
        rows = [r for r in CHECKSUM if r["locale"] == loc]
        assert sum("national_id" in r["labels"] for r in rows) >= 12
        assert sum(r["kind"] == "hard_negative" and r["check"] != "mod97" for r in rows) >= 12
        assert sum("iban" in r["labels"] for r in rows) >= 6
        assert sum(r["check"] == "mod97" for r in rows) >= 6


def test_checksum_set_is_synthetic():
    # No emails, phones or names: only the ID or IBAN in a fixed sentence.
    for r in CHECKSUM:
        assert "@" not in r["text"], r["id"]
        assert not re.search(r"\+\d", r["text"]), r["id"]


@pytest.mark.parametrize("detector", sorted(DETECTORS))
def test_checksum_recall_gate(detector):
    metrics = score_mod.score(CHECKSUM, DETECTORS[detector], score_mod.CHECKSUM_CATEGORIES)
    assert not score_mod.gate_failures(metrics, THRESHOLDS["checksum"]), \
        score_mod.report(metrics, f"{detector}, checksum set", ())


@pytest.mark.parametrize("detector", sorted(DETECTORS))
def test_broken_checksums_are_not_reported(detector):
    # Not gated as precision in thresholds.json, but every invalid ID and
    # IBAN in the set is rejected today; a regression here is a real change.
    for r in CHECKSUM:
        if r["kind"] == "hard_negative":
            got = set(DETECTORS[detector](r["text"])) & set(score_mod.CHECKSUM_CATEGORIES)
            assert not got, (r["id"], r["check"], r["text"], got)


def test_dk_cpr_without_mod11_is_still_a_cpr():
    # Since 2007 a CPR number need not pass mod-11 (hyphenated form).
    rows = [r for r in CHECKSUM if r["check"] == "valid_no_mod11"]
    assert rows
    for r in rows:
        assert "national_id" in detect_pii_categories(r["text"]), r["id"]


def test_committed_report_is_current():
    assert report_mod.main(["--check"]) == 0, \
        "run PYTHONPATH=packages/sdk python benchmarks/pii/report.py"


def test_report_gates_all_pass_and_cover_thresholds():
    rep = json.loads(report_mod.REPORT_JSON.read_text(encoding="utf-8"))
    assert rep["gates"] and all(g["pass"] for g in rep["gates"])
    keys = {(g["gate"], g["key"]) for g in rep["gates"]}
    for key in THRESHOLDS["min_recall"]:
        assert ("default", key) in keys
    for key in THRESHOLDS["checksum"]["min_recall"]:
        assert ("default.checksum", key) in keys and ("opt_in.checksum", key) in keys


def test_thresholds_marked_pending_security_sign_off():
    # Flip this only when security has agreed the thresholds (#35).
    assert "pending security sign-off" in THRESHOLDS["status"]


def test_report_gate_warn_only(monkeypatch, tmp_path, capsys):
    failing = {**THRESHOLDS, "checksum": {"min_recall": {"iban": 1.01}}}
    monkeypatch.setattr(report_mod.score_mod, "load_thresholds", lambda *a: failing)
    monkeypatch.setattr(report_mod, "REPORT_MD", tmp_path / "report.md")
    monkeypatch.setattr(report_mod, "REPORT_JSON", tmp_path / "report.json")
    assert report_mod.main([]) == 0
    assert report_mod.main(["--check", "--gate", "--warn-only"]) == 0
    assert "GATE WARN" in capsys.readouterr().err
    assert report_mod.main(["--check", "--gate"]) == 1
    assert "GATE FAIL" in capsys.readouterr().err
