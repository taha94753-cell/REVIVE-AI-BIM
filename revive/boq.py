"""
Bill of quantities (BOQ): read the priced BOQ, link its items to schedule activities, and turn the
linked amounts into (1) each activity's budget, so progress can be weighted by cost, and (2) each
activity's crash cost per day, so the recovery plan prices acceleration from the contract's own rates.

Reading (.xlsx, legacy .xls or .csv)
  * Every sheet is a bill. On each sheet the header row is found in the first 40 rows: it needs a
    description column, a quantity column and a rate or amount column. A header split over two rows
    ("Rate" above "in figures") is read as one. Sheets without a quantity column
    (bill summaries, grand summary) are skipped, so a summary is never counted twice.
  * Item rows carry a quantity and a rate, or an amount (lump sums). Amount = quantity x rate when the
    amount is blank; when both are given the file's amount is used and a mismatch over 1 % is reported.
  * Rows that are headings, totals, carried or brought forward are skipped and counted.
  * Optional columns: "Activity" (one or more schedule activity ids, "A06;A08") and "Labour and plant %"
    (the share of the rate that is labour and plant, from the rate analysis).
  * .xlsx is read with openpyxl in read-only mode, which parses the workbook XML through defusedxml;
    legacy .xls with xlrd. Each item remembers the section heading above it, and a "Ditto ..." item the
    item it repeats, so the link suggestions can use them.

Linking items to activities
  * An activity id in the file is used as given (source "file").
  * Otherwise REVIVE suggests the best match by construction keywords (excavation, RCC, slab, masonry ...).
    Several equally good matches (the same slab on every floor) all get the item; an item that only shares
    its trade with the activities (reinforcement, formwork) is spread over every activity of that trade.
    A suggestion counts
    only after a person accepts it (source "confirmed"); until then it is shown but not used.
  * An item linked to several activities is split between them in proportion to their durations.

Measured progress (read_measurement, measured_progress)
  A measurement sheet is the BOQ with a cumulative "Qty to date" (or "Amount to date") column, as in an
  interim payment certificate, or REVIVE's own template. Rows are matched to the stored items by REVIVE item
  number, then bill and item number, then description. Each item's share done is quantity to date / BOQ
  quantity (capped at 100 %, over-measurement counted as possible variations); items not in the sheet count
  as not started. The value done is given to the item's activities in planned order (earliest start first),
  so 40 % of the masonry fills the ground floor before the first floor. An activity's % complete = its value
  done / its BOQ amount. Activities without BOQ money are not measured; the analysis assumes they follow the
  plan and says so. Measured value is not actual cost, so it never yields a CPI.

Crash cost (assumptions in config.yaml, marked VERIFY)
  Accelerating activity i by y days means doing the share y / d_i of its labour and plant work on
  overtime, extra shifts or extra crews, which costs `acceleration_premium` more than the BOQ rate:
      crash cost per day_i = labour-and-plant amount_i x premium / d_i
  Materials cost the same however fast they are placed, so only the labour-and-plant share is priced.
  The labour-and-plant share comes from the item's own column, else from the activity's trade, else the default.
  The premium and the shares can be set per project from its contract and rate analysis (set_assumptions);
  otherwise the config.yaml values apply, and the page says they are unverified defaults.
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
# cumulative columns of a measurement sheet (matched before the BOQ's own quantity and amount)
DONE_COLS = {
    "rid": ("revive item",),
    "qty_done": ("qty to date", "quantity to date", "cumulative quantity", "cumulative qty", "executed quantity",
                 "executed qty", "qty done", "quantity done", "measured quantity", "measured qty", "upto date qty",
                 "up to date qty", "up to date quantity", "upto date quantity", "work done qty", "total qty to date"),
    "amt_done": ("amount to date", "value to date", "cumulative amount", "cumulative value", "amount done",
                 "work done amount", "up to date amount", "upto date amount", "executed amount", "total amount to date"),
}
DONE_HINTS = ("to date", "cumulative", "executed", "done", "measured", "previous", "this bill", "this ipc", "this period")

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


PREFIX_KEYS = ("desc", "lp", "qty", "rate", "amount")


def _boq_header(found: dict) -> bool:
    return "desc" in found and "qty" in found and ("rate" in found or "amount" in found)


def _measurement_header(found: dict) -> bool:
    return ("qty_done" in found or "amt_done" in found) and ("desc" in found or "rid" in found or "no" in found)


def _match_header(cells: list[str], need=_boq_header) -> dict | None:
    found: dict[str, int] = {}
    for key, names in {**DONE_COLS, **COLS}.items():
        done_key = key in DONE_COLS
        for j, c in enumerate(cells):
            if not c or j in found.values() or "word" in c:
                continue
            if not done_key and any(h in c for h in DONE_HINTS):
                continue          # "Qty to date" is never the BOQ quantity
            if c in names or (key in PREFIX_KEYS and any(c.startswith(n + " ") for n in names)):
                found[key] = j
                break
    return found if need(found) else None


def _find_header(rows: list[list], need=_boq_header) -> tuple[int, dict] | None:
    """(first data row, columns). Tries each row alone, then each row joined to the one below it."""
    for r, row in enumerate(rows[:HEAD_SCAN]):
        found = _match_header([_norm(c) for c in row], need)
        if found:
            return r + 1, found
        if r + 1 < len(rows):
            below = rows[r + 1]
            width = max(len(row), len(below))
            cell = lambda rr, j: rr[j] if j < len(rr) and rr[j] is not None else ""
            found = _match_header([_norm(f"{cell(row, j)} {cell(below, j)}") for j in range(width)], need)
            if found:
                return r + 2, found
    return None


def _sheet_items(title: str, rows: list[list], report: dict, cap: int, out: list[dict]) -> None:
    head = _find_header(rows)
    if head is None:
        report["sheets_skipped"].append(title)
        return
    start, col = head
    report["sheets_read"].append(title)
    cell = lambda row, k: row[col[k]] if k in col and col[k] < len(row) else None
    section, last_desc = "", ""
    for row in rows[start:]:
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
            if desc and qty is None:
                section = desc[:120]          # a heading: the items below belong to it
            continue
        if qty is not None and rate is not None and abs(qty * rate - amount) > 0.01 * amount + 1:
            report["amount_mismatches"] += 1
        if len(out) >= cap:
            report["truncated"] = True
            return
        acts = [a.strip()[:40] for a in re.split(r"[;,\s]+", str(cell(row, "activity") or "")) if a.strip()]
        lp = _num(cell(row, "lp"))
        lp = None if lp is None else max(0.0, min(1.0, lp / 100.0 if lp > 1 else lp))
        ditto = bool(re.match(r"(?i)^(ditto|do\b|-do-|as above|same as)", desc))
        context = last_desc if ditto else ""
        if not ditto:
            last_desc = desc
        out.append({"n": len(out), "bill": title[:60], "no": str(cell(row, "no") or "").strip()[:20],
                    "desc": desc[:300], "context": context[:300], "section": section, "unit": str(cell(row, "unit") or "").strip()[:12],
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


def _rows_xls(path: Path) -> list[tuple[str, list[list]]]:
    try:
        import xlrd
    except ImportError as exc:     # pragma: no cover - xlrd is in requirements.txt
        raise ValueError("This server cannot read .xls: save the BOQ as .xlsx and upload it again.") from exc
    try:
        book = xlrd.open_workbook(str(path), on_demand=True)
    except Exception as exc:
        raise ValueError("The .xls workbook could not be read. Save it as .xlsx and upload it again.") from exc
    try:
        sheets = []
        for sh in book.sheets():
            title = sh.name or "Bill"
            if re.search(r"(?i)summary|grand|abstract", title):
                sheets.append((title, []))
                continue
            sheets.append((title, [sh.row_values(i)[:40] for i in range(min(sh.nrows, 20001))]))
        return sheets
    finally:
        book.release_resources()


def _rows_csv(path: Path) -> list[tuple[str, list[list]]]:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    return [("Bill", [row[:40] for row in csv.reader(io.StringIO(text))][:20001])]


def _sheets(path: Path, filename: str) -> list[tuple[str, list[list]]]:
    ext = Path(filename or path.name).suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        return _rows_xlsx(path)
    if ext == ".xls":
        return _rows_xls(path)
    if ext == ".csv":
        return _rows_csv(path)
    raise ValueError("Upload an Excel workbook (.xlsx or .xls) or a .csv file.")


def read_boq(path: Path, filename: str = "") -> dict:
    """{"file", "uploaded_at", "items": [...], "report": {...}}. Raises ValueError when no priced item is found."""
    path = Path(path)
    sheets = _sheets(path, filename)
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
# money that is not tied to measured work: never suggested, a person links it on purpose if at all
NOT_WORK = re.compile(r"(?i)provisional sum|prime cost|\bp\.?\s?c\.? sum|daywork|contingenc|\bescalation")
LOCATION = {"roof"}        # where the work is, not what it is: counts half when matching
GENERIC = {"structure", "finishes", "mep"}     # concepts that name a trade rather than a piece of work


def _features(text: str) -> set[str]:
    low = " " + _norm(text) + " "
    feats = {c for c, words in CONCEPTS.items() if any(w in low for w in words)}
    covered = {w for words in CONCEPTS.values() for w in words}
    for tok in re.findall(r"[a-z]{3,}", low):
        if tok in STOP or any(tok.startswith(w) or w.startswith(tok) for w in covered if " " not in w):
            continue
        feats.add("w:" + tok[:6])
    return feats


def _score(f: set, acts, feats: dict, thr: float) -> list[tuple]:
    """(shared features, shared / smaller set, activity) for every activity close enough to the item."""
    out = []
    for a in acts:
        g = feats[a.id]
        if f and g and f & g:
            k = sum(0.5 if c in LOCATION else 1.0 for c in f & g)
            if k / min(len(f), len(g)) >= thr:
                out.append((k, k / min(len(f), len(g)), a.id))
    return out


def suggest(items: list[dict], acts) -> int:
    """Suggest activities for items that have none (or whose ids no longer exist). Returns how many got one."""
    ids = {a.id for a in acts}
    feats = {a.id: _features(f"{a.name} {a.trade}") for a in acts}
    thr = float(settings()["min_match_score"])
    n = 0
    for it in items:
        if it["source"] in ("file", "confirmed") and all(i in ids for i in it["activities"]) and it["activities"]:
            continue
        if NOT_WORK.search(it["desc"]):
            it["activities"], it["source"] = [], "none"
            continue
        f = _features(f"{it.get('context', '')} {it['desc']}")      # a "Ditto" item carries the item it repeats
        scored = _score(f, acts, feats, thr)
        if not scored and it.get("section"):                         # the heading above it, only as a fallback
            f = f | {c for c in _features(it["section"]) if not c.startswith("w:")}
            scored = _score(f, acts, feats, thr)        # (shared features, shared / smaller set, activity): close enough, most shared first
        shared = {i: f & feats[i] for _, _, i in scored}
        if scored and set().union(*shared.values()) <= GENERIC:
            # only the trade matches (reinforcement, formwork): spread the item over every activity of that trade
            trade = set().union(*shared.values())
            it["activities"] = [a.id for a in acts if feats[a.id] & trade][:20]
            it["source"] = "suggested"
            n += 1
        elif scored:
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
def assumptions(boq: dict | None) -> dict:
    """The premium and labour-and-plant shares in force for this project, and where each comes from."""
    cfg = settings()
    own = (boq or {}).get("assumptions") or {}
    shares = {str(k): float(v) for k, v in (cfg["labour_plant_share"] or {}).items()}
    shares.update({str(k): float(v) for k, v in (own.get("labour_plant_share") or {}).items()})
    return {"acceleration_premium": float(own.get("acceleration_premium", cfg["acceleration_premium"])),
            "labour_plant_share": shares,
            "premium_source": "project" if "acceleration_premium" in own else "default",
            "share_sources": {k: ("project" if k in (own.get("labour_plant_share") or {}) else "default") for k in shares}}


def set_assumptions(boq: dict, premium=None, shares: dict | None = None) -> None:
    """Store the project's own figures (from its contract and rate analysis). None leaves a value as it is;
    a share of None for a trade goes back to the default."""
    own = boq.setdefault("assumptions", {})
    if premium is not None:
        own["acceleration_premium"] = max(0.0, min(3.0, float(premium)))
    sh = own.setdefault("labour_plant_share", {})
    for k, v in (shares or {}).items():
        k = str(k)[:40]
        if v is None:
            sh.pop(k, None)
        else:
            sh[k] = max(0.0, min(1.0, float(v)))


def used(it: dict) -> bool:
    return it["source"] in ("file", "confirmed") and bool(it["activities"])


def overlay(boq: dict | None, variations: list[dict] | None = None) -> dict | None:
    """The small part of the BOQ that load_schedule needs: amounts grouped by the activities they are linked to,
    plus approved variations (registers.overlay_groups), which add work to the activities they change."""
    from .registers import overlay_groups
    extra = overlay_groups(variations or [])
    if not boq and not extra:
        return None
    groups: dict[tuple, dict] = {}
    for it in (boq or {}).get("items") or []:
        if not used(it):
            continue
        key = (tuple(it["activities"]), it.get("lp_share"))
        g = groups.setdefault(key, {"ids": list(key[0]), "lp_share": key[1], "amount": 0.0})
        g["amount"] += it["amount"]
    if not groups and not extra:
        return None
    a = assumptions(boq)
    return {"groups": list(groups.values()) + extra, "premium": a["acceleration_premium"], "shares": a["labour_plant_share"]}


def _lp_share(trade: str, item_share, shares: dict | None = None) -> float:
    if item_share is not None:
        return float(item_share)
    table = {str(k).lower(): float(v) for k, v in (shares or settings()["labour_plant_share"] or {}).items()}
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
            o["lp"] += amt * _lp_share(a.trade, g.get("lp_share"), ov.get("shares"))
    return out


def apply(acts, ov: dict | None) -> None:
    """Price each linked activity's acceleration from the BOQ (see the module note)."""
    alloc = allocate(ov, acts)
    if not alloc:
        return
    prem = float(ov.get("premium", settings()["acceleration_premium"]))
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
    ov = overlay(boq)
    alloc = allocate(ov, acts)
    asm = assumptions(boq)
    prem = asm["acceleration_premium"]
    work = [a for a in acts if a.duration > 0]
    unpriced = [{"id": a.id, "name": a.name, "trade": a.trade} for a in work if a.id not in alloc]
    from .schedule_analysis import settings as sa_settings
    need = float(sa_settings()["min_cost_coverage"])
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
    if work and len(unpriced) / len(work) > 1 - need:
        notes.append(f"{len(work) - len(unpriced)} of {len(work)} activities carry BOQ money. Progress is weighted by cost "
                     f"once at least {need:.0%} do; link items to the activities listed under 'Activities without BOQ money'.")
    if asm["premium_source"] == "default" or "default" in asm["share_sources"].values():
        notes.append("Crash costs use default assumptions marked VERIFY. Enter the acceleration premium and the "
                     "labour and plant shares from this contract below.")
    if boq["report"].get("truncated"):
        notes.append(f"Only the first {settings()['max_items']} items were read.")
    return {"loaded": True, "file": boq.get("file"), "uploaded_at": boq.get("uploaded_at"), "report": boq["report"],
            "total": round(sum(i["amount"] for i in items)), "linked": round(linked),
            "linked_pct": round(100 * linked / total, 1), "suggested_pct": round(100 * suggested / total, 1),
            "counts": {s: sum(1 for i in items if i["source"] == s) for s in ("file", "confirmed", "suggested", "none")},
            "premium": prem, "activities": per_act, "notes": notes, "assumptions": asm,
            "trades": sorted({a.trade for a in acts if a.trade}), "unpriced": unpriced,
            "activity_coverage_pct": round(100 * (len(work) - len(unpriced)) / len(work), 1) if work else 0.0,
            "cost_basis_needs_pct": round(100 * need),
            "choices": [{"id": a.id, "name": a.name} for a in acts],
            "items": [{k: i[k] for k in ("n", "bill", "no", "desc", "unit", "qty", "rate", "amount", "activities", "source")}
                      for i in items]}


