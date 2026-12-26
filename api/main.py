"""Local HTTP API for the React frontend (portable accounts only).

All calculations are delegated to the existing modules in ``src/`` so the React
and Streamlit interfaces report the same numbers. Bind to 127.0.0.1 only.
"""

import io
import hashlib
import json
import math
import threading
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd
from fastapi import Cookie, Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.auth import AuthError, AuthService, AuthenticatedSession, RateLimitError
from src import correction_log, statistics_engine
from src import audit_log
from src.process_definition import steps_from_times
from src.column_intelligence import suggest
from src.tabular_reader import read_table
from src.config import PROJECT_ROOT
from src.dashboard import run_in_memory_analysis
from src.document_intake import spreadsheet_steps
from src.step_details import attach_details
from src.ingestion import DataIngestionEngine
from src.statistical_analysis import calculate_activity_statistics
from src.vsm_kpi_engine import calculate_order_vsm_kpis, calculate_plant_vsm_summary
from src.vsm_generator import CurrentStateVSMGenerator

COOKIE = "vsm_session"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
# Plain text parses far faster than a workbook, so it can be larger (about 400,000 rows).
MAX_TEXT_UPLOAD_BYTES = 50 * 1024 * 1024
TEXT_SUFFIXES = {".csv", ".tsv", ".txt"}
ALLOWED_SUFFIXES = {".csv", ".tsv", ".txt", ".xlsx", ".xls"}
SAMPLE_PATH = PROJECT_ROOT / "data" / "raw" / "sample_cnc_production.csv"
DIST_DIR = PROJECT_ROOT / "frontend" / "dist"
HISTORY_PATH = PROJECT_ROOT / ".local" / "history" / "classification_history.jsonl"

app = FastAPI(title="SE-AI-VSM API", docs_url=None, redoc_url=None, openapi_url=None)
# Rejects requests for other host names (DNS rebinding protection).
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

_service: Optional[AuthService] = None
_service_lock = threading.Lock()
_analyses: dict[int, dict[str, Any]] = {}  # user_id -> latest analysis, memory only


@app.middleware("http")
async def guard(request: Request, call_next):
    # A custom header cannot be sent cross-origin without a CORS grant, which we never give.
    if request.method not in ("GET", "HEAD") and request.headers.get("x-requested-with") != "vsm":
        return JSONResponse({"detail": "Request rejected."}, status_code=403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self' data:"
    )
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def auth_service() -> AuthService:
    global _service
    with _service_lock:
        if _service is None:
            try:
                _service = AuthService.portable()
            except (AuthError, OSError) as exc:
                raise HTTPException(503, "No account yet. Run .\\run.cmd setup first.") from exc
    return _service


def current_session(vsm_session: Optional[str] = Cookie(default=None)) -> AuthenticatedSession:
    try:
        return auth_service().validate_session(vsm_session)
    except AuthError as exc:
        raise HTTPException(401, "Please sign in.") from exc


def clean(value: Any) -> Any:
    """Convert pandas/numpy values to strict JSON (NaN and NaT become null)."""
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [clean(v) for v in value]
    if value is None or value is pd.NaT or value is pd.NA:
        return None
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value if isinstance(value, (str, int, bool)) else str(value)


def records(frame: pd.DataFrame) -> list:
    if frame is None or frame.empty:
        return []
    # Send plant wall-clock times; to_json would otherwise convert them to UTC.
    zoned = [c for c in frame.columns if isinstance(frame[c].dtype, pd.DatetimeTZDtype)]
    if zoned:
        frame = frame.assign(**{c: frame[c].dt.tz_localize(None) for c in zoned})
    return json.loads(frame.to_json(orient="records", date_format="iso", default_handler=str))


