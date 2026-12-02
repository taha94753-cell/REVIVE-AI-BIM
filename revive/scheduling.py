"""
Schedule engine: CPM, progress status at a checkpoint, and the ML-driven forecast.

Forecast logic (how the AI prediction reaches the schedule)
  1. The baseline is computed with the Critical Path Method (CPM).
  2. At the checkpoint (25 % or 50 % of contract time = t0), work actually done is
     estimated with the Earned Schedule idea: ES = SPI x t0. Activities planned to
     finish before ES are complete, the one straddling ES is partly complete.
  3. The remaining work is re-networked from t0 and every remaining duration is
     scaled by one factor k chosen so the forecast finish equals the finish date
     implied by the ML forecast:  finish = planned_duration x (1 + overrun/100).
     (Uniform scaling is a transparent simplification; it keeps the network logic
     and the critical path intact.) Lags are waiting time (curing, approvals), so they
     are not scaled; a lead or lag from a predecessor already under way is reduced by
     the part of the predecessor already done.

Relationships (precedence diagramming method)
  Every link carries a type and a lag in working days (negative = lead):
      FS  successor starts after the predecessor finishes      ES_s >= EF_p + lag
      SS  successor starts after the predecessor starts         ES_s >= ES_p + lag
      FF  successor finishes after the predecessor finishes     EF_s >= EF_p + lag
      SF  successor finishes after the predecessor starts       EF_s >= ES_p + lag
  No activity starts before the data date (t0). The backward pass mirrors the same four rules.
  In the CSV layout a predecessor is written "A03" (finish-to-start, no lag), "A03:SS+5" or "A03:FF-2".
"""
from __future__ import annotations

import csv
import math
import re
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from .config import active_boq, active_file, load_config

DAYS_PER_MONTH = 30.4375


@dataclass
class Activity:
    id: str
    name: str
    wbs: str
    duration: float
    preds: list[str] = field(default_factory=list)
    crash_max_days: float | None = None
    crash_cost_per_day: float = 0.0
    crash_method: str = ""
    trade: str = ""
    ifc_storey: str = "*"
    ifc_types: list[str] = field(default_factory=list)
    weather_sensitive: bool | None = None
    rel: dict[str, tuple[str, float]] = field(default_factory=dict)   # predecessor -> (type, lag days); FS 0 if absent

    def link(self, pred: str) -> tuple[str, float]:
        return self.rel.get(pred, ("FS", 0.0))

    @property
    def is_weather_sensitive(self) -> bool:
        if self.weather_sensitive is not None:
            return self.weather_sensitive
        trades = [t.lower() for t in load_config().get("weather", {}).get("weather_sensitive_trades", [])]
        return self.trade.lower() in trades

    @property
    def crash_fraction(self) -> float:
        default = load_config()["optimizer"]["default_crash_fraction"]
        if self.crash_max_days is None or self.duration <= 0:
            return default
        return max(0.0, min(0.6, self.crash_max_days / self.duration))


LINK_TYPES = ("FS", "SS", "FF", "SF")
_PRED = re.compile(r"^(.+?)(?::(FS|SS|FF|SF)(?:\s*([+-]\s*\d+(?:\.\d+)?))?)?$", re.I)


def parse_preds(text: str) -> tuple[list[str], dict[str, tuple[str, float]]]:
    """'A01; A02:SS+3; A04:FF-2' -> ids and the links that are not plain finish-to-start."""
    ids, rel = [], {}
    for part in (text or "").replace(",", ";").split(";"):
        part = part.strip()
        if not part:
            continue
        m = _PRED.match(part)
        pid, kind, lag = m.group(1).strip(), (m.group(2) or "FS").upper(), float((m.group(3) or "0").replace(" ", ""))
        if pid not in ids:
            ids.append(pid)
        if kind != "FS" or lag:
            rel[pid] = (kind, lag)
    return ids, rel


