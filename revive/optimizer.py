"""
Recovery optimiser — time-cost trade-off with crashing and fast-tracking (PuLP/CBC).

Sets and data (remaining activities only, from the ML-driven forecast)
  i in A            remaining activities, (i, j) in P  links of type FS, SS, FF or SF with lag g_ij
  F within P        finish-to-start links with no lag that may be fast-tracked (overlapped)
  d_i               forecast remaining duration of i (days)
  c_i               crash cost per day recovered on i (PKR/day)
  u_i               maximum crashable days on i  (= crash fraction x d_i)
  f_ij, v_ij        fast-tracking: overlap cost per day and maximum overlap (= share x d_i)
  t0                checkpoint (today) in project days
  D                 contract completion (deadline) in project days
  LD                liquidated damages per day late (PKR/day)
  OH                time-related site overheads per day the project runs (PKR/day)
  B                 optional recovery budget cap (PKR);  K_t optional cap on crash days in trade t

Decision variables
  S_i >= t0         start of activity i
  0 <= y_i <= u_i   days crashed on activity i (whole days unless optimizer.whole_days is off)
  0 <= o_ij <= v_ij days successor j starts before predecessor i finishes (fast-tracking)
  T                 project finish;  L >= 0  days late beyond D

Model
  minimise   Z = sum_i c_i y_i + sum_ij f_ij o_ij + LD * L + OH * T
  subject to S_j >= S_i + d_i - y_i + g_ij - o_ij               FS   (o_ij = 0 outside F; by link type,
             S_j >= S_i + g_ij                                SS    with crashed durations d - y)
             S_j + d_j - y_j >= S_i + d_i - y_i + g_ij        FF
             S_j + d_j - y_j >= S_i + g_ij                    SF
             T   >= S_i + d_i - y_i      for every i              (finish)
             L   >= T - D                                           (lateness)
             sum_i c_i y_i + sum f_ij o_ij <= B                     (budget, optional)
             sum_{i in trade t} y_i <= K_t                          (crew limit per trade, optional)

The optimum buys a day of acceleration only when it is cheaper than what that day costs late: liquidated
damages past the deadline plus the site overheads of every day the project runs. Fast-tracking is the
planner's first move (overlap work that was planned in series); it costs rework and coordination risk,
priced as a share of the successor's crash cost (config optimizer.fast_track, VERIFY). Links with a lag
(curing, approvals) and links out of the trades listed in fast_track.exclude_predecessor_trades (by
default the structural frame, whose next lift needs the last one) are never overlapped.
Solver: CBC via PuLP (open source). Whole-day crashing is a small integer programme; if it does not solve
within optimizer.time_limit_s the continuous plan is used and the result says so.
"""
from __future__ import annotations

from dataclasses import replace

import pulp

from .config import load_config
from .scheduling import Activity, cpm, effective_lag, start_bound


def settings() -> dict:
    cfg = load_config()
    d = {"default_crash_fraction": 0.3, "default_ld_per_day_pkr": 250000, "curve_points": 12, "whole_days": True,
         "time_limit_s": 20, "trade_crash_cap_days": {},
         "fast_track": {"enabled": True, "max_overlap_share": 0.25, "cost_ratio": 0.5,
                        "exclude_predecessor_trades": ["Structure"]}}
    o = {**d, **(cfg.get("optimizer") or {})}
    o["fast_track"] = {**d["fast_track"], **(o.get("fast_track") or {})}
    o["overhead_per_day"] = float((cfg.get("sustainability") or {}).get("site_overhead_pkr_per_day", 0))
    o["fallback_crash_cost"] = float((cfg.get("schedule") or {}).get("default_crash_cost_per_day_pkr", 0))
    return o


def _var(prob, name, low=None, up=None, integer=False):
    """A variable on both PuLP 2.x (LpVariable) and PuLP 3+/4 (add_variable)."""
    cat = "Integer" if integer else "Continuous"
    if hasattr(prob, "add_variable"):
        try:
            return prob.add_variable(name, low, up, cat=cat)
        except TypeError:
            return prob.add_variable(name, low, up)
    return pulp.LpVariable(name, lowBound=low, upBound=up, cat=cat)


