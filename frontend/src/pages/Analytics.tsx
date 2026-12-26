import { useEffect, useState } from "react";
import { api, type Analysis } from "../api";
import { Card, Table } from "../components/ui";

const num = (v: number | null | undefined, digits = 4) =>
  v == null ? "—" : Math.abs(v) < 0.001 && v !== 0 ? v.toExponential(2) : Number(v.toPrecision(digits)).toString();

const List = ({ items }: { items: string[] }) => (
  <ul className="bullets">
    {items.map((t) => (
      <li key={t}>{t}</li>
    ))}
  </ul>
);

/** Individuals control chart: values in order, centre line and limits; points outside are marked. */
function ControlChart({ chart, name }: { chart: any; name: string }) {
  const values: number[] = chart.points.map((p: any) => p.value);
  const limits = chart.reliable ? [chart.lower, chart.upper] : [];
  const low = Math.min(...limits, ...values);
  const high = Math.max(...limits, ...values);
  const last = Math.max(1, chart.points[chart.points.length - 1].i);
  const x = (i: number) => 10 + (i / last) * 780;
  const y = (v: number) => 190 - ((v - low) / (high - low || 1)) * 180;
  return (
    <svg className="chart" viewBox="0 0 800 200" role="img" aria-label={`Control chart of ${name}`}>
      {[[chart.centre, "centre"], ...limits.map((v: number) => [v, "limit"])].map(([v, kind]) => (
        <line key={`${kind}${v}`} className={kind as string} x1="10" x2="790" y1={y(v as number)} y2={y(v as number)} />
      ))}
      <polyline points={chart.points.map((p: any) => `${x(p.i)},${y(p.value)}`).join(" ")} />
      {chart.points
        .filter((p: any) => chart.reliable && p.out)
        .map((p: any) => (
          <circle key={p.i} cx={x(p.i)} cy={y(p.value)} r="4">
            <title>{`Point ${p.i + 1}: ${num(p.value)}`}</title>
          </circle>
        ))}
    </svg>
  );
}

function Bars({ rows }: { rows: { label: string; value: number; text: string }[] }) {
  const max = Math.max(...rows.map((r) => r.value), 1e-9);
  return (
    <div className="bars">
      {rows.map((r) => (
        <div className="bar-row" key={r.label}>
          <span title={r.label}>{r.label}</span>
          <i>
            <b style={{ width: `${(r.value / max) * 100}%` }} />
          </i>
          <small>{r.text}</small>
        </div>
      ))}
    </div>
  );
}

function Measurements({ data }: { data: Analysis }) {
  const m = data.measurement!;
  return (
    <>
      <p className="muted">
        {m.rows} rows{m.time_column ? `, ordered by ${m.time_column}` : ""}
      </p>
      {m.columns.map((c: any) => (
        <Card title={c.name} key={c.name}>
          <div className="stats">
            {[
              ["Values", c.summary.n],
              ["Mean", num(c.summary.mean)],
              ["Median", num(c.summary.median)],
              ["Std deviation", num(c.summary.std)],
              ["Range", `${num(c.summary.minimum)} to ${num(c.summary.maximum)}`],
              ["95th percentile", num(c.summary.p95)],
            ].map(([label, value]) => (
              <div className="stat" key={label}>
                <small>{label}</small>
                <b>{value}</b>
              </div>
            ))}
          </div>
          {c.chart && <ControlChart chart={c.chart} name={c.name} />}
          <List items={c.findings} />
          {c.histogram && (
            <>
              <h3>Distribution</h3>
              <Bars
                rows={c.histogram.map((h: any) => ({
                  label: `${num(h.low, 3)} to ${num(h.high, 3)}`,
                  value: h.count,
                  text: String(h.count),
                }))}
              />
            </>
          )}
          {c.caveats.map((t: string) => (
            <p className="muted" key={t}>
              {t}
            </p>
          ))}
        </Card>
      ))}
      {m.correlations.length > 0 && (
        <Card title="Correlation">
          <Table
            columns={[
              ["first", "First"],
              ["second", "Second"],
              ["n", "n"],
              ["pearson_r", "Pearson r", (v) => num(v, 3)],
              ["pearson_p", "p", (v) => num(v, 2)],
              ["spearman_rho", "Spearman rho", (v) => num(v, 3)],
              ["spearman_p", "p", (v) => num(v, 2)],
            ]}
            rows={m.correlations}
          />
        </Card>
      )}
    </>
  );
}

