"""FS / SS / FF / SF links with lags and leads: CPM, the CSV layout, P6 import, the recovery LP and the Monte Carlo."""
import numpy as np
import pytest

from revive.optimizer import _solve, network_after, optimise
from revive.schedule_analysis import quality
from revive.schedule_import import _xer_full
from revive.scheduling import Activity, cpm, forecast, load_schedule, parse_preds, write_schedule_csv
from revive.simulation import _finish


def net():
    """A 10 d; B 5 d starts 2 d after A starts (SS+2); C 4 d finishes 3 d after A finishes (FF+3); D 1 d after B and C."""
    return [Activity("A", "A", "A", 10), Activity("B", "B", "B", 5, ["A"], rel={"A": ("SS", 2.0)}),
            Activity("C", "C", "C", 4, ["A"], rel={"A": ("FF", 3.0)}), Activity("D", "D", "D", 1, ["B", "C"])]


def test_cpm_honours_every_link_type_forward_and_backward():
    r = cpm(net())
    assert r["es"] == {"A": 0, "B": 2, "C": 9, "D": 13} and r["finish"] == 14
    assert r["tf"]["B"] == 6 and r["critical"] == ["A", "C", "D"]      # A is critical through the FF link
    sf = [Activity("P", "P", "P", 10), Activity("Q", "Q", "Q", 3, ["P"], rel={"P": ("SF", 5.0)})]
    assert cpm(sf)["ef"]["Q"] == 5                                     # Q finishes 5 d after P starts
    lead = [Activity("P", "P", "P", 10), Activity("Q", "Q", "Q", 3, ["P"], rel={"P": ("FS", -4.0)})]
    assert cpm(lead)["es"]["Q"] == 6
    early = [Activity("P", "P", "P", 2), Activity("Q", "Q", "Q", 10, ["P"], rel={"P": ("FF", 0.0)})]
    assert cpm(early)["es"]["Q"] == 0                                  # never before the data date


def test_csv_layout_round_trips_links(tmp_path):
    ids, rel = parse_preds("A01; A02:SS+3; A04:ff-2.5; A05:SF")
    assert ids == ["A01", "A02", "A04", "A05"]
    assert rel == {"A02": ("SS", 3.0), "A04": ("FF", -2.5), "A05": ("SF", 0.0)}
    f = write_schedule_csv(net(), tmp_path / "s.csv")
    assert "A:SS+2" in f.read_text() and "A:FF+3" in f.read_text()
    back = load_schedule(f)
    assert cpm(back)["finish"] == 14 and back[1].link("A") == ("SS", 2.0)
    with pytest.raises(ValueError):
        load_schedule(_csv(tmp_path, "X:SS+1"))                        # unknown predecessor is still refused


def _csv(tmp_path, preds):
    f = tmp_path / "bad.csv"
    f.write_text(f"id,name,duration_days,predecessors\nA,A,5,\nB,B,5,{preds}\n")
    return f


def test_p6_links_keep_type_and_lag():
    rows = ["ERMHDR\t19.12", "%T\tTASK", "%F\ttask_id\ttask_code\ttask_name\ttask_type\ttarget_drtn_hr_cnt",
            "%R\t1\tA\tFrame\tTT_Task\t80", "%R\t2\tB\tMasonry\tTT_Task\t40", "%R\t3\tC\tFinishes\tTT_Task\t40",
            "%T\tTASKPRED", "%F\ttask_id\tpred_task_id\tpred_type\tlag_hr_cnt",
            "%R\t2\t1\tPR_SS\t16", "%R\t3\t2\tPR_FF\t-8", "%E"]
    acts, rep, _ = _xer_full("\n".join(rows) + "\n")
    by = {a.id: a for a in acts}
    assert by["B"].link("A") == ("SS", 2.0) and by["C"].link("B") == ("FF", -1.0)
    assert rep["link_types"] == {"FS": 0, "SS": 1, "FF": 1, "SF": 0} and rep["lags"] == 1 and rep["leads"] == 1
    assert rep["planned_days"] == 10                                   # B 2..7, C finishes 1 d before B: 2..6; A to 10


def test_quality_flags_leads_lags_and_link_mix():
    q = quality(net(), cpm(net()))
    checks = {c["key"]: c for c in q["checks"]}
    assert q["link_types"] == {"FS": 2, "SS": 1, "FF": 1, "SF": 0}
    assert checks["leads"]["value"] == 0 and checks["leads"]["ok"]
    assert checks["lags"]["value"] == 2 and not checks["lags"]["ok"]   # 2 of 4 links carry a lag
    assert checks["fs_share"]["pct"] == 50 and not checks["fs_share"]["ok"]


def test_started_predecessor_uses_up_its_start_lag():
    # SS+6 from A: at the checkpoint A is 50 % done (5 d), so B may start 1 d after the data date, not 6
    acts = [Activity("A", "A", "A", 10), Activity("B", "B", "B", 10, ["A"], rel={"A": ("SS", 6.0)})]
    fc = forecast(acts, 5 / 16, 1.0, 0.0)              # planned 16 d, t0 = 5, A half done, no overrun
    assert fc["done"]["A"] == pytest.approx(5)
    assert fc["forecast"]["es"]["B"] == pytest.approx(fc["t0"] + 1)


def test_lp_and_monte_carlo_use_the_same_network():
    acts = net()
    for a in acts:
        a.crash_cost_per_day = 1000.0
    fc = forecast(acts, 0.01, 1.0, 50.0)
    plan = optimise(acts, fc, ld_per_day=1e6, deadline=14)
    assert plan["status"] == "Optimal" and plan["recovered_finish_day"] < plan["forecast_finish_day"]
    # the LP's own finish T equals CPM on the crashed durations: both read the links the same way
    status, crash, prob, extra = _solve(acts, fc, 14, 1e6, integer=False)
    crashed = {i: fc["forecast_durations"][i] - crash[i] for i in fc["active"]}
    lp_finish = prob.variablesDict()["T"].value()
    after = network_after(acts, extra["overlaps"])          # fast-tracked links become leads
    assert lp_finish == pytest.approx(cpm(after, crashed, t0=fc["t0"], active=set(fc["active"]))["finish"], abs=1e-4)
    order = acts
    idx = {a.id: j for j, a in enumerate(order)}
    links = {a.id: [(p, *a.link(p)) for p in a.preds] for a in order}
    dur = np.tile(np.array([a.duration for a in order], dtype=float), (3, 1))
    assert np.allclose(_finish(order, set(idx), links, 0.0, dur, idx), cpm(acts)["finish"])
