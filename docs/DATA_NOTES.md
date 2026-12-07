# Data notes — read before quoting any number

## What the workbook contains (122 rows)

| Group | Rows | Notes |
|---|---|---|
| Contractor A records (C01) | 26 | project records |
| Contractor B records (C02) | 26 | project records; includes one terminated contract |
| Contractor C records (C03) | 24 | project records |
| External sources (EXT) | 12 | |
| **Hypothetical scenarios (SYN)** | **32** | coded SYN-01 to SYN-32 in the private key sheet; all "still ongoing"; disclose them |
| Uncoded | 2 | one has no completion date |

- **120 rows are used for training**: 81 completed and 39 still ongoing (for these the "completion" is a reported forecast).
- Excluded from the targets:
  - one row with no completion date;
  - one **terminated** contract (PRJ-052). Its termination date read as "finished 40% early". Leaving it in cut the completed-only R² from about 0.65 to 0.26.
- 89% of projects overran by more than 10%. A yes/no "delayed" label would be meaningless. REVIVE predicts the size of the overrun, plus the probability of exceeding 40%.

## Findings that shape the design
1. **Contract data alone does not predict overrun.** Cross-validated R² was about −0.1. REVIVE therefore forecasts at 25% and 50% of contract time.
2. **SPI at 75% looks back-calculated from the outcome.** Spearman correlation with final overrun is −0.985, so it is excluded.
3. **The hypothetical rows are unusually easy to predict.** Their SPI at 25% correlates −0.97 with the final overrun, against about −0.5 for contractors B and C. Within-group R² is 0.92. They raise the headline score; they do not lower it.
4. **Within-company overruns are very uniform.** Contractor C: standard deviation 6 points. R² is low inside such groups even though the error (about 4 points) is small, because there is little variation to explain.

## Production setting (from October 2026)

The examiner's question was fair: *can a model be trained on this kind of data?*
The answer after re-testing is **yes, but only a small one, and only on the
real completed projects**. Three changes follow from the evidence below.

1. **Train on the 81 real completed projects only.** The 32 hypothetical rows are
   made up and unusually easy to predict, and the 7 real ongoing projects have a
   reported forecast instead of an outcome. Both stay in the dataset, labelled,
   and the app scores them out-of-sample in the Benchmark sheet.
2. **Ask 10 questions at 25% and 13 at 50% instead of 36** (`schema.CORE_KEYS`).
   Every one comes from the contract or the monthly progress report.
3. **Use a regularised linear model** (ridge for time and cost, logistic for high
   risk) instead of XGBoost. Its explanation is exact: coefficient x standardised
   answer, which is the SHAP value of a linear model.
4. **Keep every effect on the side engineering sense allows** (`schema.CORE_DIRECTION`):
   a free fit on 81 correlated records said complete drawings and a better CPI
   *add* delay. The constrained fit sets such effects to zero instead. It costs a
   little on random folds and improves the leave-one-company-out R² (0.43 to 0.50
   at 25%, 0.71 to 0.74 at 50%). CPI and design status end up with zero effect on
   time; they still drive the cost forecast.

### How it was tested
- **Repeated 5-fold** cross-validation (5 folds x 3 repeats), as before.
- **Leave-one-company-out (LOCO)**: train on three of Contractor A, B, C and the
  external group, predict the fourth. Random folds put a contractor's projects on
  both sides of the split, so they flatter any model that learns a contractor's
  habits. LOCO answers "will it work for a company it has never seen?".
- Baselines: always guess the median, and a linear model on **SPI alone**.

### Results on the 81 real completed projects (time overrun, percentage points)

| At | Model | MAE | R² | LOCO MAE | LOCO R² | High-risk AUC | LOCO AUC |
|---|---|---|---|---|---|---|---|
| 25% | Median guess | 9.75 | — | — | — | — | — |
| 25% | **Linear, 10 core questions, sign-constrained (production)** | **6.37** | **0.81** | **7.49** | **0.50** | **0.88** | **0.86** |
| 25% | Linear, SPI only | 6.81 | 0.74 | 7.55 | 0.58 | — | — |
| 25% | XGBoost, all 33 answers (old design) | 6.28 | 0.64 | 7.83 | 0.28 | 0.80 | 0.75 |
| 25% | XGBoost, core questions | 6.57 | 0.63 | 7.73 | 0.29 | 0.82 | 0.82 |
| 25% | Random Forest, core questions | 5.96 | 0.67 | 7.00 | 0.36 | 0.90 | 0.89 |
| 25% | SVM (RBF), core questions | 6.90 | 0.25 | 7.76 | 0.08 | 0.84 | 0.82 |
| 50% | Median guess | 9.75 | — | — | — | — | — |
| 50% | **Linear, 13 core questions, sign-constrained (production)** | **4.23** | **0.91** | **5.20** | **0.74** | **0.91** | **0.89** |
| 50% | Linear, SPI only | 3.99 | 0.91 | 4.56 | 0.83 | — | — |
| 50% | XGBoost, all 36 answers (old design) | 5.27 | 0.77 | 6.99 | 0.35 | 0.88 | 0.87 |
| 50% | XGBoost, core questions | 4.72 | 0.79 | 6.59 | 0.38 | 0.89 | 0.88 |
| 50% | Random Forest, core questions | 4.53 | 0.73 | 6.34 | 0.38 | 0.92 | 0.91 |
| 50% | SVM (RBF), core questions | 6.41 | 0.17 | 7.31 | 0.11 | 0.85 | 0.87 |