def _solver(time_limit=None):
    """Silent CBC on PuLP 2.x; default bundled solver on newer PuLP releases."""
    if hasattr(pulp, "PULP_CBC_CMD"):
        return pulp.PULP_CBC_CMD(msg=False, timeLimit=time_limit)
    try:
        return pulp.getSolver("PULP_CBC_CMD", msg=False, timeLimit=time_limit)
    except Exception:
        return None


def fast_track_links(acts, fc: dict, cfg: dict | None = None) -> dict[tuple[str, str], dict]:
    """{(pred, succ): {"max": days, "cost": PKR per day}} for the links that may be overlapped."""
    cfg = cfg or settings()
    ft = cfg["fast_track"]
    if not ft.get("enabled"):
        return {}
    active = set(fc["active"])
    by_id = {a.id: a for a in acts if a.id in active}
    d = fc["forecast_durations"]
    done = fc.get("done") or {}
    excluded = {str(t).lower() for t in ft.get("exclude_predecessor_trades") or []}
    out = {}
    for j, a in by_id.items():
        for i in a.preds:
            if i not in by_id or by_id[i].trade.lower() in excluded:
                continue
            kind, lag = a.link(i)
            if kind != "FS" or effective_lag(kind, lag, done.get(i, 0.0)) != 0 or d[i] <= 0 or d[j] <= 0:
                continue
            per_day = (a.crash_cost_per_day or cfg["fallback_crash_cost"]) * float(ft["cost_ratio"])
            out[(i, j)] = {"max": float(ft["max_overlap_share"]) * d[i], "cost": per_day}
    return out


def _solve(acts, fc, deadline, ld_per_day, budget=None, hard_finish=None, overhead=0.0, integer=None, cfg=None):
    cfg = cfg or settings()
    integer = cfg["whole_days"] if integer is None else integer
    active = set(fc["active"])
    by_id = {a.id: a for a in acts if a.id in active}
    d = fc["forecast_durations"]
    t0 = fc["t0"]
    ft = fast_track_links(acts, fc, cfg)
    prob = pulp.LpProblem("revive_recovery", pulp.LpMinimize)
    S = {i: _var(prob, f"S_{i}", t0) for i in by_id}
    cap = lambda v: int(v) if integer else v
    y = {i: _var(prob, f"y_{i}", 0, cap(by_id[i].crash_fraction * d[i]), integer) for i in by_id}
    o = {k: _var(prob, f"o_{k[0]}_{k[1]}", 0, cap(v["max"]), integer) for k, v in ft.items()}
    T = _var(prob, "T", t0)
    L = _var(prob, "L", 0)
    spend = (pulp.lpSum(by_id[i].crash_cost_per_day * y[i] for i in by_id)
             + pulp.lpSum(ft[k]["cost"] * o[k] for k in o))
    prob += spend + ld_per_day * L + float(overhead) * T + 1e-3 * T
    done = fc.get("done") or {}
    for j, a in by_id.items():
        for i in a.preds:
            if i in by_id:
                kind, lag = a.link(i)
                lag = effective_lag(kind, lag, done.get(i, 0.0))
                # successor start (or finish) after predecessor finish (or start), plus the lag; crashed durations
                es_p, ef_p, d_s = S[i], S[i] + d[i] - y[i], d[j] - y[j]
                bound = start_bound(kind, lag, es_p, ef_p, d_s)
                prob += S[j] >= (bound - o[(i, j)] if (i, j) in o else bound), f"prec_{i}_{j}"
    for i in by_id:
        prob += T >= S[i] + d[i] - y[i], f"fin_{i}"
    prob += L >= T - deadline, "late"
    if budget is not None and budget > 0:
        prob += spend <= budget, "budget"
    if hard_finish is not None:
        prob += T <= hard_finish, "target"
    for trade, k in (cfg.get("trade_crash_cap_days") or {}).items():
        members = [i for i in by_id if by_id[i].trade.lower() == str(trade).lower()]
        if members and k is not None:
            prob += pulp.lpSum(y[i] for i in members) <= float(k), f"cap_{len(prob.constraints)}"
    status = pulp.LpStatus[prob.solve(_solver(cfg["time_limit_s"] if integer else None))]
    if integer and status != "Optimal":            # not solved in time: the continuous plan instead
        return _solve(acts, fc, deadline, ld_per_day, budget, hard_finish, overhead, False, cfg)
    val = lambda v: max(0.0, v.value() or 0.0)
    return (status, {i: val(y[i]) for i in by_id}, prob,
            {"overlaps": {k: val(o[k]) for k in o}, "fast_track": ft, "whole_days": integer})