function Model() {
  const [model, setModel] = useState<any>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    api<any>("/model").then(setModel).catch((p) => setError(p.message));
  }, []);
  const train = () => {
    setBusy(true);
    setError("");
    api<any>("/model", null, true)
      .then(setModel)
      .catch((p) => setError(p.message))
      .finally(() => setBusy(false));
  };
  return (
    <Card title="AI: cycle-time prediction with explanations">
      <p className="muted">
        A random forest learns operation durations from this log. It is tested on orders it has not seen and compared
        with the operation median. SHAP shows which inputs it used.
      </p>
      <button className="btn primary" onClick={train} disabled={busy}>
        {busy ? "Training…" : model ? "Train again" : "Train and evaluate"}
      </button>
      {error && <p className="error">{error}</p>}
      {model?.status === "NOT_TRAINED" && <p className="notice">{model.reason}</p>}
      {model?.status === "TRAINED" && (
        <>
          <p className="notice">{model.verdict}</p>
          <Table
            columns={[
              ["predictor", "Predictor"],
              ["mae", "Mean error (min)", (v) => num(v)],
              ["rmse", "RMSE (min)", (v) => num(v)],
              ["r2", "R²", (v) => num(v, 3)],
            ]}
            rows={[
              { predictor: "Random forest", ...model.model_scores },
              { predictor: "Operation median", ...model.baseline_scores },
            ]}
          />
          <p className="muted">
            {model.validation}; {model.orders} orders, {model.events} events; {model.version}; data{" "}
            {model.data_fingerprint}.
          </p>
          <h3>What the model relies on (mean absolute SHAP, minutes)</h3>
          <Bars
            rows={model.importance.map((i: any) => ({
              label: i.feature,
              value: i.mean_abs_shap_minutes,
              text: num(i.mean_abs_shap_minutes, 3),
            }))}
          />
          <h3>Individual predictions on unseen orders</h3>
          {model.examples.map((e: any, index: number) => (
            <div className="finding" key={index}>
              <b>
                {e.operation} (order {e.order}): predicted {num(e.predicted, 3)} min, actual {num(e.actual, 3)} min
              </b>
              <p className="muted">
                Starting from the average {num(e.base, 3)} min:{" "}
                {e.contributions
                  .map((c: any) => `${c.feature} = ${c.value} ${c.minutes >= 0 ? "+" : ""}${num(c.minutes, 3)}`)
                  .join("; ")}
              </p>
            </div>
          ))}
          <List items={model.limitations} />
        </>
      )}
    </Card>
  );
}

function LogStatistics() {
  const [found, setFound] = useState<any>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    api<any>("/statistics").then(setFound).catch((p) => setError(p.message));
  }, []);
  if (error) return <p className="error">{error}</p>;
  if (!found) return <p className="muted">Calculating…</p>;
  return (
    <>
      <Card title="What the data shows">
        <List items={found.findings} />
        {found.caveats.map((t: string) => (
          <p className="muted" key={t}>
            {t}
          </p>
        ))}
      </Card>
      <Card title="Where processing time goes (Pareto)">
        <Bars
          rows={found.activities.slice(0, 12).map((a: any) => ({
            label: a.activity,
            value: a.share_pct,
            text: `${num(a.share_pct, 3)}% (cumulative ${num(a.cumulative_pct, 3)}%)`,
          }))}
        />
      </Card>
      <Card title="Duration by operation (minutes)">
        <Table
          columns={[
            ["activity", "Operation"],
            ["n", "n"],
            ["mean", "Mean", (v) => num(v)],
            ["mean_ci_low", "95% CI low", (v) => num(v)],
            ["mean_ci_high", "95% CI high", (v) => num(v)],
            ["median", "Median", (v) => num(v)],
            ["p90", "P90", (v) => num(v)],
            ["cv_pct", "CV %", (v) => num(v, 3)],
            ["outliers", "Outliers"],
          ]}
          rows={found.activities}
        />
      </Card>
      {found.charts?.map((c: any) => (
        <Card title={`Control chart: ${c.activity} (minutes, n = ${c.n}, in time order)`} key={c.activity}>
          <ControlChart chart={c.chart} name={c.activity} />
          <p className="muted">
            {c.chart.reliable
              ? `${c.chart.out_of_control} points outside the limits ${num(c.chart.lower)} to ${num(c.chart.upper)}. Limits describe observed variation; they are not specification limits.`
              : "No control limits: neighbouring values follow each other too closely for them to be valid."}
          </p>
        </Card>
      ))}
      {found.test && (
        <Card title="Do operations differ?">
          <p>{found.test.test}</p>
          <p className="muted">
            H0: {found.test.null_hypothesis} H1: {found.test.alternative}
          </p>
          <p>
            H = {num(found.test.statistic)}, p = {num(found.test.p_value, 3)}, epsilon² ={" "}
            {num(found.test.epsilon_squared, 3)}, n = {found.test.n}, {found.test.groups} operations
          </p>
        </Card>
      )}
    </>
  );
}

export default function Analytics({ data }: { data: Analysis }) {
  return (
    <>
      <div className="page-title">
        <h1>Statistics and AI</h1>
        <p className="muted">{data.filename}</p>
      </div>
      {data.kind === "measurement" ? (
        <Measurements data={data} />
      ) : data.kind === "log" ? (
        <>
          <Model />
          <LogStatistics />
        </>
      ) : (
        <Card title="Not available">
          <p>Statistics and prediction need recorded values. This document describes the process but records none.</p>
        </Card>
      )}
    </>
  );
}