def log_warnings(entry: dict) -> list[str]:
    """What limits the results of a loaded log. Shown on every screen and written into exports."""
    results = entry["results"]
    events = results.classified_events
    report = results.ingestion.report
    warnings = []
    if entry.get("synthetic"):
        warnings.append("Synthetic sample data. These are not factory measurements.")
    rejected = report.to_dict()["rejected_count"]
    if rejected:
        warnings.append(f"{rejected} rows were rejected and are not in the results.")
    derived = sum(r.issue_type in ("DERIVED_START_TIME", "DERIVED_END_TIME") for r in report.records)
    if derived:
        warnings.append(f"{derived} start or end times were calculated from a duration, not measured.")
    if events is not None and not events.empty:
        unknown = int((events["value_classification"] == "UNKNOWN").sum())
        if unknown:
            warnings.append(f"Value class unknown for {unknown} of {len(events)} events. "
                            "Cycle efficiency is unavailable for orders that contain them.")
        if "classification_source" in events.columns:
            stated = int((events["classification_source"] == "USER_DECLARED").sum())
            if stated:
                warnings.append(f"Value classes of {stated} events were stated by a user, not derived from evidence.")
    return warnings


def payload(filename: str, results, warnings: Optional[list[str]] = None) -> dict:
    events = results.classified_events
    has_events = events is not None and not events.empty
    counts = events["value_classification"].value_counts().to_dict() if has_events else {}
    minutes = events.groupby("value_classification")["duration_minutes"].sum().to_dict() if has_events else {}

    def options(column: str) -> list:
        if not has_events or column not in events.columns:
            return []
        return sorted(str(v) for v in events[column].dropna().unique() if str(v).strip())

    return clean({
        "kind": "log",
        "warnings": warnings or [],
        "filename": filename,
        "ok": results.ingestion.is_success,
        "validation": results.ingestion.report.to_dict(),
        "mapping": results.ingestion.column_mapping,
        "summary": results.plant_summary,
        "orders": records(results.order_kpis),
        "activities": records(results.activity_statistics),
        "events": records(events.head(500)) if has_events else [],
        "classification": [
            {"name": name, "count": counts.get(name, 0), "minutes": minutes.get(name, 0.0)}
            for name in ("VA", "NNVA", "NVA", "UNKNOWN")
        ],
        "families": options("product_family"),
        "cases": options("case_id"),
    })


def declared(results, classes: dict[str, str], user: str = ""):
    """Apply the value class the user stated for an activity, then recalculate the totals.

    The rule result stays in ``baseline_*`` columns; the rule's explanation is replaced,
    because it does not explain a class the user chose.
    """
    events = results.classified_events
    if not classes or events is None or events.empty:
        return results
    events = events.copy()
    stated = events["activity"].map(classes)
    for column in ("value_classification", "rule_id", "rationale"):
        events[f"baseline_{column}"] = events[column]
    events["classification_source"] = "RULES"
    chosen = stated.notna()
    events.loc[chosen, "value_classification"] = stated[chosen]
    events.loc[chosen, "classification_source"] = "USER_DECLARED"
    events.loc[chosen, "rule_id"] = "USER-DECLARED"
    events.loc[chosen, "rationale"] = (
        f"Class stated by {user or 'a user'}. It was not derived by the rules and has not been verified.")
    events.loc[chosen, "evidence_category"] = "USER_DECLARED"
    events.loc[chosen, "execution_status"] = "OVERRIDDEN"
    events.loc[chosen, "review_status"] = "pending_review"
    orders = calculate_order_vsm_kpis(events)
    return replace(results, classified_events=events, order_kpis=orders,
                   plant_summary=calculate_plant_vsm_summary(orders),
                   activity_statistics=calculate_activity_statistics(events))


def analyse(session: AuthenticatedSession, data: bytes, filename: str, mapping: Optional[dict] = None,
            classes: Optional[dict] = None, synthetic: bool = False) -> dict:
    results = declared(run_in_memory_analysis(data, filename, custom_mapping=mapping), classes or {}, session.username)
    events = results.classified_events
    if classes and events is not None and "baseline_value_classification" in events.columns:
        baseline = dict(zip(events["activity"], events["baseline_value_classification"]))
        correction_log.record(HISTORY_PATH, filename, session.username,
                              {a: c for a, c in classes.items() if a in baseline}, baseline)
    entry = _analyses[session.user_id] = {"filename": filename, "results": results, "synthetic": synthetic}
    audit_log.record(HISTORY_PATH, session.username, "Analyse log", filename, hashlib.sha256(data).hexdigest()[:16])
    return current_payload(entry)


