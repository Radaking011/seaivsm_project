import { AlertTriangle, ArrowRight, ChevronLeft, ChevronRight, Database, Plus, ShieldCheck, Timer } from "lucide-react";
import { useState } from "react";
import { minutes, percent, type Analysis, type Vsm } from "../api";
import type { Page } from "../components/Dock";
import { Art, Badge, Card, Ring } from "../components/ui";

type Props = {
  username: string;
  data: Analysis | null;
  vsm: Vsm | null;
  busy: boolean;
  go: (page: Page) => void;
  loadSample: () => void;
};

// Dates and times are read from the text so they stay in the plant's own time zone.
const day = (value: unknown) => String(value ?? "").slice(0, 10);
const clock = (value: unknown) => String(value ?? "").slice(11, 16) || "—";
const utc = (iso: string) => new Date(`${iso}T00:00:00Z`);
const format = (iso: string, options: Intl.DateTimeFormatOptions) =>
  utc(iso).toLocaleDateString("en-GB", { ...options, timeZone: "UTC" });

/** Week strip and the events of one day, taken from the loaded log. */
function Calendar({ events }: { events: Record<string, any>[] }) {
  const days = [...new Set(events.map((e) => day(e.start_time)).filter(Boolean))].sort();
  const [index, setIndex] = useState(0);
  if (!days.length)
    return (
      <Card title="Daily activity" className="span-4">
        <p className="muted">The log has no start times.</p>
      </Card>
    );
  const selected = days[Math.min(index, days.length - 1)];
  const monday = utc(selected);
  monday.setUTCDate(monday.getUTCDate() - ((monday.getUTCDay() + 6) % 7));
  const week = Array.from({ length: 7 }, (_, i) => {
    const date = new Date(monday);
    date.setUTCDate(monday.getUTCDate() + i);
    return date.toISOString().slice(0, 10);
  });
  const today = events
    .filter((e) => day(e.start_time) === selected)
    .sort((a, b) => String(a.start_time).localeCompare(String(b.start_time)));

  return (
    <Card
      className="span-4"
      title={format(selected, { month: "long", year: "numeric" })}
      action={
        <span className="pager">
          <button aria-label="Previous day with data" disabled={index === 0} onClick={() => setIndex(index - 1)}>
            <ChevronLeft />
          </button>
          <button aria-label="Next day with data" disabled={index >= days.length - 1} onClick={() => setIndex(index + 1)}>
            <ChevronRight />
          </button>
        </span>
      }
    >
      <div className="week">
        {week.map((d) => (
          <button key={d} disabled={!days.includes(d)} aria-pressed={d === selected} onClick={() => setIndex(days.indexOf(d))}>
            <small>{format(d, { weekday: "short" })}</small>
            <b>{format(d, { day: "numeric" })}</b>
          </button>
        ))}
      </div>
      <ul className="agenda">
        {today.slice(0, 4).map((e, i) => (
          <li key={i}>
            <span className="icon-chip small">
              <Timer />
            </span>
            <div>
              <b>{e.activity}</b>
              <small>
                {clock(e.start_time)} – {clock(e.end_time)} · {e.case_id}
              </small>
            </div>
            <Badge kind={e.value_classification} />
          </li>
        ))}
      </ul>
      {today.length > 4 && <p className="muted more">+ {today.length - 4} more that day</p>}
    </Card>
  );
}

