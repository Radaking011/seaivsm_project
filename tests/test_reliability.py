"""Step A: nothing is invented, corrections are traceable, warnings travel, scores are independent."""

import io
import math
import os
from pathlib import Path

import openpyxl
import pandas as pd
import pytest

pytest.importorskip("fastapi")

from src.classification_benchmark import EVIDENCE_COLUMNS, LABEL_COLUMNS, load_pairs
from src.process_definition import assess, what_if
from src.research_evaluation import run_complete_research_benchmark
from src.step_details import attach_details, parse_characteristics
from tests.test_api import HEADERS, client, sign_in  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
# The owner's document is not stored in the repository.
WHEEL_HUB = Path(os.environ.get("WHEEL_HUB_PDF", ROOT / ".local" / "fixtures" / "Process-Flow-EML2322L-020-R1.pdf"))


def steps(*values):
    """(cycle, wait, kind) per step."""
    return [{"name": f"Op {i}", "cycle": c, "wait": w, "kind": k} for i, (c, w, k) in enumerate(values, 1)]


def value(result, name):
    return result["totals"][name]["value"]


# ---------------------------------------------------------------- uncertainty propagation
def test_no_times_means_no_totals():
    result = assess(steps((None, None, ""), (None, None, "")))
    assert all(total["value"] is None and total["status"] == "UNAVAILABLE" for total in result["totals"].values())
    assert "cycle time missing for step 1, 2" in result["totals"]["lead_time_minutes"]["reason"]
    assert [o["value_classification"] for o in result["operations"]] == ["UNKNOWN", "UNKNOWN"]


def test_typed_cycle_times_do_not_make_waiting_lead_or_efficiency_appear():
    result = assess(steps((10, None, "VA"), (20, None, "NNVA")))
    assert value(result, "processing_minutes") == 30 and value(result, "value_added_minutes") == 10
    for name in ("waiting_minutes", "lead_time_minutes", "pce_pct"):
        assert value(result, name) is None, name


def test_one_missing_waiting_time_blocks_lead_time():
    result = assess(steps((10, None, "VA"), (20, 5, "VA"), (30, None, "VA")))
    assert value(result, "lead_time_minutes") is None and value(result, "pce_pct") is None
    assert "before step 3" in result["totals"]["lead_time_minutes"]["reason"]


def test_efficiency_needs_every_class():
    result = assess(steps((10, None, "VA"), (20, 0, "")))
    assert value(result, "lead_time_minutes") == 30
    assert value(result, "value_added_minutes") is None and value(result, "pce_pct") is None


def test_complete_inputs_give_exact_totals_and_a_stated_waiting_of_zero_counts():
    result = assess(steps((10, None, "VA"), (30, 0, "NNVA"), (10, 10, "VA")))
    assert [value(result, n) for n in ("processing_minutes", "waiting_minutes", "lead_time_minutes")] == [50, 10, 60]
    assert value(result, "pce_pct") == pytest.approx(33.33, abs=0.01)


def test_a_scenario_cannot_fill_a_missing_time():
    future = what_if(steps((10, None, "VA"), (None, 8, "VA")), {1: {"cycle": 50}, 2: {"cycle": 90, "wait": 25}})
    assert [o["cycle_minutes"] for o in future["operations"]] == [5, None]
    assert future["operations"][1]["wait_minutes"] == 6 and value(future, "lead_time_minutes") is None


