"""
Model training.

For every gate (G25, G50) three models are trained (linear by default,
XGBoost with training.model: xgboost in config.yaml):
  time  - regression of time overrun (percentage points)
  cost  - regression of cost overrun (percentage points)
  risk  - classifier: probability that time overrun exceeds the high-risk threshold

How performance is measured when the FINAL model is trained on every record
  Repeated k-fold cross-validation (5 folds x 3 repeats). Each project is held
  out once per repeat, predicted by a model that never saw it, and those
  "out-of-fold" (OOF) predictions give the reported metrics. The production
  model is then refitted on all records. This is standard practice for small
  datasets and uses the data more efficiently than a single 80:20 split.
  When new projects arrive, `python -m revive evaluate --file new.xlsx`
  scores them as a true external test set.

Leave-one-company-out
  Random folds put projects of the same contractor on both sides of the
  split, so they flatter a model that has learnt a contractor's habits. The
  card therefore also reports leave-one-company-out scores (train on the
  other contractors, predict the held-out one), the honest answer to "will
  this work for a company it has never seen?", next to three baselines: the
  median, a linear model on SPI alone, and the standard earned value formula
  (earned_value.py). The 80% range shown for a new project is built from these
  leave-one-company-out errors (ranges.py), not from the random folds.
"""
from __future__ import annotations

import json
import platform
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import shap
import sklearn
import xgboost as xgb
from sklearn.ensemble import RandomForestClassifier, RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.metrics import (accuracy_score, f1_score, mean_absolute_error, mean_squared_error,
                             precision_score, r2_score, recall_score, roc_auc_score)
from sklearn.model_selection import LeaveOneGroupOut, RepeatedKFold, RepeatedStratifiedKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVC, SVR

from .config import load_config, models_dir, reports_dir
from .data import load_clean
from .earned_value import FORMULA, EarnedValueModel
from .features import column_to_field, encode, feature_set
from .forest import FORMAT as FOREST_FORMAT, HYBRID_FORMAT, ForestModel, HybridModel
from .linear import LinearModel
from .ranges import company_weights, holds, nested_holds, share_by_company, weighted_range
from .schema import CORE_DIRECTION, FIELD_BY_KEY, LEAKAGE_EXCLUDED


# ---------------------------------------------------------------------------
def training_frame(df: pd.DataFrame | None = None) -> pd.DataFrame:
    cfg = load_config()["training"]
    df = load_clean() if df is None else df
    df = df[df["time_overrun_pct"].notna()].copy()
    if not cfg.get("include_ongoing", True):
        df = df[df["status"].ne("Still ongoing")]
    if not cfg.get("include_hypothetical", True):
        df = df[~df["is_hypothetical"].astype(bool)]
    return df.reset_index(drop=True)


def augmentation_frame() -> pd.DataFrame:
    """Hypothetical scenario rows added to the TRAINING side only
    (training.augment_with_hypothetical). They are never scored: every
    reported figure is measured on real completed projects."""
    cfg = load_config()["training"]
    if not cfg.get("augment_with_hypothetical", False) or cfg.get("include_hypothetical", False):
        return pd.DataFrame()
    df = load_clean()
    df = df[df["is_hypothetical"].astype(bool) & df["time_overrun_pct"].notna()]
    return df.reset_index(drop=True)


def fallback_columns(columns) -> list[str]:
    """Inputs of the no-progress-report model: everything except SPI and CPI."""
    return [c for c in columns if not c.startswith(("spi_", "cpi_"))]


def _fb_reg():
    return ForestModel("reg")


def _fb_clf():
    return ForestModel("clf")


def _with_extra(X, y, extra):
    """Append the augmentation rows (same columns, target known) to a training fold."""
    if extra is None:
        return X, y
    Xa, ya = extra
    keep = ya.notna().to_numpy()
    if not keep.any():
        return X, y
    return (pd.concat([X, Xa.loc[keep, list(X.columns)]], ignore_index=True),
            pd.concat([y, ya[keep]], ignore_index=True))


def blend_rows(X: pd.DataFrame, y: pd.Series, seed: int) -> tuple[pd.DataFrame, pd.Series]:
    """Blended training rows (mixup, training.blend in config.yaml).
    Each new row is a weighted average of two projects of the SAME training
    fold, inputs and outcome alike, so nothing from a held-out project can
    leak in. Projects with a large overrun are drawn more often, because the
    data has only a couple of them and tree models cannot extrapolate.
    Returns the fold with the blended rows appended."""
    cfg = load_config()["training"].get("blend") or {}
    n = int(cfg.get("multiplier", 0) * len(y))
    if n <= 0:
        return X, y
    rng = np.random.default_rng(seed)
    A, t = X.to_numpy(float), y.to_numpy(float)
    w = np.where(t > cfg.get("tail_above_pct", 60), cfg.get("tail_weight", 1.0), 1.0)
    i, j = rng.choice(len(t), n, p=w / w.sum()), rng.choice(len(t), n)
    lam = rng.uniform(0.2, 0.8, n)
    Xm = pd.DataFrame(lam[:, None] * A[i] + (1 - lam[:, None]) * A[j], columns=X.columns)
    return (pd.concat([X, Xm], ignore_index=True),
            pd.concat([y, pd.Series(lam * t[i] + (1 - lam) * t[j])], ignore_index=True))


def targets(df: pd.DataFrame) -> dict:
    cfg = load_config()["training"]
    y_time = df["time_overrun_pct"].clip(upper=cfg["time_overrun_clip_pct"])
    lo, hi = cfg["cost_overrun_clip_pct"]
    y_cost = df["cost_overrun_pct"].clip(lower=lo, upper=hi)
    y_risk = (df["time_overrun_pct"] > cfg["high_risk_threshold_pct"]).astype(int)
    return {"time": y_time, "cost": y_cost, "risk": y_risk}


def model_kind() -> str:
    return load_config()["training"].get("model", "xgboost")


def _xgb_reg(params=None):
    p = dict(load_config()["training"]["xgb_regressor"])
    p.update(params or {})
    return xgb.XGBRegressor(random_state=load_config()["training"]["random_state"], n_jobs=1, **p)


