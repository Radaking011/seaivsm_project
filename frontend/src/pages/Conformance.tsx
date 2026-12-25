import { useEffect, useState } from "react";
import { api } from "../api";
import { autoColumns, Badge, Card, Table } from "../components/ui";

type Setup = {
  flowchart: string;
  confirmed: boolean;
  valid: boolean;
  steps: { id: string; name: string; mandatory: boolean }[];
  activities: string[];
  mapping: Record<string, string>;
};

const LABELS: Record<string, [string, string]> = {
  MISSING: ["Missing", "nva"],
  EXTRA: ["Extra", "nnva"],
  WRONG_ORDER: ["Wrong order", "nva"],
  REPEATED: ["Repeated", "nnva"],
};

export default function Conformance({ openUpload }: { openUpload: () => void }) {
  const [setup, setSetup] = useState<Setup | null>(null);
  const [mapping, setMapping] = useState<Record<string, string>>({});
  const [result, setResult] = useState<any>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    api<Setup>("/conformance")
      .then((s) => {
        setSetup(s);
        setMapping(s.mapping);
      })
      .catch((p) => setError(p.message));
  }, []);

  const run = () => {
    setError("");
    api<any>("/conformance", { mapping })
      .then(setResult)
      .catch((p) => setError(p.message));
  };

  return (
    <>
      <div className="page-title">
        <h1>Process check</h1>
        <p className="muted">Compares what your log shows with what the flowchart says should happen.</p>
      </div>
      {error && <p className="error">{error}</p>}
      {!setup && (
        <div className="card empty">
          <p className="muted">A dataset and a flowchart are both needed.</p>
          <button className="btn primary" onClick={openUpload}>
            Upload a flowchart
          </button>
        </div>
      )}
      {setup && (
        <>
          {(!setup.confirmed || !setup.valid) && (
            <p className="notice">
              The flowchart “{setup.flowchart}” is {setup.valid ? "not yet confirmed" : "not yet valid"}. Treat the findings
              as provisional until you review it.{" "}
              <button className="link" onClick={openUpload}>
                Review it
              </button>
            </p>
          )}
          <Card title="Match flowchart steps to log activities">
            <p className="muted">Only identical names are matched for you. Choose the rest yourself.</p>
            <div className="fields">
              {setup.steps.map((s) => (
                <label key={s.id}>
                  {s.name} {s.mandatory ? "(required)" : "(optional)"}
                  <select
                    value={mapping[s.id] ?? ""}
                    onChange={(e) => {
                      setMapping({ ...mapping, [s.id]: e.target.value });
                      setResult(null);
                    }}
                  >
                    <option value="">Not matched</option>
                    {setup.activities.map((a) => (
                      <option key={a}>{a}</option>
                    ))}
                  </select>
                </label>
              ))}
            </div>
            <button className="btn primary" onClick={run}>
              Check process
            </button>
          </Card>
        </>
      )}
      {result && !result.evaluated && <p className="notice">{result.reason}</p>}
      {result?.evaluated && (
        <>
          {result.reason && <p className="notice">{result.reason}</p>}
          {result.unmatched_steps.length > 0 && (
            <p className="notice">Not checked, because no activity was chosen: {result.unmatched_steps.join(", ")}.</p>
          )}
          <div className="stats">
            <Card className="stat">
              <small>Orders checked</small>
              <b>{result.orders.length}</b>
            </Card>
            <Card className="stat">
              <small>Orders with no deviation</small>
              <b>{result.orders.filter((o: any) => !o.deviations).length}</b>
            </Card>
            {Object.entries(LABELS).map(([type, [label]]) => (
              <Card key={type} className="stat">
                <small>{label}</small>
                <b>{result.findings.filter((f: any) => f.type === type).length}</b>
              </Card>
            ))}
          </div>
          <Card title="Findings (open one to see its rows)">
            {!result.findings.length && <p className="muted">No deviations found for the matched steps.</p>}
            <ul className="stack findings">
              {result.findings.slice(0, 200).map((f: any, i: number) => (
                <li key={i}>
                  <details>
                    <summary>
                      <Badge kind={LABELS[f.type][1]}>{LABELS[f.type][0]}</Badge>
                      <b>{f.step}</b>
                      <span className="muted">{f.case_id}</span>
                    </summary>
                    <p>{f.detail}</p>
                    {f.rows.length > 0 && <Table columns={autoColumns(f.rows)} rows={f.rows} />}
                  </details>
                </li>
              ))}
            </ul>
          </Card>
          <Card title="Orders">
            <Table columns={autoColumns(result.orders)} rows={result.orders} />
          </Card>
        </>
      )}
    </>
  );
}