def network_after(acts: list[Activity], overlaps: dict) -> list[Activity]:
    """The programme with the chosen fast-tracking: an overlapped FS link becomes a lead of the overlap."""
    out = []
    for a in acts:
        rel = dict(a.rel)
        for (i, j), days in overlaps.items():
            if j == a.id and days > 1e-6:
                kind, lag = a.link(i)
                rel[i] = (kind, lag - days)
        out.append(replace(a, rel=rel) if rel != a.rel else a)
    return out


def optimise(acts: list[Activity], fc: dict, ld_per_day: float | None = None, budget: float | None = None,
             deadline: float | None = None, overhead_per_day: float | None = None,
             fast_track: bool | None = None) -> dict:
    cfg = settings()
    if fast_track is not None:
        cfg["fast_track"] = {**cfg["fast_track"], "enabled": bool(fast_track)}
    ld = cfg["default_ld_per_day_pkr"] if ld_per_day is None else float(ld_per_day)
    oh = cfg["overhead_per_day"] if overhead_per_day is None else float(overhead_per_day)
    deadline = fc["planned_finish"] if deadline is None else float(deadline)
    status, crash, _, extra = _solve(acts, fc, deadline, ld, budget, overhead=oh, cfg=cfg)
    if status != "Optimal":
        return {"status": status, "message": "No feasible recovery plan under these limits. "
                                              "Raise the budget or allow a later target date."}
    active = set(fc["active"])
    d = fc["forecast_durations"]
    overlaps = {k: v for k, v in extra["overlaps"].items() if v > 0.05}
    after = network_after(acts, overlaps)
    new_dur = {i: d[i] - crash[i] for i in active}
    rec = cpm(after, new_dur, t0=fc["t0"], active=active, done=fc.get("done"))
    by_id = {a.id: a for a in acts}
    crash_cost = sum(by_id[i].crash_cost_per_day * crash[i] for i in active)
    ft_cost = sum(extra["fast_track"][k]["cost"] * v for k, v in overlaps.items())
    late_before = max(0.0, fc["forecast_finish"] - deadline)
    late_after = max(0.0, rec["finish"] - deadline)
    saved_days = fc["forecast_finish"] - rec["finish"]
    plan = sorted(
        [{"id": i, "name": by_id[i].name, "trade": by_id[i].trade, "method": by_id[i].crash_method,
          "forecast_days": round(d[i], 1), "crashed_days": round(crash[i], 1),
          "cost_pkr": round(by_id[i].crash_cost_per_day * crash[i]),
          "cost_per_day_pkr": by_id[i].crash_cost_per_day,
          "on_critical_path": i in rec["critical"]}
         for i in active if crash[i] > 0.05],
        key=lambda r: -r["crashed_days"])
    fast = sorted([{"from": i, "to": j, "from_name": by_id[i].name, "to_name": by_id[j].name,
                    "overlap_days": round(v, 1), "cost_pkr": round(extra["fast_track"][(i, j)]["cost"] * v)}
                   for (i, j), v in overlaps.items()], key=lambda r: -r["overlap_days"])
    by_trade: dict[str, float] = {}
    for r in plan:
        by_trade[r["trade"] or "Other"] = by_trade.get(r["trade"] or "Other", 0.0) + r["crashed_days"]
    return {
        "status": "Optimal",
        "deadline_day": round(deadline, 1), "ld_per_day_pkr": ld, "overhead_per_day_pkr": oh, "budget_pkr": budget,
        "forecast_finish_day": round(fc["forecast_finish"], 1), "recovered_finish_day": round(rec["finish"], 1),
        "days_recovered": round(saved_days, 1),
        "days_late_before": round(late_before, 1), "days_late_after": round(late_after, 1),
        "crash_cost_pkr": round(crash_cost), "fast_track_cost_pkr": round(ft_cost),
        "recovery_cost_pkr": round(crash_cost + ft_cost),
        "ld_before_pkr": round(late_before * ld), "ld_after_pkr": round(late_after * ld),
        "overheads_saved_pkr": round(saved_days * oh),
        "net_saving_pkr": round((late_before - late_after) * ld + saved_days * oh - crash_cost - ft_cost),
        "plan": plan, "fast_tracking": fast, "crash_days_by_trade": {k: round(v, 1) for k, v in by_trade.items()},
        "whole_days": extra["whole_days"],
        "recovered": rec, "crash_days": {i: round(v, 2) for i, v in crash.items()}, "overlaps": overlaps,
        "network_after": after, "formulation": FORMULATION,
    }