def _xgb_clf(params=None):
    p = dict(load_config()["training"]["xgb_classifier"])
    p.update(params or {})
    return xgb.XGBClassifier(random_state=load_config()["training"]["random_state"], n_jobs=1,
                             eval_metric="logloss", **p)


def _signs() -> dict:
    """Sign constraints for the linear model (training.linear.sign_constraints in config)."""
    lin = load_config()["training"].get("linear", {})
    return dict(CORE_DIRECTION) if lin.get("sign_constraints", True) else {}


def _reg(params=None):
    if model_kind() == "forest":
        return ForestModel("reg")
    if model_kind() == "linear":
        return LinearModel("reg", alpha=load_config()["training"].get("linear", {}).get("alpha", 3.0), signs=_signs())
    return _xgb_reg(params)


def _time_reg(params=None):
    """training.time_model: hybrid = a sign-constrained SPI line plus a forest on what it misses
    (forest.HybridModel); same = the family named by training.model."""
    if load_config()["training"].get("time_model", "same") == "hybrid":
        return HybridModel(signs=dict(CORE_DIRECTION))
    return _reg(params)


def _clf(params=None):
    if model_kind() == "forest":
        return ForestModel("clf")
    if model_kind() == "linear":
        return LinearModel("clf", C=load_config()["training"].get("linear", {}).get("C", 0.5), signs=_signs())
    return _xgb_clf(params)


def company_groups(df: pd.DataFrame) -> np.ndarray:
    """Data source per row for leave-one-company-out; the single uncoded record joins the external group."""
    return df["source_group"].fillna("EXT").replace({"UNCODED": "EXT"}).to_numpy()


def contributions(model, X: pd.DataFrame) -> tuple[float, np.ndarray]:
    """(base value, per-column contributions) for either model family; base + row sum = prediction."""
    if isinstance(model, (LinearModel, ForestModel, HybridModel)):
        return model.contributions(X)
    explainer = shap.TreeExplainer(model)
    return float(np.ravel(explainer.expected_value)[0]), np.asarray(explainer.shap_values(X))


def _alt_models(kind: str) -> dict:
    rs = load_config()["training"]["random_state"]
    imp = SimpleImputer(strategy="median", keep_empty_features=True)
    if kind == "reg":
        return {
            "Random Forest": make_pipeline(imp, RandomForestRegressor(n_estimators=400, min_samples_leaf=2, random_state=rs, n_jobs=1)),
            "SVM (RBF)": make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True), StandardScaler(), SVR(C=30, epsilon=2.0)),
            "Ridge regression": make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True), StandardScaler(), Ridge(alpha=3.0)),
        }
    return {
        "Random Forest": make_pipeline(imp, RandomForestClassifier(n_estimators=400, min_samples_leaf=2, random_state=rs, n_jobs=1)),
        "SVM (RBF)": make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True), StandardScaler(), SVC(C=3, probability=True, random_state=rs)),
        "Logistic regression": make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True), StandardScaler(), LogisticRegression(C=0.5, max_iter=2000)),
    }


