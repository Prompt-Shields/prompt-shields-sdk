"""Routing learner cold-start prior (#34): the RouteLLM-style
matrix-factorisation retrain, its versioning and calibration, the periodic
``ps-learn-prior`` CLI, and auto mode using it for cold groups only. No
network."""

from __future__ import annotations

import copy
import json
import random

import pytest
from prompt_shields.learner import LearnerConfig, train
from prompt_shields.learner_auto import (
    AutoModeError,
    GuardConfig,
    LearningFrozen,
    prior_poisoning_signals,
)
from prompt_shields.learner_prior import (
    LATEST,
    PRIOR_VERSION_PREFIX,
    PriorConfig,
    PriorError,
    load_prior,
    main,
    model_price,
    predict_quality,
    prior_digest,
    prior_pick,
    retrain_due,
    train_prior,
    verify_prior,
)

from .test_learner_auto import (
    MISTRAL_SMALL,
    NORDIC,
    SCALEWAY,
    _learner,
    _msg,
    _recommend,
    _router,
    _snapshot,
)

LARGE = "mistral-eu:mistral-large-eu"
BERGET = "berget:berget-llama-70b"
COMPLEX_X = [1.0, 0.6, 0.05, 1.0, 0.0, 1.0, 1.0]
SIMPLE_X = [1.0, 0.3, 0.05, 0.0, 0.0, 0.0, 1.0]
COMPLEX_PROMPT = (
    "```python\ndef f(x):\n  return x\n```\nRefactor this code and explain step by "
    "step the architecture tradeoffs, analyze performance, and write tests."
)


def _tuples(n=300, seed=0, use_cases=("billing", "hr", "ops"), q_small=0.9,
            q_scaleway_complex=0.3):
    """Pooled tuples: scaleway is good on simple prompts only, mistral-small
    everywhere (``q_small``), mistral-large a little better everywhere."""
    rng = random.Random(seed)
    rows = []
    models = (
        ("scaleway", "scaleway-small", 0.9, q_scaleway_complex),
        ("mistral-eu", "mistral-small-eu", q_small, q_small),
        ("mistral-eu", "mistral-large-eu", 0.91, 0.91),
    )
    for uc in use_cases:
        for i in range(n):
            hard = rng.random() < 0.5
            p, m, q_simple, q_hard = models[i % 3]
            q = q_hard if hard else q_simple
            rows.append({
                "use_case": uc, "data_classification": "confidential",
                "provider": p, "model": m,
                "features": {"approx_input_tokens": rng.randint(50, 900), "has_code": hard,
                             "complexity": "complex" if hard else "simple",
                             "language": "en"},
                "feedback_score": min(max(rng.gauss(q, 0.03), 0.0), 1.0),
                "tokens_in": 300, "tokens_out": 100,
                "cost_usd": 0.0001 if "small" in m else 0.004,
                "latency_ms": 700,
            })
    return rows


@pytest.fixture(scope="module")
def prior():
    return train_prior(_tuples())


# --- the retrain -------------------------------------------------------------------


def test_prior_learns_context_dependent_quality_and_is_calibrated(prior):
    ev = prior["evaluation"]
    assert ev["usable"] and ev["reasons"] == []
    assert ev["holdout_rows"] > 30
    # The context matters: it beats the per-model means clearly.
    assert ev["mae"] < ev["baseline_mae"] / 2
    assert set(prior["models"]) == {SCALEWAY, MISTRAL_SMALL, LARGE}
    assert predict_quality(prior, SCALEWAY, COMPLEX_X) < 0.5
    assert predict_quality(prior, SCALEWAY, SIMPLE_X) > 0.8
    assert predict_quality(prior, MISTRAL_SMALL, COMPLEX_X) > 0.8
    assert predict_quality(prior, "openai:gpt-4o", SIMPLE_X) is None
    # No prompt text in the artifact; aggregates only.
    assert "refactor" not in json.dumps(prior).lower()


def test_prior_is_versioned_deterministic_and_order_independent(prior):
    rows = _tuples()
    random.Random(5).shuffle(rows)
    again = train_prior(rows)
    assert again["prior_version"] == prior["prior_version"]
    assert prior["prior_version"].startswith(PRIOR_VERSION_PREFIX)
    assert verify_prior(prior)
    tampered = copy.deepcopy(prior)
    tampered["models"][SCALEWAY]["bias"] = 1.0
    assert not verify_prior(tampered)
    other = train_prior(rows, PriorConfig(seed=3))
    assert other["prior_version"] != prior["prior_version"]
    assert prior_digest(prior) == prior_digest(again)


def test_prior_without_enough_data_is_not_usable():
    few = train_prior(_tuples(n=30))
    assert not few["evaluation"]["usable"]
    assert any("held-out" in r or "model(s)" in r for r in few["evaluation"]["reasons"])
    one_model = train_prior([t for t in _tuples() if t["model"] == "scaleway-small"])
    assert not one_model["evaluation"]["usable"]
    assert verify_prior(one_model)


