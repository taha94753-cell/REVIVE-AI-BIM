"""
Inference: one project in -> forecast, risk, health score and explanation out.

Every prediction is split into (average prediction) + one contribution per
input field, in percentage points of time overrun, and the contributions add
up exactly. For the forest production model they are TreeSHAP values
(forest.py); for the linear model coefficient x standardised
input; for an XGBoost model TreeSHAP. The panels read the same either way.
One-hot columns of the same field (e.g. all "project_type=..." columns) are
summed so a manager sees one line per question, not per encoded column.

Applicability (is this project like the ones the model learned from?)
  The reference set is the real completed projects the model is scored on. Three checks:
  * range: a number outside the lowest..highest training value;
  * rare answers: a category answer given by fewer than `applicability.min_support` training projects,
    and a project type with fewer than that many training projects (type is not a model input,
    but the projects it learned from are mostly of a few types);
  * distance: the mean standardised distance to the k nearest training projects, compared with the
    same distance for the training projects themselves (leave one out). Beyond the edge percentile it is
    "at the edge", beyond the outside percentile "outside".
  The forecast is still shown; the status and reasons travel with it, so nobody reads a confident number
  for a project the data never covered.

The 80% range
  A project typed into the form belongs to a contractor the model has never seen, so its range comes from
  the leave-one-company-out errors (ranges.py). The narrower range from the random folds is returned next
  to it, and is the main one only for a dataset project (its company was in training).
"""
from __future__ import annotations

import json
import math
from functools import lru_cache

import numpy as np
import pandas as pd
from .actions import actions_for
from .config import load_config, models_dir
from .data import load_clean
from .earned_value import FORMULA, formula_overrun
from .features import column_to_field, display_value, encode, encode_one, gate_fields
from .modeling import contributions, load_model
from .schema import FIELD_BY_KEY, FIELDS


def _clip01(x):
    return max(0.0, min(1.0, x))


def risk_band(overrun_pct: float) -> dict:
    bands = load_config()["risk_bands"]
    b = next((b for b in bands if overrun_pct <= b["max"]), bands[-1])
    return {"name": b["name"], "color": b["color"]}


def health_score(spi, cpi, forecast_overrun) -> dict:
    h = load_config()["health_score"]
    w = h["weights"]
    parts = {}
    if spi is not None and not math.isnan(spi):
        parts["spi"] = _clip01((spi - h["spi_floor"]) / (1 - h["spi_floor"]))
    if cpi is not None and not math.isnan(cpi):
        parts["cpi"] = _clip01((cpi - h["cpi_floor"]) / (1 - h["cpi_floor"]))
    parts["forecast"] = 1 - _clip01(forecast_overrun / h["forecast_ceiling_pct"])
    total_w = sum(w[k] for k in parts)
    score = 100 * sum(w[k] * v for k, v in parts.items()) / total_w
    return {"score": round(score, 1), "components": {k: round(v * 100, 1) for k, v in parts.items()},
            "weights": {k: w[k] for k in parts}}


def recovery_triggers(phs: float, spi, cpi) -> list[str]:
    t = load_config()["health_score"]["recovery_trigger"]
    out = []
    if phs < t["phs_below"]:
        out.append(f"Health score {phs:.0f} is below {t['phs_below']}")
    if spi is not None and not math.isnan(spi) and spi < t["spi_below"]:
        out.append(f"SPI {spi:.2f} is below {t['spi_below']}")
    if cpi is not None and not math.isnan(cpi) and cpi < t["cpi_below"]:
        out.append(f"CPI {cpi:.2f} is below {t['cpi_below']}")
    return out


