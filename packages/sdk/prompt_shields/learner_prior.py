"""Cold-start prior for the routing learner's ``auto`` mode (#34; PRD 0001 §7.13).

The bandit learner (:mod:`prompt_shields.learner`) keeps one model per
(use case, sensitivity) group, so a new use case, or one with too few scored
calls, has nothing to go on: its group is ``insufficient_data`` and auto mode
keeps the route policy's pick. This module trains a **RouteLLM-style
matrix-factorisation router** over *all* of the tenant's accumulated
(prompt features, model, score) tuples, pooled across use cases, and auto
mode uses it as the prior for those cold-start groups only.

Model
-----
Predicted quality of model ``m`` for a call with context ``x`` (the learner's
:data:`~prompt_shields.learner.CONTEXT_FEATURES`; no prompt text, no
embedding)::

    q(m, x) = b_m + v_mᵀ · (W · x)

``W`` (``dim`` × features) projects the context into a small latent space
shared by every model, ``v_m`` is the model's embedding and ``b_m`` its bias,
as in RouteLLM's matrix-factorisation router. It is fitted by alternating
ridge regressions on per-model sufficient statistics (``Σ w·x·xᵀ`` and
``Σ w·y·x``), so training is one pass over the rows plus a few small solves,
deterministic and dependency-free. Rows are weighted exactly as the bandit
weights them (explicit scores 1, implicit outcome signals 0.25, eval scores
by cell size; :func:`prompt_shields.learner.row_quality`). Only logged rows
train it (a tuple's counterfactual ``replay`` is not used). A model needs at
least ``min_model_rows`` scored rows to be in the prior.

Calibration
-----------
A deterministic share of the rows (``holdout_pct``, by a hash of the row) is
held out; the router is fitted on the rest and its weighted mean absolute
error on the held-out rows is compared with the per-model mean quality (the
same router without the context). The prior is ``usable`` only when it has
at least ``min_holdout_rows`` held-out rows, two or more models, and does not
do worse than that baseline by more than ``max_mae_regression``. Auto mode
refuses an unusable prior. The published prior is then refitted on all rows.

The decision (RouteLLM's strong-versus-weak threshold)
------------------------------------------------------
:func:`prior_pick`: among the policy-safe candidates the prior knows, take
the cheapest one whose predicted quality for the call is no more than
``quality_tolerance`` below the predicted quality of the route policy's own
pick; if none is cheaper at that bar, keep the policy's pick. The prior only
ever moves a call to a cheaper model at predicted parity, and never outside
the candidates it is given. Price per 1k tokens: the route policy's tier
prices blended by the training data's input/output token mix, else the
model's observed cost per 1k tokens; a candidate without a price is skipped.

Versioning
----------
:func:`train_prior` returns a dict (:data:`PRIOR_SCHEMA`). ``prior_version``
is ``lp1-`` plus the first 16 hex characters of the SHA-256 of its canonical
JSON without that field (no timestamp inside), so the same tuples and config
always give the same version and a changed file fails :func:`verify_prior`.

Periodic retrain
----------------
``ps-learn-prior`` (:func:`main`) retrains from the tuple files and writes
``<out-dir>/<prior_version>.json``; a usable prior also becomes
``<out-dir>/latest.json``, which a running learner picks up with
:meth:`prompt_shields.learner_auto.AutoLearner.refresh_prior`. Run it from
cron or a Kubernetes CronJob; ``--min-interval-hours`` and the data
fingerprint make a run without new data a no-op. Nothing runs by default.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import zlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from prompt_shields.learner import (
    CONTEXT_FEATURES,
    TupleInputs,
    _cholesky,
    _parse,
    _round,
    _Row,
    _row_key,
    _solve,
    _tier_prices,
    canonical_json,
    join_feedback,
    load_tuples,
)
from prompt_shields.prompt_features import FEATURE_SCHEMA_VERSION

PRIOR_SCHEMA = "ps-learner-prior.v1"
PRIOR_ALGORITHM = "mf-router.v1"
PRIOR_MODE = "prior"
PRIOR_VERSION_PREFIX = "lp1-"
LATEST = "latest.json"
STATE = "state.json"
#: Assumed input share of tokens when the training rows report none.
DEFAULT_INPUT_SHARE = 0.75


class PriorError(ValueError):
    """A prior cannot be trained, read or used as asked."""


@dataclass(frozen=True)
class PriorConfig:
    """Training and decision settings of the cold-start prior."""

    #: Latent dimensions of the factorisation.
    dim: int = 4
    ridge: float = 1.0
    #: Alternating ridge rounds.
    iterations: int = 25
    seed: int = 0
    #: Scored rows a model needs to be in the prior.
    min_model_rows: int = 30
    #: Share of rows (percent) held out for the calibration check.
    holdout_pct: int = 20
    min_holdout_rows: int = 30
    #: Largest relative MAE regression against the per-model means.
    max_mae_regression: float = 0.05
    #: Largest predicted quality drop accepted when moving a call to a
    #: cheaper model (the strong-versus-weak threshold).
    quality_tolerance: float = 0.02
    inputs: TupleInputs = field(default_factory=TupleInputs)

    def __post_init__(self):
        if not 1 <= self.dim <= 16:
            raise PriorError("dim must be between 1 and 16")
        if not 1 <= self.iterations <= 500:
            raise PriorError("iterations must be between 1 and 500")
        if not 0 <= self.holdout_pct <= 50:
            raise PriorError("holdout_pct must be between 0 and 50")
        if not (self.ridge > 0 and math.isfinite(self.ridge)):
            raise PriorError("ridge must be a positive number")
        if self.min_model_rows < 1 or self.min_holdout_rows < 0:
            raise PriorError("min_model_rows must be >= 1 and min_holdout_rows >= 0")
        for name in ("max_mae_regression", "quality_tolerance"):
            v = getattr(self, name)
            if not (math.isfinite(v) and 0.0 <= v <= 1.0):
                raise PriorError(f"{name} must be between 0 and 1")

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["inputs"] = asdict(self.inputs)
        return d


# ─── sufficient statistics and the fit ────────────────────────────────


class _Stats:
    """Per-model ``Σ w·x·xᵀ`` and ``Σ w·y·x`` (x[0] is the bias, 1)."""

    def __init__(self, d: int):
        self.d = d
        self.n = 0
        self.A = [[0.0] * d for _ in range(d)]
        self.c = [0.0] * d

    def add(self, x: Sequence[float], w: float, y: float) -> None:
        self.n += 1
        for i in range(self.d):
            wxi = w * x[i]
            row = self.A[i]
            for j in range(self.d):
                row[j] += wxi * x[j]
            self.c[i] += wxi * y

    @property
    def weight(self) -> float:
        return self.A[0][0]


def _stats(rows: Iterable[_Row], d: int) -> dict[str, _Stats]:
    out: dict[str, _Stats] = {}
    for r in rows:
        out.setdefault(r.arm, _Stats(d)).add(r.x, r.weight, r.quality)
    return out


def _fit(
    stats: Mapping[str, _Stats], cfg: PriorConfig, d: int,
) -> tuple[list[list[float]], dict[str, list[float]], dict[str, float]]:
    """(W, v, b) by alternating ridge regressions."""
    k = cfg.dim
    models = sorted(stats)
    rng = random.Random(cfg.seed)
    v = {m: [rng.gauss(0.0, 0.1) for _ in range(k)] for m in models}
    b = {m: (s.c[0] / s.weight if s.weight > 0 else 0.0) for m, s in stats.items()}
    w_mat = [[0.0] * d for _ in range(k)]
    n = k * d
    for _ in range(cfg.iterations):
        # W step: Σ_m (v vᵀ) ⊗ A_m · vec(W) = Σ_m v ⊗ (c_m − b_m·s_m).
        mat = [[cfg.ridge if i == j else 0.0 for j in range(n)] for i in range(n)]
        rhs = [0.0] * n
        for m in models:
            s, vm = stats[m], v[m]
            srow = s.A[0]
            for a in range(k):
                for i in range(d):
                    rhs[a * d + i] += vm[a] * (s.c[i] - b[m] * srow[i])
                    out_row = mat[a * d + i]
                    for bb in range(k):
                        vv = vm[a] * vm[bb]
                        if vv == 0.0:
                            continue
                        for j in range(d):
                            out_row[bb * d + j] += vv * s.A[i][j]
        flat = _solve(_cholesky(mat), rhs)
        w_mat = [flat[a * d:(a + 1) * d] for a in range(k)]
        # v, b step: ridge on z = [W·x, 1] per model (no ridge on the bias).
        for m in models:
            s = stats[m]
            wa = [[sum(w_mat[a][i] * s.A[i][j] for i in range(d)) for j in range(d)]
                  for a in range(k)]
            g = [[0.0] * (k + 1) for _ in range(k + 1)]
            for a in range(k):
                for bb in range(k):
                    g[a][bb] = sum(wa[a][j] * w_mat[bb][j] for j in range(d))
                g[a][a] += cfg.ridge
                g[a][k] = g[k][a] = sum(w_mat[a][i] * s.A[0][i] for i in range(d))
            g[k][k] = s.weight + 1e-9
            r = [sum(w_mat[a][i] * s.c[i] for i in range(d)) for a in range(k)] + [s.c[0]]
            sol = _solve(_cholesky(g), r)
            v[m], b[m] = sol[:k], sol[k]
    return w_mat, v, b


def _predict(w_mat, vm, bm, x) -> float:
    z = [sum(row[i] * x[i] for i in range(len(x))) for row in w_mat]
    return bm + sum(a * c for a, c in zip(vm, z, strict=True))


def _clamp(q: float) -> float:
    return min(max(q, 0.0), 1.0)


def _mae(rows: Sequence[_Row], pred) -> float | None:
    tw = sum(r.weight for r in rows)
    if tw <= 0:
        return None
    return sum(r.weight * abs(_clamp(pred(r)) - r.quality) for r in rows) / tw


def _held_out(key: str, pct: int) -> bool:
    return pct > 0 and zlib.crc32(key.encode()) % 100 < pct


# ─── training ─────────────────────────────────────────────────────────


def prior_digest(prior: Mapping[str, Any]) -> str:
    body = {k: v for k, v in prior.items() if k != "prior_version"}
    return hashlib.sha256(canonical_json(body).encode()).hexdigest()


def train_prior(
    tuples: Iterable[Mapping[str, Any]], config: PriorConfig | None = None,
) -> dict[str, Any]:
    """Fit the cold-start prior on logged tuples (all use cases pooled).

    Pure: no I/O, no clock, deterministic for the same rows and config,
    whatever their order.
    """
    cfg = config or PriorConfig()
    d = len(CONTEXT_FEATURES)
    keyed: list[tuple[str, _Row]] = []
    skipped = {"no_model": 0, "unscored": 0}
    for t in tuples:
        r = _parse(t, {}, cfg.inputs) if isinstance(t, Mapping) else None
        if r is None:
            skipped["no_model"] += 1
            continue
        if r.quality is None or not r.weight > 0:
            skipped["unscored"] += 1
            continue
        keyed.append((_row_key(r), r))
    keyed.sort(key=lambda kr: kr[0])
    data_hash = hashlib.sha256()
    for key, _ in keyed:
        data_hash.update(key.encode())
        data_hash.update(b"\n")
    rows = [r for _, r in keyed]

    counts: dict[str, int] = {}
    for r in rows:
        counts[r.arm] = counts.get(r.arm, 0) + 1
    eligible = {m for m, c in counts.items() if c >= cfg.min_model_rows}
    used = [(k, r) for k, r in keyed if r.arm in eligible]

    # Calibration: fit on the training split, score the held-out rows.
    train_rows = [r for k, r in used if not _held_out(k, cfg.holdout_pct)]
    hold = [r for k, r in used if _held_out(k, cfg.holdout_pct)]
    reasons: list[str] = []
    mae = base_mae = None
    if len(eligible) < 2:
        reasons.append(
            f"{len(eligible)} model(s) with {cfg.min_model_rows}+ scored rows; 2 needed"
        )
    split_stats = _stats(train_rows, d)
    hold = [r for r in hold if r.arm in split_stats]
    if len(hold) < max(cfg.min_holdout_rows, 1):
        reasons.append(f"{len(hold)} held-out rows; {max(cfg.min_holdout_rows, 1)} needed")
    elif split_stats:
        w_s, v_s, b_s = _fit(split_stats, cfg, d)
        means = {m: s.c[0] / s.weight for m, s in split_stats.items() if s.weight > 0}
        mae = _mae(hold, lambda r: _predict(w_s, v_s[r.arm], b_s[r.arm], r.x))
        base_mae = _mae(hold, lambda r: means.get(r.arm, 0.0))
        if mae is not None and base_mae is not None and (
            mae > base_mae * (1.0 + cfg.max_mae_regression) + 1e-9
        ):
            reasons.append(
                f"held-out MAE {mae:.4f} is worse than the per-model means' {base_mae:.4f}"
            )

    stats = _stats((r for _, r in used), d)
    w_mat, v, b = _fit(stats, cfg, d) if stats else ([[0.0] * d for _ in range(cfg.dim)], {}, {})

    models: dict[str, Any] = {}
    tok_in = tok_out = 0
    for m in sorted(stats):
        m_rows = [r for _, r in used if r.arm == m]
        cost_rows = [r for r in m_rows if r.cost is not None and r.tokens_in is not None
                     and r.tokens_out is not None and r.tokens_in + r.tokens_out > 0]
        tokens = sum(r.tokens_in + r.tokens_out for r in cost_rows)
        lat = [r.latency_s for r in m_rows if r.latency_s is not None]
        tok_in += sum(r.tokens_in for r in cost_rows)
        tok_out += sum(r.tokens_out for r in cost_rows)
        s = stats[m]
        models[m] = {
            "n": s.n,
            "weight": _round(s.weight),
            "mean_quality": _round(s.c[0] / s.weight) if s.weight > 0 else None,
            "cost_per_1k_tokens": (
                _round(sum(r.cost for r in cost_rows) / tokens * 1000.0) if tokens else None
            ),
            "latency_ms": _round(sum(lat) / len(lat) * 1000.0) if lat else None,
            "bias": _round(b[m]),
            "embedding": [_round(x) for x in v[m]],
        }
    total_w = sum(s.weight for s in stats.values())
    ctx_mean = (
        [_round(sum(s.A[0][j] for s in stats.values()) / total_w) for j in range(d)]
        if total_w > 0 else [1.0] + [0.0] * (d - 1)
    )
    prior: dict[str, Any] = {
        "schema": PRIOR_SCHEMA,
        "mode": PRIOR_MODE,
        "algorithm": PRIOR_ALGORITHM,
        "feature_schema": FEATURE_SCHEMA_VERSION,
        "context_features": list(CONTEXT_FEATURES),
        "config": cfg.to_dict(),
        "data": {
            "fingerprint": data_hash.hexdigest(),
            "rows": len(rows),
            "used_rows": len(used),
            "skipped": skipped,
        },
        "token_mix": {
            "input_share": _round(tok_in / (tok_in + tok_out)) if tok_in + tok_out else None,
        },
        "context_mean": ctx_mean,
        "projection": [[_round(x) for x in row] for row in w_mat],
        "models": models,
        "evaluation": {
            "holdout_rows": len(hold),
            "mae": _round(mae) if mae is not None else None,
            "baseline_mae": _round(base_mae) if base_mae is not None else None,
            "usable": not reasons,
            "reasons": reasons,
        },
    }
    prior["prior_version"] = PRIOR_VERSION_PREFIX + prior_digest(prior)[:16]
    return prior


def verify_prior(prior: Any) -> bool:
    """True when ``prior`` is a prior of this algorithm and feature set whose
    ``prior_version`` matches its content."""
    if not isinstance(prior, Mapping):
        return False
    v = prior.get("prior_version")
    try:
        ok = isinstance(v, str) and v == PRIOR_VERSION_PREFIX + prior_digest(prior)[:16]
    except (TypeError, ValueError):
        return False
    return (
        ok and prior.get("schema") == PRIOR_SCHEMA
        and prior.get("algorithm") == PRIOR_ALGORITHM
        and prior.get("context_features") == list(CONTEXT_FEATURES)
    )


# ─── using a prior ────────────────────────────────────────────────────


def predict_quality(
    prior: Mapping[str, Any], model: str, context: Sequence[float] | None = None,
) -> float | None:
    """The prior's quality in [0, 1] for ``model`` (``provider:model``) at
    ``context`` (the training mean when None); None for a model it lacks."""
    m = (prior.get("models") or {}).get(model)
    if not m:
        return None
    x = list(context) if context is not None else list(prior["context_mean"])
    if len(x) != len(CONTEXT_FEATURES):
        return None
    return _clamp(_predict(prior["projection"], m["embedding"], m["bias"], x))


def model_price(
    prior: Mapping[str, Any], policy: Mapping[str, Any] | None, model: str,
) -> float | None:
    """Blended price per 1k tokens: the policy tier's prices weighted by the
    training data's token mix, else the model's observed cost per 1k tokens."""
    prices = _tier_prices(policy or {}) if policy else {}
    if model in prices:
        share = (prior.get("token_mix") or {}).get("input_share")
        share = DEFAULT_INPUT_SHARE if share is None else float(share)
        pi, po = prices[model]
        return share * pi + (1.0 - share) * po
    m = (prior.get("models") or {}).get(model) or {}
    c = m.get("cost_per_1k_tokens")
    return float(c) if isinstance(c, (int, float)) else None


@dataclass(frozen=True)
class PriorPick:
    """What :func:`prior_pick` decided for one call."""

    model: str
    #: Predicted quality of ``model`` and of the policy's pick.
    quality: float
    reference_quality: float
    prior_version: str


def prior_pick(
    prior: Mapping[str, Any],
    candidates: Sequence[str],
    policy_model: str,
    policy: Mapping[str, Any] | None = None,
    context: Sequence[float] | None = None,
    quality_tolerance: float | None = None,
) -> PriorPick | None:
    """The cheapest candidate predicted within ``quality_tolerance`` of the
    policy's pick, else the policy's pick. None when the prior does not know
    the policy's pick or cannot price it (nothing to compare against)."""
    tol = (prior.get("config") or {}).get("quality_tolerance", 0.02) \
        if quality_tolerance is None else quality_tolerance
    q_ref = predict_quality(prior, policy_model, context)
    p_ref = model_price(prior, policy, policy_model)
    if q_ref is None or p_ref is None:
        return None
    best: tuple[float, float, str] | None = None
    for m in sorted(set(candidates)):
        if m == policy_model:
            continue
        q = predict_quality(prior, m, context)
        p = model_price(prior, policy, m)
        if q is None or p is None or p >= p_ref or q < q_ref - tol:
            continue
        key = (p, -q, m)
        if best is None or key < best:
            best = key
    version = prior["prior_version"]
    if best is None:
        return PriorPick(policy_model, q_ref, q_ref, version)
    return PriorPick(best[2], -best[1], q_ref, version)


