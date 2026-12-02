"""Variations register, delay events with their time impact, and the audit trail."""
import pytest

from revive import boq, delay, projects
from revive.registers import clean_event, clean_variation
from revive.scheduling import cpm, load_schedule

from conftest import new_project

ACTS = {a.id for a in load_schedule()}
AT_25 = {"planned_months": 12, "spi_25": 1.0, "cpi_25": 1.0}      # on programme at 25 % of contract time


def _project(client, **extra):
    return new_project(client, start_date="2026-01-01", inputs=AT_25, gate="G25", details={"planned_months": 12}, **extra)


def test_a_variation_grants_time_only_when_approved():
    v = clean_variation({"title": "Extra basement", "status": "submitted", "days_granted": 10,
                         "activities": ["A03", "NOPE"], "boq_items": [1, 99]}, ACTS, {1, 2})
    assert v["days_granted"] == 0 and v["activities"] == ["A03"] and v["boq_items"] == [1]
    v = clean_variation({"status": "approved", "days_granted": 10}, ACTS, {1}, existing=v)
    assert v["days_granted"] == 10 and v["title"] == "Extra basement"
    with pytest.raises(ValueError):
        clean_variation({"title": "  "}, ACTS, set())
    with pytest.raises(ValueError):
        clean_event({"title": "Late drawings", "activity": "NOPE", "days": 5}, ACTS, set())
    e = clean_event({"title": "Late drawings", "activity": "A08", "days": 5, "date": "2026-03-01"}, ACTS, set())
    assert e["notice_due"] == "2026-03-29" and e["responsibility"] == "employer" and e["kind"] == "prolong"


def test_approved_variations_add_work_to_their_activities():
    vos = [{"status": "approved", "activities": ["A03"], "value_pkr": 4e6},
           {"status": "submitted", "activities": ["A04"], "value_pkr": 9e6}]          # not decided: no effect
    ov = boq.overlay(None, vos)
    assert boq.budgets(ov, load_schedule()) == {"A03": 4e6}


def test_time_impact_follows_float_and_responsibility(client):
    p = projects.get(client.user["company_id"], _project(client)["id"])         # the full row, with its saved inputs
    acts = load_schedule()
    with projects.scope(p):
        ctx = delay._status(p)
    tf = ctx["upd"]["cpm"]["tf"]
    critical = next(i for i in ("A08", "A10", "A12") if tf[i] < 1e-6)
    slack = max((i for i in ctx["upd"]["active"]), key=lambda i: tf[i])
    events = [{"id": 1, "title": "Late drawings", "activity": critical, "days": 10, "kind": "prolong", "responsibility": "employer"},
              {"id": 2, "title": "Crane breakdown", "activity": critical, "days": 5, "kind": "prolong", "responsibility": "contractor"},
              {"id": 3, "title": "Landscape design change", "activity": slack, "days": 5, "kind": "prolong", "responsibility": "employer"},
              {"id": 4, "title": "Mobilisation dispute", "activity": "A01", "days": 30, "kind": "prolong", "responsibility": "employer"}]
    with projects.scope(p):
        t = delay.time_impact(p, events)
    by = {e["id"]: e for e in t["events"]}
    assert by[1]["impact_days"] == 10 and by[1]["absorbed_days"] == 0            # critical: every day counts
    assert by[3]["impact_days"] == 0 and by[3]["absorbed_days"] == 5             # float takes it all
    assert by[4]["activity_complete"] and by[4]["impact_days"] == 0              # done before the status date
    assert t["impact_all_days"] == 15 and t["eot_indicative_days"] == 10 and t["contractor_days"] == 5
    assert any("Concurrent" in n for n in t["notes"])
    assert t["impacted_finish_day"] == pytest.approx(t["unimpacted_finish_day"] + 15, abs=0.11)
    # holding a start: the activity waits for the event date plus the delay
    hold = [{"id": 5, "title": "Access", "activity": critical, "days": 7, "kind": "hold", "responsibility": "neutral",
             "date": None}]
    with projects.scope(p):
        h = delay.time_impact(p, hold)
    es = ctx["upd"]["cpm"]["es"][critical]
    assert h["events"][0]["impact_days"] == pytest.approx(max(0.0, ctx["at"] + 7 - es), abs=0.11)
    assert cpm(acts)["finish"] == t["planned_finish_day"]


