"""Discovery, bottleneck ranking, capacity simulation, text input, PDF report and audit trail."""

import hashlib

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api import extra
from api import main as core
from src import audit_log, discovery, insights, report_pdf
from src.auth import AuthenticatedSession, UserRole
from src.capacity_simulation import simulate
from src.ontology import describe
from src.text_process import steps_from_text

router = APIRouter(prefix="/api")
Session = Depends(core.current_session)


def audit(session: AuthenticatedSession, action: str, item: str = "", fingerprint: str = "") -> None:
    audit_log.record(core.HISTORY_PATH, session.username, action, item, fingerprint)


@router.get("/discovery")
def discovered(session: AuthenticatedSession = Session):
    entry, events = extra.current_events(session)
    if "discovery" not in entry:
        try:
            entry["discovery"] = discovery.discover(events)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        audit(session, "Process discovery", entry["filename"])
    return core.clean(entry["discovery"])


def insights_of(entry: dict) -> dict:
    if "insights" not in entry:
        events = entry["results"].classified_events
        rows = insights.ranking(events)
        orders = int(events["case_id"].nunique())
        rejected = entry["results"].ingestion.report.rejected_count
        entry["insights"] = {
            "summary": insights.summary(events, rows, rejected),
            "ranking": rows,
            "recommendations": insights.recommendations(rows, orders),
            "ontology": [{"operation": r["operation"], **describe(r["operation"]), "value_class": r["value_class"]}
                         for r in rows],
        }
    return entry["insights"]


@router.get("/insights")
def read_insights(session: AuthenticatedSession = Session):
    entry, _ = extra.current_events(session)
    return core.clean(insights_of(entry))