# ------------------------------------------------------------------ measured progress
def template_csv(boq: dict) -> str:
    """The BOQ as a measurement sheet: fill "Qty to date" (or "Amount to date") and upload it back."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["REVIVE item", "Bill", "Item No", "Description", "Unit", "Qty", "Amount", "Qty to date", "Amount to date"])
    for it in boq.get("items") or []:
        w.writerow([it["n"], it["bill"], it["no"], it["desc"], it["unit"],
                    "" if it["qty"] is None else f"{it['qty']:g}", f"{it['amount']:.2f}", "", ""])
    return buf.getvalue()


def _key(s) -> str:
    return _norm(s)


def read_measurement(path: Path, filename: str, boq: dict) -> dict:
    """{"done": {item n: share done 0..1}, "report": {...}} from a measurement sheet (see the module note)."""
    items = boq.get("items") or []
    by_n = {it["n"]: it for it in items}
    by_bill_no = {(_key(it["bill"]), _key(it["no"])): it["n"] for it in items if it["no"]}
    nos: dict[str, list[int]] = {}
    descs: dict[str, list[int]] = {}
    for it in items:
        if it["no"]:
            nos.setdefault(_key(it["no"]), []).append(it["n"])
        descs.setdefault(_key(it["desc"]), []).append(it["n"])
    done: dict[int, float] = {}
    rep = {"rows": 0, "matched": 0, "unmatched": 0, "over_measured": 0, "over_items": [], "sheets_read": []}
    for title, rows in _sheets(Path(path), filename):
        head = _find_header(rows, _measurement_header)
        if head is None:
            continue
        start, col = head
        rep["sheets_read"].append(title)
        cell = lambda row, k: row[col[k]] if k in col and col[k] < len(row) else None
        for row in rows[start:]:
            qd, ad = _num(cell(row, "qty_done")), _num(cell(row, "amt_done"))
            if qd is None and ad is None:
                continue
            rep["rows"] += 1
            n = None
            rid = _num(cell(row, "rid"))
            if rid is not None and int(rid) in by_n:
                n = int(rid)
            no, desc = _key(cell(row, "no")), _key(cell(row, "desc"))
            if n is None and no:
                n = by_bill_no.get((_key(title), no))
                if n is None and len(nos.get(no, [])) == 1:
                    n = nos[no][0]
            if n is None and desc and len(descs.get(desc, [])) == 1:
                n = descs[desc][0]
            if n is None:
                rep["unmatched"] += 1
                continue
            it = by_n[n]
            if qd is not None and it.get("qty"):
                share = qd / it["qty"]
            elif ad is not None and it["amount"]:
                share = ad / it["amount"]
            else:
                rep["unmatched"] += 1
                continue
            if share > 1.0 + 1e-9:
                rep["over_measured"] += 1
                rep["over_items"].append(n)
            done[n] = max(0.0, min(1.0, share))
            rep["matched"] += 1
    if not rep["sheets_read"]:
        raise ValueError("No measurement column found. Add a cumulative column such as \"Qty to date\" or "
                         "\"Amount to date\" next to the items, or fill in REVIVE's measurement template.")
    if not rep["matched"]:
        raise ValueError("None of the measured rows match the project's BOQ items. Use the same BOQ (item numbers "
                         "and descriptions) or REVIVE's measurement template.")
    return {"done": done, "report": rep}


def measured_progress(boq: dict, done: dict, acts, es: dict) -> dict:
    """% complete per activity from item shares done, filling each item's activities in planned order."""
    by_id = {a.id: a for a in acts}
    amount: dict[str, float] = {}
    value: dict[str, float] = {}
    total_done = 0.0
    for it in boq.get("items") or []:
        frac = float(done.get(it["n"], done.get(str(it["n"]), 0.0)) or 0.0)
        total_done += frac * it["amount"]
        if not used(it):
            continue
        members = sorted((by_id[i] for i in it["activities"] if i in by_id), key=lambda a: (es.get(a.id, 0.0), a.id))
        if not members:
            continue
        span = sum(max(a.duration, 0.0) for a in members)
        left = frac * it["amount"]
        for a in members:
            share = it["amount"] * ((max(a.duration, 0.0) / span) if span > 0 else 1.0 / len(members))
            amount[a.id] = amount.get(a.id, 0.0) + share
            take = min(share, left)
            value[a.id] = value.get(a.id, 0.0) + take
            left -= take
    pct = {i: round(100.0 * value.get(i, 0.0) / amt, 1) for i, amt in amount.items() if amt > 0}
    boq_total = sum(it["amount"] for it in boq.get("items") or []) or 1.0
    unmeasured = [a.id for a in acts if a.duration > 0 and a.id not in pct]
    return {"pct": pct, "value": round(total_done, 2), "boq_total": round(boq_total, 2),
            "value_pct": round(100.0 * total_done / boq_total, 1), "unmeasured": unmeasured}