def test_registers_api_moves_the_recovery_target_and_keeps_a_history(client, other):
    p = _project(client)
    pid = p["id"]
    r = client.post(f"/api/projects/{pid}/variations",
                    json={"title": "Extra basement", "status": "approved", "value_pkr": 5e6, "days_granted": 12,
                          "activities": ["A03"]})
    assert r.status_code == 200, r.text
    vo = r.json()["variations"][0]
    assert vo["number"] == "VO-01" and r.json()["extension_days"] == 12
    r = client.post(f"/api/projects/{pid}/delay-events",
                    json={"title": "Late drawings", "activity": "A08", "days": 10, "days_granted": 3, "variation": vo["id"]})
    assert r.status_code == 200 and r.json()["extension_days"] == 15
    ev = r.json()["events"][0]
    assert r.json()["impact"]["available"] and r.json()["impact"]["events"][0]["id"] == ev["id"]
    body = {"gate": "G25", "spi": 0.9, "time_overrun_pct": 30}
    rec = client.post("/api/recovery", json=body, headers={"X-Revive-Project": str(pid)}).json()
    assert rec["extension_days"] == 15 and rec["deadline_day"] == pytest.approx(rec["planned_finish_day"] + 15, abs=0.11)
    r = client.patch(f"/api/projects/{pid}/variations/{vo['id']}", json={"status": "rejected"})
    assert r.json()["variations"][0]["days_granted"] == 0 and r.json()["extension_days"] == 3
    assert client.post(f"/api/projects/{pid}/delay-events", json={"title": "x", "activity": "A08", "days": 0}).status_code == 422
    # another company sees nothing and changes nothing
    assert other.get(f"/api/projects/{pid}/registers").status_code == 404
    assert other.patch(f"/api/projects/{pid}/variations/{vo['id']}", json={"status": "approved"}).status_code == 404
    assert other.delete(f"/api/projects/{pid}/delay-events/{ev['id']}").status_code == 404
    assert other.get(f"/api/projects/{pid}/audit").status_code == 404
    assert client.delete(f"/api/projects/{pid}/variations/{vo['id']}").json()["events"][0]["variation"] is None
    hist = client.get(f"/api/projects/{pid}/audit").json()["entries"]
    actions = [h["action"] for h in hist]
    assert actions[:4] == ["Variation deleted", "Variation edited", "Delay event added", "Variation added"]
    assert actions[-1] == "Project created" and hist[0]["user_name"] == "Test Admin"
    assert "approved -> rejected" in hist[1]["detail"]


def test_over_measurement_needs_a_variation(client):
    from test_boq import _fill, workbook
    pid = _project(client)["id"]
    client.post(f"/api/projects/{pid}/boq", files={"file": ("boq.xlsx", workbook(activity_column=True), "application/octet-stream")})
    client.post(f"/api/projects/{pid}/boq/links", json={"accept_suggestions": True})
    t = client.get(f"/api/projects/{pid}/boq/measurement-template").text
    client.post(f"/api/projects/{pid}/boq/measurement", data={"as_of": "2026-04-01", "elapsed_pct": "25"},
                files={"file": ("m.csv", _fill(t, {"1.1": 1.3}), "text/csv")})          # 130 % of excavation
    s = client.get(f"/api/projects/{pid}/registers").json()["summary"]
    assert [i["no"] for i in s["over_measured_uncovered"]] == ["1.1"]
    client.post(f"/api/projects/{pid}/variations", json={"title": "Deeper excavation", "status": "approved", "boq_items": [0]})
    assert client.get(f"/api/projects/{pid}/registers").json()["summary"]["over_measured_uncovered"] == []
    assert any(h["action"] == "BOQ measurement uploaded" for h in client.get(f"/api/projects/{pid}/audit").json()["entries"])


def test_deleting_a_project_removes_its_history(client):
    pid = _project(client)["id"]
    cid = client.user["company_id"]
    assert projects.history(cid, pid)
    projects.delete(cid, pid)
    assert projects.history(cid, pid) == []


def test_evidence_pack_carries_the_claims(client):
    pid = _project(client)["id"]
    client.post(f"/api/projects/{pid}/delay-events", json={"title": "Late drawings", "activity": "A08", "days": 10})
    client.post(f"/api/projects/{pid}/variations", json={"title": "Extra basement", "status": "approved", "days_granted": 5})
    c = client.get(f"/api/projects/{pid}/evidence").json()["claims"]
    assert c["events"][0]["title"] == "Late drawings" and c["impact"]["available"]
    assert c["variations"][0]["number"] == "VO-01" and c["extension_days"] == 5 and c["notice_days"] == 28
