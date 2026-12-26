import { Download, Triangle } from "lucide-react";
import { Fragment, useState } from "react";
import { api, minutes, percent, type Analysis, type Operation, type Total } from "../api";
import type { Page } from "../components/Dock";
import { Card, Table } from "../components/ui";

const TOTALS: [string, string][] = [
  ["processing_minutes", "Processing time"],
  ["waiting_minutes", "Waiting time"],
  ["lead_time_minutes", "Lead time"],
  ["value_added_minutes", "Value-added time"],
  ["pce_pct", "Cycle efficiency"],
];
const SOURCE: Record<string, string> = {
  FROM_DOCUMENT: "Written in the document",
  USER_PROVIDED: "Typed by a user",
  CALCULATED: "Calculated",
  UNAVAILABLE: "Unavailable",
};
const DETAILS: [string, string][] = [
  ["description", "Description"],
  ["inputs", "Inputs"],
  ["outputs", "Outputs"],
  ["equipment", "Equipment"],
  ["tools", "Tools"],
  ["department", "Department"],
  ["responsible", "Responsible role"],
  ["control_method", "Control method"],
  ["inspection_method", "Inspection method"],
  ["inspection_frequency", "Inspection frequency"],
];

const show = (key: string, total: Total) =>
  total.value == null ? "Unavailable" : key === "pce_pct" ? percent(total.value) : minutes(total.value);
const time = (value: number | null) => (value == null ? "Unavailable" : minutes(value));

function Totals({ totals }: { totals: Record<string, Total> }) {
  return (
    <div className="stats">
      {TOTALS.map(([key, label]) => (
        <Card key={key} className="stat">
          <small>{label}</small>
          <b>{show(key, totals[key])}</b>
          <small>{totals[key].value == null ? totals[key].reason : SOURCE[totals[key].status]}</small>
        </Card>
      ))}
    </div>
  );
}

function Details({ op }: { op: Operation }) {
  const characteristics: any[] = op.details.characteristics ?? [];
  return (
    <details className="card">
      <summary>
        <b>
          {op.number}. {op.name}
        </b>{" "}
        {op.code} {op.safety_critical && <span className="badge badge-nva">Safety critical</span>}
      </summary>
      {DETAILS.filter(([key]) => op.details[key]).map(([key, label]) => (
        <p key={key}>
          <b>{label}:</b> {op.details[key].value} <span className="muted">({op.details[key].source})</span>
        </p>
      ))}
      {!Object.keys(op.details).length && <p className="muted">No further details were linked from the file.</p>}
      {characteristics.length > 0 && (
        <Table
          columns={[
            ["id", "ID"],
            ["type", "Type"],
            ["description", "Characteristic"],
            ["nominal", "Nominal"],
            ["tolerance", "Tolerance"],
            ["source", "Source"],
          ]}
          rows={characteristics}
        />
      )}
    </details>
  );
}

function FutureState({ data, onChanged }: { data: Analysis; onChanged: (data: Analysis) => void }) {
  const { operations, totals, future } = data.process!;
  const [cuts, setCuts] = useState<Record<string, string>>({});
  const [error, setError] = useState("");
  const timed = operations.some((o) => o.cycle_minutes != null || o.wait_minutes != null);
  const run = async () => {
    setError("");
    try {
      await api(
        "/process/simulate",
        operations.map((o) => ({
          number: o.number,
          cycle: Number(cuts[`c${o.number}`] || 0),
          wait: Number(cuts[`w${o.number}`] || 0),
        }))
      );
      onChanged(await api<Analysis>("/analysis"));
    } catch (problem) {
      setError((problem as Error).message);
    }
  };
  if (!timed)
    return (
      <Card title="Scenario">
        <p>
          A future state cannot be calculated: the file has no operation or waiting times. Enter measured times on Data
          upload first.
        </p>
      </Card>
    );
  const box = (key: string, value: number | null, label: string) => (
    <input
      type="number"
      min="0"
      max="100"
      aria-label={label}
      disabled={value == null}
      placeholder={value == null ? "No time" : "0"}
      value={cuts[key] ?? ""}
      onChange={(e) => setCuts({ ...cuts, [key]: e.target.value })}
    />
  );
  return (
    <>
      <Card title="Reduce by (%)">
        <div className="steps">
          <div className="step-row head">
            <span>#</span>
            <span>Step</span>
            <span>Processing</span>
            <span>Waiting before</span>
          </div>
          {operations.map((o) => (
            <div className="step-row" key={o.number}>
              <b>{o.number}</b>
              <span>{o.name}</span>
              {box(`c${o.number}`, o.cycle_minutes, `Step ${o.number} processing reduction`)}
              {box(`w${o.number}`, o.wait_minutes, `Step ${o.number} waiting reduction`)}
            </div>
          ))}
        </div>
        <button className="btn primary" onClick={run}>
          Calculate scenario
        </button>
        {error && <p className="error">{error}</p>}
      </Card>
      {future && (
        <Card title="Current and scenario (hypothetical, not measured)">
          <Table
            columns={[
              ["measure", "Measure"],
              ["current", "Current"],
              ["scenario", "Scenario"],
              ["missing", "Missing"],
            ]}
            rows={TOTALS.map(([key, label]) => ({
              measure: label,
              current: show(key, totals[key]),
              scenario: show(key, future.totals[key]),
              missing: future.totals[key].reason || "—",
            }))}
          />
        </Card>
      )}
    </>
  );
}