class Predictor:
    def __init__(self):
        root = models_dir()
        self.card = json.loads((root / "model_card.json").read_text())
        self.gates = {}
        for gate in load_config()["gates"]:
            gdir = root / gate
            time_m = load_model(gdir / "time.json", "reg")
            cost_m = load_model(gdir / "cost.json", "reg")
            risk_m = load_model(gdir / "risk.json", "clf")
            meta = json.loads((gdir / "meta.json").read_text())
            fallback = None
            if meta.get("fallback") and (gdir / "time_noevm.json").exists():
                fallback = {"time": load_model(gdir / "time_noevm.json", "reg"),
                            "cost": load_model(gdir / "cost_noevm.json", "reg"),
                            "risk": load_model(gdir / "risk_noevm.json", "clf"), **meta["fallback"]}
            self.gates[gate] = {
                "fallback": fallback,
                "time": time_m, "cost": cost_m, "risk": risk_m, "meta": meta,
                "global": json.loads((gdir / "shap_global.json").read_text()),
            }
        oof_path = root / "oof_predictions.csv"
        self.oof = pd.read_csv(oof_path) if oof_path.exists() else pd.DataFrame()
        try:
            self.dataset = load_clean()
        except FileNotFoundError:
            self.dataset = pd.DataFrame()

    # ------------------------------------------------------------------
    @staticmethod
    def choose_gate(inputs: dict) -> str:
        # no SPI at all: the certified value at 50% still says which gate the project is at
        if any(inputs.get(k) not in (None, "") for k in ("spi_50", "cert_50")):
            return "G50"
        return "G25"

    def _explain(self, model, X, inputs, top=8) -> dict:
        base, sv = contributions(model, X)
        sv = np.asarray(sv)[0]
        agg: dict[str, float] = {}
        for col, val in zip(X.columns, sv):
            k = column_to_field(col)
            agg[k] = agg.get(k, 0.0) + float(val)
        items = sorted(agg.items(), key=lambda kv: -abs(kv[1]))
        contribs = [{"key": k, "label": FIELD_BY_KEY[k]["label"], "value": display_value(k, inputs),
                     "shap": round(v, 2)} for k, v in items[:top]]
        rest = sum(v for _, v in items[top:])
        if items[top:]:
            contribs.append({"key": "_other", "label": f"{len(items) - top} other factors", "value": "",
                             "shap": round(rest, 2)})
        return {"base_value": round(base, 2), "contributions": contribs}

    # ------------------------------------------------------------------ applicability
    def _reference(self, gate: str) -> dict | None:
        cache = self.__dict__.setdefault("_ref", {})
        if gate in cache:
            return cache[gate]
        d = self.dataset
        if d.empty or "is_hypothetical" not in d:
            cache[gate] = None
            return None
        # the projects the forecasts learned from (risk-only company returns train the classifier alone)
        real = d[(~d["is_hypothetical"].astype(bool)) & (d.get("status", "Completed") == "Completed")
                 & ~d.get("risk_only", pd.Series(False, index=d.index)).astype(bool)]
        R = encode(real, gate)
        mu, sd = R.mean(), R.std().replace(0, 1.0).fillna(1.0)
        Z = ((R - mu) / sd).to_numpy(dtype=float)
        k = int(_app_cfg()["neighbours"])
        loo = np.array([_knn(Z[i], np.delete(Z, i, axis=0), k) for i in range(len(Z))])
        cache[gate] = {"R": R, "mu": mu, "sd": sd, "Z": Z, "loo": loo[np.isfinite(loo)],
                       "types": real["project_type"].value_counts().to_dict() if "project_type" in real else {},
                       "n": len(real)}
        return cache[gate]

    def applicability(self, inputs: dict, gate: str) -> dict | None:
        ref = self._reference(gate)
        if ref is None:
            return None
        cfg = _app_cfg()
        X = encode_one(inputs, gate)
        reasons, edge = [], False
        for col in X.columns:
            v = X[col].iloc[0]
            if v != v:
                continue
            key = column_to_field(col)
            f = FIELD_BY_KEY[key]
            if f["kind"] == "number":
                lo, hi = float(ref["R"][col].min()), float(ref["R"][col].max())
                if v < lo or v > hi:
                    reasons.append(f"{f['label']} = {display_value(key, inputs)} is outside the training range "
                                   f"({lo:g} to {hi:g}).")
            elif "=" in col and v == 1:
                n = int(ref["R"][col].fillna(0).sum())
                if n < cfg["min_support"]:
                    edge = True
                    reasons.append(f"Only {n} training projects answered {f['label']} = {col.split('=', 1)[1]}.")
        ptype = inputs.get("project_type")
        if ptype:
            n = int(ref["types"].get(ptype, 0))
            if n < cfg["min_support"]:
                edge = True
                reasons.append(f"Only {n} of the {ref['n']} training projects are {ptype}; most are "
                               f"{max(ref['types'], key=ref['types'].get)}.")
        z = ((X.iloc[0] - ref["mu"]) / ref["sd"]).to_numpy(dtype=float)
        dist = _knn(z, ref["Z"], int(cfg["neighbours"]))
        pct = float((ref["loo"] < dist).mean() * 100) if len(ref["loo"]) and np.isfinite(dist) else None
        out_of_range = any("outside the training range" in r for r in reasons)
        if out_of_range or (pct is not None and pct >= cfg["outside_percentile"]):
            status = "outside"
        elif edge or (pct is not None and pct >= cfg["edge_percentile"]):
            status = "edge"
        else:
            status = "inside"
        if pct is not None and pct >= cfg["edge_percentile"]:
            reasons.append(f"Its answers are further from the nearest training projects than {pct:.0f}% of the "
                           "training projects are from each other.")
        note = {"inside": "This project resembles the projects the model learned from.",
                "edge": "This project is at the edge of what the model learned from: read the forecast with care.",
                "outside": "This project is outside what the model learned from: treat the forecast as a rough "
                           "indication and lean on the current delay and schedule analysis instead."}[status]
        return {"status": status, "note": note, "reasons": reasons[:6],
                "distance_percentile": None if pct is None else round(pct), "training_projects": ref["n"]}

    def predict(self, inputs: dict, gate: str | None = None, source_project_id: str | None = None) -> dict:
        gate = gate or self.choose_gate(inputs)
        g = self.gates[gate]
        X = encode_one(inputs, gate)
        # No SPI for this gate: use the no-progress-report model instead of imputing an average SPI.
        no_spi = inputs.get("spi_50" if gate == "G50" else "spi_25") in (None, "")
        fb = g.get("fallback") if no_spi else None
        if fb:
            X = X[fb["columns"]]
            time_m, cost_m, risk_m = fb["time"], fb["cost"], fb["risk"]
            lo, hi = fb["time_interval_residuals"]
            clo, chi = fb["cost_interval_residuals"]
        else:
            time_m, cost_m, risk_m = g["time"], g["cost"], g["risk"]
            lo, hi = g["meta"]["time_interval_residuals"]
            clo, chi = g["meta"]["cost_interval_residuals"]
        known, known_cost = (lo, hi), (clo, chi)
        # dataset projects belong to a company the model was trained on; everything else is a new company
        in_training = bool(source_project_id) and not self.oof.empty and \
            bool(self.oof.loc[self.oof["project_id"] == source_project_id, f"{gate}_time"].notna().any())
        new = (fb or g["meta"]).get("new_company")
        if new and not in_training:
            lo, hi = new["time_interval_residuals"]
            clo, chi = new["cost_interval_residuals"]
        t = float(time_m.predict(X)[0])
        c = float(cost_m.predict(X)[0])
        p = float(risk_m.predict_proba(X)[0, 1])

        spi = _num(inputs.get("spi_50" if gate == "G50" else "spi_25"))
        cpi = _num(inputs.get("cpi_50" if gate == "G50" else "cpi_25"))
        phs = health_score(spi, cpi, t)
        planned = _num(inputs.get("planned_months"))
        forecast_months = planned * (1 + t / 100) if planned and not math.isnan(planned) else None

        missing = [f["label"] for f in gate_fields(gate)
                   if inputs.get(f["key"]) in (None, "") and f["key"] not in ("floor_area_m2", "storeys", "length_km")]
        result = {
            "gate": gate, "gate_label": load_config()["gates"][gate]["label"],
            "time_overrun_pct": round(t, 1),
            "time_interval_pct": [round(t + lo, 1), round(t + hi, 1)],
            "cost_overrun_pct": round(c, 1),
            "cost_interval_pct": [round(c + clo, 1), round(c + chi, 1)],
            "interval_basis": "new_company" if new and not in_training else "known_company",
            "time_interval_known_company_pct": [round(t + v, 1) for v in known],
            "cost_interval_known_company_pct": [round(c + v, 1) for v in known_cost],
            "high_risk_probability": round(p, 3),
            "high_risk_threshold_pct": load_config()["training"]["high_risk_threshold_pct"],
            "band": risk_band(t),
            "health": phs,
            "recovery_triggers": recovery_triggers(phs["score"], spi, cpi),
            "planned_months": planned,
            "forecast_months": round(forecast_months, 1) if forecast_months else None,
            "explanation": self._explain(time_m, X, inputs),
            "cost_explanation": self._explain(cost_m, X, inputs, top=5),
            "missing_inputs": missing,
            "mode": "no_progress_report" if fb else "standard",
        }
        if result["interval_basis"] == "new_company":
            result["interval_note"] = (
                f"The 80% range is for a contractor the model has not seen. In testing it held for "
                f"{100 * new['time_coverage']:.0f}% of {new['n_projects']} projects whose company was left out "
                f"({new['n_companies']} company groups, so read it as approximate); the cost range held for "
                f"{100 * new['cost_coverage']:.0f}%.")
        result["earned_value"] = self._earned_value(gate, spi)
        if fb:
            result["mode_note"] = ("No SPI was given, so this forecast comes from the no-progress-report model. "
                                   "It is less precise than a forecast with SPI, most of all for a contractor it has not seen.")
        result["applicability"] = self.applicability(inputs, gate)
        result["recovery_recommended"] = bool(result["recovery_triggers"]) or result["band"]["name"] in ("At risk", "Critical")
        result["actions"] = actions_for(result["explanation"])
        if source_project_id and not self.oof.empty:
            row = self.oof[self.oof["project_id"] == source_project_id]
            if len(row):
                r = row.iloc[0]
                result["training_record"] = {
                    "note": "This project is in the training data, so the figures above are in-sample. "
                            "The cross-validated (out-of-fold) estimate below is the honest one.",
                    "oof_time_overrun_pct": _safe(r.get(f"{gate}_time")),
                    "oof_high_risk_probability": _safe(r.get(f"{gate}_prob")),
                    "actual_time_overrun_pct": _safe(r.get("actual_time_overrun_pct")),
                }
        return result

    def _earned_value(self, gate: str, spi) -> dict | None:
        """The standard formula for the same project, with its own test record (None without an SPI)."""
        overrun = formula_overrun(spi)
        if overrun is None:
            return None
        out = {"formula": FORMULA, "overrun_pct": round(overrun, 1)}
        ev = self.card["gates"].get(gate, {}).get("earned_value_formula")
        if ev:
            out["note"] = (f"In testing the formula was too low on {ev['forecast_too_low']} of {ev['n_projects']} completed "
                           f"projects, by {abs(ev['mean_error_pct_points']):.0f} percentage points on average.")
        return out

    # ------------------------------------------------------------------
    def portfolio(self) -> list[dict]:
        if self.dataset.empty:
            return []
        df = self.dataset.merge(self.oof, on="project_id", how="left") if not self.oof.empty else self.dataset
        rows = []
        for _, r in df.iterrows():
            gate = "G50" if pd.notna(r.get("spi_50")) else "G25"
            pred = _safe(r.get(f"{gate}_time"))
            in_training = pred is not None
            prob = _safe(r.get(f"{gate}_prob"))
            if not in_training:
                # No out-of-fold value (ongoing or hypothetical). An ongoing project was never
                # seen by the model; a hypothetical row may have been (see "seen_in_fit" below).
                X = encode_one({f["key"]: r.get(f["key"]) for f in FIELDS}, gate)
                pred = _safe(float(self.gates[gate]["time"].predict(X)[0]))
                if prob is None:     # risk-only projects keep their out-of-fold probability
                    prob = _safe(float(self.gates[gate]["risk"].predict_proba(X)[0, 1]))
            rows.append({
                "project_id": r["project_id"], "project_type": r.get("project_type"),
                "province": r.get("province"), "contract_value": r.get("contract_value"),
                "status": r.get("status"), "planned_months": _safe(r.get("planned_months")),
                "spi": _safe(r.get("spi_50") if gate == "G50" else r.get("spi_25")),
                "cpi": _safe(r.get("cpi_50") if gate == "G50" else r.get("cpi_25")),
                "gate": gate, "predicted_time_overrun_pct": pred,
                "high_risk_probability": prob, "in_training": in_training,
                "actual_time_overrun_pct": _safe(r.get("time_overrun_pct")),
                "band": risk_band(pred) if pred is not None else None,
                "hypothetical": bool(r.get("is_hypothetical")), "source_group": r.get("source_group"),
                # hypothetical rows used as training augmentation: their prediction is in-sample
                "seen_in_fit": in_training or (bool(r.get("is_hypothetical")) and
                                               self.card.get("augmentation", {}).get("hypothetical_rows_in_training", 0) > 0),
            })
        return rows

    def inputs_for(self, project_id: str) -> dict | None:
        if self.dataset.empty:
            return None
        row = self.dataset[self.dataset["project_id"] == project_id]
        if row.empty:
            return None
        r = row.iloc[0]
        return {f["key"]: _safe(r.get(f["key"])) if f["kind"] == "number" else
                (None if pd.isna(r.get(f["key"])) else r.get(f["key"])) for f in FIELDS}


def _app_cfg() -> dict:
    d = {"neighbours": 5, "min_support": 5, "edge_percentile": 90, "outside_percentile": 98}
    return {**d, **(load_config().get("applicability") or {})}


def _knn(z: np.ndarray, Z: np.ndarray, k: int) -> float:
    """Mean distance to the k nearest rows, over the dimensions both have (missing answers are skipped)."""
    both = ~np.isnan(Z) & ~np.isnan(z)[None, :]
    diff = np.where(both, Z - np.nan_to_num(z)[None, :], 0.0)
    m = both.sum(axis=1)
    d = np.sqrt((diff ** 2).sum(axis=1) / np.maximum(m, 1))
    d = d[m > 0]
    if not len(d):
        return float("nan")
    return float(np.sort(d)[:k].mean())


def _num(v):
    try:
        return float(v) if v not in (None, "") else float("nan")
    except (TypeError, ValueError):
        return float("nan")


def _safe(v):
    try:
        f = float(v)
        return None if math.isnan(f) else round(f, 3)
    except (TypeError, ValueError):
        return None


@lru_cache(maxsize=1)
def get_predictor() -> Predictor:
    return Predictor()