def time_cost_curve(acts: list[Activity], fc: dict, ld_per_day: float, deadline: float,
                    points: int | None = None, overhead_per_day: float | None = None) -> list[dict]:
    """Minimum recovery cost (crashing and fast-tracking) for a range of target finish dates."""
    cfg = settings()
    points = points or cfg["curve_points"]
    oh = cfg["overhead_per_day"] if overhead_per_day is None else float(overhead_per_day)
    active = set(fc["active"])
    by_id = {a.id: a for a in acts}
    d = fc["forecast_durations"]
    fastest = cpm(acts, {i: d[i] * (1 - by_id[i].crash_fraction) for i in active}, t0=fc["t0"], active=active, done=fc.get("done"))["finish"]
    slowest = fc["forecast_finish"]
    out = []
    for k in range(points):
        target = slowest - (slowest - fastest) * k / max(points - 1, 1)
        status, crash, _, extra = _solve(acts, fc, deadline, 0.0, None, hard_finish=target + 1e-6, integer=False, cfg=cfg)
        if status != "Optimal":
            continue
        cost = (sum(by_id[i].crash_cost_per_day * crash[i] for i in active)
                + sum(extra["fast_track"][k2]["cost"] * v for k2, v in extra["overlaps"].items()))
        ld = max(0.0, target - deadline) * ld_per_day
        out.append({"finish_day": round(target, 1), "crash_cost_pkr": round(cost), "ld_pkr": round(ld),
                    "overheads_pkr": round((target - fc["t0"]) * oh), "total_pkr": round(cost + ld)})
    return out


FORMULATION = {
    "objective": "min Z = sum(c_i * y_i) + sum(f_ij * o_ij) + LD * L + OH * T",
    "constraints": [
        "S_j >= S_i + d_i - y_i + g_ij - o_ij  for each finish-to-start link (i, j); o_ij only on fast-trackable links",
        "SS, FF and SF links by their own rule, on crashed durations",
        "T >= S_i + d_i - y_i  for each activity i",
        "L >= T - D,  L >= 0",
        "0 <= y_i <= u_i (whole days),  0 <= o_ij <= v_ij,  S_i >= t0",
        "sum(c_i * y_i) + sum(f_ij * o_ij) <= B  (when a budget cap is set)",
        "sum(y_i over trade t) <= K_t  (when a crew limit per trade is set)",
    ],
    "solver": "CBC (COIN-OR) through PuLP",
}
