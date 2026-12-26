import { Download } from "lucide-react";
import { useEffect, useState } from "react";
import { api, minutes } from "../api";
import { Card, Table } from "../components/ui";

const num = (v: number) => Number(v.toPrecision(3)).toLocaleString();

export default function Insights() {
  const [found, setFound] = useState<any>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    api<any>("/insights").then(setFound).catch((p) => setError(p.message));
  }, []);

  return (
    <>
      <div className="page-title">
        <div>
          <h1>Insights</h1>
          <p className="muted">Written from the figures of this log. Each recommendation shows its evidence.</p>
        </div>
        <a className="btn primary" href="/api/report.pdf">
          <Download /> PDF report
        </a>
      </div>
      {error && <p className="error">{error}</p>}
      {!found && !error && <p className="muted">Calculating…</p>}
      {found && (
        <>
          <Card title="Summary">
            {found.summary.map((t: string) => (
              <p key={t}>{t}</p>
            ))}
          </Card>
          <Card title="Bottleneck ranking">
            <p className="muted">
              Minutes each operation costs an average order: its work plus the wait before it. The range and "ranked
              first" come from resampling the orders 200 times.
            </p>
            <Table
              columns={[
                ["rank", "Rank"],
                ["operation", "Operation"],
                ["minutes_per_order", "Per order", minutes],
                ["low", "95% low", minutes],
                ["high", "95% high", minutes],
                ["first_place_pct", "Ranked first", (v) => `${num(v)}%`],
                ["median_minutes", "Median work", minutes],
                ["median_wait_minutes", "Median wait", minutes],
                ["events", "Records"],
              ]}
              rows={found.ranking}
            />
          </Card>
          <Card title="Recommendations">
            <ul className="stack">
              {found.recommendations.map((r: any, i: number) => (
                <li key={i} className="finding">
                  <b>
                    {r.operation} <span className="pill">{r.confidence} confidence</span>
                  </b>
                  <p>{r.action}</p>
                  <p className="muted">Evidence: {r.evidence}</p>
                </li>
              ))}
              {!found.recommendations.length && <li className="muted">Nothing stands out in these figures.</li>}
            </ul>
          </Card>
          <Card title="Manufacturing ontology: what kind of work each operation is">
            <Table
              columns={[
                ["operation", "Operation"],
                ["category", "Category"],
                ["resource_type", "Resource type"],
                ["matched", "Recognised by"],
                ["value_class", "Value class"],
              ]}
              rows={found.ontology}
            />
          </Card>
        </>
      )}
    </>
  );
}
