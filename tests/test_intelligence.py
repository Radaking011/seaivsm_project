"""Discovery, bottleneck ranking, capacity simulation, text input, ontology and the PDF report."""

import json

import numpy as np
import pandas as pd

from src import audit_log, discovery, insights, report_pdf
from src.capacity_simulation import simulate
from src.ontology import describe
from src.statistics_engine import log_statistics
from src.text_process import steps_from_text
from tests.test_api import HEADERS, client, sign_in  # noqa: F401  (fixture)


def log(orders: int = 60) -> pd.DataFrame:
    rows = []
    rng = np.random.default_rng(1)
    for order in range(orders):
        clock = pd.Timestamp("2026-01-05 08:00") + pd.Timedelta(hours=order)
        for activity, minutes, wait in (("Saw Cut", 5, 0), ("CNC Turning", 30, 10), ("Final Inspection", 4, 2)):
            clock += pd.Timedelta(minutes=wait)
            took = minutes + float(rng.uniform(0, 2))
            end = clock + pd.Timedelta(minutes=took)
            rows.append({"case_id": f"O{order}", "activity": activity, "start_time": clock, "end_time": end,
                         "duration_minutes": took, "value_classification": "UNKNOWN"})
            clock = end
    return pd.DataFrame(rows)


def test_ranking_counts_work_and_the_wait_before_it():
    rows = insights.ranking(log())
    assert [r["operation"] for r in rows] == ["CNC Turning", "Saw Cut", "Final Inspection"] or rows[0]["operation"] == "CNC Turning"
    top = rows[0]
    assert abs(top["minutes_per_order"] - 41) < 1.5 and top["low"] <= top["minutes_per_order"] <= top["high"]
    assert top["first_place_pct"] == 100
    advice = insights.recommendations(rows, 60)
    assert advice and all(a["evidence"] and a["confidence"] in {"Low", "Medium", "High"} for a in advice)
    assert "CNC Turning" in " ".join(insights.summary(log(), rows, 0))


def test_miners_replay_a_single_route_log():
    found = discovery.discover(log())
    inductive = next(m for m in found["models"] if m["algorithm"] == "Inductive miner")
    assert inductive["fitness"] == 1.0 and inductive["precision"] == 1.0
    assert found["variant_count"] == 1 and len(found["edges"]) == 2


def test_more_machines_shorten_the_queue_and_overload_is_reported():
    steps = [{"activity": "Turn", "durations": np.array([10.0, 12.0]), "resources": 1, "factor": 1.0}]
    busy = simulate(steps, 480, 60)  # one every 8 minutes against 11 minutes of work
    assert busy["overloaded"] == ["Turn"]
    two = simulate([{**steps[0], "resources": 2}], 480, 60)
    assert two["overloaded"] == [] and two["lead_minutes"] < busy["lead_minutes"]
    assert simulate(steps, 480, 60)["lead_minutes"] == busy["lead_minutes"]  # repeatable


def test_a_step_few_orders_visit_is_loaded_less():
    step = {"activity": "Lap", "durations": np.array([20.0]), "resources": 1, "factor": 1.0}
    assert simulate([step], 480, 48)["overloaded"] == ["Lap"]
    rare = simulate([{**step, "visits": 0.25}], 480, 48)
    assert rare["overloaded"] == [] and rare["steps"][0]["load_pct"] == 50


def test_text_becomes_steps_with_only_the_stated_times():
    steps = steps_from_text("1. Cut bar stock 5 min\nWait 30 min, then CNC turning takes 2 hours\nInspect the part")
    assert [(s["name"], s["minutes"], s["wait"]) for s in steps] == [
        ("Cut bar stock", 5.0, None), ("CNC turning", 120.0, 30.0), ("Inspect the part", None, None)]


def test_ontology_leaves_the_unknown_unmapped():
    assert describe("CNC Milling-Drilling")["category"] == "Machining"
    assert describe("In-Process Inspection")["category"] == "Inspection"
    assert describe("Zyx")["category"] == "Unmapped"


def test_logs_get_control_charts_per_operation():
    events = log()
    charts = log_statistics(events)["charts"]
    assert {c["activity"] for c in charts} == {"Saw Cut", "CNC Turning", "Final Inspection"}
    assert all("out_of_control" in c["chart"] for c in charts)


def test_report_is_a_pdf_and_audit_is_kept(tmp_path):
    content = report_pdf.build("x <y>", [{"heading": "A & B", "text": ["<t>"], "flow": ["one\ntwo"],
                                          "rows": [{"a_b": None, "c": float("nan")}]}])
    assert content.startswith(b"%PDF")
    audit_log.record(tmp_path / "h.db", "u", "Analyse", "f.csv", "abc")
    assert audit_log.entries(tmp_path / "h.db")[0]["item"] == "f.csv"


def test_new_endpoints_over_a_loaded_log(client):
    sign_in(client)
    client.headers.update(HEADERS)
    mapping = {"case_id": "case_id", "activity": "activity", "start_time": "start_time", "end_time": "end_time"}
    uploaded = client.post("/api/analyze", files={"file": ("log.csv", log().to_csv(index=False), "text/csv")},
                           data={"mapping": json.dumps(mapping)})
    assert uploaded.status_code == 200 and uploaded.json()["ok"]
    for path in ("/api/insights", "/api/discovery", "/api/capacity", "/api/statistics", "/api/audit"):
        assert client.get(path).status_code == 200, path
    run = client.post("/api/capacity", json={"available_minutes": 480, "demand_units": 4,
                                             "plans": [{"name": "A", "cycle_pct": 20, "extra_resources": 1}]})
    assert run.status_code == 200 and [s["name"] for s in run.json()["scenarios"]] == ["Current", "A"]
    assert client.post("/api/text-process", json={"text": "Cut 5 min then weld 3 min"}).status_code == 200
    report = client.get("/api/report.pdf")
    assert report.status_code == 200 and report.content.startswith(b"%PDF")
    assert client.get("/api/export.xlsx").status_code == 200
