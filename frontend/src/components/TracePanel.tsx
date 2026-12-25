import { X } from "lucide-react";
import { useEffect, useState } from "react";
import { api, minutes, percent } from "../api";
import { autoColumns, Table } from "./ui";

export type TraceQuery = { kind: string; activity?: string; target?: string };

export default function TracePanel(props: { query: TraceQuery; family: string; order: string; onClose: () => void }) {
  const [trace, setTrace] = useState<any>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    setTrace(null);
    setError("");
    const params = new URLSearchParams({ ...props.query, family: props.family, order: props.order } as Record<string, string>);
    api<any>(`/trace?${params}`)
      .then(setTrace)
      .catch((p) => setError(p.message));
  }, [props.query, props.family, props.order]);

  useEffect(() => {
    const close = (e: KeyboardEvent) => e.key === "Escape" && props.onClose();
    window.addEventListener("keydown", close);
    return () => window.removeEventListener("keydown", close);
  }, [props.onClose]);

  return (
    <aside className="drawer" role="dialog" aria-label="Where this value comes from">
      <header className="card-head">
        <h2>{trace?.title ?? "Where this value comes from"}</h2>
        <button onClick={props.onClose} aria-label="Close">
          <X />
        </button>
      </header>
      {error && <p className="error">{error}</p>}
      {!trace && !error && <p className="muted">Loading…</p>}
      {trace && (
        <div className="stack">
          <p className="big">{trace.unit === "%" ? percent(trace.value) : minutes(trace.value)}</p>
          <span className={`pill basis-${trace.basis.toLowerCase()}`}>{trace.basis}</span>
          <p>{trace.method}</p>
          {trace.classification?.map((c: string) => (
            <p className="muted" key={c}>
              Rule-based classification. {c}
            </p>
          ))}
          {trace.per_order && (
            <>
              <h2>By order</h2>
              <Table columns={autoColumns(trace.per_order)} rows={trace.per_order} />
            </>
          )}
          <h2>Source rows</h2>
          <Table columns={autoColumns(trace.rows)} rows={trace.rows} />
          <p className="muted">source_row_index counts data rows from 0, not including the header.</p>
        </div>
      )}
    </aside>
  );
}