class Plan(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    cycle_pct: float = Field(0, ge=0, le=90)
    extra_resources: int = Field(0, ge=0, le=20)


class Capacity(BaseModel):
    available_minutes: float = Field(gt=0, le=100_000)
    demand_units: float = Field(gt=0, le=100_000)
    resources: dict[str, int] = Field(default_factory=dict)
    plans: list[Plan] = Field(default_factory=list, max_length=6)
    bottlenecks: int = Field(1, ge=1, le=10)


def route_of(entry: dict) -> list[dict]:
    """The operations in map order, with their observed durations and machines."""
    events = entry["results"].classified_events
    route = []
    orders = events["case_id"].nunique()
    for node in core.map_of(entry).nodes:
        times = events.loc[events["activity"] == node.activity, "duration_minutes"].dropna().to_numpy(float)
        if len(times):
            route.append({"activity": node.activity, "durations": times, "visits": len(times) / orders,
                          "resources": max(1, len(node.assigned_machines))})
    return route


@router.get("/capacity")
def capacity_defaults(session: AuthenticatedSession = Session):
    entry, _ = extra.current_events(session)
    return core.clean({"steps": [{"activity": s["activity"], "resources": s["resources"]} for s in route_of(entry)],
                       "last": entry.get("capacity")})


@router.post("/capacity")
def capacity(body: Capacity, session: AuthenticatedSession = Session):
    entry, _ = extra.current_events(session)
    route = route_of(entry)
    if len(route) > 60:
        raise HTTPException(422, "The simulation handles up to 60 operations.")
    for step in route:
        step["resources"] = min(max(int(body.resources.get(step["activity"], step["resources"])), 1), 100)
    worst = [r["operation"] for r in insights_of(entry)["ranking"][:body.bottlenecks]]

    def run(plan: Plan):
        steps = [{**s, "factor": 1 - plan.cycle_pct / 100 if s["activity"] in worst else 1.0,
                  "resources": s["resources"] + (plan.extra_resources if s["activity"] == worst[0] else 0)}
                 for s in route]
        return {"name": plan.name, "cycle_pct": plan.cycle_pct, "extra_resources": plan.extra_resources,
                **simulate(steps, body.available_minutes, body.demand_units)}

    results = [run(p) for p in [Plan(name="Current"), *body.plans]]
    entry["capacity"] = core.clean({
        "scenarios": results, "changed": worst, "available_minutes": body.available_minutes,
        "demand_units": body.demand_units,
        "assumptions": [
            f"One order is released every {body.available_minutes / body.demand_units:.1f} working minutes.",
            f"Cycle reductions apply to: {', '.join(worst)}. Extra resources are added at {worst[0]}.",
            "Each step takes one of its observed durations at random; all resources of a step are alike.",
            "An order visits each operation as often as orders in the log did on average, in map order.",
            "Setups, batches, breakdowns and shift breaks are not modelled.",
            "Results are simulated estimates (10 runs of 300 orders after warm-up), not factory measurements.",
        ],
    })
    audit(session, "Capacity simulation", entry["filename"])
    return entry["capacity"]


class Text(BaseModel):
    text: str = Field(min_length=3, max_length=20_000)


@router.post("/text-process")
def text_process(body: Text, session: AuthenticatedSession = Session):
    steps = steps_from_text(body.text)
    if not steps:
        raise HTTPException(422, "No process steps were found. Write one step per line or join them with 'then'.")
    audit(session, "Read process text", f"{len(steps)} steps",
          hashlib.sha256(body.text.encode()).hexdigest()[:16])
    return {"steps": steps}


def report_sections(entry: dict) -> list[dict]:
    payload = core.current_payload(entry)
    sections = [{"heading": "Data quality", "text": payload["warnings"] or ["No data-quality warning was raised."]}]
    if "measurement" in entry:
        columns = entry["measurement"]["columns"]
        sections.append({"heading": "Statistics of the readings",
                         "rows": [{"column": c["name"], **{k: c["summary"].get(k) for k in
                                                           ("n", "mean", "median", "std", "minimum", "maximum")}}
                                  for c in columns]})
        sections.append({"heading": "Findings", "text": [f"{c['name']}: {t}" for c in columns for t in c["findings"]]})
    elif "results" not in entry:
        definition = entry["definition"]
        operations = definition["operations"]
        sections.append({"heading": "Current-state value stream", "flow": [
            f"{o['name']}\nCycle: {report_pdf._value(o['cycle_minutes'])} min\n{o['value_classification']}"
            for o in operations]})
        sections.append({"heading": "Totals", "rows": [{"measure": k.replace("_", " "), "value": v["value"],
                                                        "status": v["status"], "reason": v["reason"]}
                                                       for k, v in definition["totals"].items()]})
    else:
        events = entry["results"].classified_events
        if events is None or events.empty:
            return sections
        found = insights_of(entry)
        state = core.map_of(entry)
        sections.insert(0, {"heading": "Summary", "text": found["summary"]})
        sections.append({"heading": "Current-state value stream", "flow": [
            f"{n.activity}\nMedian: {n.median_processing_time:.1f} min\nObserved: {n.observation_count}\n"
            f"{n.dominant_classification}" for n in state.nodes]})
        sections.append({"heading": "Bottleneck ranking (minutes per order, work plus wait before it)", "rows": [
            {k: r[k] for k in ("rank", "operation", "minutes_per_order", "low", "high", "first_place_pct", "events")}
            for r in found["ranking"]]})
        sections.append({"heading": "Recommendations", "rows": found["recommendations"]})
        statistics = extra.statistics_of(entry)
        sections.append({"heading": "Statistics", "text": statistics["findings"] + statistics["caveats"]})
        if entry.get("discovery"):
            sections.append({"heading": "Discovered process models", "rows": [
                {k: m.get(k) for k in ("algorithm", "fitness", "precision", "f_score")}
                for m in entry["discovery"]["models"]]})
        if entry.get("scenarios"):
            table = extra.compare_scenarios(list(entry["scenarios"].values())).comparison_table
            sections.append({"heading": "Future-state scenarios (simulated)",
                             "rows": core.records(table.iloc[:, :7])})
        if entry.get("capacity"):
            run = entry["capacity"]
            sections.append({"heading": "Capacity simulation (simulated)", "text": run["assumptions"], "rows": [
                {"scenario": s["name"], "lead_minutes": s["lead_minutes"], "low": s["lead_low"],
                 "high": s["lead_high"], "constraint": s["constraint"]} for s in run["scenarios"]]})
        learned = entry.get("model")
        if learned and learned["status"] == "TRAINED":
            sections.append({"heading": "Cycle-time model", "text": [learned["verdict"], *learned["limitations"]]})
    return sections


@router.get("/report.pdf")
def report(session: AuthenticatedSession = Session):
    entry = core.latest(session, log_only=False)
    content = report_pdf.build(entry["filename"], report_sections(entry))
    audit(session, "PDF report", entry["filename"], hashlib.sha256(content).hexdigest()[:16])
    return extra.download(content, "application/pdf", "SE_AI_VSM_report.pdf")


@router.get("/audit")
def read_audit(session: AuthenticatedSession = Session):
    if session.role != UserRole.ADMIN:
        raise HTTPException(403, "Only an administrator can read the audit trail.")
    return audit_log.entries(core.HISTORY_PATH)
