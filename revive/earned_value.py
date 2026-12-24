"""
The standard earned value forecast, kept as the benchmark the trained model has to beat.

    forecast duration = planned duration / SPI      ->   overrun % = (1 / SPI - 1) x 100

It needs no training data, so it is what a planner would use without REVIVE. The model comparison
scores it on the same projects as every other row, and the forecast sheet shows it beside the model's
figure. A blank SPI is filled with the training fold's median SPI, so the row covers the same projects.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

FORMULA = "planned duration / SPI"


def formula_overrun(spi) -> float | None:
    """Time overrun (%) by the formula, or None when there is no usable SPI."""
    try:
        spi = float(spi)
    except (TypeError, ValueError):
        return None
    return (1 / spi - 1) * 100 if np.isfinite(spi) and spi > 0 else None


class EarnedValueModel:
    """The formula behind the same fit/predict interface as the trained models. Expects one SPI column."""

    def fit(self, X: pd.DataFrame, y=None) -> "EarnedValueModel":
        self.median_ = float(np.nanmedian(X.iloc[:, 0].to_numpy(float)))
        return self

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        spi = X.iloc[:, 0].to_numpy(float)
        return (1 / np.where(np.isnan(spi), self.median_, spi) - 1) * 100
