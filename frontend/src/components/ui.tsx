import type { ReactNode } from "react";

export function Card(props: { title?: string; action?: ReactNode; className?: string; children: ReactNode }) {
  return (
    <section className={`card ${props.className ?? ""}`}>
      {(props.title || props.action) && (
        <header className="card-head">
          <h2>{props.title}</h2>
          {props.action}
        </header>
      )}
      {props.children}
    </section>
  );
}

export function Ring({ value, label }: { value: number | null | undefined; label: string }) {
  const filled = Math.max(0, Math.min(100, value ?? 0));
  return (
    <div className="ring" role="img" aria-label={`${label}: ${value == null ? "unavailable" : `${filled.toFixed(0)}%`}`}>
      <svg viewBox="0 0 40 40">
        <circle cx="20" cy="20" r="16" className="ring-track" />
        {value != null && (
          <circle cx="20" cy="20" r="16" className="ring-value" pathLength="100" strokeDasharray={`${filled} 100`} />
        )}
      </svg>
      <b>{value == null ? "—" : `${filled.toFixed(0)}%`}</b>
    </div>
  );
}

export const Badge = ({ kind, children }: { kind: string; children?: ReactNode }) => (
  <span className={`badge badge-${kind.toLowerCase()}`}>{children ?? kind}</span>
);

/** Columns taken from the rows themselves, for result tables whose fields come from Python. */
export function autoColumns(rows: Record<string, any>[]): [string, string, (v: any) => ReactNode][] {
  const show = (v: any) =>
    v == null || v === "" ? "—" : typeof v === "string" && /^\d{4}-\d\d-\d\dT/.test(v) ? new Date(v).toLocaleString()
    : typeof v === "boolean" ? (v ? "Yes" : "No")
    : typeof v === "number" ? String(Math.round(v * 1000) / 1000) : typeof v === "object" ? JSON.stringify(v) : String(v);
  return Object.keys(rows[0] ?? {}).map((key) => {
    const title = key.replace(/_/g, " ");
    return [key, title.charAt(0).toUpperCase() + title.slice(1), show];
  });
}

const ROW_LIMIT = 500;

export function Table({ columns, rows }: { columns: [string, string, ((v: any) => ReactNode)?][]; rows: Record<string, any>[] }) {
  if (!rows.length) return <p className="muted">Nothing to show.</p>;
  // Drawing tens of thousands of rows freezes the browser; the exports hold them all.
  const shown = rows.slice(0, ROW_LIMIT);
  return (
    <div className="table-scroll">
      {rows.length > shown.length && (
        <p className="muted">
          Showing the first {ROW_LIMIT} of {rows.length.toLocaleString("en-GB")} rows. Export has all of them.
        </p>
      )}
      <table>
        <thead>
          <tr>
            {columns.map(([key, title]) => (
              <th key={key}>{title}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {shown.map((row, index) => (
            <tr key={index}>
              {columns.map(([key, , format]) => (
                <td key={key}>{format ? format(row[key]) : String(row[key] ?? "—")}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/* Original line illustrations for the home feature cards. */
export function Art({ name }: { name: "log" | "map" | "report" }) {
  return (
    <svg className="art" viewBox="0 0 120 84" aria-hidden="true">
      {name === "log" && (
        <>
          <path className="soft" d="M20 70c-6-20 8-52 34-56s48 14 46 36-20 28-42 28-33 0-38-8z" />
          <rect className="paper" x="34" y="14" width="46" height="60" rx="5" />
          <path d="M45 14v-5h24v5M43 30h6M55 30h17M43 43h6M55 43h17M43 56h6M55 56h9" />
          <circle className="fill" cx="82" cy="60" r="13" />
          <path className="on-fill" d="M82 66V54M76.500 59.500L82 54l5.500 5.500" />
          <path d="M22 26l5 3M24 16l6 6M96 30l7-4" />
        </>
      )}
      {name === "map" && (
        <>
          <path className="soft" d="M10 52c0-26 28-40 54-36s48 14 46 34-30 26-56 26-44-4-44-24z" />
          <rect className="paper" x="10" y="30" width="28" height="22" rx="4" />
          <rect className="fill" x="82" y="30" width="28" height="22" rx="4" />
          <path className="paper" d="M50 50l10-18 10 18z" />
          <path d="M38 41h8M74 41h8M16 37h16M16 44h10M10 64h28v9h44v-9h28" />
          <path className="on-fill" d="M89 41l5 5 9-10" />
          <circle cx="60" cy="16" r="5" />
          <path d="M60 21v6" />
        </>
      )}
      {name === "report" && (
        <>
          <path className="soft" d="M14 40c4-24 34-36 62-28s36 30 26 46-34 20-58 14-34-12-30-32z" />
          <rect className="paper" x="22" y="14" width="68" height="52" rx="6" />
          <path d="M22 25h68M29 20h1M35 20h1M41 20h1M34 58V46M46 58V36M58 58V42" />
          <circle className="fill" cx="82" cy="52" r="16" />
          <path className="on-fill" d="M75 52l5 5 9-10" />
          <path d="M94 64l10 10M56 66v8M42 74h28" />
        </>
      )}
    </svg>
  );
}
