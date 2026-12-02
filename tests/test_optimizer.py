"""Textbook crashing case with a known optimum.

A (4 d, crash 2 d @ 100/d) -> B (3 d, crash 1 d @ 300/d);  C (6 d, crash 2 d @ 150/d) in parallel.
Normal length 7 d. Target 5 d, damages 1000/d.
Cheapest way to 5 d: A -2 d (200) and C -1 d (150) = 350.
"""
from revive.optimizer import optimise
from revive.scheduling import Activity, cpm, forecast, load_schedule


def _net():
    acts = [Activity("A", "A", "A", 4, [], 2, 100), Activity("B", "B", "B", 3, ["A"], 1, 300),
            Activity("C", "C", "C", 6, [], 2, 150)]
    fc = {"active": ["A", "B", "C"], "forecast_durations": {"A": 4, "B": 3, "C": 6}, "t0": 0.0,
          "planned_finish": 7.0, "forecast_finish": 7.0}
    return acts, fc


def test_cpm_finds_critical_path():
    acts, _ = _net()
    r = cpm(acts)
    assert r["finish"] == 7 and set(r["critical"]) == {"A", "B"}


def test_lp_reaches_known_optimum():
    acts, fc = _net()
    o = optimise(acts, fc, ld_per_day=1000, deadline=5, overhead_per_day=0, fast_track=False)
    assert o["status"] == "Optimal"
    assert abs(o["recovered_finish_day"] - 5) < 1e-6
    assert abs(o["crash_cost_pkr"] - 350) < 1
    assert o["crash_days"]["B"] < 1e-6          # B is the expensive option and is left alone


def test_lp_accepts_delay_when_damages_are_cheaper():
    acts, fc = _net()
    o = optimise(acts, fc, ld_per_day=50, deadline=5, overhead_per_day=0, fast_track=False)
    assert o["crash_cost_pkr"] == 0 and o["days_late_after"] == 2


def test_budget_cap_is_respected():
    acts, fc = _net()
    o = optimise(acts, fc, ld_per_day=1000, deadline=5, budget=200, overhead_per_day=0, fast_track=False)
    assert o["crash_cost_pkr"] <= 200 + 1


def test_forecast_matches_ml_finish():
    acts = load_schedule()
    fc = forecast(acts, 0.25, 0.9, 40.0)
    assert abs(fc["forecast_finish"] - fc["planned_finish"] * 1.4) < 1.0


# ---- site overheads, fast-tracking, whole days and crew limits
def test_overheads_make_early_finish_worth_buying():
    acts, fc = _net()
    # no damages and a deadline already met: only the overheads of each day the project runs can pay for crashing
    o = optimise(acts, fc, ld_per_day=0, deadline=10, overhead_per_day=1000, fast_track=False)
    # every day is worth 1000; the days cost 100 (A), 250 (A + C), 450 (B + C): buy all three, finish at day 4
    assert o["recovered_finish_day"] == 4 and o["crash_cost_pkr"] == 800
    assert o["overheads_saved_pkr"] == 3000 and o["net_saving_pkr"] == 3000 - 800
    none = optimise(acts, fc, ld_per_day=0, deadline=10, overhead_per_day=0, fast_track=False)
    assert none["crash_cost_pkr"] == 0


def test_fast_tracking_overlaps_a_link_when_it_is_cheaper():
    acts, fc = _net()
    acts[0].crash_cost_per_day = 400            # crashing A is now dear; overlapping A -> B costs 0.5 x 300 = 150 a day
    o = optimise(acts, fc, ld_per_day=1000, deadline=5, overhead_per_day=0)
    ft = o["fast_tracking"]
    assert o["recovered_finish_day"] == 5 and ft == [{"from": "A", "to": "B", "from_name": "A", "to_name": "B",
                                                      "overlap_days": 1.0, "cost_pkr": 150}]   # a quarter of A
    # the second day on A -> B is crashing B (300), plus C -1 d (150)
    assert o["crash_cost_pkr"] == 450 and o["recovery_cost_pkr"] == 600
    no_ft = optimise(acts, fc, ld_per_day=1000, deadline=5, overhead_per_day=0, fast_track=False)
    assert no_ft["recovery_cost_pkr"] > o["recovery_cost_pkr"]


def test_structure_and_lagged_links_are_never_overlapped():
    acts, fc = _net()
    acts[0].trade = "Structure"                                          # A -> B is a structural lift
    o = optimise(acts, fc, ld_per_day=1000, deadline=5, overhead_per_day=0)
    assert o["fast_tracking"] == []
    acts, fc = _net()
    acts[1].rel = {"A": ("FS", 1.0)}                                    # curing lag: not overlapped either
    fc["forecast_finish"] = 8.0
    assert optimise(acts, fc, ld_per_day=1000, deadline=6, overhead_per_day=0)["fast_tracking"] == []


def test_whole_days_and_a_crew_limit_per_trade(monkeypatch):
    from revive import optimizer
    acts, fc = _net()
    o = optimise(acts, fc, ld_per_day=1000, deadline=5, overhead_per_day=0, fast_track=False)
    assert o["whole_days"] and all(float(r["crashed_days"]).is_integer() for r in o["plan"])
    for a in acts:
        a.trade = "Masonry"
    real = optimizer.settings
    monkeypatch.setattr(optimizer, "settings", lambda: {**real(), "trade_crash_cap_days": {"Masonry": 1}})
    capped = optimise(acts, fc, ld_per_day=1000, deadline=5, overhead_per_day=0, fast_track=False)
    assert sum(capped["crash_days"].values()) <= 1 + 1e-9 and capped["days_late_after"] > 0
    assert capped["crash_days_by_trade"] == {"Masonry": 1.0}
