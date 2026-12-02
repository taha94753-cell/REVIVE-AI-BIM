"""Bill of quantities: reading, linking items to activities, budgets for cost-weighted progress, crash costs."""
import io

import pytest
from openpyxl import Workbook

from revive import boq
from revive.config import load_config
from revive.scheduling import Activity, load_schedule

from conftest import new_project


def workbook(activity_column: bool = False) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Grand Summary"                                 # summary sheet: must not be counted again
    ws.append(["Bill", "Description", "Amount"])
    ws.append([1, "Substructure and frame", 9e9])
    b = wb.create_sheet("Bill 1")
    b.append(["Hospital block, Bill No. 1"])
    b.append([])
    b.append(["Item No.", "Description of Item", "Unit", "Qty", "Rate (Rs.)", "Amount (Rs.)"]
             + (["Activity", "Labour and plant %"] if activity_column else []))
    b.append(["1", "EARTHWORK"])
    b.append(["1.1", "Excavation in foundation trenches in all kinds of soil", "m3", 1000, "1,000", "1,000,000"]
             + (["A02", 80] if activity_column else []))
    b.append(["2.2", "Reinforced cement concrete in pad footings", "m3", 100, 20000, None]
             + (["A03", None] if activity_column else []))
    b.append(["2.3", "Reinforced cement concrete in slabs and beams", "m3", 100, 30000, 3100000])   # mismatch
    b.append(["4.1", "Provisional sum for dayworks", "LS", 1, 500000, 500000])
    b.append([None, "Total carried to summary", None, None, None, 9e9])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def read(tmp_path, data: bytes, name="boq.xlsx"):
    f = tmp_path / name
    f.write_bytes(data)
    return boq.read_boq(f, name)


def test_reads_bills_and_skips_summaries_headings_and_totals(tmp_path):
    d = read(tmp_path, workbook())
    r = d["report"]
    assert r["sheets_read"] == ["Bill 1"] and r["sheets_skipped"] == ["Grand Summary"]
    assert [i["no"] for i in d["items"]] == ["1.1", "2.2", "2.3", "4.1"]
    assert d["items"][1]["amount"] == 2_000_000                # amount = qty x rate when blank
    assert d["items"][2]["amount"] == 3_100_000 and r["amount_mismatches"] == 1   # the file's amount wins, flagged
    assert r["total_rows_skipped"] == 1 and r["total_amount"] == 6_600_000


def test_csv_and_a_file_without_prices_is_rejected(tmp_path):
    d = read(tmp_path, b"Description,Unit,Qty,Rate\nBrick masonry,m3,10,15000\n", "boq.csv")
    assert d["items"][0]["amount"] == 150_000
    try:
        read(tmp_path, b"Name,Notes\nSomething,else\n", "bad.csv")
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "Description" in str(exc)


def test_suggestions_need_acceptance_and_repeat_floors_share_an_item(tmp_path):
    acts = load_schedule()
    d = read(tmp_path, workbook())
    boq.suggest(d["items"], acts)
    by_no = {i["no"]: i for i in d["items"]}
    assert by_no["1.1"]["activities"] == ["A02"] and by_no["2.2"]["activities"] == ["A03"]
    assert {"A06", "A08", "A10"} <= set(by_no["2.3"]["activities"])       # the slab on every level
    assert by_no["4.1"]["source"] == "none"                               # provisional sums stay unlinked
    assert boq.overlay(d) is None                                         # nothing used until a person accepts
    assert boq.accept_suggestions(d["items"]) == 3 and boq.overlay(d)