# ---------------------------------------------------------------------------
def _cv_regression(make_model, X, y, repeats, folds, seed, groups=None, extra=None, blend=False):
    """Repeated k-fold, or leave-one-group-out when groups are given (one pass).
    extra = (X, y) rows added to every training fold and never predicted."""
    if groups is not None:
        splits, repeats, folds = list(LeaveOneGroupOut().split(X, y, groups)), 1, None
    else:
        splits = list(RepeatedKFold(n_splits=folds, n_repeats=repeats, random_state=seed).split(X))
    oof = np.zeros((repeats, len(y)))
    for i, (tr, te) in enumerate(splits):
        m = make_model()
        Xtr, ytr = _with_extra(X.iloc[tr], y.iloc[tr], extra)
        if blend:
            Xtr, ytr = blend_rows(Xtr, ytr, seed + i)
        m.fit(Xtr, ytr)
        oof[0 if folds is None else i // folds, te] = m.predict(X.iloc[te])
    per_rep = [dict(mae=mean_absolute_error(y, o), rmse=float(np.sqrt(mean_squared_error(y, o))),
                    r2=r2_score(y, o)) for o in oof]
    return _summarise(per_rep), oof.mean(axis=0)


def _cv_classification(make_model, X, y, repeats, folds, seed, groups=None, extra=None):
    if groups is not None:
        splits, repeats, folds = list(LeaveOneGroupOut().split(X, y, groups)), 1, None
    else:
        splits = list(RepeatedStratifiedKFold(n_splits=folds, n_repeats=repeats, random_state=seed).split(X, y))
    oof = np.zeros((repeats, len(y)))
    for i, (tr, te) in enumerate(splits):
        m = make_model()
        Xtr, ytr = _with_extra(X.iloc[tr], y.iloc[tr], extra)
        if ytr.nunique() < 2:                 # a held-out company can leave one class only
            oof[0 if folds is None else i // folds, te] = float(ytr.mean())
            continue
        m.fit(Xtr, ytr)
        oof[0 if folds is None else i // folds, te] = m.predict_proba(X.iloc[te])[:, 1]
    per_rep = []
    for o in oof:
        pred = (o >= 0.5).astype(int)
        per_rep.append(dict(auc=roc_auc_score(y, o), f1=f1_score(y, pred, zero_division=0),
                            accuracy=accuracy_score(y, pred), precision=precision_score(y, pred, zero_division=0),
                            recall=recall_score(y, pred, zero_division=0)))
    return _summarise(per_rep), oof.mean(axis=0)


def _new_company_range(make_model, X, y, groups, seed, loco_oof, known_range, extra=None, blend=False) -> dict:
    """The 80% range for an unseen company (ranges.py) and how often it, and the range from the random
    folds, held for a company left out of training."""
    def loco_predict(rows):
        return _cv_regression(make_model, X.iloc[rows].reset_index(drop=True), y.iloc[rows].reset_index(drop=True),
                              1, None, seed, groups=groups[rows], extra=extra, blend=blend)[1]
    resid = y.to_numpy() - loco_oof
    lo, hi = weighted_range(resid, groups)
    before = holds(y, loco_oof, *known_range)
    after = nested_holds(loco_predict, y, groups, loco_oof)
    return {"range": [lo, hi], "residuals": resid,
            "coverage": {"target": 0.8, "n_projects": int(len(y)), "n_companies": int(len(np.unique(groups))),
                         "random_fold_range": round(float(before.mean()), 3),
                         "random_fold_range_by_company": share_by_company(before, groups),
                         "new_company_range": round(float(after.mean()), 3),
                         "new_company_range_by_company": share_by_company(after, groups)}}


def _earned_value_report(y, raw, ev, loco_oof, groups, threshold) -> dict:
    """The formula against the model, both on projects of a company the model did not see."""
    y, late = y.to_numpy(), (raw > threshold).to_numpy()
    inside = (raw <= load_config()["training"]["time_overrun_clip_pct"]).to_numpy()

    def score(p, m):
        return {"mae": round(float(mean_absolute_error(y[m], p[m])), 2),
                "rmse": round(float(np.sqrt(mean_squared_error(y[m], p[m]))), 2),
                "r2": round(float(r2_score(y[m], p[m])), 3)}
    every = np.ones(len(y), bool)
    return {
        "formula": FORMULA, "n_projects": int(len(y)),
        "forecast_too_low": int((ev < y).sum()),
        "mean_error_pct_points": round(float((ev - y).mean()), 2),
        "score": score(ev, every), "model_unseen_company": score(loco_oof, every),
        "without_extreme_projects": {"n_projects": int(inside.sum()), "score": score(ev, inside),
                                     "model_unseen_company": score(loco_oof, inside)},
        "mae_by_company": {str(c): {"formula": score(ev, groups == c)["mae"],
                                    "model_unseen_company": score(loco_oof, groups == c)["mae"]}
                           for c in np.unique(groups)},
        "ranking_auc": {"formula": round(float(roc_auc_score(late, ev)), 3),
                        "model_unseen_company": round(float(roc_auc_score(late, loco_oof)), 3)},
        "note": "The formula has nothing to train, so it is the same with random folds and with a company left out. "
                "ranking_auc: how well each forecast orders projects above the high-risk threshold; 0.5 is chance.",
    }


def _summarise(per_rep: list[dict]) -> dict:
    keys = per_rep[0].keys()
    return {k: {"mean": float(np.mean([r[k] for r in per_rep])), "std": float(np.std([r[k] for r in per_rep]))}
            for k in keys}


def bootstrap_ci(y, pred, kind: str, n_boot: int = 2000, seed: int = 0, level: float = 0.95) -> dict:
    """Percentile bootstrap over projects of out-of-fold predictions (no refitting): how much a
    score depends on which projects happened to be in the sample."""
    y, pred = np.asarray(y, float), np.asarray(pred, float)
    rng = np.random.default_rng(seed)
    stats = {"mae": [], "r2": []} if kind == "reg" else {"auc": []}
    for _ in range(n_boot):
        i = rng.integers(0, len(y), len(y))
        if kind == "reg":
            stats["mae"].append(mean_absolute_error(y[i], pred[i]))
            stats["r2"].append(r2_score(y[i], pred[i]))
        elif len(np.unique(y[i])) == 2:
            stats["auc"].append(roc_auc_score(y[i], pred[i]))
    q = [(1 - level) / 2, (1 + level) / 2]
    return {k: [round(float(v), 3) for v in np.quantile(vals, q)] for k, vals in stats.items()}


def tune_regressor(X, y, seed) -> dict:
    """Small, transparent grid search on CV MAE (run with --tune; XGBoost only)."""
    if model_kind() != "xgboost":
        return {}
    grid = [dict(max_depth=d, learning_rate=lr, n_estimators=n, min_child_weight=m)
            for d in (2, 3, 4) for lr in (0.03, 0.06) for n in (300, 600) for m in (1, 3)]
    best, best_mae = None, np.inf
    for g in grid:
        res, _ = _cv_regression(lambda: _reg(g), X, y, repeats=1, folds=5, seed=seed)
        if res["mae"]["mean"] < best_mae:
            best, best_mae = g, res["mae"]["mean"]
    return best


# ---------------------------------------------------------------------------
def _group_shap(values: np.ndarray, columns: list[str]) -> tuple[np.ndarray, list[str]]:
    fields, idx = [], {}
    for j, c in enumerate(columns):
        k = column_to_field(c)
        if k not in idx:
            idx[k] = len(fields)
            fields.append(k)
    grouped = np.zeros((values.shape[0], len(fields)))
    for j, c in enumerate(columns):
        grouped[:, idx[column_to_field(c)]] += values[:, j]
    return grouped, fields


def _field_numeric_value(df: pd.DataFrame, X: pd.DataFrame, key: str) -> np.ndarray:
    """0-1 scaled feature value used to colour beeswarm dots (NaN = grey)."""
    if key in X.columns:
        v = X[key].to_numpy(dtype=float)
        lo, hi = np.nanmin(v) if np.isfinite(v).any() else 0, np.nanmax(v) if np.isfinite(v).any() else 1
        return (v - lo) / (hi - lo) if hi > lo else np.zeros_like(v)
    return np.full(len(X), np.nan)


def global_explanation(model, X: pd.DataFrame, df: pd.DataFrame, top: int = 12) -> dict:
    base, sv = contributions(model, X)
    grouped, fields = _group_shap(np.asarray(sv), list(X.columns))
    importance = np.abs(grouped).mean(axis=0)
    order = np.argsort(-importance)
    ranking = [{"key": fields[i], "label": FIELD_BY_KEY[fields[i]]["label"],
                "mean_abs_shap": round(float(importance[i]), 3)} for i in order]
    swarm = []
    for i in order[:top]:
        k = fields[i]
        vals = _field_numeric_value(df, X, k)
        swarm.append({"key": k, "label": FIELD_BY_KEY[k]["label"],
                      "points": [[round(float(s), 3), None if not np.isfinite(v) else round(float(v), 3)]
                                 for s, v in zip(grouped[:, i], vals)]})
    return {"base_value": float(base), "ranking": ranking, "beeswarm": swarm}


# ---------------------------------------------------------------------------
def train(compare: bool = True, tune: bool = False, verbose: bool = True) -> dict:
    cfg = load_config()
    tcfg = cfg["training"]
    df_all = training_frame()
    # Company returns without a measured SPI/CPI (data.company_returns_file) train and
    # are scored only in the high-risk classifier; every other model uses the rest.
    risk_only = df_all["risk_only"].fillna(False).astype(bool).to_numpy() if "risk_only" in df_all \
        else np.zeros(len(df_all), bool)
    df = df_all[~risk_only].reset_index(drop=True)
    T = targets(df)
    T_risk = targets(df_all)["risk"]
    groups_all = company_groups(df_all)
    aug = augmentation_frame()
    Ta = targets(aug) if len(aug) else None
    seed, folds, reps = tcfg["random_state"], tcfg["cv_folds"], tcfg["cv_repeats"]
    out_dir = models_dir()
    started = time.time()
    card = {
        "trained_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "training_scope": {"include_ongoing": tcfg["include_ongoing"],
                           "include_hypothetical": tcfg["include_hypothetical"]},
        "augmentation": {"hypothetical_rows_in_training": int(len(aug)),
                         "blend": tcfg.get("blend") or {},
                         "note": "Hypothetical scenario rows are added to the training side only. "
                                 "Every score in this card is measured on real completed projects."},
        "dataset": _dataset_summary(df),
        "high_risk_threshold_pct": tcfg["high_risk_threshold_pct"],
        "model": model_kind(),
        "time_model": "SPI line (sign-constrained) + random forest on its residuals, blended rows"
                      if tcfg.get("time_model", "same") == "hybrid" else model_kind(),
        "feature_set": feature_set(),
        "sign_constraints": _signs() if model_kind() == "linear" else {},
        "validation": f"Repeated {folds}-fold cross-validation x {reps} repeats (out-of-fold predictions), "
                      "plus leave-one-company-out; final models refitted on all records.",
        "excluded_for_leakage": LEAKAGE_EXCLUDED,
        "versions": {"python": platform.python_version(), "xgboost": xgb.__version__,
                     "scikit-learn": sklearn.__version__, "shap": shap.__version__},
        "gates": {},
    }
    groups = company_groups(df)
    card["dataset"]["companies"] = sorted(set(groups.tolist()))
    if risk_only.any():
        card["dataset"]["risk_only"] = {
            **_dataset_summary(df_all[risk_only]),
            "note": "Real completed projects from company returns without a measured SPI or CPI (their SPI/CPI "
                    "sheet is back-calculated from the outcome and is never read). They train and are scored "
                    "only in the high-risk classifier; the time and cost forecasts and the no-progress-report "
                    "model use the projects above."}
    oof_rows = pd.DataFrame({"project_id": df_all["project_id"], "actual_time_overrun_pct": df_all["time_overrun_pct"],
                             "actual_cost_overrun_pct": df_all["cost_overrun_pct"]})
    keep = ~risk_only
    comparison = []

    for gate, gcfg in cfg["gates"].items():
        X = encode(df, gate)
        gdir = out_dir / gate
        gdir.mkdir(exist_ok=True)
        # augmentation rows for this gate, wide enough for the core and the all-answers comparisons
        ex_t = ex_c = ex_r = None
        if Ta is not None:
            Xa = encode(aug, gate)
            Xa_all = encode(aug, gate, feature_set="all")
            Xa = pd.concat([Xa, Xa_all[[c for c in Xa_all.columns if c not in Xa.columns]]], axis=1)
            ex_t, ex_c, ex_r = (Xa, Ta["time"]), (Xa, Ta["cost"]), (Xa, Ta["risk"])
        reg_params = tune_regressor(X, T["time"], seed) if tune else {}
        if verbose:
            print(f"[{gate}] {len(X)} projects x {X.shape[1]} encoded columns" + (f", tuned {reg_params}" if tune else ""))

        # ---- time overrun -----------------------------------------------
        blend = model_kind() == "forest"      # blended rows help the trees and hurt the linear model
        m_time, oof_time = _cv_regression(lambda: _time_reg(reg_params), X, T["time"], reps, folds, seed, extra=ex_t, blend=blend)
        resid = T["time"].to_numpy() - oof_time
        q_lo, q_hi = np.quantile(resid, [0.10, 0.90])
        base_mae = mean_absolute_error(T["time"], np.full(len(T["time"]), T["time"].median()))

        # ---- cost overrun -----------------------------------------------
        cmask = T["cost"].notna().to_numpy()
        Xc, yc = X[cmask].reset_index(drop=True), T["cost"][cmask].reset_index(drop=True)
        m_cost, oof_cost_part = _cv_regression(lambda: _reg(), Xc, yc, reps, folds, seed, extra=ex_c)
        oof_cost = np.full(len(X), np.nan)
        oof_cost[cmask] = oof_cost_part
        cres = yc.to_numpy() - oof_cost_part
        c_lo, c_hi = np.quantile(cres, [0.10, 0.90])

        # ---- high-risk classifier (also learns from the risk-only projects) --
        Xr = encode(df_all, gate)
        m_risk, oof_prob = _cv_classification(lambda: _clf(), Xr, T_risk, reps, folds, seed, extra=ex_r)
        majority = max(T_risk.mean(), 1 - T_risk.mean())

        # ---- leave-one-company-out (does it work for an unseen contractor?) --
        loco_time, loco_time_oof = _cv_regression(lambda: _time_reg(reg_params), X, T["time"], 1, folds, seed, groups=groups, extra=ex_t, blend=blend)
        loco_cost, loco_cost_oof = _cv_regression(lambda: _reg(), Xc, yc, 1, folds, seed, groups=groups[cmask], extra=ex_c)
        new_time = _new_company_range(lambda: _time_reg(reg_params), X, T["time"], groups, seed, loco_time_oof,
                                      (q_lo, q_hi), extra=ex_t, blend=blend)
        new_cost = _new_company_range(lambda: _reg(), Xc, yc, groups[cmask], seed, loco_cost_oof, (c_lo, c_hi), extra=ex_c)
        loco_risk, loco_prob = _cv_classification(lambda: _clf(), Xr, T_risk, 1, folds, seed, groups=groups_all, extra=ex_r)
        risk_split = None
        rv = T_risk.to_numpy()
        if risk_only.any():
            # the same classifier without the risk-only projects, scored on the same projects
            _, base_prob = _cv_classification(lambda: _clf(), X, T["risk"], reps, folds, seed, extra=ex_r)
            _, base_loco = _cv_classification(lambda: _clf(), X, T["risk"], 1, folds, seed, groups=groups, extra=ex_r)

            def _auc(y, p):
                return round(float(roc_auc_score(y, p)), 3) if len(set(y)) > 1 else None
            risk_split = {
                "note": "Out-of-fold AUC pooled over repeats, by subset; 'without' = the classifier trained on the "
                        "measured-progress projects alone.",
                "measured_progress": {"n": int(keep.sum()), "auc": _auc(rv[keep], oof_prob[keep]),
                                      "loco_auc": _auc(rv[keep], loco_prob[keep]),
                                      "auc_without": _auc(T["risk"], base_prob),
                                      "loco_auc_without": _auc(T["risk"], base_loco)},
                "risk_only": {"n": int(risk_only.sum()), "auc": _auc(rv[risk_only], oof_prob[risk_only]),
                              "loco_auc": _auc(rv[risk_only], loco_prob[risk_only])},
            }
        spi_cols = [c for c in X.columns if c.startswith("spi_")]
        if not spi_cols:   # feature_set: all without EVM never happens, but stay safe
            spi_cols = list(X.columns[:1])
        spi_rand, spi_oof = _cv_regression(lambda: LinearModel("reg", signs=_signs()), X[spi_cols], T["time"], reps, folds, seed, extra=ex_t)
        spi_loco, spi_loco_oof = _cv_regression(lambda: LinearModel("reg", signs=_signs()), X[spi_cols], T["time"], 1, folds, seed, groups=groups, extra=ex_t)

        # ---- 95% bootstrap intervals (projects resampled, out-of-fold predictions kept) ----
        ci = {"method": "Percentile bootstrap, 2000 resamples of the scored projects, out-of-fold predictions; "
                        "95% interval. High-risk on the projects with measured progress.",
              "time_overrun": bootstrap_ci(T["time"], oof_time, "reg", seed=seed),
              "cost_overrun": bootstrap_ci(yc, oof_cost_part, "reg", seed=seed),
              "high_risk": bootstrap_ci(rv[keep], oof_prob[keep], "clf", seed=seed),
              "spi_only_linear": bootstrap_ci(T["time"], spi_oof, "reg", seed=seed),
              "leave_company_out": {"time_overrun": bootstrap_ci(T["time"], loco_time_oof, "reg", seed=seed),
                                    "cost_overrun": bootstrap_ci(yc, loco_cost_oof, "reg", seed=seed),
                                    "high_risk": bootstrap_ci(rv[keep], loco_prob[keep], "clf", seed=seed),
                                    "spi_only_linear": bootstrap_ci(T["time"], spi_loco_oof, "reg", seed=seed)}}

        # ---- the standard earned value formula: nothing is trained ------
        ev_col = [f"spi_{gate[1:]}"]
        ev_score, ev_pred = _cv_regression(EarnedValueModel, X[ev_col], T["time"], reps, folds, seed)
        ev_loco, _ = _cv_regression(EarnedValueModel, X[ev_col], T["time"], 1, folds, seed, groups=groups)
        ev_report = _earned_value_report(T["time"], df["time_overrun_pct"], ev_pred, loco_time_oof, groups,
                                         tcfg["high_risk_threshold_pct"])

        # ---- no-progress-report model (used when SPI is left blank) ------
        # The production random forest on everything except SPI and CPI. A linear model on
        # these inputs is no better than the median for an unseen contractor; the forest is.
        fb_cols = fallback_columns(X.columns)
        Xf, Xfc = X[fb_cols], Xc[fb_cols]
        fb_time, fb_oof = _cv_regression(_fb_reg, Xf, T["time"], reps, folds, seed, extra=ex_t, blend=True)
        fb_cost, fb_oof_cost = _cv_regression(_fb_reg, Xfc, yc, reps, folds, seed, extra=ex_c)
        fb_risk, _ = _cv_classification(_fb_clf, Xf, T["risk"], reps, folds, seed, extra=ex_r)
        fb_loco, fb_loco_oof = _cv_regression(_fb_reg, Xf, T["time"], 1, folds, seed, groups=groups, extra=ex_t, blend=True)
        fb_loco_risk, _ = _cv_classification(_fb_clf, Xf, T["risk"], 1, folds, seed, groups=groups, extra=ex_r)
        fq_lo, fq_hi = np.quantile(T["time"].to_numpy() - fb_oof, [0.10, 0.90])
        fc_lo, fc_hi = np.quantile(yc.to_numpy() - fb_oof_cost, [0.10, 0.90])
        _, fb_loco_cost_oof = _cv_regression(_fb_reg, Xfc, yc, 1, folds, seed, groups=groups[cmask], extra=ex_c)
        fb_new_time = _new_company_range(_fb_reg, Xf, T["time"], groups, seed, fb_loco_oof, (fq_lo, fq_hi), extra=ex_t, blend=True)
        fb_new_cost = _new_company_range(_fb_reg, Xfc, yc, groups[cmask], seed, fb_loco_cost_oof, (fc_lo, fc_hi), extra=ex_c)
        weights = [round(float(w), 6) for w in company_weights(groups)]

        def _new_company_meta(t, c):
            return {"time_interval_residuals": t["range"], "cost_interval_residuals": c["range"],
                    "time_residuals": [round(float(v), 2) for v in t["residuals"]], "weights": weights,
                    "time_coverage": t["coverage"]["new_company_range"], "cost_coverage": c["coverage"]["new_company_range"],
                    "n_projects": int(len(X)), "n_companies": t["coverage"]["n_companies"]}

        def _new_company_card(r):
            return {"interval_80pct_residuals": [round(v, 2) for v in r["range"]], "coverage": r["coverage"]}

        _fb_reg().fit(*blend_rows(*_with_extra(Xf, T["time"], ex_t), seed)).save_model(gdir / "time_noevm.json")
        _fb_reg().fit(*_with_extra(Xfc, yc, ex_c)).save_model(gdir / "cost_noevm.json")
        _fb_clf().fit(*_with_extra(Xf, T["risk"], ex_r)).save_model(gdir / "risk_noevm.json")

        # ---- final fits on every record ---------------------------------
        Xft, yft = _with_extra(X, T["time"], ex_t)
        if blend:
            Xft, yft = blend_rows(Xft, yft, seed)
        final_time = _time_reg(reg_params).fit(Xft, yft)
        final_cost = _reg().fit(*_with_extra(Xc, yc, ex_c))
        final_risk = _clf().fit(*_with_extra(Xr, T_risk, ex_r))
        final_time.save_model(gdir / "time.json")
        final_cost.save_model(gdir / "cost.json")
        final_risk.save_model(gdir / "risk.json")

        glob = global_explanation(final_time, X, df)
        (gdir / "shap_global.json").write_text(json.dumps(glob))
        meta = {"gate": gate, "label": gcfg["label"], "columns": list(X.columns),
                "time_interval_residuals": [float(q_lo), float(q_hi)],
                "time_residuals": [round(float(v), 2) for v in resid],
                "cost_interval_residuals": [float(c_lo), float(c_hi)],
                "new_company": _new_company_meta(new_time, new_cost),
                "time_params": reg_params, "n_train": int(len(X)), "n_train_cost": int(cmask.sum()),
                "fallback": {"columns": fb_cols,
                             "time_interval_residuals": [float(fq_lo), float(fq_hi)],
                             "cost_interval_residuals": [float(fc_lo), float(fc_hi)],
                             "new_company": _new_company_meta(fb_new_time, fb_new_cost)}}
        (gdir / "meta.json").write_text(json.dumps(meta, indent=2))

        card["gates"][gate] = {
            "label": gcfg["label"], "n_projects": int(len(X)), "n_encoded_columns": int(X.shape[1]),
            "time_overrun": {**_round(m_time), "baseline_median_mae": round(float(base_mae), 2),
                             "interval_80pct_residuals": [round(float(q_lo), 2), round(float(q_hi), 2)]},
            "cost_overrun": _round(m_cost),
            "high_risk": {**_round(m_risk), "n_projects": int(len(Xr)), "positives": int(T_risk.sum()),
                          "majority_class_accuracy": round(float(majority), 3),
                          **({"by_subset": risk_split} if risk_split else {})},
            "leave_company_out": {
                "time_overrun": {k: round(v["mean"], 3) for k, v in loco_time.items()},
                "cost_overrun": {k: round(v["mean"], 3) for k, v in loco_cost.items()},
                "high_risk_auc": round(loco_risk["auc"]["mean"], 3),
                "spi_only_linear": {k: round(v["mean"], 3) for k, v in spi_loco.items()},
                "time_range": _new_company_card(new_time),
                "cost_range": _new_company_card(new_cost),
            },
            "earned_value_formula": ev_report,
            "confidence_intervals_95": ci,
            "spi_only_linear": {k: round(v["mean"], 3) for k, v in spi_rand.items()},
            "no_progress_report": {
                "model": "random forest without SPI or CPI",
                "time_overrun": {**_round(fb_time),
                                 "interval_80pct_residuals": [round(float(fq_lo), 2), round(float(fq_hi), 2)]},
                "cost_overrun": _round(fb_cost),
                "high_risk": _round(fb_risk),
                "leave_company_out": {"time_overrun": {k: round(v["mean"], 3) for k, v in fb_loco.items()},
                                      "high_risk_auc": round(fb_loco_risk["auc"]["mean"], 3),
                                      "time_range": _new_company_card(fb_new_time),
                                      "cost_range": _new_company_card(fb_new_cost)},
            },
            "top_drivers": glob["ranking"][:8],
        }
        for col, vals in ((f"{gate}_time", oof_time.round(2)), (f"{gate}_cost", np.round(oof_cost, 2))):
            oof_rows[col] = np.nan
            oof_rows.loc[keep, col] = vals
        oof_rows[f"{gate}_prob"] = oof_prob.round(4)

        # ---- model comparison (for the report) --------------------------
        if compare:
            prod = {"linear": "Linear, core questions (production)",
                    "forest": "Random Forest, blended training rows (production)"}.get(model_kind(), "XGBoost (production)")
            hybrid = tcfg.get("time_model", "same") == "hybrid"
            if hybrid:
                prod = "SPI line + random forest on residuals, blended rows (production time model)"
            comparison.append(_comparison_row(gate, "Median baseline", {"mae": {"mean": base_mae, "std": 0}}, None))
            comparison.append(_comparison_row(gate, "Earned value formula (planned duration / SPI)", ev_score, None, ev_loco))
            comparison.append(_comparison_row(gate, prod, m_time, m_risk, loco_time, loco_risk))
            comparison.append(_comparison_row(gate, "Linear, SPI only", spi_rand, None, spi_loco))
            if hybrid and model_kind() == "forest":     # the previous production time model, same folds
                r, _ = _cv_regression(lambda: ForestModel("reg"), X, T["time"], reps, folds, seed, extra=ex_t, blend=True)
                rl, _ = _cv_regression(lambda: ForestModel("reg"), X, T["time"], 1, folds, seed, groups=groups, extra=ex_t, blend=True)
                comparison.append(_comparison_row(gate, "Random Forest, blended training rows (previous production)", r, None, rl))
            comparison.append(_comparison_row(gate, "Random forest, no SPI or CPI (fallback)",
                                              fb_time, fb_risk, fb_loco, fb_loco_risk))
            # the previous design: XGBoost on every survey answer
            Xall = encode(df, gate, feature_set="all")
            r, _ = _cv_regression(lambda: _xgb_reg(), Xall, T["time"], 1, folds, seed, extra=ex_t)
            c, _ = _cv_classification(lambda: _xgb_clf(), Xall, T["risk"], 1, folds, seed, extra=ex_r)
            rl, _ = _cv_regression(lambda: _xgb_reg(), Xall, T["time"], 1, folds, seed, groups=groups, extra=ex_t)
            cl, _ = _cv_classification(lambda: _xgb_clf(), Xall, T["risk"], 1, folds, seed, groups=groups, extra=ex_r)
            comparison.append(_comparison_row(gate, f"XGBoost, all {len(_fields_of(Xall))} answers", r, c, rl, cl))
            if model_kind() != "linear":      # keep the sign-constrained linear model in view as the simple baseline
                lin_r, lin_c = (lambda: LinearModel("reg", alpha=tcfg.get("linear", {}).get("alpha", 3.0), signs=dict(CORE_DIRECTION)),
                                lambda: LinearModel("clf", C=tcfg.get("linear", {}).get("C", 0.5), signs=dict(CORE_DIRECTION)))
                r, _ = _cv_regression(lin_r, X, T["time"], reps, folds, seed, extra=ex_t)
                c, _ = _cv_classification(lin_c, X, T["risk"], reps, folds, seed, extra=ex_r)
                rl, _ = _cv_regression(lin_r, X, T["time"], 1, folds, seed, groups=groups, extra=ex_t)
                cl, _ = _cv_classification(lin_c, X, T["risk"], 1, folds, seed, groups=groups, extra=ex_r)
                comparison.append(_comparison_row(gate, "Linear, core questions (sign-constrained)", r, c, rl, cl))
            if model_kind() != "xgboost":
                r, _ = _cv_regression(lambda: _xgb_reg(), X, T["time"], 1, folds, seed, extra=ex_t)
                c, _ = _cv_classification(lambda: _xgb_clf(), X, T["risk"], 1, folds, seed, extra=ex_r)
                rl, _ = _cv_regression(lambda: _xgb_reg(), X, T["time"], 1, folds, seed, groups=groups, extra=ex_t)
                cl, _ = _cv_classification(lambda: _xgb_clf(), X, T["risk"], 1, folds, seed, groups=groups, extra=ex_r)
                comparison.append(_comparison_row(gate, "XGBoost, core questions", r, c, rl, cl))
            for name, model in _alt_models("reg").items():
                if name == "Ridge regression" and model_kind() != "xgboost":
                    continue                      # a linear row is already in the table
                label = {"Ridge regression": "Linear (Ridge / Logistic)"}.get(name, name)
                if name == "Random Forest" and model_kind() == "forest":
                    label = "Random Forest, no blended rows"
                r, _ = _cv_regression(lambda: sklearn.base.clone(model), X, T["time"], 1, folds, seed, extra=ex_t)
                c_model = _alt_models("clf")[{"Ridge regression": "Logistic regression"}.get(name, name)]
                c, _ = _cv_classification(lambda: sklearn.base.clone(c_model), X, T["risk"], 1, folds, seed, extra=ex_r)
                # same unseen-company test as the production model, so every row is judged alike
                rl, _ = _cv_regression(lambda: sklearn.base.clone(model), X, T["time"], 1, folds, seed, groups=groups, extra=ex_t)
                cl, _ = _cv_classification(lambda: sklearn.base.clone(c_model), X, T["risk"], 1, folds, seed, groups=groups, extra=ex_r)
                comparison.append(_comparison_row(gate, label, r, c, rl, cl))
                if name == "Random Forest" and model_kind() != "forest":
                    # same forest with blended training rows (time model only; the classifier is unchanged)
                    r, _ = _cv_regression(lambda: sklearn.base.clone(model), X, T["time"], reps, folds, seed, extra=ex_t, blend=True)
                    rl, _ = _cv_regression(lambda: sklearn.base.clone(model), X, T["time"], 1, folds, seed, groups=groups, extra=ex_t, blend=True)
                    comparison.append(_comparison_row(gate, "Random Forest, blended training rows", r, None, rl))

    oof_rows.to_csv(out_dir / "oof_predictions.csv", index=False)
    if comparison:
        comp = pd.DataFrame(comparison)
        comp.to_csv(reports_dir() / "model_comparison.csv", index=False)
        card["model_comparison"] = comp.to_dict(orient="records")
    card["training_seconds"] = round(time.time() - started, 1)
    (out_dir / "model_card.json").write_text(json.dumps(card, indent=2))
    _figures(df, oof_rows)
    if verbose:
        for g, v in card["gates"].items():
            t, r = v["time_overrun"], v["high_risk"]
            lc = v["leave_company_out"]
            print(f"[{g}] time MAE {t['mae']['mean']:.1f} pts (median baseline {t['baseline_median_mae']:.1f}), "
                  f"R2 {t['r2']['mean']:.2f} | high-risk AUC {r['auc']['mean']:.3f}, F1 {r['f1']['mean']:.3f} | "
                  f"leave-company-out MAE {lc['time_overrun']['mae']:.1f}, R2 {lc['time_overrun']['r2']:.2f}, "
                  f"AUC {lc['high_risk_auc']:.3f}")
            ev, cov = v["earned_value_formula"], lc["time_range"]["coverage"]
            print(f"     earned value formula MAE {ev['score']['mae']:.1f}, too low on {ev['forecast_too_low']} of "
                  f"{ev['n_projects']} | 80% range held for an unseen company: {100 * cov['random_fold_range']:.0f}% with "
                  f"random-fold errors, {100 * cov['new_company_range']:.0f}% with unseen-company errors")
        print(f"Saved models to {out_dir}  ({card['training_seconds']} s)")
    return card


def _round(m: dict) -> dict:
    return {k: {"mean": round(v["mean"], 3), "std": round(v["std"], 3)} for k, v in m.items()}


def _comparison_row(gate, name, reg, clf, reg_loco=None, clf_loco=None):
    row = {"gate": gate, "model": name, "time_MAE": round(reg["mae"]["mean"], 2)}
    row["time_R2"] = round(reg["r2"]["mean"], 3) if "r2" in reg else None
    row["risk_AUC"] = round(clf["auc"]["mean"], 3) if clf else None
    row["risk_F1"] = round(clf["f1"]["mean"], 3) if clf else None
    row["loco_time_MAE"] = round(reg_loco["mae"]["mean"], 2) if reg_loco else None
    row["loco_time_R2"] = round(reg_loco["r2"]["mean"], 3) if reg_loco else None
    row["loco_risk_AUC"] = round(clf_loco["auc"]["mean"], 3) if clf_loco else None
    return row


def _fields_of(X: pd.DataFrame) -> set[str]:
    return {column_to_field(c) for c in X.columns}


def _dataset_summary(df: pd.DataFrame) -> dict:
    return {
        "n_projects": int(len(df)),
        "by_source": df["source_group"].value_counts().to_dict(),
        "hypothetical": int(df["is_hypothetical"].astype(bool).sum()),
        "by_status": df["status"].fillna("Unknown").value_counts().to_dict(),
        "by_type": df["project_type"].fillna("Unknown").value_counts().to_dict(),
        "time_overrun_pct": {k: round(float(v), 1) for k, v in
                             df["time_overrun_pct"].describe()[["mean", "50%", "min", "max"]].items()},
        "cost_overrun_pct": {k: round(float(v), 1) for k, v in
                             df["cost_overrun_pct"].describe()[["mean", "50%", "min", "max"]].items()},
    }


def load_model(path, kind: str):
    """Load a saved model of either family; the file says which it is."""
    import json as _json
    from pathlib import Path as _Path
    try:
        d = _json.loads(_Path(path).read_text())
    except ValueError:
        d = {}
    if isinstance(d, dict) and d.get("format") == "revive-linear-1":
        return LinearModel.from_dict(d)
    if isinstance(d, dict) and d.get("format") == HYBRID_FORMAT:
        return HybridModel.from_dict(d)
    if isinstance(d, dict) and d.get("format") == FOREST_FORMAT:
        return ForestModel.from_dict(d)
    m = xgb.XGBRegressor() if kind == "reg" else xgb.XGBClassifier()
    m.load_model(path)
    return m


def _figures(df: pd.DataFrame, oof: pd.DataFrame) -> None:
    """Static figures for the written report (reports/figures)."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:  # pragma: no cover
        return
    fig_dir = reports_dir() / "figures"
    for gate in load_config()["gates"]:
        if f"{gate}_time" not in oof:
            continue
        fig, ax = plt.subplots(figsize=(5, 5))
        y = oof["actual_time_overrun_pct"].clip(upper=load_config()["training"]["time_overrun_clip_pct"])
        ax.scatter(y, oof[f"{gate}_time"], s=18, alpha=0.7)
        lim = [min(y.min(), oof[f"{gate}_time"].min()) - 5, max(y.max(), oof[f"{gate}_time"].max()) + 5]
        ax.plot(lim, lim, "k--", lw=1)
        ax.set_xlabel("Actual time overrun (%)")
        ax.set_ylabel("Out-of-fold predicted overrun (%)")
        ax.set_title(f"{gate}: predicted vs actual (cross-validated)")
        fig.tight_layout()
        fig.savefig(fig_dir / f"{gate}_oof_scatter.png", dpi=160)
        plt.close(fig)
        try:
            X = encode(df, gate)
            model = load_model(models_dir() / gate / "time.json", "reg")
            base, sv = contributions(model, X)
            plt.figure()
            shap.plots.beeswarm(shap.Explanation(values=np.asarray(sv), base_values=np.full(len(X), base),
                                                 data=X.to_numpy(dtype=float), feature_names=list(X.columns)),
                                max_display=15, show=False)
            plt.tight_layout()
            plt.savefig(fig_dir / f"{gate}_shap_beeswarm.png", dpi=160)
            plt.close("all")
        except Exception as exc:  # pragma: no cover
            print(f"(skipped beeswarm figure: {exc})")


# ---------------------------------------------------------------------------
def sensitivity(verbose: bool = True) -> pd.DataFrame:
    """How much do the results depend on the data scope and on SPI/CPI?
    Answers the two examiner questions: 'what if you drop the hypothetical rows?'
    and 'is the model just reading SPI?'."""
    tcfg = load_config()["training"]
    base = load_clean()
    base = base[base["time_overrun_pct"].notna() & ~base["risk_only"]]
    scopes = {
        "Real completed projects (production)": dict(ongoing=False, hyp=False, evm=True),
        "Real projects incl. ongoing": dict(ongoing=True, hyp=False, evm=True),
        "All records incl. hypothetical": dict(ongoing=True, hyp=True, evm=True),
        "Real completed, SPI/CPI removed": dict(ongoing=False, hyp=False, evm=False),
    }
    rows = []
    for name, sc in scopes.items():
        df = base.copy()
        if not sc["ongoing"]:
            df = df[df["status"].eq("Completed")]
        if not sc["hyp"]:
            df = df[~df["is_hypothetical"].astype(bool)]
        df = df.reset_index(drop=True)
        T = targets(df)
        for gate in load_config()["gates"]:
            X = encode(df, gate)
            if not sc["evm"]:
                X = X[[c for c in X.columns if not c.startswith(("spi_", "cpi_"))]]
            r, _ = _cv_regression(lambda: _reg(), X, T["time"], 2, tcfg["cv_folds"], tcfg["random_state"])
            rl, _ = _cv_regression(lambda: _reg(), X, T["time"], 1, tcfg["cv_folds"], tcfg["random_state"],
                                   groups=company_groups(df))
            auc = None
            if 5 <= T["risk"].sum() <= len(T["risk"]) - 5:
                c, _ = _cv_classification(lambda: _clf(), X, T["risk"], 2, tcfg["cv_folds"], tcfg["random_state"])
                auc = round(c["auc"]["mean"], 3)
            rows.append({"scope": name, "gate": gate, "n": len(df),
                         "time_MAE": round(r["mae"]["mean"], 2), "time_R2": round(r["r2"]["mean"], 3),
                         "loco_time_MAE": round(rl["mae"]["mean"], 2), "loco_time_R2": round(rl["r2"]["mean"], 3),
                         "baseline_MAE": round(float(np.mean(np.abs(T["time"] - T["time"].median()))), 2),
                         "risk_AUC": auc})
    out = pd.DataFrame(rows)
    out.to_csv(reports_dir() / "sensitivity.csv", index=False)
    (models_dir() / "sensitivity.json").write_text(out.to_json(orient="records"))
    if verbose:
        print(out.to_string(index=False))
    return out
