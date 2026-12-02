"""
Bill of quantities (BOQ): read the priced BOQ, link its items to schedule activities, and turn the
linked amounts into (1) each activity's budget, so progress can be weighted by cost, and (2) each
activity's crash cost per day, so the recovery plan prices acceleration from the contract's own rates.

Reading (.xlsx or .csv)
  * Every sheet is a bill. On each sheet the header row is found in the first 40 rows: it needs a
    description column, a quantity column and a rate or amount column. Sheets without a quantity column
    (bill summaries, grand summary) are skipped, so a summary is never counted twice.
  * Item rows carry a quantity and a rate, or an amount (lump sums). Amount = quantity x rate when the
    amount is blank; when both are given the file's amount is used and a mismatch over 1 % is reported.
  * Rows that are headings, totals, carried or brought forward are skipped and counted.
  * Optional columns: "Activity" (one or more schedule activity ids, "A06;A08") and "Labour and plant %"
    (the share of the rate that is labour and plant, from the rate analysis).
  * .xlsx is read with openpyxl in read-only mode, which parses the workbook XML through defusedxml.

Linking items to activities
  * An activity id in the file is used as given (source "file").
  * Otherwise REVIVE suggests the best match by construction keywords (excavation, RCC, slab, masonry ...).
    Several equally good matches (the same slab on every floor) all get the item. A suggestion counts
    only after a person accepts it (source "confirmed"); until then it is shown but not used.
  * An item linked to several activities is split between them in proportion to their durations.

Crash cost (assumptions in config.yaml, marked VERIFY)
  Accelerating activity i by y days means doing the share y / d_i of its labour and plant work on
  overtime, extra shifts or extra crews, which costs `acceleration_premium` more than the BOQ rate:
      crash cost per day_i = labour-and-plant amount_i x premium / d_i
  Materials cost the same however fast they are placed, so only the labour-and-plant share is priced.
  The labour-and-plant share comes from the item's own column, else from the activity's trade, else the default.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import datetime
from pathlib import Path

from .config import load_config

HEAD_SCAN = 40
SKIP_WORDS = ("total", "carried forward", "carried to", "brought forward", "b/f", "c/f", "summary", "sub total")
COLS = {
    "no": ("item no", "item", "s no", "sr no", "s/no", "sno", "ref", "item ref", "boq item", "no"),
    "desc": ("description", "item description", "description of item", "description of work", "particulars",
             "description of items", "work description"),
    "unit": ("unit", "units", "uom", "unit of measurement"),
    "qty": ("qty", "quantity", "quantities", "estimated quantity", "boq quantity"),
    "rate": ("rate", "unit rate", "rate pkr", "rate rs", "rate in figures", "rate per unit"),
    "amount": ("amount", "amount pkr", "amount rs", "total amount", "total", "cost", "total pkr"),
    "activity": ("activity", "activity id", "activity ids", "schedule activity", "activities", "activity code"),
    "lp": ("labour and plant", "labour and plant %", "labour plant share", "labour %", "labour share",
           "labor and plant", "labor %", "lp share"),
}
# construction concepts: an item and an activity that share one are likely the same work
CONCEPTS = {
    "earthwork": ("excavat", "earthwork", "backfill", "compact", "grading", "embankment", "subgrade", "trench", "earth"),
    "concrete": ("concrete", "rcc", "pcc", "blinding", "cement concrete"),
    "structure": ("structur", "reinforc", "rebar", "formwork", "shuttering", "rcc", "reinforced concrete"),
    "rebar": ("reinforc", "rebar", "deformed bar", "steel bar"),
    "formwork": ("formwork", "shuttering"),
    "footing": ("footing", "foundation", "pile", "raft", "plinth"),
    "slab": ("slab", "deck"),
    "column": ("column",),
    "beam": ("beam", "lintel"),
    "masonry": ("brick", "block", "masonry"),
    "plaster": ("plaster", "render"),
    "paint": ("paint", "emulsion", "distemper", "enamel"),
    "floorfinish": ("tile", "terrazzo", "marble", "flooring", "screed", "granite", "skirting"),
    "openings": ("door", "window", "glazing", "aluminium", "curtain wall"),
    "finishes": ("finish", "plaster", "paint", "tile", "ceiling", "joinery"),
    "roof": ("roof", "parapet"),
    "waterproof": ("waterproof", "membrane", "bitumen", "dpc", "damp proof"),
    "plumbing": ("plumbing", "sanitary", "water supply", "drainage", "sewer", "manhole", "pipe"),
    "electrical": ("electric", "wiring", "cable", "lighting", "conduit", "switch"),
    "hvac": ("hvac", "duct", "air condition", "chiller", "ventilation"),
    "mep": ("plumbing", "electric", "hvac", "mechanical", "mep", "fire fighting", "sanitary", "wiring"),
    "external": ("road", "paving", "asphalt", "kerb", "landscap", "boundary wall", "external"),
    "prelim": ("mobilis", "mobiliz", "site office", "prelim", "setting out", "site establishment"),
    "testing": ("testing", "commissioning"),
}
STOP = {"and", "the", "for", "with", "including", "all", "complete", "etc", "supply", "supplying", "laying",
        "providing", "provide", "fixing", "fix", "work", "works", "item", "per", "specification", "specified",
        "drawing", "drawings", "engineer", "instruction", "instructions", "as", "of", "in", "to", "on", "at", "by",
        "mm", "nos", "no", "level", "levels", "ground", "floor", "storey", "first", "second", "third", "upto", "up",
        "required", "directed", "approved", "type", "grade", "size", "from", "into", "under", "over", "class"}


def settings() -> dict:
    d = {"acceleration_premium": 0.5, "labour_plant_share": {"default": 0.35}, "max_items": 5000,
         "min_match_score": 0.3}
    return {**d, **(load_config().get("boq") or {})}


# ------------------------------------------------------------------ reading
def _norm(s) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9%/ ]", " ", str(s or "").lower())).strip()


def _num(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if v == v else None
    s = re.sub(r"(?i)(rs\.?|pkr|/-)", "", str(v)).replace(",", "").strip()
    if s in ("", "-", "--"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _find_header(rows: list[list]) -> tuple[int, dict] | None:
    for r, row in enumerate(rows[:HEAD_SCAN]):
        cells = [_norm(c) for c in row]
        found: dict[str, int] = {}
        for key, names in COLS.items():
            for j, c in enumerate(cells):
                if c and j not in found.values() and (c in names or (key in ("desc", "lp") and any(c.startswith(n) for n in names))):
                    found[key] = j
                    break
        if "desc" in found and "qty" in found and ("rate" in found or "amount" in found):
            return r, found
    return None


def _sheet_items(title: str, rows: list[list], report: dict, cap: int, out: list[dict]) -> None:
    head = _find_header(rows)
    if head is None:
        report["sheets_skipped"].append(title)
        return
    r0, col = head
    report["sheets_read"].append(title)
    cell = lambda row, k: row[col[k]] if k in col and col[k] < len(row) else None
    for row in rows[r0 + 1:]:
        desc = re.sub(r"\s+", " ", str(cell(row, "desc") or "")).strip()
        qty, rate, amount = _num(cell(row, "qty")), _num(cell(row, "rate")), _num(cell(row, "amount"))
        if not desc and qty is None and amount is None:
            continue
        low = desc.lower()
        if any(w in low for w in SKIP_WORDS) and (qty is None or rate is None):
            report["total_rows_skipped"] += 1
            continue
        if amount is None and qty is not None and rate is not None:
            amount = qty * rate
        if amount is None or amount <= 0 or not desc:
            report["heading_rows_skipped"] += 1
            continue
        if qty is not None and rate is not None and abs(qty * rate - amount) > 0.01 * amount + 1:
            report["amount_mismatches"] += 1
        if len(out) >= cap:
            report["truncated"] = True
            return
        acts = [a.strip()[:40] for a in re.split(r"[;,\s]+", str(cell(row, "activity") or "")) if a.strip()]
        lp = _num(cell(row, "lp"))
        lp = None if lp is None else max(0.0, min(1.0, lp / 100.0 if lp > 1 else lp))
        out.append({"n": len(out), "bill": title[:60], "no": str(cell(row, "no") or "").strip()[:20],
                    "desc": desc[:300], "unit": str(cell(row, "unit") or "").strip()[:12],
                    "qty": qty, "rate": rate, "amount": round(amount, 2), "lp_share": lp,
                    "activities": acts[:20], "source": "file" if acts else "none"})


def _rows_xlsx(path: Path) -> list[tuple[str, list[list]]]:
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        sheets = []
        for ws in wb.worksheets:
            title = ws.title or "Bill"
            if re.search(r"(?i)summary|grand|abstract", title):
                sheets.append((title, []))
                continue
            rows = []
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i > 20000:
                    break
                rows.append(list(row[:40]))
            sheets.append((title, rows))
        return sheets
    finally:
        wb.close()


def _rows_csv(path: Path) -> list[tuple[str, list[list]]]:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    return [("Bill", [row[:40] for row in csv.reader(io.StringIO(text))][:20001])]


def read_boq(path: Path, filename: str = "") -> dict:
    """{"file", "uploaded_at", "items": [...], "report": {...}}. Raises ValueError when no priced item is found."""
    path = Path(path)
    ext = Path(filename or path.name).suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        sheets = _rows_xlsx(path)
    elif ext == ".csv":
        sheets = _rows_csv(path)
    else:
        raise ValueError("Upload the BOQ as an Excel .xlsx workbook or a .csv file.")
    report = {"sheets_read": [], "sheets_skipped": [], "total_rows_skipped": 0, "heading_rows_skipped": 0,
              "amount_mismatches": 0, "truncated": False}
    items: list[dict] = []
    cap = int(settings()["max_items"])
    for title, rows in sheets:
        _sheet_items(title, rows, report, cap, items)
    if not items:
        raise ValueError("No priced items found. The BOQ needs a header row with Description, Quantity and "
                         "Rate (or Amount) columns.")
    report["items"] = len(items)
    report["total_amount"] = round(sum(i["amount"] for i in items), 2)
    return {"file": (Path(filename).name if filename else path.name)[:120],
            "uploaded_at": datetime.now().isoformat(timespec="seconds"), "items": items, "report": report}


# ------------------------------------------------------------------ linking items to activities
def _features(text: str) -> set[str]:
    low = " " + _norm(text) + " "
    feats = {c for c, words in CONCEPTS.items() if any(w in low for w in words)}
    covered = {w for words in CONCEPTS.values() for w in words}
    for tok in re.findall(r"[a-z]{3,}", low):
        if tok in STOP or any(tok.startswith(w) or w.startswith(tok) for w in covered if " " not in w):
            continue
        feats.add("w:" + tok[:6])
    return feats


def suggest(items: list[dict], acts) -> int:
    """Suggest activities for items that have none (or whose ids no longer exist). Returns how many got one."""
    ids = {a.id for a in acts}
    feats = {a.id: _features(f"{a.name} {a.trade}") for a in acts}
    thr = float(settings()["min_match_score"])
    n = 0
    for it in items:
        if it["source"] in ("file", "confirmed") and all(i in ids for i in it["activities"]) and it["activities"]:
            continue
        f = _features(it["desc"])
        scored = []        # (shared features, shared / smaller set, activity): close enough, most shared first
        for a in acts:
            g = feats[a.id]
            if f and g and f & g:
                k = len(f & g)
                if k / min(len(f), len(g)) >= thr:
                    scored.append((k, k / min(len(f), len(g)), a.id))
        if scored:
            top = max(k for k, _, _ in scored)
            best = max(r for k, r, _ in scored if k == top)
            # the same work on several floors scores alike: link it to all of them
            it["activities"] = [i for k, r, i in scored if k == top and r >= 0.6 * best][:20]
            it["source"] = "suggested"
            n += 1
        else:
            it["activities"], it["source"] = [], "none"
    return n


def set_links(items: list[dict], links: dict, ids: set[str]) -> None:
    """links = {item index: [activity ids]} from the person; an empty list unlinks. Unknown ids are dropped."""
    by_n = {it["n"]: it for it in items}
    for k, v in links.items():
        it = by_n.get(int(k))
        if it is None:
            continue
        acts = [str(a)[:40] for a in (v or []) if str(a) in ids][:20]
        it["activities"], it["source"] = acts, ("confirmed" if acts else "none")


def accept_suggestions(items: list[dict]) -> int:
    n = 0
    for it in items:
        if it["source"] == "suggested" and it["activities"]:
            it["source"] = "confirmed"
            n += 1
    return n


# ------------------------------------------------------------------ budgets and crash costs
def used(it: dict) -> bool:
    return it["source"] in ("file", "confirmed") and bool(it["activities"])


def overlay(boq: dict | None) -> dict | None:
    """The small part of the BOQ that load_schedule needs: amounts grouped by the activities they are linked to."""
    if not boq:
        return None
    groups: dict[tuple, dict] = {}
    for it in boq.get("items") or []:
        if not used(it):
            continue
        key = (tuple(it["activities"]), it.get("lp_share"))
        g = groups.setdefault(key, {"ids": list(key[0]), "lp_share": key[1], "amount": 0.0})
        g["amount"] += it["amount"]
    return {"groups": list(groups.values())} if groups else None


def _lp_share(trade: str, item_share) -> float:
    if item_share is not None:
        return float(item_share)
    table = {str(k).lower(): float(v) for k, v in (settings()["labour_plant_share"] or {}).items()}
    return table.get((trade or "").lower(), table.get("default", 0.35))


def allocate(ov: dict | None, acts) -> dict[str, dict]:
    """{activity id: {"amount": BOQ money linked to it, "lp": its labour-and-plant part}}."""
    out: dict[str, dict] = {}
    if not ov:
        return out
    by_id = {a.id: a for a in acts}
    for g in ov.get("groups") or []:
        members = [by_id[i] for i in g["ids"] if i in by_id]
        if not members:
            continue
        total = sum(max(a.duration, 0.0) for a in members)
        for a in members:
            share = (max(a.duration, 0.0) / total) if total > 0 else 1.0 / len(members)
            amt = g["amount"] * share
            o = out.setdefault(a.id, {"amount": 0.0, "lp": 0.0})
            o["amount"] += amt
            o["lp"] += amt * _lp_share(a.trade, g.get("lp_share"))
    return out


def apply(acts, ov: dict | None) -> None:
    """Price each linked activity's acceleration from the BOQ (see the module note)."""
    alloc = allocate(ov, acts)
    if not alloc:
        return
    prem = float(settings()["acceleration_premium"])
    for a in acts:
        o = alloc.get(a.id)
        if o and o["lp"] > 0 and a.duration > 0:
            a.crash_cost_per_day = round(o["lp"] * prem / a.duration, 2)
            a.crash_method = (a.crash_method + " (cost from BOQ)").strip() if "BOQ" not in a.crash_method else a.crash_method