def test_crash_cost_is_labour_and_plant_times_premium_over_duration(tmp_path):
    acts = load_schedule()
    d = read(tmp_path, workbook(activity_column=True))
    by_no = {i["no"]: i for i in d["items"]}
    assert by_no["1.1"]["source"] == "file" and by_no["1.1"]["lp_share"] == 0.8
    ov = boq.overlay(d)
    a = {x.id: x for x in acts}
    boq.apply(acts, ov)
    cfg = load_config()["boq"]
    prem = cfg["acceleration_premium"]
    assert abs(a["A02"].crash_cost_per_day - 1_000_000 * 0.8 * prem / a["A02"].duration) < 1     # item share
    share = cfg["labour_plant_share"]["Structure"]
    assert abs(a["A03"].crash_cost_per_day - 2_000_000 * share * prem / a["A03"].duration) < 1   # trade share
    assert "BOQ" in a["A03"].crash_method


def test_split_by_duration_and_cost_loaded_schedule_keeps_its_own_budgets():
    acts = [Activity("X", "Slab 1", "X", 10), Activity("Y", "Slab 2", "Y", 30, preds=["X"])]
    ov = {"groups": [{"ids": ["X", "Y"], "lp_share": None, "amount": 400.0}]}
    assert boq.budgets(ov, acts) == {"X": 100.0, "Y": 300.0}
    own = {"activities": {"X": {"budget": 5}, "Y": {"budget": 5}}}
    assert boq.merge_loading(own, ov, acts, 0.5) == (own, False)
    merged, used = boq.merge_loading(None, ov, acts, 0.5)
    assert used and merged["activities"]["Y"]["budget"] == 300.0


def test_api_round_trip_prices_recovery_and_weights_progress(client):
    p = new_project(client)
    pid = p["id"]
    hdr = {"X-Revive-Project": str(pid)}
    body = {"gate": "G25", "spi": 0.8, "time_overrun_pct": 40, "high_risk_probability": 0.8, "ld_per_day": 5e6}
    before = client.post("/api/recovery", json=body, headers=hdr).json()
    r = client.post(f"/api/projects/{pid}/boq", files={"file": ("boq.xlsx", workbook(), "application/octet-stream")})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["loaded"] and b["counts"]["suggested"] == 3 and b["linked"] == 0
    r = client.post(f"/api/projects/{pid}/boq/links", json={"links": {"0": ["A02", "NOPE"]}, "accept_suggestions": True})
    b = r.json()
    assert b["items"][0]["activities"] == ["A02"] and b["counts"]["confirmed"] == 3   # unknown ids are dropped
    assert {a["id"] for a in b["activities"]} >= {"A02", "A03", "A06"}
    after = client.post("/api/recovery", json=body, headers=hdr).json()
    assert after["optimisation"] != before["optimisation"]                 # crash costs now come from the BOQ
    sa = client.get(f"/api/projects/{pid}/schedule-analysis").json()
    assert sa["basis"] == "duration"            # under half of the activities carry BOQ money: no false cost basis
    # unlink everything, then the BOQ is removed
    assert client.delete(f"/api/projects/{pid}/boq").json() == {"loaded": False}
    assert client.get(f"/api/projects/{pid}/boq").json() == {"loaded": False}


def test_boq_with_most_activities_linked_weights_progress_by_cost(client):
    pid = new_project(client)["id"]
    acts = load_schedule()
    rows = "Description,Qty,Rate,Activity\n" + "".join(f"Work for {a.id},1,{1000 * (i + 1)},{a.id}\n" for i, a in enumerate(acts))
    r = client.post(f"/api/projects/{pid}/boq", files={"file": ("boq.csv", rows.encode(), "text/csv")})
    assert r.status_code == 200, r.text
    assert r.json()["linked_pct"] == 100
    sa = client.get(f"/api/projects/{pid}/schedule-analysis").json()
    assert sa["basis"] == "cost" and sa["cost_source"] == "boq"
    assert sa["bac"] == sum(1000 * (i + 1) for i in range(len(acts)))