def current_payload(entry: dict) -> dict:
    """What the screens show for the loaded log or document."""
    if "results" in entry:
        return payload(entry["filename"], entry["results"], log_warnings(entry))
    empty = {
        "validation": {"total_records": 0, "accepted_count": 0, "rejected_count": 0, "warning_count": 0, "records": []},
        "summary": {}, "orders": [], "activities": [], "events": [], "classification": [],
        "families": [], "cases": [], "mapping": {},
    }
    if "measurement" in entry:
        warnings = ["These are readings, not a production log: there is no value stream, lead time or efficiency.",
                    *entry["measurement"]["caveats"]]
        return clean({**empty, "kind": "measurement", "filename": entry["filename"], "ok": True, "warnings": warnings,
                      "measurement": entry["measurement"]})
    definition = entry["definition"]
    return clean({
        "kind": "process", "filename": entry["filename"], "ok": True, "warnings": definition["warnings"],
        "process": {**definition, "history": correction_log.history(HISTORY_PATH, entry["filename"]),
                    "future": entry.get("future")},
        # The log screens' fields, empty: there are no events behind a document.
        "validation": {"total_records": 0, "accepted_count": 0, "rejected_count": 0,
                       "warning_count": len(definition["warnings"]), "records": []},
        "summary": {}, "orders": [], "activities": [], "events": [], "classification": [],
        "families": [], "cases": [], "mapping": {},
    })


def map_of(entry: dict, family: str = "ALL", order: str = "ALL"):
    """The current-state map of a loaded log, built once: it takes seconds on large logs."""
    maps = entry.setdefault("maps", {})
    # The screens ask for the same map at once; without the lock each request builds it.
    with entry.setdefault("lock", threading.Lock()):
        if (family, order) not in maps:
            maps[family, order] = CurrentStateVSMGenerator().generate_current_state_vsm(
                entry["results"].classified_events, product_family_filter=family, order_filter=order
            )
    return maps[family, order]


def latest(session: AuthenticatedSession, log_only: bool = True) -> dict:
    entry = _analyses.get(session.user_id)
    if entry is None:
        raise HTTPException(404, "Analyze a dataset first.")
    if log_only and "results" not in entry:
        raise HTTPException(404, "This needs a production log with timestamps. The loaded file has none.")
    return entry


def read_upload(file: UploadFile) -> tuple[bytes, str]:
    filename = Path(file.filename or "upload").name
    if Path(filename).suffix.lower() not in ALLOWED_SUFFIXES:
        raise HTTPException(415, "Upload a CSV, TSV or Excel file.")
    return read_limited(file, filename), filename


def read_limited(file: UploadFile, filename: str) -> bytes:
    limit = MAX_TEXT_UPLOAD_BYTES if Path(filename).suffix.lower() in TEXT_SUFFIXES else MAX_UPLOAD_BYTES
    data = file.file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"File is larger than {limit // (1024 * 1024)} MB.")
    return data


def user_json(session: AuthenticatedSession) -> dict:
    return {"username": session.username, "role": session.role.display_name}


class Credentials(BaseModel):
    username: str
    password: str


@app.post("/api/auth/login")
def login(body: Credentials, response: Response):
    try:
        result = auth_service().authenticate(body.username, body.password)
    except RateLimitError as exc:
        raise HTTPException(429, str(exc)) from exc
    except AuthError as exc:
        raise HTTPException(401, str(exc)) from exc
    response.set_cookie(COOKIE, result.session_token, httponly=True, samesite="strict", path="/")
    return user_json(result.session)


@app.get("/api/auth/me")
def me(session: AuthenticatedSession = Depends(current_session)):
    return user_json(session)


@app.post("/api/auth/logout")
def logout(response: Response, vsm_session: Optional[str] = Cookie(default=None)):
    if vsm_session:
        try:
            session = auth_service().validate_session(vsm_session)
            _analyses.pop(session.user_id, None)
            drafts.pop(session.user_id, None)
            auth_service().logout(vsm_session)
        except AuthError:
            pass
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@app.post("/api/preview")
def preview(file: UploadFile = File(...), session: AuthenticatedSession = Depends(current_session)):
    data, filename = read_upload(file)
    try:
        frame, notes = read_table(data, filename, nrows=3000)
    except Exception as exc:
        raise HTTPException(422, f"Could not read the file: {exc}") from exc
    columns = [str(c) for c in frame.columns]
    frame.columns = columns
    mapping = DataIngestionEngine().resolve_column_mapping(columns)
    suggestions = suggest(frame, mapping)
    return {
        "notes": notes,
        "suggestions": suggestions,
        "steps": attach_details(data, filename, spreadsheet_steps(data, filename)),
        "columns": columns,
        "rows": records(frame.head(5)),
        "mapping": {**mapping, **{field: s["column"] for field, s in suggestions.items()}},
    }


