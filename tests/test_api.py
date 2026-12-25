from unittest.mock import patch

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

import api.main as web  # noqa: E402
from src.auth import AuthService  # noqa: E402
from src.dashboard import run_in_memory_analysis

PASSWORD = "Strong#Test123"
HEADERS = {"X-Requested-With": "vsm"}


@pytest.fixture
def client(tmp_path):
    with patch("src.auth.get_default_auth_dir", return_value=tmp_path):
        service = AuthService.portable(create=True)
        service.create_initial_admin("owner", PASSWORD, PASSWORD)
        with patch.object(web, "_service", service):
            yield TestClient(web.app)
        web._analyses.clear()
        service.close()


def sign_in(client):
    return client.post("/api/auth/login", json={"username": "owner", "password": PASSWORD}, headers=HEADERS)


def test_requires_sign_in_and_header(client):
    assert client.get("/api/analysis").status_code == 401
    assert client.post("/api/sample", headers=HEADERS).status_code == 401
    assert client.post("/api/auth/login", json={"username": "owner", "password": PASSWORD}).status_code == 403
    bad = client.post("/api/auth/login", json={"username": "owner", "password": "wrong"}, headers=HEADERS)
    assert bad.status_code == 401


def test_sample_analysis_map_export_and_logout(client):
    assert sign_in(client).status_code == 200
    data = client.post("/api/sample", headers=HEADERS).json()
    assert data["ok"]
    assert data["events"][0]["start_time"].startswith("2026-01-01T08:00")
    assert data["summary"]["mean_lead_time_minutes"] == 250
    assert data["summary"]["weighted_aggregate_pce_pct"] == 18
    state = client.get("/api/vsm").json()
    assert len(state["nodes"]) == 7 and len(state["transitions"]) == 6
    assert client.get("/api/export.xlsx").content[:2] == b"PK"
    client.post("/api/auth/logout", headers=HEADERS)
    assert client.get("/api/analysis").status_code == 401


def test_upload_preview_and_type_check(client):
    sign_in(client)
    files = {"file": ("log.csv", web.SAMPLE_PATH.read_bytes(), "text/csv")}
    preview = client.post("/api/preview", files=files, headers=HEADERS).json()
    assert preview["mapping"]["case_id"] == "order_id"
    bad = client.post("/api/preview", files={"file": ("x.exe", b"MZ", "application/octet-stream")}, headers=HEADERS)
    assert bad.status_code == 415


def test_simulation_exports_and_accounts(client):
    sign_in(client)
    client.post("/api/sample", headers=HEADERS)
    body = {"name": "Faster", "process": [{"activity": "CNC Machining", "cycle": 20}]}
    result = client.post("/api/simulate", json=body, headers=HEADERS).json()
    assert result["result"]["timeline"]["lead_time_reduction_minutes"] > 0
    assert len(result["comparison"]) == 2
    assert client.get("/api/export/future_scenarios_comparison.csv").status_code == 200
    new = {"action": "create", "username": "worker", "password": PASSWORD, "confirm": PASSWORD}
    assert client.post("/api/accounts", json=new, headers=HEADERS).status_code == 200
    assert len(client.get("/api/accounts").json()["users"]) == 2
    last_admin = {"action": "disable", "username": "owner"}
    assert client.post("/api/accounts", json=last_admin, headers=HEADERS).status_code == 400
    client.post("/api/auth/login", json={"username": "worker", "password": PASSWORD}, headers=HEADERS)
    assert client.get("/api/accounts").status_code == 403


def test_flowchart_extract_edit_save_reopen(client, tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    sign_in(client)
    state = client.post("/api/diagram/sample", headers=HEADERS).json()
    assert state["nodes"]
    node = state["nodes"][0]
    edit = {"op": "update_node", "id": node["id"], "name": "Renamed", "type": node["type"]}
    state = client.post("/api/diagram/edit", json=edit, headers=HEADERS).json()
    assert state["nodes"][0]["name"] == "Renamed"
    saved = client.post("/api/diagram/save", json={"name": "Demo"}, headers=HEADERS).json()
    assert saved["revision"] == 1
    opened = client.post("/api/diagram/open", json={"project_id": saved["project_id"]}, headers=HEADERS).json()
    assert opened["nodes"][0]["name"] == "Renamed"
    assert client.get("/api/diagram/overlay.png").content[:4] == b"\x89PNG"


def test_stated_value_classes_give_cycle_efficiency(client):
    sign_in(client)
    log = b"case_id,activity,start_time,end_time\nF,Cut,2026-01-01 08:00,2026-01-01 08:06\nF,Pack,2026-01-01 08:08,2026-01-01 08:10\n"
    data = client.post("/api/analyze", files={"file": ("flow.csv", log)}, headers=HEADERS,
                       data={"classes": '{"Cut": "VA", "Pack": "NNVA"}'}).json()
    assert [e["value_classification"] for e in data["events"]] == ["VA", "NNVA"]
    assert data["summary"]["weighted_aggregate_pce_pct"] == pytest.approx(60.0)


def test_only_exact_copies_count_as_duplicates():
    row = "1,Cut,2026-01-05 08:00,2026-01-05 08:30,Ann\n"
    log = ("case_id,activity,start_time,end_time,operator\n" + row + row
           + "1,Cut,2026-01-05 08:00,2026-01-05 09:00,Ann\n"   # same start, later end
           + "1,Cut,2026-01-05 08:00,2026-01-05 08:30,Ben\n")  # second worker
    result = run_in_memory_analysis(log.encode(), "log.csv")
    assert len(result.classified_events) == 3
    assert [r.issue_type for r in result.ingestion.report.records].count("DUPLICATE_RECORD") == 1
