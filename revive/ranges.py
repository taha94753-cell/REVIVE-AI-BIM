"""
The 80% range for a contractor the model has never seen.

Random folds leave projects of the same contractor on both sides of the split, so their errors are
smaller than the errors on a new contractor, and a range built from them is too narrow for one. Here
the range comes from leave-one-company-out errors, and every company counts equally whatever its number
of projects, because the question is "how wrong are we for the next company?", not "for the next project
of a company we know?".

The coverage reported for it is nested: to score company A, both the model and the range are built
without A (the errors come from leaving out each of the other companies in turn). With four company
groups this is a measured figure, not a guarantee.
"""
from __future__ import annotations

import numpy as np

LOW, HIGH = 0.10, 0.90


def company_weights(groups) -> np.ndarray:
    """One weight per project; every company's weights add up to the same total, and all to 1."""
    groups = np.asarray(groups)
    names, inverse, n = np.unique(groups, return_inverse=True, return_counts=True)
    return 1.0 / (n[inverse] * len(names))


def weighted_range(residuals, groups) -> tuple[float, float]:
    """10th and 90th percentile of the errors with every company counted equally."""
    r, w = np.asarray(residuals, float), company_weights(groups)
    order = np.argsort(r, kind="stable")
    cum = np.cumsum(w[order])
    pick = [min(int(np.searchsorted(cum, q - 1e-9)), len(r) - 1) for q in (LOW, HIGH)]
    return float(r[order][pick[0]]), float(r[order][pick[1]])


def holds(y, pred, lo, hi) -> np.ndarray:
    """Whether each actual value fell inside forecast + (lo, hi)."""
    e = np.asarray(y, float) - np.asarray(pred, float)
    return (e >= lo) & (e <= hi)


def nested_holds(loco_predict, y, groups, loco_pred) -> np.ndarray:
    """Whether the range held for each project when its company was kept out of the range as well.
    loco_predict(rows) must return leave-one-company-out forecasts within those rows only."""
    y, groups, loco_pred = np.asarray(y, float), np.asarray(groups), np.asarray(loco_pred, float)
    ok = np.zeros(len(y), bool)
    for company in np.unique(groups):
        rest, held = np.flatnonzero(groups != company), groups == company
        lo, hi = weighted_range(y[rest] - loco_predict(rest), groups[rest])
        ok[held] = holds(y[held], loco_pred[held], lo, hi)
    return ok


def share_by_company(ok, groups) -> dict:
    groups = np.asarray(groups)
    return {str(c): round(float(ok[groups == c].mean()), 3) for c in np.unique(groups)}
