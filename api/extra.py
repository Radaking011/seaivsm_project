"""Future-state simulation, research evaluation, exports, accounts and flowchart endpoints."""

from typing import Any, Literal, Optional

import pandas as pd
from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field

from api import main as core
from src import correction_log, cycle_time_model, statistics_engine
from src.conformance import check_conformance, reference_steps, steps_in_flow_order, suggest_mapping
from src.auth import AuthError, AuthenticatedSession, AuthorizationError, UserRole
from src.config import PROJECT_ROOT
from src.dashboard import prepare_export_csv, prepare_export_excel
from src.document_intake import IntakeError, read_document, routing_steps
from src.process_definition import assess, what_if
from src.step_details import attach_details
from src.future_state_simulator import (
    DemandTaktParameters,
    FutureStateSimulator,
    ProcessImprovementAssumption,
    SimulationScenarioInput,
    TransitionImprovementAssumption,
    compare_scenarios,
)
from src.research_evaluation import export_research_evaluation_excel, run_complete_research_benchmark
from src.specification.enums import NodeType
from src.specification.graph_validation import validate_process_graph
from src.specification.image_processing import graph_adapter as graphs
from src.specification.image_processing.input_handler import ImageInputError
from src.specification.persistence.project_store import ProjectPersistenceError, ProjectStore
from src.specification.ui.diagram_workspace import _format_status_badge, build_annotated_overlay_png
from src.traceability import trace