const TITLES: Partial<Record<Page, string>> = {
  home: "Process overview",
  validation: "Data quality",
  stream: "Current-state value stream",
  future: "Future state",
  kpis: "KPIs",
  check: "Process check",
  export: "Export",
};

/** The screens for a file that describes a process but records no events. */
export default function ProcessPages(props: {
  page: Page;
  data: Analysis;
  onChanged: (data: Analysis) => void;
  go: (page: Page) => void;
}) {
  const { data, page } = props;
  const { operations, totals, history } = data.process!;
  if (page === "insights" || page === "discovery")
    return (
      <div className="card empty">
        <h2>This needs a production log</h2>
        <p className="muted">Process discovery and bottleneck ranking are calculated from recorded events.</p>
      </div>
    );
  const known = operations.filter((o) => o.cycle_minutes != null).length;

  return (
    <>
      <div className="page-title">
        <h1>{TITLES[page]}</h1>
        <p className="muted">{data.filename}</p>
      </div>

      {page === "home" && (
        <>
          <div className="stats">
            {[
              ["Operations", operations.length],
              ["With a cycle time", `${known} of ${operations.length}`],
              ["Safety critical", operations.filter((o) => o.safety_critical).length],
              ["Lead time", show("lead_time_minutes", totals.lead_time_minutes)],
            ].map(([label, value]) => (
              <Card key={label} className="stat">
                <small>{label}</small>
                <b>{value}</b>
              </Card>
            ))}
          </div>
          <button className="btn primary" onClick={() => props.go("stream")}>
            Open the value stream
          </button>
        </>
      )}

      {page === "stream" && (
        <>
          <Card title="Process flow">
            <div className="flow">
              {operations.map((o, i) => (
                <Fragment key={o.number}>
                  {i > 0 && (
                    <div className="wait" title="Waiting before the next step">
                      <Triangle />
                      <span>{time(o.wait_minutes)}</span>
                    </div>
                  )}
                  <article className="process">
                    <header>{o.name}</header>
                    <dl>
                      <dt>Cycle</dt>
                      <dd>{time(o.cycle_minutes)}</dd>
                      <dt>Code</dt>
                      <dd>{o.code || "—"}</dd>
                    </dl>
                    <span className={`badge badge-${o.value_classification.toLowerCase()}`}>{o.value_classification}</span>
                    {o.safety_critical && <small>Safety critical</small>}
                  </article>
                </Fragment>
              ))}
            </div>
          </Card>
          <Totals totals={totals} />
          <h2>Operation details</h2>
          {operations.map((o) => (
            <Details key={o.number} op={o} />
          ))}
        </>
      )}

      {page === "kpis" && (
        <>
          <Totals totals={totals} />
          <Card title="Operations">
            <Table
              columns={[
                ["name", "Operation"],
                ["cycle", "Cycle time"],
                ["cycle_from", "Cycle time source"],
                ["wait", "Waiting before"],
                ["value_classification", "Class"],
              ]}
              rows={operations.map((o) => ({
                ...o,
                cycle: time(o.cycle_minutes),
                cycle_from: SOURCE[o.cycle_status],
                wait: o.number === 1 ? "—" : time(o.wait_minutes),
              }))}
            />
          </Card>
          <p className="muted">
            Totals assume one unit passing through the operations in order, without overlap. A total is shown only when
            every value it needs is known.
          </p>
        </>
      )}

      {page === "future" && <FutureState data={data} onChanged={props.onChanged} />}

      {page === "validation" && (
        <>
          <Card title="What is missing">
            <Table
              columns={[
                ["measure", "Result"],
                ["state", "State"],
                ["missing", "Missing input"],
              ]}
              rows={TOTALS.map(([key, label]) => ({
                measure: label,
                state: SOURCE[totals[key].status],
                missing: totals[key].reason || "—",
              }))}
            />
          </Card>
          <Card title="Classification history">
            <Table
              columns={[
                ["at", "When"],
                ["user", "User"],
                ["item", "Operation"],
                ["from", "From"],
                ["to", "To"],
              ]}
              rows={history}
            />
          </Card>
        </>
      )}

      {page === "check" && (
        <Card title="Not available">
          <p>The process check compares recorded events with a flowchart. This file records no events.</p>
        </Card>
      )}

      {page === "export" && (
        <Card title="Excel workbook">
          <p>Operations, totals with their status, linked details, characteristics, warnings and history.</p>
          <a className="btn primary" href="/api/export.xlsx">
            <Download /> Download
          </a>
        </Card>
      )}
    </>
  );
}
