import { useEffect, useState } from "react";
import { api, minutes } from "../api";
import { Card, Table } from "./ui";

const PLANS = [
  { name: "Conservative", cycle_pct: 10, extra_resources: 0 },
  { name: "Moderate", cycle_pct: 20, extra_resources: 0 },
  { name: "Aggressive", cycle_pct: 30, extra_resources: 1 },
];
const num = (v: number | null) => (v === null ? "—" : Number(v.toPrecision(3)).toLocaleString());

/** Queueing simulation: what demand, machine counts and faster bottlenecks would do to lead time. */
export default function CapacityCard() {
  const [steps, setSteps] = useState<{ activity: string; resources: number }[]>([]);
  const [available, setAvailable] = useState(480);
  const [demand, setDemand] = useState(12);
  const [bottlenecks, setBottlenecks] = useState(1);
  const [plans, setPlans] = useState(PLANS);
  const [result, setResult] = useState<any>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api<any>("/capacity")
      .then((found) => {
        setSteps(found.steps);
        setResult(found.last);
      })
      .catch((p) => setError(p.message));
  }, []);

  const run = () => {
    setBusy(true);
    setError("");
    api<any>("/capacity", {
      available_minutes: available,
      demand_units: demand,
      bottlenecks,
      plans,
      resources: Object.fromEntries(steps.map((s) => [s.activity, s.resources])),
    })
      .then(setResult)
      .catch((p) => setError(p.message))
      .finally(() => setBusy(false));
  };
  const positive = (value: string) => Math.max(1, Number(value) || 1);

  return (
    <Card title="Capacity and demand simulation">
      <p className="muted">
        Orders queue for limited machines (SimPy). The current case and each plan are simulated the same way, so compare
        them with each other.
      </p>
      <div className="fields">
        <label>
          Working minutes per shift
          <input type="number" min={1} value={available} onChange={(e) => setAvailable(positive(e.target.value))} />
        </label>
        <label>
          Orders needed per shift
          <input type="number" min={1} value={demand} onChange={(e) => setDemand(positive(e.target.value))} />
        </label>
        <label>
          Bottleneck operations to speed up
          <input type="number" min={1} max={10} value={bottlenecks} onChange={(e) => setBottlenecks(positive(e.target.value))} />
        </label>
      </div>
      <h3>Machines or people per operation</h3>
      <div className="fields">
        {steps.map((s, i) => (
          <label key={s.activity}>
            {s.activity}
            <input
              type="number"
              min={1}
              value={s.resources}
              onChange={(e) => setSteps(steps.map((x, j) => (j === i ? { ...x, resources: positive(e.target.value) } : x)))}
            />
          </label>
        ))}
      </div>
      <h3>Plans</h3>
      <div className="fields">
        {plans.map((p, i) => (
          <label key={p.name}>
            {p.name}: cycle time reduction %
            <input
              type="number"
              min={0}
              max={90}
              value={p.cycle_pct}
              onChange={(e) =>
                setPlans(plans.map((x, j) => (j === i ? { ...x, cycle_pct: Math.min(90, Math.max(0, Number(e.target.value))) } : x)))
              }
            />
            <small className="muted">
              {p.extra_resources ? `plus ${p.extra_resources} machine at the worst step` : "same machines"}
            </small>
          </label>
        ))}
      </div>
      {error && <p className="error">{error}</p>}
      <button className="btn primary" onClick={run} disabled={busy || !steps.length}>
        {busy ? "Simulating…" : "Simulate capacity"}
      </button>
      {result && (
        <>
          {result.scenarios[0].overloaded.length > 0 && (
            <p className="notice">
              Demand is more than these steps can do: <b>{result.scenarios[0].overloaded.slice(0, 5).join(", ")}</b>
              {result.scenarios[0].overloaded.length > 5 && ` and ${result.scenarios[0].overloaded.length - 5} more`}. The queue keeps
              growing, so lead times depend on how long the simulation runs.
            </p>
          )}
          <Table
            columns={[
              ["name", "Scenario"],
              ["lead_minutes", "Lead time", minutes],
              ["lead_low", "95% low", minutes],
              ["lead_high", "95% high", minutes],
              ["constraint", "Most loaded step"],
            ]}
            rows={result.scenarios}
          />
          <h3>Current case by operation</h3>
          <Table
            columns={[
              ["activity", "Operation"],
              ["resources", "Machines"],
              ["visits_per_order", "Visits per order", num],
              ["cycle_minutes", "Cycle", minutes],
              ["capacity_per_shift", "Units per shift", num],
              ["load_pct", "Load %", num],
              ["utilisation_pct", "Busy %", num],
              ["queue_wait_minutes", "Queue wait", minutes],
            ]}
            rows={result.scenarios[0].steps}
          />
          <p className="muted">{result.assumptions.join(" · ")}</p>
        </>
      )}
    </Card>
  );
}
