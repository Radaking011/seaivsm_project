import { Triangle } from "lucide-react";
import { Fragment, useEffect, useState } from "react";
import { api, minutes, percent, type Analysis, type Vsm } from "../api";
import CapacityCard from "../components/CapacityCard";
import { autoColumns, Card, Table } from "../components/ui";

export type Simulation = { result: any; takt_minutes: number | null; comparison: Record<string, any>[] };

// Assumed percentage reductions: cycle and setup at bottleneck candidates, waiting everywhere.
const LEVELS: Record<string, number> = { "Conservative (10%)": 10, "Moderate (20%)": 20, "Aggressive (35%)": 35 };

const PRESETS = [
  "Scenario A: Kaizen Pacer Cycle-Time Reduction",
  "Scenario B: SMED & Logistics Buffer Compression",
  ...Object.keys(LEVELS),
  "Custom Scenario",
];

function Slider({ label, value, onChange }: { label: string; value: number; onChange: (v: number) => void }) {
  return (
    <label className="slider">
      <span>
        {label} <b>{value}%</b>
      </span>
      <input type="range" min={0} max={100} step={5} value={value} onChange={(e) => onChange(Number(e.target.value))} />
    </label>
  );
}

export default function Future(props: {
  data: Analysis;
  vsm: Vsm | null;
  simulation: Simulation | null;
  onSimulated: (s: Simulation) => void;
}) {
  const { vsm, simulation } = props;
  const [preset, setPreset] = useState(PRESETS[0]);
  const [name, setName] = useState(PRESETS[0]);
  const [process, setProcess] = useState<{ cycle: number; setup: number }[]>([]);
  const [gaps, setGaps] = useState<number[]>([]);
  const [available, setAvailable] = useState(480);
  const [demand, setDemand] = useState(12);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!vsm) return;
    const a = preset === PRESETS[0];
    const b = preset === PRESETS[1];
    const level = LEVELS[preset] ?? 0;
    setName(preset);
    setProcess(
      vsm.nodes.map((n) => ({
        cycle: a && n.is_bottleneck_candidate ? 20 : n.is_bottleneck_candidate ? level : 0,
        setup:
          b && (n.setup_time_minutes != null || n.activity.toLowerCase().includes("setup"))
            ? 50
            : n.is_bottleneck_candidate
              ? level
              : 0,
      }))
    );
    setGaps(vsm.transitions.map(() => (b ? 40 : level)));
  }, [preset, vsm]);

  if (!vsm) return <p className="muted">Building the current-state baseline…</p>;

  const run = async () => {
    setBusy(true);
    setError("");
    try {
      props.onSimulated(
        await api<Simulation>("/simulate", {
          name: name.trim() || preset,
          process: vsm.nodes.map((n, i) => ({ activity: n.activity, ...process[i] })),
          gaps: vsm.transitions.map((t: any, i) => ({ from_activity: t.from_activity, to_activity: t.to_activity, wait: gaps[i] })),
          available_minutes: available,
          demand_units: demand,
        })
      );
    } catch (problem) {
      setError((problem as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const t = vsm.timeline;
  const s = simulation?.result.timeline;
  const stats: [string, string, string?][] = s
    ? [
        ["Simulated lead time", minutes(s.simulated_lead_time_minutes), `${minutes(s.lead_time_reduction_minutes)} saved`],
        ["Active processing", minutes(s.simulated_active_processing_minutes), `${minutes(s.active_processing_reduction_minutes)} saved`],
        ["Waiting", minutes(s.simulated_waiting_time_minutes), `${minutes(s.waiting_time_reduction_minutes)} saved`],
        ["Simulated efficiency", percent(s.simulated_pce_pct), `was ${percent(s.baseline_pce_pct)}`],
      ]
    : [
        ["Lead time (observed)", minutes(t.total_lead_time_minutes)],
        ["Active processing (observed)", minutes(t.total_active_processing_minutes)],
        ["Waiting (observed)", minutes(t.total_waiting_time_minutes)],
        ["Efficiency (observed)", percent(t.pce_pct)],
      ];

  return (
    <>
      <div className="page-title">
        <h1>Future-state simulation</h1>
        <p className="muted">Current state is observed. Future state is simulated and estimated.</p>
      </div>
      <div className="stats">
        {stats.map(([label, value, note]) => (
          <Card key={label} className="stat">
            <small>{label}</small>
            <b>{value}</b>
            {note && <small>{note}</small>}
          </Card>
        ))}
      </div>
      <Card title="Scenario">
        <div className="fields">
          <label>
            Preset
            <select value={preset} onChange={(e) => setPreset(e.target.value)}>
              {PRESETS.map((p) => (
                <option key={p}>{p}</option>
              ))}
            </select>
          </label>
          <label>
            Display name
            <input value={name} maxLength={120} onChange={(e) => setName(e.target.value)} />
          </label>
          <label>
            Available minutes per shift
            <input type="number" min={0} value={available} onChange={(e) => setAvailable(Math.max(0, Number(e.target.value)))} />
          </label>
          <label>
            Customer demand (units per shift)
            <input type="number" min={0} value={demand} onChange={(e) => setDemand(Math.max(0, Number(e.target.value)))} />
          </label>
        </div>
        <p className="muted">Takt time: {available > 0 && demand > 0 ? `${minutes(available / demand)} per unit` : "not set"}</p>
      </Card>
      <div className="grid">
        <Card title="Process and setup time reductions" className="span-6">
          {vsm.nodes.map((n, i) => (
            <div className="sim-row" key={n.step_index}>
              <b>
                {n.activity}
                <small>{minutes(n.mean_processing_time)} average</small>
              </b>
              {process[i] && (
                <>
                  <Slider label="Cycle" value={process[i].cycle} onChange={(v) => setProcess(process.map((p, j) => (j === i ? { ...p, cycle: v } : p)))} />
                  <Slider label="Setup" value={process[i].setup} onChange={(v) => setProcess(process.map((p, j) => (j === i ? { ...p, setup: v } : p)))} />
                </>
              )}
            </div>
          ))}
        </Card>
        <Card title="Waiting gap reductions" className="span-6">
          {vsm.transitions.map((tr: any, i) => (
            <div className="sim-row two" key={i}>
              <b>
                {tr.from_activity} → {tr.to_activity}
                <small>{minutes(tr.mean_waiting_time_minutes)} average gap</small>
              </b>
              <Slider label="Gap" value={gaps[i] ?? 0} onChange={(v) => setGaps(gaps.map((g, j) => (j === i ? v : g)))} />
            </div>
          ))}
        </Card>
      </div>
      {error && <p className="error">{error}</p>}
      <button className="btn primary" onClick={run} disabled={busy}>
        {busy ? "Simulating…" : "Run simulation"}
      </button>
      {simulation && (
        <>
          <Card title={`Proposed future-state map: ${simulation.result.scenario_name} (simulated)`}>
            <div className="flow">
              {simulation.result.nodes.map((n: any, i: number) => (
                <Fragment key={n.step_index}>
                  <article className={`process ${n.is_bottleneck_candidate ? "hot" : ""}`}>
                    <header>{n.activity}</header>
                    <dl>
                      <dt>Now</dt>
                      <dd>{minutes(n.baseline_processing_time)}</dd>
                      <dt>Future</dt>
                      <dd>{minutes(n.simulated_processing_time)}</dd>
                    </dl>
                    {n.is_bottleneck_candidate && <small>Bottleneck candidate</small>}
                  </article>
                  {i < simulation.result.transitions.length && (
                    <div className="wait" title="Simulated waiting before the next step">
                      <Triangle />
                      <span>{minutes(simulation.result.transitions[i].simulated_waiting_time_minutes)}</span>
                    </div>
                  )}
                </Fragment>
              ))}
            </div>
          </Card>
          <Card title={`Simulated flow: ${simulation.result.scenario_name}`}>
            <Table
              columns={[
                ["activity", "Activity"],
                ["baseline_processing_time", "Observed", minutes],
                ["simulated_processing_time", "Simulated", minutes],
                ["dominant_classification", "Class"],
                ["takt_time_comparison", "Takt check"],
              ]}
              rows={simulation.result.nodes}
            />
          </Card>
          <Card title="Remaining bottlenecks">
            <Table
              columns={[
                ["activity", "Activity"],
                ["category", "Category"],
                ["observed_value", "Simulated", minutes],
                ["recommended_investigation", "Recommendation"],
                ["interpretation_limitation", "Limitation"],
              ]}
              rows={simulation.result.remaining_bottlenecks}
            />
          </Card>
          <Card title="Scenario comparison">
            <Table columns={autoColumns(simulation.comparison)} rows={simulation.comparison} />
          </Card>
          <p className="muted">{simulation.result.assumptions_and_limitations.join(" · ")}</p>
        </>
      )}
      <CapacityCard />
    </>
  );
}
