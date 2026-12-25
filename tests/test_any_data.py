"""Files with any separator or column names, readings, statistics and the explained model."""

import io

import numpy as np
import openpyxl
import pandas as pd
import pytest

pytest.importorskip("fastapi")

from src.column_intelligence import date_order, suggest
from src.cycle_time_model import train
from src.dashboard import run_in_memory_analysis
from src.statistics_engine import control_chart, log_statistics, measurements
from src.synthetic_data import generate_synthetic_events
from src.tabular_reader import read_table
from tests.test_api import HEADERS, client, sign_in  # noqa: F401
from src.document_intake import _text_table
from src.process_definition import assess, steps_from_times
from src.statistics_engine import measurements

READINGS = "Time;Value\n" + "".join(f"{d:%d.%m.%Y %H:%M};{10 + i % 5},5\n"
                                    for i, d in enumerate(pd.date_range("2026-03-01", periods=40, freq="D")))


def test_semicolons_decimal_commas_and_day_first_dates():
    frame, notes = read_table(READINGS.encode(), "a.csv")
    assert list(frame.columns) == ["Time", "Value"] and frame["Value"].iloc[0] == 10.5
    assert any("';'" in n for n in notes) and date_order(frame["Time"]) == (True, False)
    assert date_order(pd.Series(["03/04/2026"])) == (False, True)
    assert read_table(b"a\tb\n1\t2\n", "a.txt")[0].shape == (1, 2)


def test_a_file_without_a_header_keeps_its_first_row():
    frame, notes = read_table(b"1\t2.5\t3\n4\t5\t6\n", "a.txt")
    assert frame.shape == (2, 3) and list(frame.columns)[0] == "column_1" and "no header" in notes[0]
    assert read_table(b'-1 "19/07/2008 11:55:00"\n1 "19/07/2008 13:17:00"\n', "a.txt")[0].shape == (2, 2)


def test_space_separated_readings():
    frame, notes = read_table(b"3030.93 2564  NaN\n3095.78 2465.14 1\n", "a.txt")
    assert frame.shape == (2, 3) and any("spaces" in n for n in notes)


def test_no_log_columns_are_guessed_for_a_file_that_cannot_be_a_log():
    frame = pd.DataFrame({"date": pd.date_range("2026-01-01", periods=28).astype(str),
                          "Day_of_week": ["Monday", "Friday"] * 14, "department": ["a", "b"] * 14,
                          "no_of_workers": range(28), "actual_productivity": [0.5] * 28})
    assert set(suggest(frame)) == {"start_time"}


def test_dependent_readings_get_no_control_limits_and_dropped_columns_are_named():
    wave = measurements(pd.DataFrame({"x": np.sin(np.arange(200) / 20)}))
    assert wave["columns"][0]["chart"]["reliable"] is False
    assert any("No control limits" in f for f in wave["columns"][0]["findings"])
    wide = measurements(pd.DataFrame(np.random.default_rng(0).normal(size=(30, 15))))
    assert any("12 of 15" in c for c in wide["caveats"])


def test_day_first_is_applied_to_the_whole_column():
    log = ("case_id;activity;start_time;end_time\n"
           "1;Cut;03.04.2026 08:00;03.04.2026 08:30\n1;Pack;15.04.2026 08:00;15.04.2026 08:10\n")
    events = run_in_memory_analysis(log.encode(), "a.csv").classified_events
    assert sorted(t.month for t in events["start_time"]) == [4, 4]