def format_preds(a: "Activity") -> str:
    out = []
    for p in a.preds:
        kind, lag = a.link(p)
        out.append(p if kind == "FS" and not lag else f"{p}:{kind}{lag:+g}" if lag else f"{p}:{kind}")
    return ";".join(out)


def start_bound(kind: str, lag, es_p, ef_p, d_s):
    """Earliest start a link allows the successor (works on floats and numpy arrays)."""
    if kind == "SS":
        return es_p + lag
    if kind == "FF":
        return ef_p + lag - d_s
    if kind == "SF":
        return es_p + lag - d_s
    return ef_p + lag


def finish_bound(kind: str, lag, ls_s, lf_s, d_p):
    """Latest finish a link allows the predecessor."""
    if kind == "SS":
        return ls_s - lag + d_p
    if kind == "FF":
        return lf_s - lag
    if kind == "SF":
        return lf_s - lag + d_p
    return ls_s - lag


def effective_lag(kind: str, lag: float, done: float) -> float:
    """A start-based link (SS, SF) from a predecessor already under way counts from the data date, so the part of
    the predecessor already done is taken off its lag. Finish-based links are unaffected."""
    return max(0.0, lag - done) if kind in ("SS", "SF") and done > 0 and lag > 0 else lag


def load_schedule(file: str | Path | None = None) -> list[Activity]:
    """The scoped project's schedule (or `file`). A scoped project with a linked BOQ gets crash costs from it."""
    scoped = file is None
    file = Path(file) if file else active_file("schedule")
    acts = []
    with open(file, newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            preds, rel = parse_preds(row.get("predecessors") or "")
            acts.append(Activity(
                id=row["id"].strip(), name=row["name"].strip(), wbs=row.get("wbs", row["id"]).strip(),
                duration=float(row["duration_days"]), preds=preds, rel=rel,
                crash_max_days=float(row["crash_max_days"]) if row.get("crash_max_days") else None,
                crash_cost_per_day=float(row.get("crash_cost_per_day_pkr") or 0),
                crash_method=(row.get("crash_method") or "").strip(),
                trade=(row.get("trade") or "").strip(),
                ifc_storey=(row.get("ifc_storey") or "*").strip(),
                ifc_types=[t.strip() for t in (row.get("ifc_types") or "").split(";") if t.strip()],
                weather_sensitive=_yes_no(row.get("weather_sensitive")),
            ))
    validate(acts)
    if scoped and active_boq():
        from .boq import apply
        apply(acts, active_boq())
    return acts


def _yes_no(v) -> bool | None:
    v = (v or "").strip().lower()
    return True if v in ("yes", "y", "true", "1") else False if v in ("no", "n", "false", "0") else None


COLUMNS = ["id", "name", "wbs", "duration_days", "predecessors", "crash_max_days", "crash_cost_per_day_pkr",
           "crash_method", "trade", "ifc_storey", "ifc_types", "weather_sensitive"]


def write_schedule_csv(acts: list[Activity], dest: str | Path) -> Path:
    dest = Path(dest)
    with open(dest, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS)
        w.writeheader()
        for a in acts:
            w.writerow({"id": a.id, "name": a.name, "wbs": a.wbs, "duration_days": a.duration,
                        "predecessors": format_preds(a), "crash_max_days": a.crash_max_days,
                        "crash_cost_per_day_pkr": a.crash_cost_per_day, "crash_method": a.crash_method,
                        "trade": a.trade, "ifc_storey": a.ifc_storey if a.ifc_storey != "*" else "",
                        "ifc_types": ";".join(a.ifc_types),
                        "weather_sensitive": "" if a.weather_sensitive is None else ("yes" if a.weather_sensitive else "no")})
    return dest


def validate(acts: list[Activity]) -> None:
    ids = {a.id for a in acts}
    for a in acts:
        for p in a.preds:
            if p not in ids:
                raise ValueError(f"Activity {a.id} lists unknown predecessor {p}")
        for p, (kind, lag) in a.rel.items():
            if p not in a.preds or kind not in LINK_TYPES or not math.isfinite(lag):
                raise ValueError(f"Activity {a.id} has a bad link from {p}")
    topo_order(acts)  # raises on cycles


def topo_order(acts: list[Activity]) -> list[Activity]:
    by_id = {a.id: a for a in acts}
    indeg = {a.id: len(a.preds) for a in acts}
    succ = {a.id: [] for a in acts}
    for a in acts:
        for p in a.preds:
            succ[p].append(a.id)
    queue = deque(i for i, d in indeg.items() if d == 0)
    order = []
    while queue:
        i = queue.popleft()
        order.append(by_id[i])
        for s in succ[i]:
            indeg[s] -= 1
            if indeg[s] == 0:
                queue.append(s)
    if len(order) != len(acts):
        raise ValueError("Schedule contains a dependency cycle")
    return order


def cpm(acts: list[Activity], durations: dict[str, float] | None = None, t0: float = 0.0,
        active: set[str] | None = None, done: dict[str, float] | None = None) -> dict:
    """Forward/backward pass with FS/SS/FF/SF links and lags. `active` limits the network to remaining
    activities; `done` (days of each activity already worked) shortens start-based lags (effective_lag)."""
    durations = durations or {a.id: a.duration for a in acts}
    done = done or {}
    order = [a for a in topo_order(acts) if active is None or a.id in active]
    ids = {a.id for a in order}
    lag = {(a.id, p): (a.link(p)[0], effective_lag(*a.link(p), done.get(p, 0.0))) for a in order for p in a.preds if p in ids}
    es, ef = {}, {}
    for a in order:
        d = durations[a.id]
        start = max([start_bound(k, g, es[p], ef[p], d) for p in a.preds if p in ids for k, g in [lag[(a.id, p)]]] + [t0])
        es[a.id], ef[a.id] = start, start + d
    finish = max(ef.values()) if ef else t0
    succ = {a.id: [] for a in order}
    for a in order:
        for p in a.preds:
            if p in ids:
                succ[p].append(a.id)
    ls, lf = {}, {}
    for a in reversed(order):
        d = durations[a.id]
        lf[a.id] = min([finish_bound(*lag[(s, a.id)], ls[s], lf[s], d) for s in succ[a.id]] + [finish])
        ls[a.id] = lf[a.id] - d
    tf = {i: max(0.0, ls[i] - es[i]) for i in es}
    return {"es": es, "ef": ef, "ls": ls, "lf": lf, "tf": tf, "finish": finish,
            "critical": [i for i in es if tf[i] < 1e-6]}


def forecast(acts: list[Activity], elapsed_fraction: float, spi: float | None,
             predicted_overrun_pct: float) -> dict:
    base = cpm(acts)
    planned = base["finish"]
    t0 = elapsed_fraction * planned
    spi = 1.0 if spi is None or (isinstance(spi, float) and math.isnan(spi)) else max(0.2, min(1.5, spi))
    earned = min(planned, spi * t0)

    pct, remaining = {}, {}
    for a in acts:
        s, f = base["es"][a.id], base["ef"][a.id]
        p = 1.0 if f <= earned else (0.0 if s >= earned else (earned - s) / max(a.duration, 1e-9))
        pct[a.id] = round(p, 4)
        remaining[a.id] = a.duration * (1 - p)
    active = {a.id for a in acts if pct[a.id] < 1.0}
    done = {a.id: a.duration * pct[a.id] for a in acts}
    unit = cpm(acts, remaining, t0=t0, active=active, done=done)
    span = max(unit["finish"] - t0, 1e-6)
    target_finish = planned * (1 + predicted_overrun_pct / 100.0)
    k = max(0.3, (target_finish - t0) / span)
    fdur = {i: remaining[i] * k for i in active}
    fc = cpm(acts, fdur, t0=t0, active=active, done=done)
    return {"baseline": base, "planned_finish": planned, "t0": t0, "earned_schedule": earned, "spi_used": spi,
            "pct_complete": pct, "active": sorted(active), "k": k, "forecast_durations": fdur,
            "forecast": fc, "forecast_finish": fc["finish"], "done": done}
