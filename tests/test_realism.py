"""Checks that keep the numbers honest on a real project: applicability, the demo schedule, the progress basis."""
from conftest import new_project
from test_schedule_analysis import xer

TYPICAL = {"planned_months": 24, "spi_25": 0.9, "cpi_25": 0.95, "cert_25": 18, "project_type": "Highway"}


def test_forecast_says_when_a_project_is_unlike_the_training_data(client):
    def check(inputs):
        r = client.post("/api/predict", json={"inputs": inputs, "gate": "G25"})
        assert r.status_code == 200, r.text
        return r.json()["applicability"]
    assert check(TYPICAL)["status"] == "inside"
    rare = check({**TYPICAL, "project_type": "Bridge"})                # only 3 bridges were in the training data
    assert rare["status"] == "edge" and "Bridge" in rare["reasons"][0]
    far = check({**TYPICAL, "spi_25": 0.3})                            # training SPI at 25 % runs 0.8 to 0.98
    assert far["status"] == "outside" and any("SPI" in r and "outside the training range" in r for r in far["reasons"])


def test_recovery_says_when_it_runs_on_the_demo_schedule(client):
    p = new_project(client)
    hdr = {"X-Revive-Project": str(p["id"])}
    body = {"gate": "G25", "spi": 0.85, "time_overrun_pct": 40, "high_risk_probability": 0.7}
    r = client.post("/api/recovery", json=body, headers=hdr).json()
    assert r["schedule"]["demo"] is True and "demo schedule" in r["schedule"]["warning"]
    o = r["optimisation"]
    assert {"overheads_saved_pkr", "fast_tracking", "recovery_cost_pkr", "crash_days_by_trade"} <= set(o)
    up = client.post("/api/schedule/upload", headers=hdr, files={"file": ("plan.xer", xer().encode(), "application/octet-stream")})
    assert up.status_code == 200, up.text
    r = client.post("/api/recovery", json=body, headers=hdr).json()
    assert r["schedule"] == {"demo": False, "warning": None}


def test_progress_can_be_weighted_by_labour_hours(client):
    p = new_project(client)
    client.post("/api/schedule/upload", headers={"X-Revive-Project": str(p["id"])},
                files={"file": ("plan.xer", xer().encode(), "application/octet-stream")})
    auto = client.get(f"/api/projects/{p['id']}/schedule-analysis").json()
    assert auto["basis"] == "cost"
    lab = client.get(f"/api/projects/{p['id']}/schedule-analysis?basis=labour").json()
    assert lab["basis"] == "labour" and lab["labour_hours"] == 80 + 160 + 80          # masons only, not cement
    dur = client.get(f"/api/projects/{p['id']}/schedule-analysis?basis=duration").json()
    assert dur["basis"] == "duration"
    assert client.get(f"/api/projects/{p['id']}/schedule-analysis?basis=bogus").status_code == 422
