"""
Variations register and delay events: the contract records a project manager keeps by hand.

Variations (change orders)
  Each variation has a number (VO-01 ...), a status (proposed, submitted, approved, rejected), its value,
  the days claimed and, once decided, the days granted, the schedule activities it changes and the BOQ
  items it covers. Approved variations:
    * add their value to the linked activities' budgets (cost-weighted progress) through the same overlay
      as the BOQ, so extra work counts as work;
    * add their days granted to the contract completion the recovery plan aims for;
    * cover BOQ items measured beyond their quantity. Over-measurement on items no variation covers is
      listed, because unpaid extra work is the commonest source of a cost dispute.

Delay events (time impact analysis, delay.time_impact)
  An event names the activity it hits, how (it prolongs the activity, or holds its start until the event
  day plus the delay), the days, its date and who carries the risk (employer, contractor, neutral). The
  notice date is the event date plus delay.notice_days (FIDIC 2017 sub-clause 20.2: 28 days; VERIFY
  against your contract). Days granted on an event also move the recovery plan's target.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from .config import load_config

STATUSES = ("proposed", "submitted", "approved", "rejected")
RESPONSIBILITY = {"employer": "Employer's risk", "contractor": "Contractor's risk",
                  "neutral": "Neutral (for example exceptional weather)"}
KINDS = {"prolong": "Prolongs the activity", "hold": "Holds the activity's start"}
MAX_ROWS = 300


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _txt(v, n: int) -> str:
    return " ".join(str(v or "").split())[:n]


def _num(v, lo: float, hi: float, default=None):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    return default if x != x else max(lo, min(hi, x))


def _date(v) -> str | None:
    try:
        return date.fromisoformat(str(v)[:10]).isoformat() if v else None
    except ValueError:
        return None


def _next_id(rows: list[dict]) -> int:
    return max((int(r.get("id") or 0) for r in rows), default=0) + 1


def notice_days() -> int:
    return int((load_config().get("delay") or {}).get("notice_days", 28))


# ------------------------------------------------------------------ variations
def clean_variation(body: dict, act_ids: set[str], item_ns: set[int], existing: dict | None = None) -> dict:
    """A validated variation; unknown activity ids and BOQ items are dropped. existing = the row being edited."""
    v = dict(existing or {})
    if "title" in body or not existing:
        title = _txt(body.get("title"), 160)
        if not title:
            raise ValueError("Give the variation a title.")
        v["title"] = title
    if "number" in body and body.get("number"):
        v["number"] = _txt(body["number"], 20)
    if "status" in body or not existing:
        st = str(body.get("status") or "proposed").lower()
        if st not in STATUSES:
            raise ValueError("Status must be proposed, submitted, approved or rejected.")
        v["status"] = st
    for k, hi in (("value_pkr", 1e13), ("days_claimed", 3650), ("days_granted", 3650)):
        if k in body or not existing:
            v[k] = _num(body.get(k), -hi if k == "value_pkr" else 0, hi, 0.0)
    if "activities" in body or not existing:
        v["activities"] = [str(a)[:40] for a in (body.get("activities") or []) if str(a) in act_ids][:30]
    if "boq_items" in body or not existing:
        items = []
        for n in body.get("boq_items") or []:
            try:
                if int(n) in item_ns:
                    items.append(int(n))
            except (TypeError, ValueError):
                continue
        v["boq_items"] = items[:100]
    for k, n in (("note", 600), ("reference", 80)):
        if k in body or not existing:
            v[k] = _txt(body.get(k), n)
    if "date" in body or not existing:
        v["date"] = _date(body.get("date")) or date.today().isoformat()
    if v.get("status") != "approved":
        v["days_granted"] = 0.0          # only a decided (approved) variation grants time
    v["updated_at"] = _now()
    return v


def add_variation(rows: list[dict], v: dict) -> dict:
    if len(rows) >= MAX_ROWS:
        raise ValueError(f"A project can hold at most {MAX_ROWS} variations.")
    v["id"] = _next_id(rows)
    v.setdefault("number", f"VO-{v['id']:02d}")
    v["created_at"] = v["updated_at"]
    rows.append(v)
    return v


def summary(rows: list[dict], boq: dict | None, updates: list[dict]) -> dict:
    total = sum(i["amount"] for i in (boq or {}).get("items") or []) or None
    by = {s: [r for r in rows if r.get("status") == s] for s in STATUSES}
    approved = sum(r.get("value_pkr") or 0 for r in by["approved"])
    pending = sum(r.get("value_pkr") or 0 for r in by["proposed"] + by["submitted"])
    covered = {n for r in by["approved"] for n in r.get("boq_items") or []}
    over = []
    meas = next((u.get("measured") for u in reversed(updates or []) if u.get("measured")), None)
    if meas and boq:
        names = {i["n"]: i for i in boq.get("items") or []}
        over = [{"n": n, "no": names[n]["no"], "desc": names[n]["desc"]}
                for n in (meas.get("report") or {}).get("over_items") or [] if n in names and n not in covered]
    return {"count": len(rows), "by_status": {s: len(v) for s, v in by.items()},
            "approved_value_pkr": round(approved), "pending_value_pkr": round(pending),
            "approved_pct_of_boq": round(100 * approved / total, 1) if total else None,
            "days_claimed": round(sum(r.get("days_claimed") or 0 for r in rows if r.get("status") != "rejected"), 1),
            "days_granted": round(sum(r.get("days_granted") or 0 for r in by["approved"]), 1),
            "over_measured_uncovered": over[:50]}


def overlay_groups(rows: list[dict]) -> list[dict]:
    """Approved variations as budget groups for boq.overlay (value split over the linked activities)."""
    return [{"ids": list(r["activities"]), "lp_share": None, "amount": float(r["value_pkr"])}
            for r in rows if r.get("status") == "approved" and r.get("activities") and (r.get("value_pkr") or 0) > 0]


# ------------------------------------------------------------------ delay events
def clean_event(body: dict, act_ids: set[str], vo_ids: set[int], existing: dict | None = None) -> dict:
    e = dict(existing or {})
    if "title" in body or not existing:
        title = _txt(body.get("title"), 160)
        if not title:
            raise ValueError("Describe the delay event.")
        e["title"] = title
    if "activity" in body or not existing:
        a = str(body.get("activity") or "")[:40]
        if a not in act_ids:
            raise ValueError("Choose the schedule activity the event affects.")
        e["activity"] = a
    if "kind" in body or not existing:
        k = str(body.get("kind") or "prolong")
        if k not in KINDS:
            raise ValueError("The event either prolongs the activity or holds its start.")
        e["kind"] = k
    if "responsibility" in body or not existing:
        r = str(body.get("responsibility") or "employer")
        if r not in RESPONSIBILITY:
            raise ValueError("Responsibility must be employer, contractor or neutral.")
        e["responsibility"] = r
    if "days" in body or not existing:
        d = _num(body.get("days"), 0, 3650)
        if not d:
            raise ValueError("Give the delay in days (more than 0).")
        e["days"] = d
    if "date" in body or not existing:
        e["date"] = _date(body.get("date")) or date.today().isoformat()
    if "days_granted" in body or not existing:
        e["days_granted"] = _num(body.get("days_granted"), 0, 3650, 0.0)
    if "variation" in body or not existing:
        try:
            vid = int(body.get("variation")) if body.get("variation") not in (None, "") else None
        except (TypeError, ValueError):
            vid = None
        e["variation"] = vid if vid in vo_ids else None
    if "note" in body or not existing:
        e["note"] = _txt(body.get("note"), 600)
    e["notice_due"] = (date.fromisoformat(e["date"]) + timedelta(days=notice_days())).isoformat()
    e["updated_at"] = _now()
    return e


def add_event(rows: list[dict], e: dict) -> dict:
    if len(rows) >= MAX_ROWS:
        raise ValueError(f"A project can hold at most {MAX_ROWS} delay events.")
    e["id"] = _next_id(rows)
    e["created_at"] = e["updated_at"]
    rows.append(e)
    return e


def extension_days(variations: list[dict], events: list[dict]) -> float:
    """Time granted so far (approved variations plus events), which moves the recovery target."""
    return round(sum(v.get("days_granted") or 0 for v in variations if v.get("status") == "approved")
                 + sum(e.get("days_granted") or 0 for e in events), 1)