export default function Home({ username, data, vsm, busy, go, loadSample }: Props) {
  const loaded = !!data?.ok;
  const summary = data?.summary ?? {};
  const totalMinutes = data?.classification.reduce((sum, c) => sum + c.minutes, 0) ?? 0;
  const va = data?.classification.find((c) => c.name === "VA");
  const activities = [...(data?.activities ?? [])].sort((a, b) => b.mean_duration_minutes - a.mean_duration_minutes);
  const longest = activities[0]?.mean_duration_minutes || 1;
  const report = data?.validation;
  const finding = vsm?.bottlenecks[0];
  const node = vsm?.nodes.find((n) => n.activity === finding?.activity);
  const unknown = data?.classification.find((c) => c.name === "UNKNOWN")?.count ?? 0;

  const features = [
    { art: "log", title: "Upload your data", text: "Logs, documents or flowcharts", page: "upload" },
    { art: "map", title: "Map the value stream", text: "Process steps and waiting gaps", page: "stream" },
    { art: "report", title: "Check the process", text: "Compare the log with a flowchart", page: "check" },
  ] as const;

  return (
    <>
      <section className="hero">
        <div>
          <h1>
            Hi, {username}!<br />
            What will you
            <br />
            improve today?
          </h1>
          <p className="muted">Turn production event logs into value stream maps and see where time is lost.</p>
        </div>
        <button className="tile-new" onClick={() => go("upload")} aria-label="Upload a new dataset">
          <span>
            <Plus />
          </span>
        </button>
        {features.map((f) => (
          <button key={f.title} className="card feature" onClick={() => go(f.page)}>
            <Art name={f.art} />
            <b>{f.title}</b>
            <small>{f.text}</small>
          </button>
        ))}
      </section>

      {!loaded ? (
        <Card className="empty">
          <Database />
          <h2>No dataset loaded</h2>
          <p className="muted">Upload a production log, or explore with the built-in CNC sample.</p>
          <div className="row">
            <button className="btn primary" onClick={loadSample} disabled={busy}>
              {busy ? "Loading…" : "Load sample dataset"}
            </button>
            <button className="btn" onClick={() => go("upload")}>
              Upload a file
            </button>
          </div>
        </Card>
      ) : (
        <div className="grid">
          <Card
            title="Notifications"
            className="span-4"
            action={
              <button className="link quiet" onClick={() => go("validation")}>
                View all
              </button>
            }
          >
            <ul className="stack">
              {finding && (
                <li className="notify lifted">
                  <span className="icon-chip small warn">
                    <AlertTriangle />
                  </span>
                  <div>
                    <b>Bottleneck candidate</b>
                    <small>
                      {finding.activity} · {minutes(finding.observed_value)}
                    </small>
                  </div>
                </li>
              )}
              <li className="notify">
                <span className="icon-chip small">
                  <ShieldCheck />
                </span>
                <div>
                  <b>Data quality</b>
                  <small>
                    {report!.accepted_count} accepted · {report!.warning_count} warnings · {report!.rejected_count} rejected
                  </small>
                </div>
              </li>
              <li className="notify">
                <span className="icon-chip small">
                  <Database />
                </span>
                <div>
                  <b>{unknown ? `${unknown} events unclassified` : "All events classified"}</b>
                  <small>{data!.filename}</small>
                </div>
              </li>
            </ul>
          </Card>

          <Card
            title="Process focus"
            className="span-4"
            action={
              <button className="link quiet" onClick={() => go("stream")}>
                Open map
              </button>
            }
          >
            <div className="focus lifted">
              <div className="tags">
                <span className="tag-link">Longest step</span>
                {node && <Badge kind={node.dominant_classification} />}
              </div>
              <h3>{finding ? finding.activity : "No bottleneck evidence found"}</h3>
              {node && (
                <p className="muted">
                  Median {minutes(node.median_processing_time)} · seen {node.observation_count}× ·{" "}
                  {node.assigned_machines.join(", ") || "no machine recorded"}
                </p>
              )}
            </div>
            <div className="split-bar">
              {data!.classification.map(
                (c) => c.minutes > 0 && <i key={c.name} className={`fill-${c.name.toLowerCase()}`} style={{ flex: c.minutes }} />
              )}
            </div>
            <p className="legend">
              {data!.classification
                .filter((c) => c.minutes > 0)
                .map((c) => (
                  <span key={c.name}>
                    <i className={`fill-${c.name.toLowerCase()}`} />
                    {c.name} {minutes(c.minutes)}
                  </span>
                ))}
            </p>
            <button className="add-row" onClick={() => go("future")}>
              <span>
                <Plus />
              </span>
              Add improvement scenario
            </button>
          </Card>

          <Calendar key={data!.filename} events={data!.events} />

          <Card
            title="Activity times"
            className="span-5"
            action={
              <button className="link quiet" onClick={() => go("kpis")}>
                All KPIs
              </button>
            }
          >
            <ul className="tasks">
              {activities.slice(0, 4).map((a) => (
                <li key={a.activity}>
                  <div>
                    <b>{a.activity}</b>
                    <small>
                      {a.event_count} {a.event_count === 1 ? "event" : "events"}
                    </small>
                  </div>
                  <div>
                    <small>Average</small>
                    <b>{minutes(a.mean_duration_minutes)}</b>
                  </div>
                  <span className="meter">
                    <i style={{ width: `${(a.mean_duration_minutes / longest) * 100}%` }} />
                  </span>
                </li>
              ))}
            </ul>
          </Card>

          <section className="promo span-3">
            <Art name="map" />
            <h2>Current-state map</h2>
            <p>
              Lead time {minutes(summary.mean_lead_time_minutes)}, with{" "}
              {minutes(summary.mean_estimated_non_processing_minutes)} of waiting.
            </p>
            <button className="btn dark" onClick={() => go("stream")}>
              Open map <ArrowRight />
            </button>
          </section>

          <div className="span-4 column">
            <div className="rings">
              <Card className="ring-card">
                <Ring value={summary.weighted_aggregate_pce_pct} label="Process cycle efficiency" />
                <b>Cycle efficiency</b>
                <small className="muted">Lead time that adds value: {percent(summary.weighted_aggregate_pce_pct)}</small>
              </Card>
              <Card className="ring-card alt">
                <Ring value={totalMinutes ? ((va?.minutes ?? 0) / totalMinutes) * 100 : null} label="Value-added share" />
                <b>Value-added share</b>
                <small className="muted">Share of all processing time</small>
              </Card>
            </div>
            <Card title="Report">
              <p className="muted">
                {summary.total_orders_analyzed} {summary.total_orders_analyzed === 1 ? "order" : "orders"} analysed from{" "}
                {data!.filename}
              </p>
              <div className="row left">
                <button className="btn soft" onClick={() => go("export")}>
                  All exports
                </button>
                <a className="btn primary" href="/api/export.xlsx">
                  Download Excel
                </a>
              </div>
            </Card>
          </div>
        </div>
      )}
    </>
  );
}