def test_unfamiliar_column_names_are_suggested_with_reasons():
    rows = 60
    frame = pd.DataFrame({
        "Fertigungsauftrag": [f"A{i // 4}" for i in range(rows)],
        "Was": ["Saw", "Turn", "Mill", "Pack"] * (rows // 4),
        "t_a": pd.date_range("2026-01-01", periods=rows, freq="h").astype(str),
        "t_b": (pd.date_range("2026-01-01", periods=rows, freq="h") + pd.Timedelta("20min")).astype(str),
    })
    found = suggest(frame)
    assert {f: s["column"] for f, s in found.items()} == {
        "case_id": "Fertigungsauftrag", "activity": "Was", "start_time": "t_a", "end_time": "t_b"}
    assert all(s["reason"] for s in found.values())


def test_an_uncertain_operation_column_names_the_other_candidates():
    frame = pd.DataFrame({"x": ["p", "q"] * 20, "y": ["r", "s", "t", "u"] * 10, "Maschine": ["m1", "m2"] * 20,
                          "Start": pd.date_range("2026-01-01", periods=40, freq="h").astype(str), "Minutes": [5] * 40})
    found = suggest(frame)
    assert found["machine_id"]["column"] == "Maschine"
    assert found["activity"]["column"] == "x" and "also possible: y" in found["activity"]["reason"]


def test_seconds_are_converted_to_minutes():
    log = "order_id,operation,start_time,duration_sec\n1,Cut,2026-01-01 08:00,120\n"
    assert run_in_memory_analysis(log.encode(), "a.csv").classified_events["duration_minutes"].iloc[0] == 2


def test_control_chart_and_findings():
    values = np.r_[np.tile([9.0, 10, 11], 10), 40.0]
    chart = control_chart(values)
    assert chart["out_of_control"] == 1 and chart["lower"] < 9 < 11 < chart["upper"]
    assert control_chart(values[:5]) is None
    rising = measurements(pd.DataFrame({"x": np.arange(30.0), "y": np.arange(30.0) * 2}))
    assert rising["correlations"][0]["pearson_r"] == pytest.approx(1)
    assert any("rise" in f for f in rising["columns"][0]["findings"])


def test_log_statistics_pareto_and_test():
    events = pd.DataFrame({"activity": ["a"] * 10 + ["b"] * 10, "duration_minutes": [1.0, 2] * 5 + [50.0, 60] * 5})
    found = log_statistics(events)
    assert found["activities"][0]["activity"] == "b" and found["activities"][-1]["cumulative_pct"] == pytest.approx(100)
    assert found["test"]["p_value"] < 0.001


def test_model_refuses_small_logs_and_is_compared_with_the_median():
    events = run_in_memory_analysis(generate_synthetic_events(10, seed=1).to_csv(index=False).encode(), "a.csv")
    assert train(events.classified_events)["status"] == "NOT_TRAINED"
    events = run_in_memory_analysis(generate_synthetic_events(120, seed=2).to_csv(index=False).encode(), "a.csv")
    model = train(events.classified_events)
    assert model["status"] == "TRAINED" and model["orders"] == 120
    assert {"mae", "rmse", "r2"} <= set(model["model_scores"]) and model["baseline_scores"]["mae"] > 0
    assert not {"End time", "Duration"} & set(model["features"])
    assert train(events.classified_events)["model_scores"] == model["model_scores"]  # reproducible


def test_readings_upload_to_statistics_and_export(client):
    sign_in(client)
    preview = client.post("/api/preview", files={"file": ("m.csv", READINGS)}, headers=HEADERS).json()
    assert preview["columns"] == ["Time", "Value"] and "activity" not in preview["mapping"]
    data = client.post("/api/measure", files={"file": ("m.csv", READINGS)}, headers=HEADERS).json()
    assert data["kind"] == "measurement" and data["measurement"]["time_column"] == "Time"
    assert data["measurement"]["columns"][0]["summary"]["n"] == 40
    assert client.get("/api/vsm").status_code == 404
    book = openpyxl.load_workbook(io.BytesIO(client.get("/api/export.xlsx").content))
    assert {"Data Quality", "Statistics", "Findings"} <= set(book.sheetnames)


def test_log_statistics_and_model_reach_the_workbook(client):
    sign_in(client)
    log = generate_synthetic_events(80, seed=3).to_csv(index=False)
    client.post("/api/analyze", files={"file": ("a.csv", log)}, headers=HEADERS)
    assert client.get("/api/model").json() is None
    assert client.get("/api/statistics").json()["findings"]
    assert client.post("/api/model", headers=HEADERS).json()["status"] == "TRAINED"
    book = openpyxl.load_workbook(io.BytesIO(client.get("/api/export.xlsx").content))
    assert {"Operation Statistics", "Model Evaluation", "Shap Importance"} <= set(book.sheetnames)


def test_one_order_option(client):
    sign_in(client)
    log = "Step,Start,End\nCut,2026-01-01 08:00,2026-01-01 08:10\n"
    data = client.post("/api/analyze", files={"file": ("a.csv", log)},
                       data={"mapping": '{"case_id": "__single_order__"}'}, headers=HEADERS).json()
    assert data["ok"] and data["cases"] == ["ONE-ORDER"]


def test_times_without_timestamps_become_averaged_steps():
    frame = pd.DataFrame({"Process Step": ["Cut", "Turn", "Cut", None], "Cycle Time": [4.0, 10.0, 6.0, 3.0],
                          "Queue Time": [1.0, 2.0, 3.0, 9.0]})
    steps, notes = steps_from_times(frame, "Process Step", "Cycle Time", "Queue Time")
    assert [(s["name"], s["minutes"], s["wait"]) for s in steps] == [("Cut", 5.0, 2.0), ("Turn", 10.0, 2.0)]
    assert any("order of the steps" in n for n in notes) and any("1 rows without" in n for n in notes)
    result = assess([{"name": s["name"], "cycle": s["minutes"], "wait": s["wait"], "cycle_source": "file",
                      "wait_source": "file", "kind": ""} for s in steps], "step_times")
    assert result["totals"]["lead_time_minutes"]["value"] == 19.0  # the first queue counts
    assert result["operations"][0]["cycle_status"] == "CALCULATED"
    assert result["totals"]["pce_pct"]["value"] is None


def test_a_row_counter_is_not_analysed_as_a_reading():
    frame = pd.DataFrame({"Time": range(1, 51), "Value": [10 + i % 7 for i in range(50)]})
    result = measurements(frame)
    assert [c["name"] for c in result["columns"]] == ["Value"] and result["time_column"] == "Time"


def test_a_table_printed_as_text_in_a_pdf_is_read():
    pages = [["report", "Step;Minutes;Qty", "Cut;7 01;3", "Turn;5 50;4", "Page 1"],
             ["report", "Cut;6 00;2", "Turn;1 25;9", "Page 2"]]
    table = _text_table(pages)
    assert list(table.columns) == ["Step", "Minutes", "Qty"] and list(table["Minutes"]) == ["7.01", "5.50", "6.00", "1.25"]
    assert _text_table([["This page is prose.", "It has no table in it at all.", "Nothing here.", "The end."]]) is None