Cost overrun (linear, core questions): R² **0.16** at 25% (MAE 4.4 points) and
**0.81** at 50% (MAE 2.4 points). **The 25% cost forecast is barely better than
guessing the average and must be presented as indicative only.** The old 0.82 came from the
hypothetical rows.

### What this means (say it this way in the defence)
- **On this data, a small model on the progress-report signals beats a big model
  on every survey answer.** More questions added noise, not skill, and the old
  XGBoost set collapses on an unseen contractor (LOCO R² 0.28 at 25%, 0.35 at 50%).
- **SPI carries most of the signal.** SPI alone transfers to a new contractor
  slightly better than the 10/13-question model (LOCO R² 0.58 vs 0.50 at 25%,
  0.83 vs 0.74 at 50%). The other
  questions help inside a contractor and give the explanation its reasons (late
  IPCs, how the duration was set, design status), but they do not yet transfer.
  With only four company groups this comparison is itself noisy.
- **Random Forest is the honest runner-up, not a clear loser.** On an unseen
  contractor it ranks high-risk projects slightly better (LOCO AUC 0.89 vs 0.86 at
  25%, 0.91 vs 0.89 at 50%) and has a lower error at 25% (7.0 vs 7.5 points). But
  it explains far less of the variation in overrun (LOCO R² 0.36 vs 0.50 at 25%,
  0.38 vs 0.74 at 50%) and is worse at 50% (6.3 vs 5.2 points), and it has no exact
  per-answer explanation. The linear model stays in production for the time and
  cost forecasts; the AUC gap is small enough to sit inside the noise of four
  company groups. SVM is the weakest model on every measure.
- **The high-risk classifier transfers well** (LOCO AUC 0.86 at 25%, 0.89 at 50%):
  "will this project overrun by more than 40%?" is the most dependable output.
- Old headline figures (R² 0.77/0.81 on all 120 records) were inflated by the
  hypothetical rows and by random folds. Do not quote them.

### Robustness (`python -m revive train --sensitivity`, linear core model)

| Data used | At | n | MAE | LOCO MAE | R² | LOCO R² | AUC |
|---|---|---|---|---|---|---|---|
| Real completed projects (production) | 25% | 81 | 6.31 | 7.49 | 0.81 | 0.50 | 0.88 |
| Real completed projects (production) | 50% | 81 | 4.25 | 5.20 | 0.91 | 0.74 | 0.91 |
| Real projects incl. ongoing | 25% | 88 | 8.77 | 9.14 | 0.70 | 0.69 | 0.90 |
| Real projects incl. ongoing | 50% | 88 | 6.97 | 8.38 | 0.79 | 0.77 | 0.92 |
| All records incl. hypothetical | 25% | 120 | 7.00 | 9.00 | 0.78 | 0.70 | 0.92 |
| All records incl. hypothetical | 50% | 120 | 6.28 | 8.38 | 0.83 | 0.77 | 0.93 |
| Real completed, SPI/CPI removed | 25% | 81 | 8.01 | 9.89 | 0.69 | 0.32 | 0.84 |
| Real completed, SPI/CPI removed | 50% | 81 | 7.19 | 8.86 | 0.75 | 0.42 | 0.86 |

### Limits that remain
- 81 projects from three contractors plus a few external records. That is a
  pilot study, not a model for the industry.
- 33 records mix project records with recall. SPI at 75% was already found to
  be back-calculated; SPI at 25% for Contractor A correlates −0.92 with the
  final overrun (Contractor C: −0.58), which should be checked against records.
- The way to stronger claims is more completed projects from more companies,
  scored with `evaluate` before they are merged.

## Earlier setting (kept for the record)
The first version trained XGBoost on all 120 records (incl. hypothetical and
ongoing) with all answers, validated with random folds only. Its figures:
MAE 6.79 / R² 0.765 at 25% and MAE 5.86 / R² 0.810 at 50%; AUC 0.907 / 0.943.

## What was tried to raise R² (and did not help)
All tested under the same repeated cross-validation:
- **Engineered features** (SPI drop 25→50%, value-certified gap, CPI−SPI gap): +0.00 to +0.01.
- **Monotone constraints on SPI/CPI**: −0.01 to +0.01.
- **Log-transformed target**: +0.03 at 25% on completed projects, but −0.03 to −0.12 elsewhere.

