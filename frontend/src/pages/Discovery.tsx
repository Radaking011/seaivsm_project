import { useEffect, useState } from "react";
import { api } from "../api";
import { Card, Table } from "../components/ui";

const ROW = 58, WIDTH = 760, BOX = 260, HIGH = 34;

/** Who follows whom: forward arcs on the right, returns on the left, thicker when more frequent. */
function FollowsGraph({ nodes, edges }: { nodes: any[]; edges: any[] }) {
  const at = new Map(nodes.map((n, i) => [n.name, i]));
  const most = Math.max(1, ...edges.map((e) => e.count));
  const y = (i: number) => i * ROW + HIGH / 2 + 6;
  const left = (WIDTH - BOX) / 2, right = left + BOX;
  return (
    <svg className="graph" viewBox={`0 0 ${WIDTH} ${nodes.length * ROW + 6}`} role="img" aria-label="Directly-follows graph">
      {edges.map((e) => {
        const from = at.get(e.from)!, to = at.get(e.to)!;
        const forward = to >= from;
        const x = forward ? right : left;
        const bend = x + (forward ? 1 : -1) * Math.min(230, 30 + Math.abs(to - from) * 28);
        const end = y(to) + (from === to ? 10 : 0);
        return (
          <g key={`${e.from}>${e.to}`}>
            <path d={`M${x} ${y(from)} C${bend} ${y(from)} ${bend} ${end} ${x} ${end}`} strokeWidth={1 + (e.count / most) * 5}>
              <title>{`${e.from} → ${e.to}: ${e.count} times`}</title>
            </path>
            <circle cx={x} cy={end} r={3.5} fill="#1fa79a">
              <title>arrives here</title>
            </circle>
          </g>
        );
      })}
      {nodes.map((n, i) => (
        <g key={n.name}>
          <rect x={left} y={y(i) - HIGH / 2} width={BOX} height={HIGH} rx={9} />
          <text x={WIDTH / 2} y={y(i) + 4} textAnchor="middle">
            {n.name.length > 30 ? `${n.name.slice(0, 29)}…` : n.name} · {n.count}
          </text>
        </g>
      ))}
    </svg>
  );
}

export default function Discovery() {
  const [found, setFound] = useState<any>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    api<any>("/discovery").then(setFound).catch((p) => setError(p.message));
  }, []);

  return (
    <>
      <div className="page-title">
        <div>
          <h1>Process discovery</h1>
          <p className="muted">Models mined from the log with PM4Py, and how well each one fits it.</p>
        </div>
      </div>
      {error && <p className="error">{error}</p>}
      {!found && !error && <p className="muted">Mining the log… this can take about a minute.</p>}
      {found && (
        <>
          <Card title={`Models (${found.orders} orders, ${found.events} events)`}>
            <Table
              columns={[
                ["algorithm", "Algorithm"],
                ["fitness", "Fitness"],
                ["precision", "Precision"],
                ["f_score", "F-score"],
                ["fitting_orders_pct", "Orders fitting %"],
                ["places", "Places"],
                ["transitions", "Transitions"],
                ["error", "Problem"],
              ]}
              rows={found.models}
            />
            {found.best && <p>{found.best} balances fitness and precision best on this log.</p>}
            {found.notes.map((n: string) => (
              <p className="muted" key={n}>
                {n}
              </p>
            ))}
          </Card>
          <Card title="What follows what (the most frequent links)">
            <FollowsGraph nodes={found.nodes} edges={found.edges} />
          </Card>
          <Card title={`Most common routes (${found.variant_count} different)`}>
            <Table
              columns={[
                ["sequence", "Route"],
                ["orders", "Orders"],
                ["share_pct", "Share %"],
              ]}
              rows={found.variants}
            />
          </Card>
        </>
      )}
    </>
  );
}
