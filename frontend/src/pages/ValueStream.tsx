import { Triangle } from "lucide-react";
import { Fragment, useEffect, useState } from "react";
import { api, minutes, percent, type Analysis, type Vsm } from "../api";
import TracePanel, { type TraceQuery } from "../components/TracePanel";
import { Badge, Card } from "../components/ui";

export default function ValueStream({ data }: { data: Analysis }) {
  const [family, setFamily] = useState("ALL");
  const [order, setOrder] = useState("ALL");
  const [vsm, setVsm] = useState<Vsm | null>(null);
  const [error, setError] = useState("");
  const [query, setQuery] = useState<TraceQuery | null>(null);

  useEffect(() => {
    let current = true;
    setError("");
    api<Vsm>(`/vsm?${new URLSearchParams({ family, order })}`)
      .then((result) => current && setVsm(result))
      .catch((problem) => current && setError(problem.message));
    return () => {
      current = false;
    };
  }, [family, order, data]);

  const timeline = vsm?.timeline;
  const select = (label: string, value: string, set: (v: string) => void, options: string[]) => (
    <label>
      {label}
      <select value={value} onChange={(e) => set(e.target.value)}>
        <option value="ALL">All</option>
        {options.map((o) => (
          <option key={o}>{o}</option>
        ))}
      </select>
    </label>
  );

  return (
    <>
      <div className="page-title">
        <div>
          <h1>Current-state value stream</h1>
          <p className="muted">Click any step, waiting gap or total to see where it comes from.</p>
        </div>
        <div className="row">
          {select("Product family", family, setFamily, data.families)}
          {select("Production order", order, setOrder, data.cases)}
        </div>
      </div>
      {error && <p className="error">{error}</p>}
      {vsm && !vsm.nodes.length && <p className="muted">No events match these filters.</p>}
      {vsm && vsm.nodes.length > 0 && (
        <>
          <Card title="Process flow">
            <div className="flow">
              {vsm.nodes.map((node, index) => (
                <Fragment key={node.step_index}>
                  <article
                    className={`process ${node.is_bottleneck_candidate ? "hot" : ""}`}
                    role="button"
                    tabIndex={0}
                    onClick={() => setQuery({ kind: "activity", activity: node.activity })}
                    onKeyDown={(e) => e.key === "Enter" && setQuery({ kind: "activity", activity: node.activity })}
                  >
                    <header>{node.activity}</header>
                    <dl>
                      <dt>Median</dt>
                      <dd>{minutes(node.median_processing_time)}</dd>
                      <dt>Observed</dt>
                      <dd>{node.observation_count}×</dd>
                      <dt>Machine</dt>
                      <dd>{node.assigned_machines.join(", ") || "—"}</dd>
                    </dl>
                    <Badge kind={node.dominant_classification} />
                    {node.is_bottleneck_candidate && <small>Bottleneck candidate</small>}
                  </article>
                  {index < vsm.transitions.length && (
                    <button
                      className="wait"
                      title="Median waiting before the next step"
                      onClick={() => setQuery({ kind: "wait", activity: node.activity, target: vsm.nodes[index + 1].activity })}
                    >
                      <Triangle />
                      <span>{minutes(vsm.transitions[index].median_waiting_time_minutes)}</span>
                    </button>
                  )}
                </Fragment>
              ))}
            </div>
          </Card>
          <div className="stats">
            {[
              ["lead_time", "Lead time", minutes(timeline!.total_lead_time_minutes)],
              ["processing", "Active processing", minutes(timeline!.total_active_processing_minutes)],
              ["waiting", "Waiting", minutes(timeline!.total_waiting_time_minutes)],
              ["efficiency", "Cycle efficiency", percent(timeline!.pce_pct)],
            ].map(([kind, label, value]) => (
              <button key={kind} className="card stat" onClick={() => setQuery({ kind })}>
                <small>{label}</small>
                <b>{value}</b>
              </button>
            ))}
          </div>
          {!timeline!.pce_eligible && <p className="muted">{timeline!.pce_eligibility_reason}</p>}
          <Card title="Bottleneck evidence">
            <ul className="stack">
              {vsm.bottlenecks.map((b, index) => (
                <li key={index} className="finding">
                  <b>
                    {b.activity} <span className="pill">{b.category.replace(/_/g, " ").toLowerCase()}</span>
                  </b>
                  <p>{b.reason}</p>
                  <p className="muted">{b.recommended_investigation}</p>
                  <small className="muted">{b.interpretation_limitation}</small>
                </li>
              ))}
              {!vsm.bottlenecks.length && <li className="muted">No bottleneck evidence found.</li>}
            </ul>
          </Card>
        </>
      )}
      {query && <TracePanel query={query} family={family} order={order} onClose={() => setQuery(null)} />}
    </>
  );
}