None was adopted. The remaining gains are in the data, not the model:
- more completed projects with a wide spread of outcomes;
- complete SPI/CPI records (PRJ-121 has none and is the worst-predicted completed project);
- checking the extreme external records (PRJ-084: 222% overrun).

## Next data step
Collect completed projects and score them before merging:

    python -m revive evaluate --file data/raw/new_projects.xlsx


## November 2026: augmentation and the no-progress-report model

1. **Hypothetical rows now train, and are still never scored.** With
   `training.augment_with_hypothetical: true` the 32 SYN rows join the training
   side of every cross-validation fold and the final fit. The scored set is
   unchanged: the 81 real completed projects. The rows keep their flag in the
   dataset and the app. Effect on the linear model: better at 25% (unseen
   company MAE 7.49 to 7.09), mixed at 50% (unseen company MAE 5.20 to 5.43,
   high-risk AUC 0.913 to 0.890). Set the switch to false to go back.
2. **No SPI, no problem.** Many contractors do not keep earned-value records.
   When SPI is blank the app now uses a random forest trained without SPI or
   CPI instead of imputing an average SPI. A linear model on those inputs is no
   better than the median for an unseen contractor (MAE 9.9 against 9.75); the
   forest is (see `no_progress_report` in the model card). It is weaker than
   the standard model and the app says so on the forecast.
3. **Blended training rows (mixup) for the tree models.** `training.blend` adds
   rows that are weighted averages of two projects of the same training fold,
   drawn more often from large overruns. They are made inside each fold, so no
   held-out project leaks, and they are never scored. Random-fold R2 of the
   forests rises sharply (Random Forest 0.71 to 0.90 at 25%, 0.81 to 0.93 at
   50%; no-progress-report forest 0.64 to 0.86 and 0.71 to 0.87). The
   unseen-company R2 hardly moves (0.46 to 0.49 and 0.59 to 0.63; fallback 0.35
   to 0.38 and 0.44 to 0.38). Read that gap as: the gain is knowledge of
   contractors already in the data, not of a new one. Always quote both. The
   linear model gets worse with blended rows and does not use them.
4. **45 extra scenario rows (`SCN-*`).** A workbook of 45 further projects arrived on
   14 November 2026. Its origin could not be verified (written by a script minutes
   before it was sent, project types spread evenly across all seven types, seven
   overruns above 100% against two in the 81 real projects), so the rows are kept in
   `data/processed/scenarios_extra.csv` and always loaded as hypothetical. 36 have an
   outcome and join the training side. Effect, measured on the 81 real projects:
   unseen-company R2 rises (linear 0.60 to 0.68 at 25%, 0.76 to 0.79 at 50%; Random
   Forest 0.46 to 0.63 and 0.59 to 0.78), while the typical error gets worse in places
   (linear 50% MAE 4.22 to 5.01; no-progress-report forest 5.34 to 7.02 and 5.46 to
   6.35). Remove `data.extra_scenarios_file` from config.yaml and retrain to undo.
5. **Production time model: SPI line + random forest on its residuals** (`training.time_model: hybrid`,
   `forest.HybridModel`; cost and high-risk stay random forests, `training.model: forest`). A
   sign-constrained line on SPI (direction from `schema.CORE_DIRECTION`) carries the forecast and a
   forest on every core answer corrects what the line misses; trained without blended rows. Why: the
   previous blended forest could not forecast past the overruns it had seen, and on an unseen
   contractor it lost to SPI alone. Scored on the 81 real projects (model card, December 2026):
   - 25%: unseen contractor MAE 6.84, RMSE 10.13, R2 0.74 (previous forest 6.07, 11.98, 0.64; SPI alone
     6.50, 10.24, 0.74). Random folds MAE 5.17, R2 0.85 (previous forest 4.30, 0.92). At 25% the gain is
     in the large misses (RMSE) only; the typical error on random folds is worse, and SPI alone is about
     as good for an unseen contractor.
   - 50%: unseen contractor MAE 3.86, RMSE 6.29, R2 0.90 (previous forest 5.16, 10.31, 0.73; SPI alone
     3.76, 7.60, 0.86). Random folds MAE 3.25, R2 0.94 (previous 3.60, 0.94).
   - Without the scenario rows the hybrid keeps most of its unseen-contractor R2 (0.68 at 25%, 0.87 at
     50%); the previous forest fell to 0.28 and 0.38. The hybrid depends far less on unverified rows.
   Explanations stay exact and additive: the line's contribution is added to SPI's TreeSHAP value.
   The forest part has no direction constraints, so a non-SPI answer can occasionally push the forecast
   the unexpected way; read the explanation before acting on it.
