import { minutes, percent, type Analysis } from "../api";
import { autoColumns, Badge, Card, Table } from "../components/ui";

export default function Kpis({ data }: { data: Analysis }) {
  const s = data.summary;
  const longest = Math.max(...data.activities.map((a) => a.mean_duration_minutes), 1);
  const longestLead = Math.max(...data.orders.map((o) => o.lead_time_minutes ?? 0), 1);
  const totalMinutes = data.classification.reduce((sum, c) => sum + c.minutes, 0) || 1;
  const stats = [
    ["Orders", String(s.total_orders_analyzed ?? 0)],
    ["Mean lead time", minutes(s.mean_lead_time_minutes)],
    ["Mean processing", minutes(s.mean_active_processing_minutes)],
    ["Mean waiting", minutes(s.mean_estimated_non_processing_minutes)],
    ["Cycle efficiency", percent(s.weighted_aggregate_pce_pct)],
    ["Orders with rework", String(s.orders_with_rework_count ?? 0)],
  ];
  return (
    <>
      <div className="page-title">
        <h1>Lean and VSM KPIs</h1>
        <p className="muted">{data.filename}</p>
      </div>
      <div className="stats">
        {stats.map(([label, value]) => (
          <Card key={label} className="stat">
            <small>{label}</small>
            <b>{value}</b>
          </Card>
        ))}
      </div>
      <div className="grid">
        <Card title="Mean duration by activity" className="span-8">
          <ul className="stack">
            {data.activities.map((a) => (
              <li key={a.activity} className="task">
                <b>{a.activity}</b>
                <span className="meter">
                  <i style={{ width: `${(a.mean_duration_minutes / longest) * 100}%` }} />
                </span>
                <span>{minutes(a.mean_duration_minutes)}</span>
              </li>
            ))}
          </ul>
        </Card>
        <Card title="Processing time by class" className="span-4">
          <ul className="stack">
            {data.classification.map((c) => (
              <li key={c.name} className="line">
                <Badge kind={c.name} />
                <span>{percent((c.minutes / totalMinutes) * 100)}</span>
                <b>{minutes(c.minutes)}</b>
              </li>
            ))}
          </ul>
        </Card>
      </div>
      <Card title="Lead time, processing and value-added time by order">
        <ul className="stack">
          {data.orders.slice(0, 25).map((o) => (
            <li key={o.case_id} className="order-bars">
              <b>{o.case_id}</b>
              <div>
                {[
                  ["Lead", o.lead_time_minutes, "var(--accent)"],
                  ["Processing", o.active_processing_minutes, "var(--accent-2)"],
                  ["Value-added", o.va_duration_minutes, "var(--va)"],
                ].map(([name, value, colour]) => (
                  <span key={name as string}>
                    <small>{name}</small>
                    <i style={{ width: `${(((value as number) ?? 0) / longestLead) * 70}%`, background: colour as string }} />
                    <small>{minutes(value as number)}</small>
                  </span>
                ))}
              </div>
            </li>
          ))}
        </ul>
      </Card>
      <Card title="Activity statistics">
        <Table columns={autoColumns(data.activities)} rows={data.activities} />
      </Card>
      <Card title="Orders">
        <Table
          columns={[
            ["case_id", "Order"],
            ["product_family", "Family"],
            ["lead_time_minutes", "Lead time", minutes],
            ["active_processing_minutes", "Processing", minutes],
            ["estimated_non_processing_minutes", "Waiting", minutes],
            ["process_cycle_efficiency_pct", "Efficiency", percent],
          ]}
          rows={data.orders}
        />
      </Card>
    </>
  );
}