router = APIRouter(prefix="/api")
Session = Depends(core.current_session)
SAMPLE_DIAGRAM = PROJECT_ROOT / "data" / "samples" / "sample_manufacturing_flowchart.png"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def download(content: bytes, media_type: str, filename: str) -> Response:
    return Response(content, media_type=media_type, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


# ---------------------------------------------------------------- simulation
class ProcessChange(BaseModel):
    activity: str
    cycle: float = Field(0, ge=0, le=100)
    setup: float = Field(0, ge=0, le=100)


class GapChange(BaseModel):
    from_activity: str
    to_activity: str
    wait: float = Field(0, ge=0, le=100)


class Scenario(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    process: list[ProcessChange] = []
    gaps: list[GapChange] = []
    available_minutes: float = Field(0, ge=0)
    demand_units: float = Field(0, ge=0)


def current_events(session: AuthenticatedSession):
    entry = core.latest(session)
    events = entry["results"].classified_events
    if events is None or events.empty:
        raise HTTPException(404, "No valid events to simulate.")
    return entry, events


@router.post("/simulate")
def simulate(body: Scenario, session: AuthenticatedSession = Session):
    entry, events = current_events(session)
    current = core.map_of(entry)
    engine = FutureStateSimulator()
    scenarios = entry.setdefault("scenarios", {})
    if not scenarios:
        baseline = SimulationScenarioInput("Baseline: Observed", description="Observed baseline without improvements.")
        scenarios[baseline.scenario_name] = engine.simulate_future_state(current, baseline, events)
    takt = None
    if body.available_minutes > 0 and body.demand_units > 0:
        takt = DemandTaktParameters(body.available_minutes, body.demand_units)
    scenario = SimulationScenarioInput(
        scenario_name=body.name,
        description="Simulated future-state projection",
        process_improvements={
            p.activity: ProcessImprovementAssumption(
                activity=p.activity, cycle_time_reduction_pct=p.cycle, setup_time_reduction_pct=p.setup
            )
            for p in body.process
            if p.cycle or p.setup
        },
        transition_improvements=[
            TransitionImprovementAssumption(g.from_activity, g.to_activity, g.wait) for g in body.gaps if g.wait
        ],
        takt_parameters=takt,
    )
    result = engine.simulate_future_state(current, scenario, events)
    scenarios[body.name] = result
    return core.clean({
        "result": result.to_dict(),
        "takt_minutes": takt.takt_time_minutes if takt else None,
        "comparison": core.records(compare_scenarios(list(scenarios.values())).comparison_table),
    })


# ---------------------------------------------------------------- documents without a log
class ProcessStep(BaseModel):
    name: str = Field(min_length=1, max_length=500)
    code: str = Field("", max_length=100)
    cycle: Optional[float] = Field(None, gt=0, allow_inf_nan=False)
    wait: Optional[float] = Field(None, ge=0, allow_inf_nan=False)
    cycle_source: Literal["document", "user", "file"] = "user"
    wait_source: Literal["user", "file"] = "user"
    kind: Literal["", "VA", "NNVA", "NVA"] = ""
    details: dict[str, Any] = Field(default_factory=dict)


class ProcessDefinition(BaseModel):
    source: str = Field(min_length=1, max_length=300)
    steps: list[ProcessStep] = Field(min_length=1, max_length=200)
    basis: Literal["document", "step_times"] = "document"


@router.post("/process")
def define_process(body: ProcessDefinition, session: AuthenticatedSession = Session):
    steps = [step.model_dump() for step in body.steps]
    try:
        result = assess(steps, body.basis)
    except (AttributeError, KeyError, TypeError) as exc:
        raise HTTPException(422, "Invalid step details.") from exc
    # Named by operation, not position, so moving a step is not recorded as a change.
    stated: dict[str, str] = {}
    for op in result["operations"]:
        label = f"{op['name']} ({op['code']})" if op["code"] else op["name"]
        item, repeat = label, 1
        while item in stated:
            repeat += 1
            item = f"{label} #{repeat}"
        stated[item] = op["value_classification"]
    # The rules need timestamps, so for a document every rule result is UNKNOWN.
    correction_log.record(core.HISTORY_PATH, body.source, session.username, stated, {})
    entry = core._analyses[session.user_id] = {"filename": body.source, "definition": result,
                                                "steps": steps, "basis": body.basis}
    return core.current_payload(entry)


class Reduction(BaseModel):
    number: int
    cycle: float = Field(0, ge=0, le=100)
    wait: float = Field(0, ge=0, le=100)


@router.post("/process/simulate")
def simulate_process(body: list[Reduction], session: AuthenticatedSession = Session):
    entry = core.latest(session, log_only=False)
    if "definition" not in entry:
        raise HTTPException(404, "Load a process document first.")
    entry["future"] = what_if(entry["steps"], {r.number: {"cycle": r.cycle, "wait": r.wait} for r in body}, entry["basis"])
    return core.clean(entry["future"])


# ---------------------------------------------------------------- research
_bundle = None


def research_bundle(refresh: bool = False):
    global _bundle
    if _bundle is None or refresh:
        _bundle = run_complete_research_benchmark()
    return _bundle


@router.get("/research")
def research(refresh: bool = False, session: AuthenticatedSession = Session):
    bundle = research_bundle(refresh)
    data = bundle.to_dict()
    matrix = bundle.classification_metrics.confusion_matrix
    data["confusion"] = [{"reference": str(i), **{str(c): int(matrix.loc[i, c]) for c in matrix.columns}} for i in matrix.index]
    return core.clean(data)


@router.get("/research.xlsx")
def research_excel(session: AuthenticatedSession = Session):
    return download(export_research_evaluation_excel(research_bundle()), XLSX, "SE_AI_VSM_Research_Evaluation_Report.xlsx")


# ---------------------------------------------------------------- exports
def quality_frame(warnings: list[str]) -> pd.DataFrame:
    return pd.DataFrame({"data_quality_warning": warnings or ["No data-quality warning was raised."]})


def history_frame(entry: dict) -> pd.DataFrame:
    return pd.DataFrame(correction_log.history(core.HISTORY_PATH, entry["filename"]))


def process_frames(entry: dict) -> dict[str, pd.DataFrame]:
    """Export sheets for a document. Missing values are written as "Unavailable", never left to guess."""
    definition = entry["definition"]
    shown = lambda value: "Unavailable" if value is None else value
    operations, links, characteristics = [], [], []
    for op in definition["operations"]:
        operations.append({
            "step": op["number"], "code": op["code"], "operation": op["name"],
            "cycle_minutes": shown(op["cycle_minutes"]), "cycle_status": op["cycle_status"],
            "wait_before_minutes": "" if op["number"] == 1 else shown(op["wait_minutes"]), "wait_status": op["wait_status"],
            "value_classification": op["value_classification"], "classification_source": op["classification_source"],
            "safety_critical_in_document": "Yes" if op["safety_critical"] else "",
        })
        for field, value in op["details"].items():
            if field == "characteristics":
                for item in value:
                    characteristics.append({"step": op["number"], "operation": op["name"],
                                            **{k: ", ".join(v) if isinstance(v, list) else v for k, v in item.items()}})
            else:
                links.append({"step": op["number"], "operation": op["name"], "field": field, **value})
    frames = {
        "data_quality": quality_frame(definition["warnings"]),
        "operations": pd.DataFrame(operations),
        "totals": pd.DataFrame([{"measure": name, "value": shown(t["value"]), "status": t["status"], "missing": t["reason"]}
                                for name, t in definition["totals"].items()]),
        "operation_details": pd.DataFrame(links),
        "characteristics": pd.DataFrame(characteristics),
        "classification_history": history_frame(entry),
    }
    if entry.get("future"):
        frames["future_scenario"] = pd.DataFrame([
            {"measure": name, "current": shown(definition["totals"][name]["value"]), "scenario": shown(t["value"]),
             "status": "HYPOTHETICAL" if t["value"] is not None else t["status"], "missing": t["reason"]}
            for name, t in entry["future"]["totals"].items()
        ])
    return frames


def measurement_frames(entry: dict) -> dict[str, pd.DataFrame]:
    result = entry["measurement"]
    columns = result["columns"]
    return {
        "data_quality": quality_frame(core.current_payload(entry)["warnings"]),
        "statistics": pd.DataFrame([{"column": c["name"], **c["summary"]} for c in columns]),
        "findings": pd.DataFrame([{"column": c["name"], "kind": kind, "text": text} for c in columns
                                  for kind in ("findings", "caveats") for text in c[kind]]),
        "control_limits": pd.DataFrame([{"column": c["name"], **{k: v for k, v in c["chart"].items() if k != "points"}}
                                        for c in columns if c["chart"]]),
        "correlations": pd.DataFrame(result["correlations"]),
    }


def statistics_of(entry: dict) -> dict:
    if "statistics" not in entry:
        events = entry["results"].classified_events
        if events is None or events.empty:
            raise HTTPException(404, "No valid events to analyse.")
        entry["statistics"] = statistics_engine.log_statistics(events)
    return entry["statistics"]


@router.get("/statistics")
def statistics(session: AuthenticatedSession = Session):
    return core.clean(statistics_of(core.latest(session)))


@router.get("/model")
def model(session: AuthenticatedSession = Session):
    return core.clean(core.latest(session).get("model"))


@router.post("/model")
def train_model(session: AuthenticatedSession = Session):
    entry = core.latest(session)
    events = entry["results"].classified_events
    if events is None or events.empty:
        raise HTTPException(404, "No valid events to learn from.")
    entry["model"] = cycle_time_model.train(events)
    return core.clean(entry["model"])


def export_frames(session: AuthenticatedSession) -> dict[str, pd.DataFrame]:
    entry = core.latest(session, log_only=False)
    if "measurement" in entry:
        return measurement_frames(entry)
    if "results" not in entry:
        return process_frames(entry)
    results = entry["results"]
    events = results.classified_events
    state = core.map_of(entry) if events is not None and not events.empty else None
    frames = {
        "data_quality": quality_frame(core.log_warnings(entry)),
        "classified_events": events,
        "order_vsm_kpis": results.order_kpis,
        "plant_summary": results.plant_summary_df,
        "activity_statistics": results.activity_statistics,
        "vsm_process_nodes": pd.DataFrame([n.to_dict() for n in state.nodes] if state else []),
        "vsm_bottlenecks": pd.DataFrame([b.to_dict() for b in state.bottlenecks] if state else []),
        "validation_log": pd.DataFrame([
            {"Row": r.row_index, "Severity": r.severity.value, "Field": r.field, "Issue": r.issue_type, "Message": r.message}
            for r in results.ingestion.report.records
        ]),
    }
    if events is not None and not events.empty:
        found = statistics_of(entry)
        frames["operation_statistics"] = pd.DataFrame(found["activities"])
        frames["statistical_findings"] = pd.DataFrame({"finding": found["findings"] + found["caveats"]})
        if found["test"]:
            frames["hypothesis_test"] = pd.DataFrame([found["test"]])
    learned = entry.get("model")
    if learned and learned["status"] == "TRAINED":
        frames["model_evaluation"] = pd.DataFrame(
            [{"predictor": learned["model"], **learned["model_scores"]},
             {"predictor": learned["baseline"], **learned["baseline_scores"]}])
        frames["model_record"] = pd.DataFrame(
            [{"item": k, "value": str(learned[k])} for k in
             ("model", "version", "data_fingerprint", "events", "orders", "features", "validation", "verdict")]
            + [{"item": "limitation", "value": v} for v in learned["limitations"]])
        frames["shap_importance"] = pd.DataFrame(learned["importance"])
        frames["shap_examples"] = pd.DataFrame(
            [{**{k: e[k] for k in ("order", "operation", "actual", "predicted", "base")}, **c}
             for e in learned["examples"] for c in e["contributions"]])
    if events is not None and not events.empty:
        from api.insights import insights_of  # imported here: that module imports this one
        found = insights_of(entry)
        frames["bottleneck_ranking"] = pd.DataFrame(found["ranking"])
        frames["recommendations"] = pd.DataFrame(found["recommendations"])
        frames["ontology_mapping"] = pd.DataFrame(found["ontology"])
    if entry.get("discovery"):
        frames["process_discovery"] = pd.DataFrame(entry["discovery"]["models"])
        frames["process_variants"] = pd.DataFrame(entry["discovery"]["variants"])
    if entry.get("capacity"):
        frames["capacity_simulation"] = pd.DataFrame(
            [{"scenario": s["name"], **row} for s in entry["capacity"]["scenarios"] for row in s["steps"]])
    changes = history_frame(entry)
    if not changes.empty:
        frames["classification_history"] = changes
    if entry.get("scenarios"):
        frames["future_scenarios_comparison"] = compare_scenarios(list(entry["scenarios"].values())).comparison_table
    return frames


@router.get("/exports")
def export_list(session: AuthenticatedSession = Session):
    return [{"name": k, "rows": 0 if v is None else len(v)} for k, v in export_frames(session).items()]


@router.get("/export/{name}.csv")
def export_csv(name: str, session: AuthenticatedSession = Session):
    frames = export_frames(session)
    if name not in frames:
        raise HTTPException(404, "Unknown export.")
    frame = frames[name]
    # A CSV travels without the workbook's warning sheet, so each row carries the warnings.
    notes = frames["data_quality"]["data_quality_warning"]
    if name != "data_quality" and frame is not None and not frame.empty and not notes.iloc[0].startswith("No data-quality"):
        frame = frame.assign(data_quality_warning=" | ".join(notes))
    return download(prepare_export_csv(frame), "text/csv", f"{name}.csv")


@router.get("/export.xlsx")
def export_excel(session: AuthenticatedSession = Session):
    sheets = {k.replace("_", " ").title(): v for k, v in export_frames(session).items()}
    return download(prepare_export_excel(sheets), XLSX, "vsm_analysis.xlsx")


# ---------------------------------------------------------------- accounts
def account_call(action):
    try:
        return action()
    except AuthorizationError as exc:
        raise HTTPException(403, str(exc)) from exc
    except AuthError as exc:
        raise HTTPException(400, str(exc)) from exc


class AccountChange(BaseModel):
    action: Literal["create", "role", "enable", "disable", "reset"]
    username: str
    admin: bool = False
    password: str = ""
    confirm: str = ""


@router.get("/accounts")
def accounts(vsm_session: Optional[str] = core.Cookie(default=None), session: AuthenticatedSession = Session):
    service = core.auth_service()

    def read():
        users = service.list_users(vsm_session)
        events = service.list_audit_events(vsm_session, limit=25)
        return users, events

    users, events = account_call(read)
    return core.clean({
        "users": [
            {"username": u.username, "role": u.role.display_name, "status": "Active" if u.is_active else "Disabled",
             "created_at": u.created_at, "last_login_at": u.last_login_at}
            for u in users
        ],
        "events": [
            {"time": e.occurred_at, "event": e.event_type, "actor": e.actor_username, "target": e.target_username,
             "outcome": e.outcome, "detail": e.detail}
            for e in events
        ],
    })


@router.post("/accounts")
def change_account(body: AccountChange, vsm_session: Optional[str] = core.Cookie(default=None),
                   session: AuthenticatedSession = Session):
    service = core.auth_service()
    role = UserRole.ADMIN if body.admin else UserRole.USER
    actions = {
        "create": lambda: service.create_user(vsm_session, username=body.username, password=body.password,
                                              confirm_password=body.confirm, role=role),
        "role": lambda: service.change_user_role(vsm_session, target_username=body.username, new_role=role),
        "enable": lambda: service.set_user_active(vsm_session, target_username=body.username, is_active=True),
        "disable": lambda: service.set_user_active(vsm_session, target_username=body.username, is_active=False),
        "reset": lambda: service.reset_user_password(vsm_session, target_username=body.username,
                                                     new_password=body.password, confirm_password=body.confirm),
    }
    account_call(actions[body.action])
    return {"ok": True}


# ---------------------------------------------------------------- flowcharts
drafts: dict[int, dict] = {}  # user_id -> flowchart being reviewed (memory only until saved)


def extraction_meta(res) -> dict:
    """Same metadata layout the Streamlit workspace saves, so projects open in both."""
    ocr_rows = []
    for r in res.ocr_result.regions:
        unsure = bool(r.is_low_confidence or r.is_unreadable_or_noise)
        ocr_rows.append({
            "Region ID": r.region_id, "Extracted Text": r.text, "Confidence": r.confidence, "Uncertain?": unsure,
            "Status": _format_status_badge(r.review_status.value, is_uncertain=unsure),
            "Normalized BBox": str(r.bbox_norm_yxyx),
            "bbox_original_xyxy": [round(float(x), 2) for x in r.bbox_original_xyxy], "uncertain": unsure,
        })
    geometry = res.geometry_result
    shapes = [
        {"Element": s.shape_id, "Kind": f"Shape:{s.shape_type.value}", "Confidence": s.confidence,
         "Uncertain?": s.is_ambiguous,
         "Details": "; ".join(s.ambiguity_reasons) if s.ambiguity_reasons else "Closed boundary detected"}
        for s in geometry.shapes
    ] + [
        {"Element": c.connector_id, "Kind": "Arrow" if c.direction_known else "Ambiguous Connector",
         "Confidence": c.confidence, "Uncertain?": c.is_ambiguous,
         "Details": f"{c.source_shape_id or '?'} -> {c.target_shape_id or '?'}"
         + (f" ({'; '.join(c.ambiguity_reasons)})" if c.ambiguity_reasons else "")}
        for c in geometry.connectors
    ]
    unmapped = [
        {"Connector ID": c.connector_id, "Source Candidate": c.source_shape_id or "<detached>",
         "Target Candidate": c.target_shape_id or "<detached>",
         "Reasons": "; ".join(c.ambiguity_reasons) or "Undirected or disconnected"}
        for c in res.unmapped_connectors
    ]
    return {
        **res.extraction_bundle.metadata, "ocr_rows": ocr_rows, "shape_rows": shapes, "unmapped_connectors": unmapped,
        "extraction_warnings": [i.message for i in res.bridge_result.issues],
        "ocr_succeeded": res.ocr_result.ocr_succeeded, "ocr_error": res.ocr_result.error_message,
    }


def draft_of(session: AuthenticatedSession) -> dict:
    draft = drafts.get(session.user_id)
    if draft is None:
        raise HTTPException(404, "Upload or open a flowchart first.")
    return draft


def diagram_state(draft: dict) -> dict:
    graph, meta = draft["graph"], draft["meta"]
    state = {
        "name": draft["name"], "description": draft["description"], "project_id": draft["project_id"],
        "revision": draft["revision"], "filename": draft["filename"],
        "ocr": [{k: v for k, v in r.items() if k not in ("bbox_original_xyxy", "uncertain")} for r in meta.get("ocr_rows", [])],
        "shapes": meta.get("shape_rows", []), "unmapped": meta.get("unmapped_connectors", []),
        "warnings": meta.get("extraction_warnings", []), "node_types": [t.value for t in NodeType],
        "nodes": [], "edges": [], "issues": [], "review": None, "valid": False,
    }
    if graph is not None:
        validation = validate_process_graph(graph)
        state.update({
            "valid": validation.is_valid,
            "review": graphs.summarize_graph_review_state(graph),
            "issues": [{"severity": i.severity.value, "code": i.issue_code.value, "message": i.message} for i in validation.issues],
            "nodes": [
                {"id": nid, "name": n.name, "type": n.node_type.value,
                 "status": _format_status_badge(str(n.metadata.get("review_status", "")),
                                                is_uncertain=bool(n.metadata.get("is_uncertain")))}
                for nid, n in graph.nodes.items()
            ],
            "edges": [
                {"id": e.edge_id, "source": e.source_node_id, "target": e.target_node_id,
                 "condition": e.condition_label or "", "feedback": e.is_feedback_loop}
                for e in graph.edges
            ],
        })
    return core.clean(state)


def extract(session: AuthenticatedSession, data: bytes, filename: str) -> dict:
    name = filename.rsplit(".", 1)[0]
    try:
        res = graphs.ImageToSpecificationAdapter().process_image_bytes(data, filename, graph_name=name)
    except ImageInputError as exc:
        raise HTTPException(422, str(exc)) from exc
    drafts[session.user_id] = {
        "graph": res.canonical_graph, "meta": extraction_meta(res), "image": res.preprocessed.original_bytes,
        "filename": res.preprocessed.source_filename, "name": name, "description": "",
        "project_id": None, "revision": None,
    }
    return diagram_state(drafts[session.user_id])


@router.get("/diagram")
def diagram(session: AuthenticatedSession = Session):
    draft = drafts.get(session.user_id)
    return diagram_state(draft) if draft else None


def open_upload(file: UploadFile):
    filename = core.Path(file.filename or "upload").name
    data = core.read_limited(file, filename)
    try:
        return data, filename, read_document(data, filename)
    except IntakeError as exc:
        raise HTTPException(415, str(exc)) from exc


def extract_picture(session: AuthenticatedSession, file: UploadFile, index: int) -> dict:
    data, filename, intake = open_upload(file)
    if not 0 <= index < len(intake.pictures):
        raise HTTPException(422, "There is no picture to read in this file.")
    stem = filename.rsplit(".", 1)[0]
    if len(intake.pictures) > 1:
        stem = f"{stem} - {intake.pictures[index].name}"
    # PNG and JPEG images go to the reader untouched; everything else is converted.
    if core.Path(filename).suffix.lower() in (".png", ".jpg", ".jpeg") and len(data) <= 15 * 1024 * 1024:
        return extract(session, data, filename)
    try:
        png = intake.pictures[index].png()
    except Exception as exc:
        raise HTTPException(422, "Could not read that picture.") from exc
    return extract(session, png, f"{stem}.png")


@router.post("/intake")
def intake_file(file: UploadFile = File(...), session: AuthenticatedSession = Session):
    """List the tables and pictures found in an image, PDF or Word file."""
    data, filename, intake = open_upload(file)
    steps = []
    for _, frame in intake.tables:
        steps = routing_steps([list(frame.columns), *frame.values.tolist()])
        if steps:
            break
    return {
        "steps": attach_details(data, filename, steps),
        "tables": [
            {"name": name, "rows": len(frame), "columns": list(frame.columns), "csv": frame.to_csv(index=False)}
            for name, frame in intake.tables
        ],
        "pictures": [picture.name for picture in intake.pictures],
    }


@router.post("/diagram/extract")
def diagram_extract(file: UploadFile = File(...), index: int = Form(0), session: AuthenticatedSession = Session):
    return extract_picture(session, file, index)


@router.get("/diagram/steps")
def diagram_steps(session: AuthenticatedSession = Session):
    graph = draft_of(session)["graph"]
    return [] if graph is None else steps_in_flow_order(graph)


@router.post("/diagram/sample")
def diagram_sample(session: AuthenticatedSession = Session):
    return extract(session, SAMPLE_DIAGRAM.read_bytes(), SAMPLE_DIAGRAM.name)


class Edit(BaseModel):
    op: Literal["update_node", "add_node", "remove_node", "add_edge", "update_edge", "remove_edge", "confirm"]
    id: str = ""
    name: str = ""
    type: str = ""
    source: str = ""
    target: str = ""
    condition: str = ""
    feedback: bool = False


@router.post("/diagram/edit")
def diagram_edit(body: Edit, session: AuthenticatedSession = Session):
    draft = draft_of(session)
    graph, who = draft["graph"], session.username
    if graph is None:
        raise HTTPException(422, "This image produced no process graph.")
    try:
        if body.op == "update_node":
            graph = graphs.rename_graph_node(graph, body.id, body.name, reviewer=who)
            graph = graphs.change_graph_node_type(graph, body.id, NodeType(body.type), reviewer=who)
        elif body.op == "add_node":
            graph = graphs.add_graph_node(graph, body.id, body.name, NodeType(body.type), reviewer=who)
        elif body.op == "remove_node":
            if len(graph.nodes) <= 1:
                raise ValueError("Cannot remove the last remaining node.")
            graph = graphs.remove_graph_node(graph, body.id, reviewer=who)
        elif body.op == "add_edge":
            graph = graphs.add_graph_edge(graph, body.source, body.target, condition_label=body.condition or None,
                                          is_feedback_loop=body.feedback, reviewer=who)
        elif body.op == "update_edge":
            graph = graphs.update_graph_edge(graph, body.id, condition_label=body.condition,
                                             is_feedback_loop=body.feedback, reviewer=who)
        elif body.op == "remove_edge":
            graph = graphs.remove_graph_edge(graph, body.id, reviewer=who)
        else:
            graph, _ = graphs.confirm_graph_review(graph, reviewer=who)
    except (ValueError, KeyError) as exc:
        raise HTTPException(422, str(exc)) from exc
    draft["graph"] = graph
    return diagram_state(draft)


class Save(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    note: str = "Reviewed and updated extracted process graph"


@router.post("/diagram/save")
def diagram_save(body: Save, session: AuthenticatedSession = Session):
    draft = draft_of(session)
    if draft["graph"] is None:
        raise HTTPException(422, "There is no process graph to save.")
    try:
        store = ProjectStore()
        if draft["project_id"]:
            opened = store.save_revision(draft["project_id"], process_graph=draft["graph"], extraction_metadata=draft["meta"],
                                         saved_by=session.username, change_note=body.note, rename_project_to=body.name)
        else:
            opened = store.create_project(
                name=body.name, description=body.description or None, original_image_bytes=draft["image"],
                original_image_filename=draft["filename"], process_graph=draft["graph"],
                extraction_metadata=draft["meta"], created_by=session.username, change_note=body.note)
    except ProjectPersistenceError as exc:
        raise HTTPException(422, f"Save failed (previous revision untouched): {exc}") from exc
    draft.update(project_id=opened.summary.project_id, revision=opened.revision.revision_number,
                 name=opened.summary.name, description=opened.summary.description or "")
    return diagram_state(draft)


@router.get("/diagram/projects")
def diagram_projects(session: AuthenticatedSession = Session):
    store = ProjectStore()
    return core.clean([
        {"id": p.project_id, "name": p.name,
         "revisions": [{"number": r.revision_number, "note": r.change_note} for r in store.list_revisions(p.project_id)]}
        for p in store.list_projects()
    ])


class Open(BaseModel):
    project_id: str
    revision: Optional[int] = None


@router.post("/diagram/open")
def diagram_open(body: Open, session: AuthenticatedSession = Session):
    try:
        opened = ProjectStore().open_project(body.project_id, revision_number=body.revision)
    except ProjectPersistenceError as exc:
        raise HTTPException(422, str(exc)) from exc
    drafts[session.user_id] = {
        "graph": opened.process_graph, "meta": opened.extraction_metadata or {}, "image": opened.original_image_bytes,
        "filename": opened.summary.original_image_filename, "name": opened.summary.name,
        "description": opened.summary.description or "", "project_id": opened.summary.project_id,
        "revision": opened.revision.revision_number,
    }
    return diagram_state(drafts[session.user_id])


@router.get("/diagram/overlay.png")
def diagram_overlay(session: AuthenticatedSession = Session):
    draft = draft_of(session)
    png = build_annotated_overlay_png(draft["image"], graph=draft["graph"], ocr_rows=draft["meta"].get("ocr_rows", []))
    if png is None:
        raise HTTPException(422, "Could not draw the image.")
    return Response(png, media_type="image/png")


@router.get("/diagram/graph.json")
def diagram_json(session: AuthenticatedSession = Session):
    graph = draft_of(session)["graph"]
    if graph is None:
        raise HTTPException(404, "There is no process graph to export.")
    return download(graph.to_json(indent=2).encode("utf-8"), "application/json", "process_graph.json")


# ---------------------------------------------------------------- traceability
@router.get("/trace")
def trace_value(kind: str, family: str = "ALL", order: str = "ALL", activity: str = "", target: str = "",
                session: AuthenticatedSession = Session):
    _, events = current_events(session)
    try:
        result = trace(events, kind, family, order, activity, target)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    result["rows"] = result["rows"][:500]
    return core.clean(result)


# ---------------------------------------------------------------- process check
class Mapping(BaseModel):
    mapping: dict[str, str]


def reference_graph(session: AuthenticatedSession):
    draft = drafts.get(session.user_id)
    if draft is None or draft["graph"] is None:
        raise HTTPException(404, "Upload a flowchart in Data upload first.")
    return draft


@router.get("/conformance")
def conformance_setup(session: AuthenticatedSession = Session):
    _, events = current_events(session)
    draft = reference_graph(session)
    graph = draft["graph"]
    activities = sorted(str(a) for a in events["activity"].dropna().unique())
    return core.clean({
        "flowchart": draft["name"],
        "confirmed": bool(graph.metadata.get("is_human_confirmed")),
        "valid": validate_process_graph(graph).is_valid,
        "steps": reference_steps(graph),
        "activities": activities,
        "mapping": suggest_mapping(graph, activities),
    })


@router.post("/conformance")
def conformance_run(body: Mapping, session: AuthenticatedSession = Session):
    _, events = current_events(session)
    graph = reference_graph(session)["graph"]
    try:
        return core.clean(check_conformance(graph, events, body.mapping))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