def load_prior(path: str | os.PathLike) -> dict[str, Any]:
    """Read a prior file; :class:`PriorError` when it fails :func:`verify_prior`."""
    with open(path, encoding="utf-8") as fh:
        prior = json.load(fh)
    if not verify_prior(prior):
        raise PriorError(f"{os.fspath(path)} is not a valid {PRIOR_SCHEMA} document")
    return prior


# ─── the periodic retrain (ps-learn-prior) ────────────────────────────


def _write_json(path: str, obj: Any) -> None:
    """Write atomically: a reader never sees a half-written file."""
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, sort_keys=True, indent=1)
        fh.write("\n")
    os.replace(tmp, path)


def _read_state(out_dir: str) -> dict[str, Any]:
    try:
        with open(os.path.join(out_dir, STATE), encoding="utf-8") as fh:
            state = json.load(fh)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def retrain_due(
    state: Mapping[str, Any], *, now: datetime, min_interval_hours: float,
) -> bool:
    """False while the last retrain is younger than ``min_interval_hours``."""
    last = state.get("trained_at")
    if not isinstance(last, str) or min_interval_hours <= 0:
        return True
    try:
        then = datetime.fromisoformat(last)
    except ValueError:
        return True
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    return (now - then).total_seconds() >= min_interval_hours * 3600.0