def budgets(ov: dict | None, acts) -> dict[str, float]:
    return {i: round(o["amount"], 2) for i, o in allocate(ov, acts).items()}


def merge_loading(loading: dict | None, ov: dict | None, acts, min_coverage: float) -> tuple[dict | None, bool]:
    """Give the schedule analysis BOQ budgets when the schedule file itself is not cost-loaded.
    Returns (loading, used_boq). A cost-loaded schedule keeps its own budgets."""
    b = budgets(ov, acts)
    if not b:
        return loading, False
    la = (loading or {}).get("activities") or {}
    work = [a for a in acts if a.duration > 0]
    own = sum(1 for a in work if float((la.get(a.id) or {}).get("budget") or 0) > 0)
    if work and own / len(work) >= min_coverage:
        return loading, False
    merged = {i: dict(v) for i, v in la.items()}
    for a in acts:
        merged.setdefault(a.id, {"budget": 0.0, "actual_cost": 0.0, "pct": None, "resources": []})["budget"] = b.get(a.id, 0.0)
    return {**(loading or {"data_date": None, "start": None, "finish": None}), "activities": merged}, True


# ------------------------------------------------------------------ what the API returns
def public(boq: dict | None, acts) -> dict:
    if not boq:
        return {"loaded": False}
    items = boq.get("items") or []
    total = sum(i["amount"] for i in items) or 1.0
    linked = sum(i["amount"] for i in items if used(i))
    suggested = sum(i["amount"] for i in items if i["source"] == "suggested")
    ids = {a.id for a in acts}
    stale = sum(1 for i in items if used(i) and any(x not in ids for x in i["activities"]))
    alloc = allocate(overlay(boq), acts)
    prem = float(settings()["acceleration_premium"])
    per_act = [{"id": a.id, "name": a.name, "trade": a.trade, "duration": a.duration,
                "amount": round(alloc[a.id]["amount"]), "labour_plant": round(alloc[a.id]["lp"]),
                "crash_cost_per_day": round(alloc[a.id]["lp"] * prem / a.duration) if a.duration > 0 else 0}
               for a in acts if a.id in alloc]
    notes = []
    if suggested:
        notes.append("Suggested links are not used until you accept them.")
    if stale:
        notes.append(f"{stale} linked items name activities that are not in the current baseline; those links are ignored.")
    if boq["report"].get("amount_mismatches"):
        notes.append(f"{boq['report']['amount_mismatches']} items have an amount that differs from quantity x rate "
                     "by more than 1 %; the amount in the file is used.")
    if boq["report"].get("truncated"):
        notes.append(f"Only the first {settings()['max_items']} items were read.")
    return {"loaded": True, "file": boq.get("file"), "uploaded_at": boq.get("uploaded_at"), "report": boq["report"],
            "total": round(sum(i["amount"] for i in items)), "linked": round(linked),
            "linked_pct": round(100 * linked / total, 1), "suggested_pct": round(100 * suggested / total, 1),
            "counts": {s: sum(1 for i in items if i["source"] == s) for s in ("file", "confirmed", "suggested", "none")},
            "premium": prem, "activities": per_act, "notes": notes,
            "choices": [{"id": a.id, "name": a.name} for a in acts],
            "items": [{k: i[k] for k in ("n", "bill", "no", "desc", "unit", "qty", "rate", "amount", "activities", "source")}
                      for i in items]}
