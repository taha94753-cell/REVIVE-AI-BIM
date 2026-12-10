"""
Data ingestion: raw survey workbook  ->  anonymised, cleaned, human-readable CSV.

What happens here, in order
  1. Columns are recognised by their survey code ("B12 –", "D2_q1 –", "[G4 ...]"),
     so re-worded question text or a new Google Forms export still loads.
  2. Personal / identifying data is dropped: timestamps, consent text, e-mail
     contacts, city names and the private project-code key. Each row gets a
     neutral id (PRJ-001 ...). Only the source group (C01, EXT, SYN ...) is kept
     so the model card can report data provenance honestly.
  3. Every answer is mapped onto the canonical option list in schema.py.
     Answers that do not match are reported, never silently guessed.
  4. Targets are derived from dates and costs:
        time_overrun_pct = (actual duration / planned duration - 1) x 100
        cost_overrun_pct = (final cost / original cost - 1) x 100
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import pandas as pd

from .config import load_config, path, reports_dir
from .scheduling import DAYS_PER_MONTH
from .schema import CAUSE_FAMILY, FIELD_BY_KEY, FIELDS, match_option, norm, option_labels

CODE_RE = re.compile(r"^\s*([A-Z]\d+[a-z]?(?:_q1|_tot)?)\s*[\u2013\u2014-]")
GCODE_RE = re.compile(r"\[(G\d+)\b")

CAUSE_OPTIONS = ["Payment delays", "Design changes / incomplete drawings", "Material shortage or price",
                 "Labour issues", "Weather", "Contractor management", "Client decision-making",
                 "Regulatory / approvals", "Land acquisition / right of way", "Funding release",
                 "No significant delay"]


def _code_for(col: str) -> str | None:
    col = str(col)
    if col.strip().lower() == "project code":
        return "project_code"
    m = GCODE_RE.search(col)
    if m:
        return m.group(1)
    m = CODE_RE.match(col)
    return m.group(1) if m else None


def read_raw(file: str | Path | None = None, sheet: str | None = None) -> pd.DataFrame:
    cfg = load_config()["data"]
    file = Path(file) if file else path(cfg["raw_file"])
    xl = pd.ExcelFile(file)
    sheet = sheet or cfg.get("raw_sheet")
    if sheet not in xl.sheet_names:
        sheet = xl.sheet_names[0]
    raw = xl.parse(sheet)
    rename, seen = {}, set()
    for col in raw.columns:
        code = _code_for(col)
        if code and code not in seen:
            rename[col] = code
            seen.add(code)
    df = raw[list(rename)].rename(columns=rename)
    df = df.dropna(how="all")
    return df.reset_index(drop=True)


def _to_date(s):
    return pd.to_datetime(s, errors="coerce")


def _num(s):
    return pd.to_numeric(s, errors="coerce")


def clean(raw: pd.DataFrame, id_prefix: str = "PRJ") -> tuple[pd.DataFrame, dict]:
    out = pd.DataFrame(index=raw.index)
    out["project_id"] = [f"{id_prefix}-{i + 1:03d}" for i in range(len(raw))]
    codes = raw["project_code"].astype(str) if "project_code" in raw else pd.Series([""] * len(raw))
    grp = codes.str.extract(r"^([A-Z]+\d*)", expand=False).fillna("UNCODED")
    out["source_group"] = grp.replace("NA", "UNCODED")
    out["is_hypothetical"] = out["source_group"].eq("SYN")
    out["info_source"] = raw.get("A7")
    out["respondent_role"] = raw.get("A1")

    quality: dict = {"rows": int(len(raw)), "unmatched_answers": {}, "missing_by_field": {}}

    c1, c2, c4 = (_to_date(raw.get(k)) for k in ("C1", "C2", "C4"))
    planned_days = (c2 - c1).dt.days
    actual_days = (c4 - c1).dt.days

    for f in FIELDS:
        key, code = f["key"], f["code"]
        if key == "planned_months":
            out[key] = (planned_days / DAYS_PER_MONTH).round(1)
            continue
        col = raw.get(code)
        if col is None:
            out[key] = np.nan
            quality["missing_by_field"][key] = int(len(raw))
            continue
        if f["kind"] == "number":
            vals = _num(col)
            if key in ("floor_area_m2", "storeys", "length_km"):
                vals = vals.fillna(0.0)
            out[key] = vals
        else:
            labels = col.map(lambda v: match_option(f, v))
            bad = sorted({str(v) for v, lab in zip(col, labels) if lab is None and norm(v)})
            if bad:
                quality["unmatched_answers"][key] = bad
            out[key] = labels
        quality["missing_by_field"][key] = int(pd.isna(out[key]).sum())

    # descriptive-only survey items
    for g in CAUSE_FAMILY:
        out[g] = _num(raw.get(g)) if g in raw else np.nan          # "NE" (not experienced) -> NaN
    if "D10" in raw:
        fake = {"key": "d10", "kind": "category", "options": CAUSE_OPTIONS}
        out["main_delay_cause"] = raw["D10"].map(lambda v: match_option(fake, v) or ("Other / multiple causes" if norm(v) else None))
    out["status"] = raw.get("C5")
    out["award_year"] = _num(raw.get("B8b"))
    out["eot_months"] = _num(raw.get("C3"))

    # targets
    out["actual_months"] = (actual_days / DAYS_PER_MONTH).round(1)
    with np.errstate(divide="ignore", invalid="ignore"):
        out["time_overrun_pct"] = ((actual_days / planned_days) - 1.0) * 100.0
        c6, c7 = _num(raw.get("C6")), _num(raw.get("C7"))
        out["cost_overrun_pct"] = (c7 / c6 - 1.0) * 100.0
        out["original_cost_pkr_m"] = c6
    out.loc[planned_days <= 0, "time_overrun_pct"] = np.nan
    # A terminated contract has no completion outcome: its "completion" date is the
    # termination date, which would read as finishing early. Exclude it from the targets.
    terminated = out["status"].astype(str).str.strip().str.lower().eq("terminated")
    out.loc[terminated, ["time_overrun_pct", "cost_overrun_pct"]] = np.nan
    quality_terminated = int(terminated.sum())
    out["time_overrun_pct"] = out["time_overrun_pct"].round(2)
    out["cost_overrun_pct"] = out["cost_overrun_pct"].round(2)

    quality["rows_with_time_target"] = int(out["time_overrun_pct"].notna().sum())
    quality["rows_with_cost_target"] = int(out["cost_overrun_pct"].notna().sum())
    quality["source_groups"] = out["source_group"].value_counts().to_dict()
    quality["status"] = out["status"].value_counts(dropna=False).rename(str).to_dict() if "status" in out else {}
    quality["hypothetical_rows"] = int(out["is_hypothetical"].sum())
    quality["terminated_excluded_from_targets"] = quality_terminated
    return out, quality


def ingest(file: str | Path | None = None, sheet: str | None = None, save: bool = True) -> tuple[pd.DataFrame, dict]:
    raw = read_raw(file, sheet)
    df, quality = clean(raw)
    if save:
        dest = path(load_config()["data"]["clean_file"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(dest, index=False)
        (reports_dir() / "data_quality.json").write_text(json.dumps(quality, indent=2, default=str))
    return df, quality


def load_clean() -> pd.DataFrame:
    """The cleaned survey table plus, when present, the extra scenario rows
    (data.extra_scenarios_file) and the company returns (data.company_returns_file).
    Scenario rows are always flagged hypothetical: they can train a model but are
    never scored as real projects. Company returns are real completed projects
    without a measured SPI or CPI, flagged risk_only (see read_company_return)."""
    cfg = load_config()["data"]
    df = pd.read_csv(path(cfg["clean_file"]))
    extra = cfg.get("extra_scenarios_file")
    if extra and path(extra).exists():
        more = pd.read_csv(path(extra))
        more["is_hypothetical"], more["source_group"] = True, "SYN"
        df = pd.concat([df, more[~more["project_id"].isin(df["project_id"])]], ignore_index=True)
    returns = cfg.get("company_returns_file")
    if returns and path(returns).exists():
        more = pd.read_csv(path(returns))
        more["is_hypothetical"], more["risk_only"] = False, True
        df = pd.concat([df, more[~more["project_id"].isin(df["project_id"])]], ignore_index=True)
    df["risk_only"] = df["risk_only"].fillna(False).astype(bool) if "risk_only" in df else False
    return df


# ---------------------------------------------------------------------------
# Company returns: one contractor's portfolio workbook ("<CODE>_Construction_Data_Complete.xlsx",
# sheets "Survey Data" and "Project Data"), a different layout from the survey form.
# Their SPI/CPI sheet is back-calculated from the final outcome, so it is never read
# (outcome leakage). Funding, how the duration was set and value certified are not in
# the return, and the 1-5 design-completeness rating is a different question from
# design status at award, so those inputs stay blank rather than being guessed.
_RET_BANDS = {
    "variations_q1": ("Variation Orders to 25% Progress (No.)", [0, 3, 6, 10]),
    "rfis_q1": ("Design Changes / RFIs to 25% Progress (No.)", [0, 5, 15, 30]),
    "late_payments_q1": ("IPC Paid >30 Days Late (25%)", [0, 2, 5, 10]),
    "material_events_q1": ("Material Shortage Events (25%)", [0, 2, 5, 10]),
    "weather_days_q1": ("Working Days Lost to Weather (25%)", [0, 10, 30, 60]),
}
_RET_RATINGS = {"labour_q1": "D6 Labour Availability", "subcontractor_q1": "D7 Subcontractor Performance"}
_RET_TYPE = {"highway / infrastructure": "Highway", "bridge / civil structure": "Bridge",
             "industrial / infrastructure": "Industrial"}
_RET_CONTRACT = {"item-rate / sub-contract": "Item-rate", "epc / item-rate": "EPC",
                 "design-build / lump-sum": "Design-build"}
_RET_CLIENT = {"private": "Private", "public / donor-funded": "Donor-funded"}   # "Public" alone is ambiguous
_RET_PLACE = {"rawalpindi": "Punjab", "lahore": "Punjab", "multan": "Punjab", "faisalabad": "Punjab",
              "karachi": "Sindh", "port qasim, karachi": "Sindh", "quetta": "Balochistan",
              "peshawar": "Khyber Pakhtunkhwa", "islamabad": "Islamabad Capital Territory"}


def _sheet_table(file, sheet: str) -> pd.DataFrame:
    raw = pd.read_excel(file, sheet, header=None)
    head = raw.index[raw.astype(str).eq("Project Name & Location").any(axis=1)][0]
    t = raw.iloc[head + 1:].copy()
    t.columns = [re.sub(r"\s+", " ", str(c)).strip() for c in raw.iloc[head]]
    t = t.loc[:, ~pd.Index(t.columns).duplicated()]
    return t[t["Project Name & Location"].astype(str).str.contains(r"\bProject \d", regex=True)].reset_index(drop=True)


def read_company_return(file: str | Path, code: str | None = None) -> pd.DataFrame:
    """One company return -> rows in the clean-table layout, flagged risk_only."""
    code = code or Path(file).stem.split("_")[0].split("-")[-1].upper()
    s, p = _sheet_table(file, "Survey Data"), _sheet_table(file, "Project Data")
    if list(s["Project Name & Location"]) != list(p["Project Name & Location"]):
        raise ValueError(f"{file}: Survey Data and Project Data list different projects")
    f = FIELD_BY_KEY
    start, due, done = (_to_date(s[c]) for c in ("Project Start (Month-Year)", "Contract Completion Date",
                                                  "Date of Substantial Completion / Handover"))
    planned, actual = (due - start).dt.days, (done - start).dt.days
    place = s["Project Name & Location"].astype(str).str.extract(r"\(([^)]*)\)\s*$", expand=False).str.strip()
    out = pd.DataFrame({
        "project_id": [f"{code}-{i + 1:02d}" for i in range(len(s))],
        "source_group": code, "is_hypothetical": False, "risk_only": True,
        "info_source": "Company records", "respondent_role": s["Survey Respondent Role"],
        "project_type": [match_option(f["project_type"], _RET_TYPE.get(norm(v), v)) for v in s["Project Type"]],
        "contract_type": [match_option(f["contract_type"], _RET_CONTRACT.get(norm(v), v)) for v in p["B2 Contract Type"]],
        "client_sector": [_RET_CLIENT.get(norm(v)) for v in s["Client Sector"]],
        "province": [match_option(f["province"], _RET_PLACE.get(norm(v), v)) for v in place],
        "contract_value": [match_option(f["contract_value"], v) for v in p["B3 Budget Range"]],
        "planned_months": (planned / DAYS_PER_MONTH).round(1),
        "floor_area_m2": 0.0, "storeys": 0.0, "length_km": 0.0,
        "pec_category": [match_option(f["pec_category"], str(v)[:3]) for v in s["PEC Registration Category"]],
    })
    for key, (col, edges) in _RET_BANDS.items():
        labels = option_labels(f[key])
        out[key] = [labels[int(np.searchsorted(edges, v))] if pd.notna(v) else None for v in _num(s[col])]
    for key, col in _RET_RATINGS.items():
        labels = option_labels(f[key])
        out[key] = [labels[int(round(v)) - 1] if pd.notna(v) else None for v in _num(s[col])]
    oc, fc = _num(s["Original Contract Cost (PKR M)"]), _num(s["Final Project Cost (PKR M)"])
    out["status"] = s["Project Status"].astype(str).str.strip()
    out["award_year"] = _to_date(s["Contract Award (Month-Year)"]).dt.year
    out["eot_months"] = (_num(s["Total EOT Granted (Days)"]) / DAYS_PER_MONTH).round(1)
    out["actual_months"] = (actual / DAYS_PER_MONTH).round(1)
    out["time_overrun_pct"] = ((actual / planned - 1.0) * 100.0).round(2)
    out["cost_overrun_pct"] = ((fc / oc - 1.0) * 100.0).round(2)
    out["original_cost_pkr_m"] = oc
    out.loc[~out["status"].str.lower().eq("completed"), ["time_overrun_pct", "cost_overrun_pct"]] = np.nan
    return out


def ingest_returns(files, save: bool = True) -> pd.DataFrame:
    """Company returns -> data/processed (data.company_returns_file). Pass FILE=CODE to give
    the company a neutral code (C04 ...), as the survey data does; the key stays private.
    Rows that repeat a
    project already in the clean table (same original cost, cost overrun, planned and
    actual months)
    are dropped."""
    parts = [str(f).rsplit("=", 1) if "=" in str(f) else (f, None) for f in files]
    df = pd.concat([read_company_return(f, code) for f, code in parts], ignore_index=True)
    known = pd.read_csv(path(load_config()["data"]["clean_file"]))
    key = ["original_cost_pkr_m", "cost_overrun_pct", "planned_months", "actual_months"]
    seen = set(map(tuple, known[key].round(1).itertuples(index=False)))
    df = df[[tuple(r) not in seen for r in df[key].round(1).itertuples(index=False)]].reset_index(drop=True)
    if save:
        df.to_csv(path(load_config()["data"]["company_returns_file"]), index=False)
    return df