def test_prior_skips_unscored_rows_and_rejects_bad_config():
    rows = _tuples(n=60)
    rows.append({"provider": "scaleway", "model": "scaleway-small", "features": {}})
    rows.append({"model": None})
    p = train_prior(rows)
    assert p["data"]["skipped"] == {"no_model": 1, "unscored": 1}
    for bad in ({"dim": 0}, {"holdout_pct": 90}, {"ridge": 0}, {"quality_tolerance": 2}):
        with pytest.raises(PriorError):
            PriorConfig(**bad)


def test_prior_pick_moves_to_the_cheapest_model_at_predicted_parity(prior):
    cands = [SCALEWAY, MISTRAL_SMALL, LARGE, BERGET]
    # Simple prompt: scaleway is the cheapest at parity.
    pick = prior_pick(prior, cands, LARGE, NORDIC, SIMPLE_X, quality_tolerance=0.05)
    assert pick.model == SCALEWAY and pick.prior_version == prior["prior_version"]
    # Complex prompt: scaleway is predicted far below; mistral-small is next.
    pick = prior_pick(prior, cands, LARGE, NORDIC, COMPLEX_X, quality_tolerance=0.05)
    assert pick.model == MISTRAL_SMALL
    # Never pricier than the policy's pick; a model it lacks is never chosen.
    pick = prior_pick(prior, [BERGET, LARGE], MISTRAL_SMALL, NORDIC, SIMPLE_X)
    assert pick.model == MISTRAL_SMALL
    # Nothing to compare against: the policy's pick is unknown to the prior.
    assert prior_pick(prior, cands, BERGET, NORDIC, SIMPLE_X) is None
    # A tight bar keeps the policy's pick.
    pick = prior_pick(prior, cands, LARGE, NORDIC, COMPLEX_X, quality_tolerance=0.0)
    assert pick.model == LARGE
    # Tier prices win over observed cost; observed cost without a policy.
    assert model_price(prior, NORDIC, SCALEWAY) == pytest.approx(0.75 * 0.0002 + 0.25 * 0.0005)
    assert model_price(prior, None, SCALEWAY) == pytest.approx(0.0001 / 400 * 1000)


# --- the periodic CLI ----------------------------------------------------------------