# ---------------------------------------------------------------- through the API and into exports
def define(client, *values, source="routing.pdf"):
    body = {"source": source, "steps": [
        {"name": f"Op {i}", "cycle": c, "wait": w, "kind": k} for i, (c, w, k) in enumerate(values, 1)]}
    response = client.post("/api/process", json=body, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def workbook(client):
    book = openpyxl.load_workbook(io.BytesIO(client.get("/api/export.xlsx").content))
    return {sheet.title: list(sheet.iter_rows(values_only=True)) for sheet in book}


def test_document_without_times_shows_unavailable_everywhere(client):
    sign_in(client)
    data = define(client, (None, None, ""), (None, None, ""))
    assert data["kind"] == "process" and data["summary"] == {} and data["orders"] == []
    assert any("Cycle time unavailable for 2 of 2" in w for w in data["warnings"])
    assert any("Waiting time unavailable for 1 of 1" in w for w in data["warnings"])
    for path in ("/api/vsm", "/api/trace?kind=lead_time", "/api/conformance"):
        assert client.get(path).status_code == 404, path
    sheets = workbook(client)
    assert any("Cycle time unavailable" in row[0] for row in sheets["Data Quality"])
    assert {row[1] for row in sheets["Totals"][1:]} == {"Unavailable"}
    assert {row[3] for row in sheets["Operations"][1:]} == {"Unavailable"}
    assert "data_quality_warning" in client.get("/api/export/totals.csv").text.splitlines()[0]


def test_document_scenario_is_exported_as_hypothetical(client):
    sign_in(client)
    define(client, (10, None, "VA"), (20, 5, "NNVA"))
    future = client.post("/api/process/simulate", json=[{"number": 2, "cycle": 50}], headers=HEADERS).json()
    assert future["totals"]["lead_time_minutes"]["value"] == 25
    rows = workbook(client)["Future Scenario"]
    assert any(row[:4] == ("lead_time_minutes", 35, 25, "HYPOTHETICAL") for row in rows)


def test_log_warnings_reach_the_workbook_and_csv(client):
    sign_in(client)
    data = client.post("/api/sample", headers=HEADERS).json()
    assert data["warnings"][0].startswith("Synthetic sample data")
    assert workbook(client)["Data Quality"][1][0].startswith("Synthetic sample data")
    assert "Synthetic sample data" in client.get("/api/export/order_vsm_kpis.csv").text


LOG = ("case_id,activity,start_time,end_time\n"
       "1,Cut,2026-01-01 08:00,2026-01-01 08:10\n1,Pack,2026-01-01 08:20,2026-01-01 08:30\n")


def analyse(client, classes):
    import json
    return client.post("/api/analyze", files={"file": ("log.csv", LOG)}, data={"classes": json.dumps(classes)},
                       headers=HEADERS).json()


def test_manual_class_replaces_the_rule_explanation_and_keeps_history(client):
    sign_in(client)
    before = {e["activity"]: e for e in analyse(client, {})["events"]}
    after = {e["activity"]: e for e in analyse(client, {"Cut": "VA"})["events"]}
    assert after["Cut"]["value_classification"] == "VA" and after["Cut"]["rule_id"] == "USER-DECLARED"
    assert "not derived by the rules" in after["Cut"]["rationale"]
    assert after["Cut"]["baseline_value_classification"] == before["Cut"]["value_classification"] == "UNKNOWN"
    assert after["Cut"]["baseline_rule_id"] == before["Cut"]["rule_id"]
    assert after["Pack"]["rule_id"] == before["Pack"]["rule_id"]  # untouched

    analyse(client, {"Cut": "VA"})   # unchanged: nothing new recorded
    analyse(client, {"Cut": "NVA"})
    rows = workbook(client)["Classification History"]
    columns = {name: i for i, name in enumerate(rows[0])}
    assert [(r[columns["from"]], r[columns["to"]], r[columns["user"]]) for r in rows[1:]] == [
        ("UNKNOWN", "VA", "owner"), ("VA", "NVA", "owner")]


def test_document_class_corrections_are_recorded_including_withdrawal(client):
    sign_in(client)
    define(client, (None, None, "VA"), (None, None, ""))
    define(client, (None, None, "NNVA"), (None, None, ""))
    data = define(client, (None, None, ""), (None, None, ""))
    assert [(h["item"], h["from"], h["to"]) for h in data["process"]["history"]] == [
        ("Op 1", "UNKNOWN", "VA"), ("Op 1", "VA", "NNVA"), ("Op 1", "NNVA", "UNKNOWN")]


# ---------------------------------------------------------------- independent benchmark
def write_benchmark(folder, evidence, labels):
    folder.mkdir(exist_ok=True)
    pd.DataFrame(evidence, columns=list(EVIDENCE_COLUMNS)).to_csv(folder / "events_evidence.csv", index=False)
    pd.DataFrame(labels, columns=list(LABEL_COLUMNS)).to_csv(folder / "reference_labels.csv", index=False)


EVIDENCE = [{"item_id": "a", "activity": "CNC Machining", "customer_spec_verified": "1"},
            {"item_id": "b", "activity": "CNC Machining"}]


def labelled(a, b, status="REVIEWED", reviewer="expert"):
    return [{"item_id": i, "expected_classification": c, "reviewer": reviewer, "review_status": status}
            for i, c in (("a", a), ("b", b))]


def test_predictions_do_not_depend_on_the_labels(tmp_path):
    write_benchmark(tmp_path, EVIDENCE, labelled("VA", "UNKNOWN"))
    first, _ = load_pairs(tmp_path)
    write_benchmark(tmp_path, EVIDENCE, labelled("NVA", "VA"))
    second, reference = load_pairs(tmp_path)
    assert first == second == ["VA", "UNKNOWN"] and reference == ["NVA", "VA"]


def test_only_reviewed_labels_count_and_labels_in_evidence_are_refused(tmp_path):
    write_benchmark(tmp_path, EVIDENCE, labelled("VA", "VA", status="PENDING_EXPERT_REVIEW"))
    assert load_pairs(tmp_path) == ([], [])
    write_benchmark(tmp_path, EVIDENCE, labelled("VA", "VA", reviewer=""))
    assert load_pairs(tmp_path) == ([], [])
    pd.DataFrame([{"item_id": "a", "activity": "x", "expected_classification": "VA"}]).to_csv(
        tmp_path / "events_evidence.csv", index=False)
    with pytest.raises(ValueError, match="must not carry labels"):
        load_pairs(tmp_path)


def test_shipped_benchmark_reports_no_score():
    metrics = run_complete_research_benchmark().classification_metrics
    assert metrics.total_evaluated == 0 and "NOT_EVALUATED" in metrics.notes
    assert math.isnan(metrics.accuracy) and math.isnan(metrics.weighted_f1)


# ---------------------------------------------------------------- document linking
def test_columns_beside_the_operation_are_linked_and_department_is_not_invented():
    sheet = [["Step Number", "Operation", "Operation Code", "Input", "Equipment"],
             ["1", "Receive", "R-1", "Bar stock", "Scale"], ["2", "Saw", "S-1", "Tagged bar", "Band saw"]]
    buffer = io.BytesIO()
    pd.DataFrame(sheet).to_excel(buffer, index=False, header=False)
    out = attach_details(buffer.getvalue(), "flow.xlsx", [{"name": "Receive"}, {"name": "Saw"}])
    assert out[1]["code"] == "S-1" and out[1]["details"]["equipment"]["value"] == "Band saw"
    assert out[1]["details"]["inputs"]["link"] == "same row" and "department" not in out[1]["details"]


def test_a_cut_off_characteristic_list_keeps_whole_entries_only():
    text = "[{'id': 'SC-1', 'type': 'SC', 'description': 'Bore'}, {'id': 'KC-2', 'type': 'KC', 'descr"
    items = parse_characteristics(text)
    assert [(i["id"], i["type"]) for i in items] == [("SC-1", "SC"), ("", "")]
    assert "cut off" in items[1]["description"]
    assert parse_characteristics("Critical bore, check closely") == [
        {"id": "", "type": "", "description": "Critical bore, check closely"}]  # no type is guessed


@pytest.mark.skipif(not WHEEL_HUB.is_file(), reason="wheel hub document not available")
def test_wheel_hub_regression(client):
    sign_in(client)
    found = client.post("/api/intake", files={"file": ("hub.pdf", WHEEL_HUB.read_bytes())}, headers=HEADERS).json()
    operations = found["steps"]
    assert [o["code"] for o in operations] == [
        "RI-001", "SAW-001", "CNC-T-001", "CNC-T-002", "CNC-T-003", "CNC-M-001", "DBR-001", "IPI-001", "CLN-001",
        "FI-001", "DOC-001"]
    assert all(o["minutes"] is None for o in operations)
    for field in ("description", "inputs", "outputs", "equipment", "control_method", "responsible"):
        assert all(field in o["details"] for o in operations), field
    assert not any("department" in o["details"] for o in operations)
    safety = {o["code"]: [c["id"] for c in o["details"].get("characteristics", []) if c["type"] == "SC"]
              for o in operations}
    assert {code: ids for code, ids in safety.items() if ids} == {
        "CNC-T-002": ["SC-001"], "CNC-M-001": ["SC-002", "SC-003"],
        "IPI-001": ["SC-001-IPI", "SC-002-IPI", "SC-003-IPI"], "FI-001": ["SC-001-FI", "SC-002-FI"]}
    bore = next(c for c in operations[3]["details"]["characteristics"] if c["id"] == "SC-001")
    assert bore["tolerance"].startswith("+0.002 / +0.001 in") and bore["source"] == "page 24"

    data = client.post("/api/process", json={"source": "hub.pdf", "steps": [
        {"name": o["name"], "code": o["code"], "details": o["details"]} for o in operations]}, headers=HEADERS).json()
    assert all(t["value"] is None for t in data["process"]["totals"].values())
    assert any("Department" in w for w in data["warnings"]) and any("cut off" in w for w in data["warnings"])
    sheets = workbook(client)
    assert len(sheets["Operations"]) == 12
    assert any(row[0] == 4 and "SC-001" in row for row in sheets["Characteristics"])
