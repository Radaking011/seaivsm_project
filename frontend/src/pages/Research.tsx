import { Download, RefreshCw } from "lucide-react";
import { useEffect, useState } from "react";
import { api } from "../api";
import { autoColumns, Card, Table } from "../components/ui";

const TABS = ["Classification", "KPI error", "Sequence discovery", "Sensitivity", "Ingestion"] as const;

export default function Research() {
  const [bundle, setBundle] = useState<any>(null);
  const [tab, setTab] = useState<(typeof TABS)[number]>("Classification");
  const [error, setError] = useState("");

  const load = (refresh: boolean) => {
    setBundle(null);
    setError("");
    api<any>(`/research?refresh=${refresh}`)
      .then(setBundle)
      .catch((p) => setError(p.message));
  };
  useEffect(() => load(false), []);

  const table = (title: string, rows: Record<string, any>[]) => (
    <Card title={title}>
      <Table columns={autoColumns(rows)} rows={rows} />
    </Card>
  );
  const fixed = (v: number | null, digits = 3) => (v == null ? "—" : v.toFixed(digits));

  return (
    <>
      <div className="page-title">
        <h1>Research evaluation</h1>
        <div className="row">
          <button className="btn" onClick={() => load(true)} disabled={!bundle}>
            <RefreshCw /> Re-run
          </button>
          <a className="btn" href="/api/research.xlsx">
            <Download /> Report (Excel)
          </a>
        </div>
      </div>
      <p className="muted">
        Ingestion, KPI and sequence checks use small synthetic benchmarks. They are not results from real factory data.
      </p>
      {error && <p className="error">{error}</p>}
      {!bundle && !error && <p className="muted">Running the benchmarks…</p>}
      {bundle && (
        <>
          <div className="stats">
            {[
              ["Ingestion accuracy", `${fixed(bundle.ingestion_metrics.validation_accuracy_pct, 1)}%`],
              ["Classification weighted F1", fixed(bundle.classification_metrics.weighted_f1)],
              ["KPI mean absolute error", `${fixed(bundle.kpi_evaluation.mean_absolute_error, 4)}m`],
              ["Exact matches", `${bundle.kpi_evaluation.exact_match_count}/${bundle.kpi_evaluation.total_metrics_compared}`],
            ].map(([label, value]) => (
              <Card key={label} className="stat">
                <small>{label}</small>
                <b>{value}</b>
              </Card>
            ))}
          </div>
          <div className="tabs" role="tablist">
            {TABS.map((t) => (
              <button key={t} role="tab" aria-selected={tab === t} onClick={() => setTab(t)}>
                {t}
              </button>
            ))}
          </div>
          {tab === "Classification" && (
            <>
              <p className="notice">{bundle.classification_metrics.notes}</p>
              {table("Confusion matrix (rows: reference, columns: predicted)", bundle.confusion)}
              {table(
                "Per class",
                bundle.confusion.map((r: any) => ({
                  lean_class: r.reference,
                  precision: bundle.classification_metrics.per_class_precision[r.reference],
                  recall: bundle.classification_metrics.per_class_recall[r.reference],
                  f1: bundle.classification_metrics.per_class_f1[r.reference],
                  support: bundle.classification_metrics.per_class_support[r.reference],
                }))
              )}
            </>
          )}
          {tab === "KPI error" && (
            <>
              {table("Reference vs calculated", Object.values(bundle.kpi_evaluation.metrics))}
              {table("Independent reference calculations", Object.values(bundle.independent_kpi_references))}
            </>
          )}
          {tab === "Sequence discovery" && table("Sequence and bottleneck benchmarks", bundle.vsm_evaluations)}
          {tab === "Sensitivity" && (
            <>
              {table("Missing timestamps", bundle.missing_timestamp_sensitivity)}
              {table("Parameterized sensitivity", bundle.sensitivity_records)}
            </>
          )}
          {tab === "Ingestion" && table("Ingestion hygiene benchmark", [bundle.ingestion_metrics])}
        </>
      )}
    </>
  );
}
