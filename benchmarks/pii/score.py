"""Score a PII detector on the labelled benchmark (#35).

    PYTHONPATH=packages/sdk python benchmarks/pii/score.py            # SDK report
    PYTHONPATH=packages/sdk python benchmarks/pii/score.py --gate     # also apply the gate
    PYTHONPATH=packages/sdk python benchmarks/pii/score.py --misses email
    PYTHONPATH=packages/sdk python benchmarks/pii/score.py --extended --gate
    PYTHONPATH=packages/sdk python benchmarks/pii/score.py --extended --holdout --gate
    PYTHONPATH=packages/sdk python benchmarks/pii/score.py --holdout2 --gate
    PYTHONPATH=packages/sdk python benchmarks/pii/score.py --checksum --gate

Scoring is per example and per category, the way the detectors report
(category presence, never spans): for each category, an example is a true
positive when it is labelled and detected, a false positive when detected
but not labelled, and a false negative when labelled but missed.

`--extended` scores the opt-in detector
(``prompt_shields.pii_extended.detect_pii_categories_extended``, rule-based)
instead, which also reports person_name and postal_address (#351);
`--holdout` scores on ``dataset.optin.v1.jsonl``, the hand-written held-out
set for the opt-in categories (only those four categories are scored there);
`--holdout2` scores on ``dataset.optin.v2.jsonl``, the second held-out set,
for person_name and postal_address only (``dataset.optin.v1.jsonl`` was used
to tune those two since); `--checksum` scores national_id and iban on
``dataset.checksum.v1.jsonl`` (valid vs. invalid checksums). `report.py`
writes the committed report for every detector and dataset.

`thresholds.json` holds the recall gate. A key is a category (all locales)
or `category@locale`. The gateway port is scored the same way by
`gateway/src/middlewares/router/piiBenchmark.test.ts`, against the same
thresholds; the SDK side runs in `packages/sdk/tests/test_pii_benchmark.py`.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATASET = HERE / "dataset.v1.jsonl"
OPTIN_DATASET = HERE / "dataset.optin.v1.jsonl"
OPTIN_V2_DATASET = HERE / "dataset.optin.v2.jsonl"
CHECKSUM_DATASET = HERE / "dataset.checksum.v1.jsonl"
THRESHOLDS = HERE / "thresholds.json"

# Labelled in the dataset, but the default detector never reports them: they
# are listed in its report and gated only for the opt-in detector (#351).
UNSUPPORTED = ("person_name", "postal_address")
# The categories the held-out set labels and scores.
OPTIN_CATEGORIES = ("financial_data", "health_data", "person_name", "postal_address")
# The categories the second held-out set labels and scores.
OPTIN_V2_CATEGORIES = ("person_name", "postal_address")
# The categories the checksum set (valid vs. invalid Nordic IDs and IBANs) scores.
CHECKSUM_CATEGORIES = ("iban", "national_id")


def load_dataset(path: Path = DATASET) -> list[dict]:
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def load_thresholds(path: Path = THRESHOLDS) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _ratio(num: int, den: int) -> float | None:
    return None if den == 0 else num / den


def score(records: Iterable[dict], detect: Callable[[str], Iterable[str]],
          categories: Iterable[str] | None = None) -> dict:
    """Per-key counts and P/R/F1. Keys: `category` and `category@locale`.
    With ``categories``, only those are scored."""
    only = None if categories is None else set(categories)
    counts: dict[str, dict[str, int]] = {}

    def bump(key: str, field: str):
        counts.setdefault(key, {"tp": 0, "fp": 0, "fn": 0})[field] += 1

    for rec in records:
        expected = set(rec["labels"])
        predicted = set(detect(rec["text"]))
        if only is not None:
            expected &= only
            predicted &= only
        for cat in expected | predicted:
            field = "tp" if cat in expected and cat in predicted else (
                "fp" if cat in predicted else "fn")
            bump(cat, field)
            bump(f"{cat}@{rec['locale']}", field)

    metrics = {}
    for key, c in sorted(counts.items()):
        p = _ratio(c["tp"], c["tp"] + c["fp"])
        r = _ratio(c["tp"], c["tp"] + c["fn"])
        f1 = None if p is None or r is None or p + r == 0 else 2 * p * r / (p + r)
        metrics[key] = {**c, "support": c["tp"] + c["fn"], "precision": p, "recall": r, "f1": f1}
    return metrics


def gate_failures(metrics: dict, thresholds: dict) -> list[str]:
    """Gated keys whose recall is below the threshold (or that have no support)."""
    failures = []
    for key, minimum in sorted(thresholds["min_recall"].items()):
        recall = metrics.get(key, {}).get("recall")
        if recall is None or recall + 1e-9 < minimum:
            failures.append(f"{key}: recall {recall} < {minimum}")
    return failures


def _fmt(x: float | None) -> str:
    return "  -  " if x is None else f"{x:.3f}"


def report(metrics: dict, title: str, unsupported: Iterable[str] = UNSUPPORTED) -> str:
    unsupported = tuple(unsupported)
    cats = [k for k in metrics if "@" not in k]
    lines = [f"### {title}", "",
             "| category | support | TP | FP | FN | precision | recall | F1 |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for k in sorted(cats, key=lambda c: (c in unsupported, c)):
        m = metrics[k]
        name = f"{k} (not detected)" if k in unsupported else k
        lines.append(f"| {name} | {m['support']} | {m['tp']} | {m['fp']} | {m['fn']} | "
                     f"{_fmt(m['precision'])} | {_fmt(m['recall'])} | {_fmt(m['f1'])} |")
    locales = sorted({k.split("@")[1] for k in metrics if "@" in k})
    lines += ["", "Recall by locale (support in brackets):", "",
              "| category | " + " | ".join(locales) + " |",
              "|---|" + "---:|" * len(locales)]
    for k in sorted(c for c in cats if c not in unsupported):
        row = []
        for loc in locales:
            m = metrics.get(f"{k}@{loc}")
            row.append("" if not m or not m["support"] else f"{_fmt(m['recall'])} ({m['support']})")
        if any(row):
            lines.append(f"| {k} | " + " | ".join(row) + " |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Score the SDK PII detector on the benchmark.")
    ap.add_argument("--gate", action="store_true", help="exit 1 if a gated recall is below threshold")
    ap.add_argument("--misses", metavar="CATEGORY", help="print missed and false-positive examples")
    ap.add_argument("--extended", action="store_true",
                    help="score the opt-in detector (prompt_shields.pii_extended)")
    ap.add_argument("--holdout", action="store_true",
                    help="score on the opt-in held-out set (implies --extended)")
    ap.add_argument("--holdout2", action="store_true",
                    help="score names and addresses on the second held-out set "
                         "(implies --extended)")
    ap.add_argument("--checksum", action="store_true",
                    help="score national_id and iban on the checksum set")
    args = ap.parse_args(argv)

    if args.extended or args.holdout or args.holdout2:
        from prompt_shields.pii_extended import detect_pii_categories_extended as detect
        name, unsupported = "prompt_shields.pii_extended", ()
    else:
        from prompt_shields.pii import detect_pii_categories as detect
        name, unsupported = "prompt_shields.pii", UNSUPPORTED

    if args.checksum:
        records, cats = load_dataset(CHECKSUM_DATASET), CHECKSUM_CATEGORIES
    elif args.holdout2:
        records, cats = load_dataset(OPTIN_V2_DATASET), OPTIN_V2_CATEGORIES
    elif args.holdout:
        records, cats = load_dataset(OPTIN_DATASET), OPTIN_CATEGORIES
    else:
        records, cats = load_dataset(DATASET), None
    metrics = score(records, detect, cats)
    print(report(metrics, f"SDK ({name}), {len(records)} examples", unsupported))
    if args.misses:
        for rec in records:
            got = set(detect(rec["text"]))
            want = args.misses in rec["labels"]
            if want != (args.misses in got):
                print(("MISS " if want else "FP   ") + f"{rec['id']}: {rec['text']}")
    if args.gate:
        thresholds = load_thresholds()
        if args.checksum:
            thresholds = thresholds["checksum"]
        elif args.holdout2:
            thresholds = {"min_recall": thresholds["opt_in"]["min_recall_holdout_v2"]}
        elif args.holdout:
            thresholds = {"min_recall": thresholds["opt_in"]["min_recall_holdout"]}
        elif args.extended:
            thresholds = {"min_recall": {**thresholds["min_recall"],
                                         **thresholds["opt_in"]["min_recall"]}}
        failures = gate_failures(metrics, thresholds)
        for f in failures:
            print("GATE FAIL", f, file=sys.stderr)
        return 1 if failures else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
