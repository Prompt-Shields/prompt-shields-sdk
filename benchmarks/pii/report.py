"""Write the committed PII benchmark report (#35): report.md and report.json.

    PYTHONPATH=packages/sdk python benchmarks/pii/report.py           # rewrite both files
    PYTHONPATH=packages/sdk python benchmarks/pii/report.py --check   # fail if either is stale
    PYTHONPATH=packages/sdk python benchmarks/pii/report.py --gate    # also exit 1 on a gate failure
    PYTHONPATH=packages/sdk python benchmarks/pii/report.py --gate --warn-only

Scores both SDK detectors, the default ``prompt_shields.pii`` and the opt-in
``prompt_shields.pii_extended`` (rule-based, ``ner=None``), on every dataset
in this folder, with the per-category precision, recall and F1 that
``score.py`` computes, and checks each recall gate in ``thresholds.json``.
The output is deterministic (no timestamps), so CI can check that the
committed report matches the detectors (``test_pii_benchmark.py``).

The gate values are a proposal: they still need security sign-off (#35).
``--warn-only`` prints gate failures without failing, for local runs.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPORT_MD = HERE / "report.md"
REPORT_JSON = HERE / "report.json"


def _load_score():
    spec = importlib.util.spec_from_file_location("pii_bench_score_for_report", HERE / "score.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


score_mod = _load_score()

# (dataset key, file, categories scored or None for all)
DATASETS = (
    ("v1", score_mod.DATASET, None),
    ("optin_v1", score_mod.OPTIN_DATASET, score_mod.OPTIN_CATEGORIES),
    ("optin_v2", score_mod.OPTIN_V2_DATASET, score_mod.OPTIN_V2_CATEGORIES),
    ("checksum_v1", score_mod.CHECKSUM_DATASET, score_mod.CHECKSUM_CATEGORIES),
)
# Which detector runs on which dataset. The default detector reports none of
# the opt-in sets' person_name/postal_address, so it is scored on v1 and the
# checksum set only.
RUNS = (
    ("default", "v1"),
    ("default", "checksum_v1"),
    ("opt_in", "v1"),
    ("opt_in", "optin_v1"),
    ("opt_in", "optin_v2"),
    ("opt_in", "checksum_v1"),
)


def _detectors():
    from prompt_shields.pii import detect_pii_categories
    from prompt_shields.pii_extended import detect_pii_categories_extended

    return {"default": detect_pii_categories, "opt_in": detect_pii_categories_extended}


def gates(thresholds: dict) -> list[tuple[str, str, str, dict]]:
    """(name, detector, dataset key, {key: min_recall}) for each gate section."""
    opt = thresholds["opt_in"]
    chk = thresholds["checksum"]["min_recall"]
    return [
        ("default", "default", "v1", thresholds["min_recall"]),
        ("default.checksum", "default", "checksum_v1", chk),
        ("opt_in", "opt_in", "v1", {**thresholds["min_recall"], **opt["min_recall"]}),
        ("opt_in.holdout", "opt_in", "optin_v1", opt["min_recall_holdout"]),
        ("opt_in.holdout_v2", "opt_in", "optin_v2", opt["min_recall_holdout_v2"]),
        ("opt_in.checksum", "opt_in", "checksum_v1", chk),
    ]


def _r(x: float | None) -> float | None:
    return None if x is None else round(x, 4)


def build() -> dict:
    detect = _detectors()
    thresholds = score_mod.load_thresholds()
    data = {}
    for key, path, cats in DATASETS:
        raw = path.read_bytes()
        records = score_mod.load_dataset(path)
        data[key] = {
            "file": path.name,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "examples": len(records),
            "positive": sum(1 for r in records if r["labels"]),
            "categories": list(cats) if cats else "all",
            "records": records,
            "cats": cats,
        }
    results: dict[str, dict] = {}
    for det, ds in RUNS:
        m = score_mod.score(data[ds]["records"], detect[det], data[ds]["cats"])
        results.setdefault(det, {})[ds] = {
            k: {**{f: v[f] for f in ("support", "tp", "fp", "fn")},
                "precision": _r(v["precision"]), "recall": _r(v["recall"]), "f1": _r(v["f1"])}
            for k, v in m.items()
        }
    gate_rows = []
    for name, det, ds, mins in gates(thresholds):
        for key, minimum in sorted(mins.items()):
            recall = results[det][ds].get(key, {}).get("recall")
            ok = recall is not None and recall + 1e-9 >= minimum
            gate_rows.append({"gate": name, "detector": det, "dataset": ds, "key": key,
                              "min_recall": minimum, "recall": recall,
                              "margin": None if recall is None else round(recall - minimum, 4),
                              "pass": ok})
    return {
        "schema": "ps-pii-benchmark-report.v1",
        "issue": "#35",
        "threshold_status": thresholds.get("status", "proposed"),
        "datasets": {k: {f: v[f] for f in ("file", "sha256", "examples", "positive", "categories")}
                     for k, v in data.items()},
        "results": results,
        "gates": gate_rows,
    }


def _fmt(x: float | None) -> str:
    return "-" if x is None else f"{x:.3f}"


DETECTOR_NAMES = {
    "default": "default detector (`prompt_shields.pii.detect_pii_categories`)",
    "opt_in": "opt-in detector (`prompt_shields.pii_extended.detect_pii_categories_extended`, rules)",
}


def render_md(rep: dict) -> str:
    out = [
        "# PII benchmark report",
        "",
        "Generated by `benchmarks/pii/report.py` (do not edit by hand; CI fails if it is stale).",
        "Scoring: per example and per category present (see `README.md`). The gateway",
        "ports report the same categories on every example (checked in the gateway tests),",
        "so these numbers are theirs too.",
        "",
        f"**Thresholds: {rep['threshold_status']} (#35).** The recall gates in",
        "`thresholds.json` are the measured values rounded down, so a drop fails CI. They are",
        "a proposal, not an agreed security bar. Until security signs them off, the opt-in",
        "categories are for detection and telemetry only, never for blocking.",
        "",
        "## Datasets",
        "",
        "| key | file | examples | positive | categories scored | sha256 |",
        "|---|---|---:|---:|---|---|",
    ]
    for k, d in rep["datasets"].items():
        cats = d["categories"] if d["categories"] == "all" else ", ".join(d["categories"])
        out.append(f"| {k} | `{d['file']}` | {d['examples']} | {d['positive']} | {cats} | "
                   f"`{d['sha256'][:16]}…` |")
    for det, per_ds in rep["results"].items():
        out += ["", f"## {DETECTOR_NAMES[det]}"]
        for ds, metrics in per_ds.items():
            out += ["", f"### {ds}", "",
                    "| category | support | TP | FP | FN | precision | recall | F1 |",
                    "|---|---:|---:|---:|---:|---:|---:|---:|"]
            for k in sorted(k for k in metrics if "@" not in k):
                m = metrics[k]
                out.append(f"| {k} | {m['support']} | {m['tp']} | {m['fp']} | {m['fn']} | "
                           f"{_fmt(m['precision'])} | {_fmt(m['recall'])} | {_fmt(m['f1'])} |")
    out += ["", "## Recall gates", "",
            "| gate | dataset | key | min recall | recall | margin | pass |",
            "|---|---|---|---:|---:|---:|---|"]
    for g in rep["gates"]:
        out.append(f"| {g['gate']} | {g['dataset']} | {g['key']} | {g['min_recall']:.2f} | "
                   f"{_fmt(g['recall'])} | {_fmt(g['margin'])} | {'yes' if g['pass'] else 'NO'} |")
    return "\n".join(out) + "\n"


def render_json(rep: dict) -> str:
    return json.dumps(rep, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="fail if report.md or report.json is stale")
    ap.add_argument("--gate", action="store_true", help="exit 1 if a recall gate fails")
    ap.add_argument("--warn-only", action="store_true", help="with --gate: report failures, exit 0")
    args = ap.parse_args(argv)
    rep = build()
    outputs = ((REPORT_MD, render_md(rep)), (REPORT_JSON, render_json(rep)))
    status = 0
    if args.check:
        stale = [p for p, text in outputs
                 if not p.exists() or p.read_text(encoding="utf-8") != text]
        for p in stale:
            print(f"{p} is out of date: run benchmarks/pii/report.py", file=sys.stderr)
        status = 1 if stale else 0
    else:
        for path, text in outputs:
            path.write_text(text, encoding="utf-8")
            print(f"wrote {path}")
    if args.gate:
        failed = [g for g in rep["gates"] if not g["pass"]]
        for g in failed:
            print(f"GATE {'WARN' if args.warn_only else 'FAIL'} {g['gate']} {g['key']}: "
                  f"recall {g['recall']} < {g['min_recall']}", file=sys.stderr)
        if failed and not args.warn_only:
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