@app.post("/api/measure")
def measure(
    file: UploadFile = File(...),
    time_column: str = Form(""),
    session: AuthenticatedSession = Depends(current_session),
):
    """Statistics for a file of readings that is not an event log."""
    data, filename = read_upload(file)
    try:
        frame, notes = read_table(data, filename)
        frame.columns = [str(c) for c in frame.columns]
        if not time_column:
            found = suggest(frame)
            time_column = next((found[f]["column"] for f in ("start_time", "end_time") if f in found), "")
        result = statistics_engine.measurements(frame, time_column if time_column in frame.columns else None)
    except Exception as exc:
        raise HTTPException(422, f"Could not analyse the file: {exc}") from exc
    result["caveats"] = notes + result["caveats"]
    entry = _analyses[session.user_id] = {"filename": filename, "measurement": result}
    audit_log.record(HISTORY_PATH, session.username, "Analyse readings", filename, hashlib.sha256(data).hexdigest()[:16])
    return current_payload(entry)


@app.post("/api/step-times")
def step_times(
    file: UploadFile = File(...),
    mapping: str = Form("{}"),
    session: AuthenticatedSession = Depends(current_session),
):
    """Operations and their average times, for a table that has durations but no timestamps."""
    data, filename = read_upload(file)
    try:
        chosen = json.loads(mapping)
        frame, notes = read_table(data, filename)
        frame.columns = [str(c) for c in frame.columns]
        steps, more = steps_from_times(frame, chosen["activity"], chosen["duration_minutes"],
                                       chosen.get("wait_minutes") or "")
    except KeyError as exc:
        raise HTTPException(422, f"Column not found: {exc}") from exc
    except Exception as exc:
        raise HTTPException(422, f"Could not read the times: {exc}") from exc
    return clean({"steps": steps, "notes": notes + more})


@app.post("/api/analyze")
def analyze(
    file: UploadFile = File(...),
    mapping: str = Form("{}"),
    classes: str = Form("{}"),
    session: AuthenticatedSession = Depends(current_session),
):
    data, filename = read_upload(file)
    try:
        parsed = json.loads(mapping)
        custom = {str(k): str(v) for k, v in parsed.items() if v}
        stated = {str(k): v for k, v in json.loads(classes).items() if v in ("VA", "NNVA", "NVA")}
    except (ValueError, AttributeError) as exc:
        raise HTTPException(422, "Invalid column mapping or value classes.") from exc
    return analyse(session, data, filename, custom, stated)


@app.post("/api/sample")
def sample(session: AuthenticatedSession = Depends(current_session)):
    return analyse(session, SAMPLE_PATH.read_bytes(), SAMPLE_PATH.name, synthetic=True)


@app.get("/api/analysis")
def analysis(session: AuthenticatedSession = Depends(current_session)):
    entry = _analyses.get(session.user_id)
    return current_payload(entry) if entry else None


@app.get("/api/vsm")
def vsm(family: str = "ALL", order: str = "ALL", session: AuthenticatedSession = Depends(current_session)):
    entry = latest(session)
    events = entry["results"].classified_events
    if events is None or events.empty:
        raise HTTPException(404, "No valid events to map.")
    return clean(map_of(entry, family, order).to_dict())


from api.extra import drafts, router  # noqa: E402  (needs the helpers above)
from api.insights import router as insights_router  # noqa: E402

app.include_router(router)
app.include_router(insights_router)


if DIST_DIR.is_dir():
    app.mount("/assets", StaticFiles(directory=DIST_DIR / "assets"), name="assets")

    @app.get("/")
    def index():
        return FileResponse(DIST_DIR / "index.html")
