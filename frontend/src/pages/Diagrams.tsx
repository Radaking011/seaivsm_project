import { CheckCircle2, Download, Save } from "lucide-react";
import { useEffect, useState } from "react";
import { api } from "../api";
import { autoColumns, Card, Table } from "../components/ui";

type State = {
  name: string;
  description: string;
  project_id: string | null;
  revision: number | null;
  filename: string;
  nodes: { id: string; name: string; type: string; status: string }[];
  edges: { id: string; source: string; target: string; condition: string; feedback: boolean }[];
  issues: { severity: string; code: string; message: string }[];
  review: Record<string, number | boolean> | null;
  valid: boolean;
  node_types: string[];
  ocr: Record<string, any>[];
  shapes: Record<string, any>[];
  unmapped: Record<string, any>[];
  warnings: string[];
};
type Project = { id: string; name: string; revisions: { number: number; note: string }[] };

const emptyNode = { id: "", name: "", type: "" };
const emptyEdge = { id: "", source: "", target: "", condition: "", feedback: false };

export default function Diagrams() {
  const [state, setState] = useState<State | null>(null);
  const [projects, setProjects] = useState<Project[]>([]);
  const [open, setOpen] = useState({ project: "", revision: "" });
  const [node, setNode] = useState(emptyNode);
  const [edge, setEdge] = useState(emptyEdge);
  const [meta, setMeta] = useState({ name: "", description: "", note: "Reviewed and updated extracted process graph" });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [version, setVersion] = useState(0);

  const loadProjects = () => api<Project[]>("/diagram/projects").then(setProjects);

  const show = (next: State | null) => {
    setState(next);
    setVersion((v) => v + 1);
    setNode(emptyNode);
    setEdge(emptyEdge);
    if (next) setMeta((m) => ({ ...m, name: next.name, description: next.description }));
  };

  useEffect(() => {
    api<State | null>("/diagram").then(show).catch((p) => setError(p.message));
    loadProjects().catch((p) => setError(p.message));
  }, []);

  const run = async (path: string, body: object | FormData | null) => {
    setBusy(true);
    setError("");
    try {
      show(await api<State>(path, body, true));
      if (path === "/diagram/save") await loadProjects();
    } catch (problem) {
      setError((problem as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const edit = (body: object) => run("/diagram/edit", body);
  const chosen = projects.find((p) => p.id === open.project);
  const label = (id: string) => `${id}: ${state?.nodes.find((n) => n.id === id)?.name ?? ""}`;
  const nodeOptions = (
    <>
      <option value="">Choose…</option>
      {state?.nodes.map((n) => (
        <option key={n.id} value={n.id}>
          {label(n.id)}
        </option>
      ))}
    </>
  );
  const nodeExists = state?.nodes.some((n) => n.id === node.id);

  return (
    <>
      <div className="page-title">
        <h1>Process diagrams</h1>
        <p className="muted">Review flowcharts added in Data upload. Nothing is confirmed until you check it.</p>
      </div>
      {error && <p className="error">{error}</p>}
      <div className="grid">
        <Card title="Saved projects" className="span-8">
          <div className="form">
            <select value={open.project} onChange={(e) => setOpen({ project: e.target.value, revision: "" })} aria-label="Project">
              <option value="">{projects.length ? "Choose a project…" : "No saved projects yet"}</option>
              {projects.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
            <select value={open.revision} onChange={(e) => setOpen({ ...open, revision: e.target.value })} aria-label="Revision">
              <option value="">Latest revision</option>
              {chosen?.revisions.map((r) => (
                <option key={r.number} value={r.number}>
                  Rev {r.number}: {r.note}
                </option>
              ))}
            </select>
            <div className="row">
              <button
                className="btn"
                disabled={!open.project || busy}
                onClick={() => run("/diagram/open", { project_id: open.project, revision: open.revision ? Number(open.revision) : null })}
              >
                Open project
              </button>
              <button className="btn" disabled={busy} onClick={() => run("/diagram/sample", null)}>
                Load sample flowchart
              </button>
            </div>
          </div>
        </Card>
      </div>
      {busy && <p className="muted">Working… reading an image can take a few seconds.</p>}
      {state && (
        <>
          <div className="grid">
            <Card title="Detected on your image" className="span-6">
              <img className="diagram" src={`/api/diagram/overlay.png?v=${version}`} alt={`Detected regions on ${state.filename}`} />
              <p className="muted">Amber: draft · Red: ambiguous · Blue: corrected · Green: confirmed</p>
            </Card>
            <Card title={state.valid ? "Validation passed" : "Validation needs attention"} className="span-6">
              {state.review && (
                <p className="muted">
                  {state.review.draft} draft · {state.review.uncertain} ambiguous · {state.review.corrected} corrected ·{" "}
                  {state.review.confirmed} confirmed
                </p>
              )}
              <ul className="stack">
                {state.issues.map((i, k) => (
                  <li key={k} className={i.severity === "ERROR" ? "error" : "note"}>
                    <b>{i.code}</b>
                    <small>{i.message}</small>
                  </li>
                ))}
                {state.warnings.map((w, k) => (
                  <li key={`w${k}`} className="muted">
                    {w}
                  </li>
                ))}
              </ul>
            </Card>
          </div>

          <div className="grid">
            <Card title="Process nodes (click a row to edit)" className="span-6">
              <ul className="stack pick">
                {state.nodes.map((n) => (
                  <li key={n.id}>
                    <button aria-pressed={node.id === n.id} onClick={() => setNode(n)}>
                      <b>{n.name}</b>
                      <small>
                        {n.id} · {n.type} · {n.status}
                      </small>
                    </button>
                  </li>
                ))}
              </ul>
              <div className="form divided">
                <label>
                  Node ID
                  <input value={node.id} onChange={(e) => setNode({ ...node, id: e.target.value })} />
                </label>
                <label>
                  Name
                  <input value={node.name} onChange={(e) => setNode({ ...node, name: e.target.value })} />
                </label>
                <label>
                  Type
                  <select value={node.type} onChange={(e) => setNode({ ...node, type: e.target.value })}>
                    <option value="">Choose…</option>
                    {state.node_types.map((t) => (
                      <option key={t}>{t}</option>
                    ))}
                  </select>
                </label>
                <div className="row">
                  <button
                    className="btn primary"
                    disabled={busy || !node.id || !node.name || !node.type}
                    onClick={() => edit({ op: nodeExists ? "update_node" : "add_node", ...node })}
                  >
                    {nodeExists ? "Apply changes" : "Add node"}
                  </button>
                  <button className="btn" disabled={busy || !nodeExists} onClick={() => edit({ op: "remove_node", id: node.id })}>
                    Remove
                  </button>
                  <button className="link" onClick={() => setNode(emptyNode)}>
                    New node
                  </button>
                </div>
              </div>
            </Card>

            <Card title="Connections (click a row to edit)" className="span-6">
              <ul className="stack pick">
                {state.edges.map((c) => (
                  <li key={c.id}>
                    <button aria-pressed={edge.id === c.id} onClick={() => setEdge(c)}>
                      <b>
                        {label(c.source)} → {label(c.target)}
                      </b>
                      <small>
                        {c.id}
                        {c.condition && ` · ${c.condition}`}
                        {c.feedback && " · rework loop"}
                      </small>
                    </button>
                  </li>
                ))}
              </ul>
              <div className="form divided">
                <label>
                  From
                  <select value={edge.source} disabled={!!edge.id} onChange={(e) => setEdge({ ...edge, source: e.target.value })}>
                    {nodeOptions}
                  </select>
                </label>
                <label>
                  To
                  <select value={edge.target} disabled={!!edge.id} onChange={(e) => setEdge({ ...edge, target: e.target.value })}>
                    {nodeOptions}
                  </select>
                </label>
                <label>
                  Condition label
                  <input value={edge.condition} onChange={(e) => setEdge({ ...edge, condition: e.target.value })} />
                </label>
                <label className="check">
                  <input type="checkbox" checked={edge.feedback} onChange={(e) => setEdge({ ...edge, feedback: e.target.checked })} />
                  Rework feedback loop
                </label>
                <div className="row">
                  <button
                    className="btn primary"
                    disabled={busy || !edge.source || !edge.target}
                    onClick={() => edit({ op: edge.id ? "update_edge" : "add_edge", ...edge })}
                  >
                    {edge.id ? "Update connection" : "Add connection"}
                  </button>
                  <button className="btn" disabled={busy || !edge.id} onClick={() => edit({ op: "remove_edge", id: edge.id })}>
                    Remove
                  </button>
                  <button className="link" onClick={() => setEdge(emptyEdge)}>
                    New connection
                  </button>
                </div>
              </div>
            </Card>
          </div>

          <Card title={state.project_id ? `Save revision (loaded: Rev ${state.revision})` : "Save project"}>
            <div className="fields">
              <label>
                Project name
                <input value={meta.name} maxLength={120} onChange={(e) => setMeta({ ...meta, name: e.target.value })} />
              </label>
              <label>
                Description
                <input value={meta.description} onChange={(e) => setMeta({ ...meta, description: e.target.value })} />
              </label>
              <label>
                Change note
                <input value={meta.note} onChange={(e) => setMeta({ ...meta, note: e.target.value })} />
              </label>
            </div>
            <div className="row">
              <button className="btn" disabled={busy || !state.valid} onClick={() => edit({ op: "confirm" })}>
                <CheckCircle2 /> Confirm verified graph
              </button>
              <button className="btn primary" disabled={busy || !meta.name.trim()} onClick={() => run("/diagram/save", meta)}>
                <Save /> Save revision
              </button>
              <a className="btn" href="/api/diagram/graph.json">
                <Download /> Graph JSON
              </a>
            </div>
          </Card>
          <Card title="Extracted text">
            <Table columns={autoColumns(state.ocr)} rows={state.ocr} />
          </Card>
          <Card title="Shapes and connectors">
            <Table columns={autoColumns(state.shapes)} rows={state.shapes} />
          </Card>
          {state.unmapped.length > 0 && (
            <Card title="Unmapped connectors (need manual review)">
              <Table columns={autoColumns(state.unmapped)} rows={state.unmapped} />
            </Card>
          )}
        </>
      )}
    </>
  );
}
