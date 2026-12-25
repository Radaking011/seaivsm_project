import { minutes, type Analysis } from "../api";
import { Badge, Card, Table } from "../components/ui";

export default function Validation({ data }: { data: Analysis }) {
  const report = data.validation;
  const stats = [
    ["Records read", report.total_records],
    ["Accepted", report.accepted_count],
    ["Warnings", report.warning_count],
    ["Rejected", report.rejected_count],
  ];
  return (
    <>
      <div className="page-title">
        <h1>Data quality</h1>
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
      <Card title="Issues">
        <Table
          columns={[
            ["severity", "Severity", (v) => <Badge kind={v === "REJECTED" ? "nva" : "nnva"}>{v}</Badge>],
            ["row_index", "Row"],
            ["field", "Field"],
            ["issue_type", "Issue"],
            ["message", "Detail"],
          ]}
          rows={report.records}
        />
      </Card>
      <Card title="Accepted events">
        <Table
          columns={[
            ["case_id", "Order"],
            ["activity", "Activity"],
            ["machine_id", "Machine"],
            ["duration_minutes", "Duration", minutes],
            ["value_classification", "Class", (v) => <Badge kind={v} />],
          ]}
          rows={data.events}
        />
      </Card>
    </>
  );
}
