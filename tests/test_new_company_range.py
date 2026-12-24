"""The earned value benchmark and the 80% range for a contractor the model has never seen."""
import json

import numpy as np
import pandas as pd
import pytest

from revive.config import load_config, models_dir
from revive.earned_value import EarnedValueModel, formula_overrun
from revive.inference import get_predictor
from revive.presets import PRESETS
from revive.ranges import company_weights, nested_holds, weighted_range


@pytest.fixture(scope="module")
def card():
    return json.loads((models_dir() / "model_card.json").read_text())


def _project(gate="G25"):
    p = next(p for p in PRESETS if p["gate"] == gate)
    return dict(p["inputs"]), p["gate"]


def test_formula_is_planned_duration_over_spi():
    assert formula_overrun(0.8) == pytest.approx(25.0)
    assert formula_overrun(1.0) == pytest.approx(0.0)
    assert all(formula_overrun(v) is None for v in (None, "", 0, -1, float("nan"), "n/a"))
    m = EarnedValueModel().fit(pd.DataFrame({"spi_25": [0.5, 0.8, 1.0, np.nan]}))
    np.testing.assert_allclose(m.predict(pd.DataFrame({"spi_25": [0.8, np.nan]})), [25.0, 25.0])   # blank = median


def test_every_company_counts_equally_in_the_range():
    groups = np.array(["A"] * 90 + ["B"] * 10)
    w = company_weights(groups)
    assert w[groups == "A"].sum() == pytest.approx(0.5) and w.sum() == pytest.approx(1.0)
    r = np.where(groups == "A", 0.0, 20.0)
    assert np.quantile(r, 0.9) < 20                      # pooled: the small company disappears
    assert weighted_range(r, groups) == (0.0, 20.0)      # equal weight: it does not


def test_nested_coverage_never_uses_the_held_out_company():
    groups = np.repeat(["A", "B", "C"], 5)
    y = np.where(groups == "C", 50.0, 0.0) + np.tile(np.arange(5.0), 3)
    seen = []

    def loco_predict(rows):
        seen.append(set(groups[rows]))
        return np.zeros(len(rows))

    ok = nested_holds(loco_predict, y, groups, np.zeros(len(y)))
    assert seen == [{"B", "C"}, {"A", "C"}, {"A", "B"}]
    assert not ok[groups == "C"].any()                   # C's own errors cannot widen the range it is judged by


def test_card_reports_the_formula_and_the_range_coverage(card):
    names = {row["model"] for row in card["model_comparison"]}
    assert "Earned value formula (planned duration / SPI)" in names
    for g in card["gates"].values():
        ev = g["earned_value_formula"]
        assert ev["n_projects"] == g["n_projects"] and 0 <= ev["forecast_too_low"] <= ev["n_projects"]
        for block in (g["leave_company_out"], g["no_progress_report"]["leave_company_out"]):
            for kind in ("time_range", "cost_range"):
                cov = block[kind]["coverage"]
                assert 0 <= cov["random_fold_range"] <= 1 and 0 <= cov["new_company_range"] <= 1
                assert set(cov["new_company_range_by_company"]) == set(card["dataset"]["companies"])


def test_card_formula_score_matches_a_direct_calculation(card):
    from revive.modeling import targets, training_frame
    df = training_frame()
    df = df[~df["risk_only"].fillna(False).astype(bool)]
    y = targets(df)["time"]
    for gate, col in (("G25", "spi_25"), ("G50", "spi_50")):
        ok = df[col].notna()
        direct = ((1 / df[col] - 1) * 100 - y)[ok]
        ev = card["gates"][gate]["earned_value_formula"]
        assert ev["score"]["mae"] == pytest.approx(direct.abs().mean(), abs=0.5)      # one blank SPI is filled


def test_a_new_project_gets_the_unseen_company_range():
    inputs, gate = _project()
    r = get_predictor().predict(inputs, gate)
    new = get_predictor().gates[gate]["meta"]["new_company"]
    assert r["interval_basis"] == "new_company" and "left out" in r["interval_note"]
    lo, hi = r["time_interval_pct"]
    assert hi - lo == pytest.approx(np.diff(new["time_interval_residuals"])[0], abs=0.15)
    klo, khi = r["time_interval_known_company_pct"]
    assert hi - lo > khi - klo                           # a new contractor is harder to forecast
    assert r["earned_value"]["overrun_pct"] == pytest.approx(formula_overrun(inputs["spi_25"]), abs=0.06)


def test_a_dataset_project_keeps_the_known_company_range():
    P = get_predictor()
    pid = P.oof.loc[P.oof["G25_time"].notna(), "project_id"].iloc[0]
    r = P.predict(P.inputs_for(pid), "G25", source_project_id=pid)
    assert r["interval_basis"] == "known_company" and "interval_note" not in r
    assert r["time_interval_pct"] == r["time_interval_known_company_pct"]


def test_without_an_spi_there_is_no_formula_and_the_fallback_range_applies():
    inputs, _ = _project()
    for k in ("spi_25", "spi_50", "cpi_25", "cpi_50"):
        inputs[k] = None
    P = get_predictor()
    r = P.predict(inputs, "G25")
    assert r["mode"] == "no_progress_report" and r["earned_value"] is None
    want = P.gates["G25"]["fallback"]["new_company"]["time_interval_residuals"]
    assert np.diff(r["time_interval_pct"])[0] == pytest.approx(np.diff(want)[0], abs=0.15)


def test_monte_carlo_draws_the_unseen_company_errors(monkeypatch):
    from revive import simulation
    from revive.recovery import run_recovery
    calls, real = [], simulation.simulate

    def spy(*a, **k):
        calls.append((a[5], k["weights"]))
        return real(*a, **k)
    monkeypatch.setattr(simulation, "simulate", spy)
    assert run_recovery("G25", 0.91, 40.0, 0.7, with_curve=False)["simulation"]["samples"] == load_config()["simulation"]["samples"]
    run_recovery("G25", None, 40.0, 0.7, with_curve=False)
    g = get_predictor().gates["G25"]
    for (residuals, weights), src in zip(calls, (g["meta"], g["fallback"])):
        assert residuals == src["new_company"]["time_residuals"] and len(weights) == len(residuals)
