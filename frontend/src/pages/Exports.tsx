import { Download } from "lucide-react";
import { useEffect, useState } from "react";
import { api } from "../api";
import { Card } from "../components/ui";

export default function Exports() {
  const [files, setFiles] = useState<{ name: string; rows: number }[]>([]);
  const [error, setError] = useState("");
  useEffect(() => {
    api<typeof files>("/exports")
      .then(setFiles)
      .catch((p) => setError(p.message));
  }, []);

  return (
    <>
      <div className="page-title">
        <h1>Export</h1>
        <a className="btn primary" href="/api/report.pdf">
          <Download /> PDF report
        </a>
        <a className="btn" href="/api/export.xlsx">
          <Download /> Complete Excel workbook
        </a>
      </div>
      {error && <p className="error">{error}</p>}
      <Card title="CSV files">
        <ul className="stack">
          {files.map((f) => (
            <li key={f.name} className="export-row">
              <b>{f.name.replace(/_/g, " ")}</b>
              <span className="muted">{f.rows} rows</span>
              {f.rows > 0 ? (
                <a className="btn" href={`/api/export/${f.name}.csv`}>
                  <Download /> CSV
                </a>
              ) : (
                <span className="muted">Empty</span>
              )}
            </li>
          ))}
        </ul>
      </Card>
    </>
  );
}