def _write_tuples(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_cli_writes_versioned_priors_and_skips_without_new_data(tmp_path, capsys):
    tuples = tmp_path / "t.jsonl"
    _write_tuples(tuples, _tuples())
    out = tmp_path / "priors"
    assert main(["--tuples", str(tuples), "--out-dir", str(out)]) == 0
    latest = load_prior(out / LATEST)
    assert (out / f"{latest['prior_version']}.json").exists()
    state = json.loads((out / "state.json").read_text())
    assert state["prior_version"] == latest["prior_version"] and state["usable"]
    # Same data: a no-op.
    assert main(["--tuples", str(tuples), "--out-dir", str(out)]) == 0
    assert "unchanged" in capsys.readouterr().out
    # Inside the interval: skipped without reading the data.
    assert main(["--tuples", str(tmp_path / "missing.jsonl"), "--out-dir", str(out),
                 "--min-interval-hours", "24"]) == 0
    assert "skipped" in capsys.readouterr().out
    # New data after the interval: a new version becomes latest.
    _write_tuples(tuples, _tuples(seed=1))
    assert main(["--tuples", str(tuples), "--out-dir", str(out)]) == 0
    assert load_prior(out / LATEST)["prior_version"] != latest["prior_version"]


def test_cli_does_not_promote_an_unusable_prior(tmp_path):
    good = tmp_path / "good.jsonl"
    _write_tuples(good, _tuples())
    out = tmp_path / "priors"
    assert main(["--tuples", str(good), "--out-dir", str(out)]) == 0
    first = load_prior(out / LATEST)["prior_version"]
    few = tmp_path / "few.jsonl"
    _write_tuples(few, _tuples(n=20))
    assert main(["--tuples", str(few), "--out-dir", str(out)]) == 3
    assert load_prior(out / LATEST)["prior_version"] == first
    assert json.loads((out / "state.json").read_text())["latest"] == first
    assert main(["--tuples", str(tmp_path / "nope.jsonl"), "--out-dir", str(out),
                 "--force"]) == 2


def test_load_prior_refuses_a_tampered_file(tmp_path, prior):
    bad = copy.deepcopy(prior)
    bad["evaluation"]["usable"] = True
    bad["models"][SCALEWAY]["n"] = 1
    path = tmp_path / "p.json"
    path.write_text(json.dumps(bad))
    with pytest.raises(PriorError):
        load_prior(path)


def test_retrain_due():
    from datetime import UTC, datetime, timedelta
    now = datetime(2026, 12, 9, tzinfo=UTC)
    assert retrain_due({}, now=now, min_interval_hours=24)
    recent = {"trained_at": (now - timedelta(hours=2)).isoformat()}
    assert not retrain_due(recent, now=now, min_interval_hours=24)
    assert retrain_due(recent, now=now, min_interval_hours=1)
    assert retrain_due({"trained_at": "garbage"}, now=now, min_interval_hours=24)


# --- auto mode: cold groups only --------------------------------------------------------


def test_learner_without_a_prior_is_unchanged():
    al = _learner()
    choice = al.choose("support", "confidential", [SCALEWAY, MISTRAL_SMALL, LARGE], LARGE,
                       NORDIC, context=COMPLEX_X)
    assert choice.mode == "policy" and choice.model == LARGE
    assert choice.prior_version is None and al.prior_version is None


def test_prior_decides_cold_groups_only(prior):
    loose = copy.deepcopy(prior)
    al = _learner(prior=loose)
    cands = [SCALEWAY, MISTRAL_SMALL, LARGE, BERGET]
    # No snapshot: every group is cold.
    c = al.choose("support", "confidential", cands, LARGE, NORDIC, context=COMPLEX_X)
    assert c.mode == "prior" and c.model == MISTRAL_SMALL
    assert c.prior_version == prior["prior_version"] and c.learner_version is None
    assert c.propensity == 1.0 and c.reference_quality is not None
    # A snapshot recommendation for the group wins over the prior.
    snap = _snapshot([_recommend(model=BERGET)])
    al.load_snapshot(snap)
    c = al.choose("support", "confidential", cands, LARGE, NORDIC, context=COMPLEX_X)
    assert c.mode == "exploit" and c.model == BERGET and c.prior_version is None
    # Another use case is still cold under that snapshot.
    c = al.choose("claim-summary", "confidential", cands, LARGE, NORDIC, context=COMPLEX_X)
    assert c.mode == "prior"
    # A group with data that recommends nothing keeps the policy's pick.
    snap2 = _snapshot(groups=[{"use_case": "claim-summary", "sensitivity": "confidential",
                               "status": "keep_current", "arms": {}}])
    al.load_snapshot(snap2)
    c = al.choose("claim-summary", "confidential", cands, LARGE, NORDIC, context=COMPLEX_X)
    assert c.mode == "policy" and c.model == LARGE
    # An insufficient_data group is cold.
    snap3 = _snapshot(groups=[{"use_case": "claim-summary", "sensitivity": "confidential",
                               "status": "insufficient_data", "arms": {}}])
    al.load_snapshot(snap3)
    c = al.choose("claim-summary", "confidential", cands, LARGE, NORDIC, context=COMPLEX_X)
    assert c.mode == "prior"


def test_prior_exploration_and_restricted_rules_still_apply(prior):
    al = _learner(prior=prior, explore_rate=0.2, seed=2)
    cands = [SCALEWAY, MISTRAL_SMALL, LARGE, BERGET]
    modes = [al.choose("support", "confidential", cands, LARGE, NORDIC,
                       context=COMPLEX_X).mode for _ in range(200)]
    assert set(modes) == {"prior", "explore"}
    c = al.choose("support", "restricted", [LARGE, BERGET], LARGE, NORDIC, context=COMPLEX_X)
    assert c.explore_rate == 0.0


def test_router_routes_cold_use_cases_by_the_prior(prior):
    router, events = _router(learner=_learner(prior=prior))
    resp = router.chat.completions.create(
        messages=[{"role": "user", "content": COMPLEX_PROMPT}], use_case="support",
        data_classification="confidential")
    r = resp.ps.route
    assert r.learner.policy_model == LARGE
    assert r.learner.mode == "prior" and r.reason == "heuristic:complex+learner-prior"
    assert f"{r.provider}:{r.model}" == MISTRAL_SMALL
    assert events[-1]["route_learner_mode"] == "prior"
    assert events[-1]["route_learner_prior"] == prior["prior_version"]
    assert "route_learner_version" not in events[-1]
    # A simple prompt's policy pick is already the cheapest: kept (the
    # prior still decided it, so the event names it).
    resp = router.chat.completions.create(messages=_msg(), use_case="support",
                                          data_classification="confidential")
    assert resp.ps.route.learner.mode == "policy"
    assert events[-1]["route_learner_prior"] == prior["prior_version"]
    # A use case the learner is not enabled for: no learner fields at all.
    router.chat.completions.create(messages=_msg(), use_case="billing",
                                   data_classification="confidential")
    assert "route_learner_prior" not in events[-1]


def test_unusable_tampered_or_frozen_priors_are_refused(prior):
    al = _learner()
    with pytest.raises(AutoModeError, match="not usable"):
        al.load_prior(train_prior(_tuples(n=20)))
    bad = copy.deepcopy(prior)
    bad["models"][SCALEWAY]["bias"] = 1.0
    with pytest.raises(AutoModeError, match="version check"):
        al.load_prior(bad)
    assert al.prior_version is None
    al.freeze("manual")
    with pytest.raises(LearningFrozen):
        al.load_prior(prior)
    with pytest.raises(LearningFrozen):
        al.retrain_prior(_tuples())
    assert [e["event"] for e in al.events].count("prior_refused") == 3


def test_prior_poisoning_freezes_learning(prior):
    jump = train_prior(_tuples(seed=1, q_small=0.4))
    assert any(s.startswith(f"prior_quality_jump:{MISTRAL_SMALL}")
               for s in prior_poisoning_signals(prior, jump))
    small = train_prior(_tuples(n=150, seed=2))
    spike = train_prior(_tuples(n=150 * 6, seed=3))
    assert any(s.startswith("prior_volume_spike:")
               for s in prior_poisoning_signals(small, spike))
    calm = train_prior(_tuples(seed=4))
    assert prior_poisoning_signals(prior, calm) == []
    al = _learner(prior=prior)
    al.load_prior(calm)
    with pytest.raises(LearningFrozen, match="poisoning"):
        al.load_prior(jump)
    assert al.frozen and al.prior_version == calm["prior_version"]


def test_refresh_and_retrain_prior(tmp_path, prior):
    al = _learner()
    path = tmp_path / LATEST
    path.write_text(json.dumps(prior))
    assert al.refresh_prior(str(path)) is True
    assert al.refresh_prior(str(path)) is False
    loaded = al.retrain_prior(_tuples(seed=6))
    assert al.prior_version == loaded["prior_version"] != prior["prior_version"]


GUARD = GuardConfig(window=20, min_samples=5, promote_after=10)


def test_prior_is_switched_off_for_a_group_on_implicit_failures(prior):
    al = _learner(prior=prior, guard=GUARD)
    cands = [SCALEWAY, MISTRAL_SMALL, LARGE]
    for i in range(5):
        c = al.choose("support", "confidential", cands, LARGE, NORDIC, context=COMPLEX_X)
        assert c.mode == "prior"
        al.observe(f"c{i}", c, ["refusal"])
    assert ("support", "confidential") in al.prior_off
    ev = [e for e in al.events if e["event"] == "prior_rollback"]
    assert ev and ev[0]["reason"] == "implicit_failure"
    c = al.choose("support", "confidential", cands, LARGE, NORDIC, context=COMPLEX_X)
    assert c.mode == "policy" and c.model == LARGE
    # Other groups keep the prior; a new prior version turns it back on.
    c = al.choose("claim-summary", "confidential", cands, LARGE, NORDIC, context=COMPLEX_X)
    assert c.mode == "prior"
    al.load_prior(train_prior(_tuples(seed=7)))
    assert al.prior_off == {}


def test_prior_is_switched_off_on_parity_against_its_own_prediction(prior):
    al = _learner(prior=prior, guard=GUARD)
    cands = [SCALEWAY, MISTRAL_SMALL, LARGE]
    for i in range(5):
        c = al.choose("support", "confidential", cands, LARGE, NORDIC, context=COMPLEX_X)
        al.observe(f"p{i}", c, [])
        assert al.record_outcome(f"p{i}", quality=0.5)
    ev = [e for e in al.events if e["event"] == "prior_rollback"]
    assert ev and ev[0]["reason"] == "parity"


def test_prior_calls_that_meet_parity_keep_the_prior(prior):
    al = _learner(prior=prior, guard=GUARD)
    cands = [SCALEWAY, MISTRAL_SMALL, LARGE]
    for i in range(10):
        c = al.choose("support", "confidential", cands, LARGE, NORDIC, context=COMPLEX_X)
        al.observe(f"k{i}", c, [])
        al.record_outcome(f"k{i}", quality=0.92)
    assert al.prior_off == {}


def test_a_cold_group_unlike_the_pooled_traffic_does_not_freeze(prior):
    al = _learner(prior=prior, guard=GUARD)
    far = [1.0, 0.0, 1.0, 0.0, 1.0, 0.0, 0.0]
    for _ in range(10):
        al.choose("support", "confidential", [SCALEWAY, LARGE], LARGE, NORDIC, context=far)
    assert not al.frozen


def test_prior_and_bandit_share_the_tuple_format():
    rows = _tuples()
    snap = train(rows, NORDIC, LearnerConfig(min_arm_samples=10))
    pr = train_prior(rows)
    assert snap["data"]["rows"] == pr["data"]["rows"]
    assert snap["context_features"] == pr["context_features"]