def main(argv: Sequence[str] | None = None) -> int:
    """``ps-learn-prior``: retrain the cold-start prior from tuple files.

    Exit 0 when a usable prior was written (or the run was skipped), 3 when
    the new prior is not usable (written, not made ``latest``), 2 on bad input.
    """
    import argparse
    import sys

    ap = argparse.ArgumentParser(
        prog="ps-learn-prior",
        description="Periodic retrain of the routing learner's cold-start prior "
        "(a RouteLLM-style matrix-factorisation router over all logged tuples). "
        "Auto mode uses it only for (use case, sensitivity) groups its snapshot "
        "has too little data for.",
    )
    ap.add_argument("--tuples", required=True, action="append",
                    help="learning tuples JSONL (ps-teardown --learning-tuples); repeatable")
    ap.add_argument("--feedback", help="JSONL of {call_id, score} to join onto the tuples")
    ap.add_argument("--out-dir", required=True,
                    help="directory for <prior_version>.json, latest.json and state.json")
    ap.add_argument("--min-interval-hours", type=float, default=0.0,
                    help="skip when the last retrain is younger than this")
    ap.add_argument("--force", action="store_true",
                    help="retrain even when due-time or data say there is nothing new")
    ap.add_argument("--dim", type=int, default=PriorConfig.dim)
    ap.add_argument("--seed", type=int, default=PriorConfig.seed)
    ap.add_argument("--min-model-rows", type=int, default=PriorConfig.min_model_rows)
    ap.add_argument("--quality-tolerance", type=float, default=PriorConfig.quality_tolerance)
    args = ap.parse_args(argv)

    os.makedirs(args.out_dir, exist_ok=True)
    state = _read_state(args.out_dir)
    now = datetime.now(UTC)
    if not args.force and not retrain_due(state, now=now,
                                          min_interval_hours=args.min_interval_hours):
        print(f"ps-learn-prior: skipped, last retrain at {state.get('trained_at')}")
        return 0
    try:
        cfg = PriorConfig(dim=args.dim, seed=args.seed, min_model_rows=args.min_model_rows,
                          quality_tolerance=args.quality_tolerance)
        tuples: list[dict[str, Any]] = []
        for path in args.tuples:
            with open(path, encoding="utf-8") as fh:
                tuples.extend(load_tuples(fh))
        if args.feedback:
            with open(args.feedback, encoding="utf-8") as fh:
                tuples = join_feedback(tuples, load_tuples(fh))
    except (OSError, ValueError) as e:
        print(f"ps-learn-prior: {e}", file=sys.stderr)
        return 2
    prior = train_prior(tuples, cfg)
    version = prior["prior_version"]
    if not args.force and state.get("prior_version") == version:
        print(f"ps-learn-prior: skipped, {version} is unchanged (no new data)")
        return 0
    _write_json(os.path.join(args.out_dir, f"{version}.json"), prior)
    ev = prior["evaluation"]
    usable = ev["usable"]
    if usable:
        _write_json(os.path.join(args.out_dir, LATEST), prior)
    _write_json(os.path.join(args.out_dir, STATE), {
        "prior_version": version,
        "trained_at": now.isoformat(),
        "rows": prior["data"]["rows"],
        "fingerprint": prior["data"]["fingerprint"],
        "usable": usable,
        "latest": version if usable else state.get("latest"),
    })
    print(
        f"prior_version {version}: {len(prior['models'])} models, "
        f"{prior['data']['used_rows']} rows, held-out MAE {ev['mae']} "
        f"(per-model means {ev['baseline_mae']}), "
        + ("usable, now latest" if usable else "NOT usable: " + "; ".join(ev["reasons"]))
    )
    return 0 if usable else 3


__all__ = [
    "LATEST",
    "PRIOR_ALGORITHM",
    "PRIOR_MODE",
    "PRIOR_SCHEMA",
    "PRIOR_VERSION_PREFIX",
    "PriorConfig",
    "PriorError",
    "PriorPick",
    "load_prior",
    "main",
    "model_price",
    "predict_quality",
    "prior_digest",
    "prior_pick",
    "retrain_due",
    "train_prior",
    "verify_prior",
]