def test_another_company_gets_404_and_bad_files_are_refused(client, other):
    pid = new_project(client)["id"]
    client.post(f"/api/projects/{pid}/boq", files={"file": ("boq.xlsx", workbook(), "application/octet-stream")})
    assert other.get(f"/api/projects/{pid}/boq").status_code == 404
    assert other.post(f"/api/projects/{pid}/boq/links", json={"accept_suggestions": True}).status_code == 404
    assert other.delete(f"/api/projects/{pid}/boq").status_code == 404
    assert client.get(f"/api/projects/{pid}/boq").json()["loaded"]
    bad = client.post(f"/api/projects/{pid}/boq", files={"file": ("boq.xlsx", b"not a workbook", "application/octet-stream")})
    assert bad.status_code == 400
    bad = client.post(f"/api/projects/{pid}/boq", files={"file": ("boq.pdf", b"%PDF-1.4", "application/pdf")})
    assert bad.status_code == 400


FIXTURE = __import__("pathlib").Path(__file__).parent / "fixtures" / "boq_two_row_header.xls"


def test_legacy_xls_with_a_two_row_header_and_ditto_items():
    d = boq.read_boq(FIXTURE, "boq.xls")                 # "Rate" above "in figures"; a "Rate in words" column
    assert [i["amount"] for i in d["items"]] == [1_500_000, 160_000, 200_000]
    acts = load_schedule()
    boq.suggest(d["items"], acts)
    ditto, prov = d["items"][1], d["items"][2]
    assert ditto["context"].startswith("Brick masonry") and set(ditto["activities"]) == {"A13", "A14", "A15", "A16"}
    assert prov["source"] == "none"                      # provisional sums are never suggested


def test_trade_wide_items_spread_over_the_whole_trade(tmp_path):
    acts = load_schedule()
    d = read(tmp_path, b"Description,Qty,Rate\nSteel reinforcement Grade 60 deformed bars,10,290000\n", "r.csv")
    boq.suggest(d["items"], acts)
    structure = {a.id for a in acts if a.trade == "Structure"}
    assert set(d["items"][0]["activities"]) == structure  # every structural activity, the roof slab included


def test_contract_assumptions_replace_the_defaults_and_coverage_is_listed(client):
    pid = new_project(client)["id"]
    client.post(f"/api/projects/{pid}/boq", files={"file": ("boq.xlsx", workbook(activity_column=True), "application/octet-stream")})
    b = client.get(f"/api/projects/{pid}/boq").json()
    assert b["assumptions"]["premium_source"] == "default" and any("VERIFY" in n for n in b["notes"])
    a02 = next(a for a in b["activities"] if a["id"] == "A02")
    r = client.post(f"/api/projects/{pid}/boq/assumptions",
                    json={"acceleration_premium_pct": 100, "labour_plant_share_pct": {"Structure": 50}})
    b2 = r.json()
    assert b2["assumptions"]["premium_source"] == "project" and b2["assumptions"]["labour_plant_share"]["Structure"] == 0.5
    assert next(a for a in b2["activities"] if a["id"] == "A02")["crash_cost_per_day"] == 2 * a02["crash_cost_per_day"]
    a03 = next(a for a in b2["activities"] if a["id"] == "A03")
    assert a03["labour_plant"] == round(2_000_000 * 0.5)  # the contract's Structure share, not the default
    assert {u["id"] for u in b2["unpriced"]} >= {"A01", "A23"} and b2["activity_coverage_pct"] < 50
    # a re-issued BOQ keeps the contract's figures; a share of null goes back to the default
    client.post(f"/api/projects/{pid}/boq", files={"file": ("boq.xlsx", workbook(), "application/octet-stream")})
    b3 = client.post(f"/api/projects/{pid}/boq/assumptions", json={"labour_plant_share_pct": {"Structure": None}}).json()
    assert b3["assumptions"]["acceleration_premium"] == 1.0
    assert b3["assumptions"]["share_sources"]["Structure"] == "default"
    assert client.post(f"/api/projects/{pid}/boq/assumptions", json={"acceleration_premium_pct": 900}).status_code == 422
    bad = client.post(f"/api/projects/{pid}/boq", files={"file": ("boq.xls", b"not an xls", "application/octet-stream")})
    assert bad.status_code == 400


def _fill(template: str, done: dict) -> bytes:
    """Fill "Qty to date" in REVIVE's measurement template: done = {item no: share of the BOQ quantity}."""
    import csv as _csv
    rows = list(_csv.reader(io.StringIO(template)))
    for r in rows[1:]:
        if r[2] in done and r[5]:
            r[7] = f"{float(r[5]) * done[r[2]]:g}"
    buf = io.StringIO()
    _csv.writer(buf).writerows(rows)
    return buf.getvalue().encode()


def test_measurement_fills_repeated_work_in_planned_order(tmp_path):
    acts = load_schedule()
    d = read(tmp_path, b"Description,Qty,Rate,Activity\nBrick masonry,100,1000,A13;A14;A15;A16\n"
                       b"Roof waterproofing,10,1000,A17\nExtra excavation,5,1000,A02\n", "b.csv")
    sheet = tmp_path / "m.csv"
    sheet.write_text("Description,Qty to date\nBrick masonry,40\nRoof waterproofing,15\nSomething else,3\n")
    m = boq.read_measurement(sheet, "m.csv", d)
    assert m["report"]["matched"] == 2 and m["report"]["unmatched"] == 1 and m["report"]["over_measured"] == 1
    from revive.scheduling import cpm
    r = boq.measured_progress(d, m["done"], acts, cpm(acts)["es"])
    # masonry 40 % of 82 days of work: the ground floor (22 d) is full before level 1 starts filling
    assert r["pct"]["A13"] == 100 and 0 < r["pct"]["A14"] < 100 and r["pct"]["A16"] == 0
    assert r["pct"]["A17"] == 100 and r["pct"]["A02"] == 0           # over-measurement is capped; unmeasured is 0
    assert r["value"] == 40_000 + 10_000 and "A01" in r["unmeasured"]
    with pytest.raises(ValueError):
        bad = tmp_path / "x.csv"
        bad.write_text("Description,Qty\nBrick masonry,40\n")
        boq.read_measurement(bad, "x.csv", d)                       # no cumulative column


def test_measurement_becomes_a_dated_progress_update(client, other):
    pid = new_project(client)["id"]
    client.post(f"/api/projects/{pid}/boq", files={"file": ("boq.xlsx", workbook(activity_column=True), "application/octet-stream")})
    client.post(f"/api/projects/{pid}/boq/links", json={"accept_suggestions": True})
    t = client.get(f"/api/projects/{pid}/boq/measurement-template")
    assert t.status_code == 200 and t.headers["content-type"].startswith("text/csv") and "Qty to date" in t.text
    assert other.get(f"/api/projects/{pid}/boq/measurement-template").status_code == 404
    sheet = _fill(t.text, {"1.1": 1.0, "2.2": 0.5})
    r = client.post(f"/api/projects/{pid}/boq/measurement", data={"as_of": "2026-03-01", "elapsed_pct": "25"},
                    files={"file": ("m.csv", sheet, "text/csv")})
    assert r.status_code == 200, r.text
    sa = r.json()
    u = sa["history"][-1]
    assert u["format"] == "BOQ measurement" and u["cpi"] is None          # measured value is never actual cost
    assert u["measured"]["value"] == 1_000_000 + 1_000_000                 # 100 % of 1.1 and 50 % of 2.2
    assert sa["suggested_inputs"]["inputs"]["cert_25"] == round(100 * 2_000_000 / 6_600_000, 1)
    assert any("BOQ measurement" in n for n in sa["notes"])
    prog = client.get(f"/api/projects/{pid}").json()["progress"]
    assert prog["activities"]["A02"] == 100 and prog["activities"]["A03"] == 50
    assert other.post(f"/api/projects/{pid}/boq/measurement", files={"file": ("m.csv", sheet, "text/csv")}).status_code == 404
