import { ArrowDown, ArrowUp, Plus, Trash2 } from "lucide-react";
import { Card } from "./ui";

export type Step = {
  id: number;
  name: string;
  minutes: string;
  wait: string;
  kind: string;
  code: string;
  details: Record<string, any>;
  written: boolean; // the processing time is written in the document
  waitRead?: boolean; // the waiting time comes from the file
};
export type Flow = { source: string; steps: Step[]; picture?: boolean; basis?: "step_times"; notes?: string[] };

// A time written inside a flowchart box, such as "Cutting 5 min" or "Curing (2 hr)".
const WRITTEN = /\(?\s*(\d+(?:\.\d+)?)\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?|s|m|h)\b\s*\)?/i;

/** A step as read from a file. Anything the file does not say stays empty. */
export function toStep(
  read: string,
  id: number,
  minutes: number | null = null,
  code = "",
  details: Record<string, any> = {}
): Step {
  const unread = /^IMG_N_\d+$/.test(read); // a box whose text could not be read
  const text = unread ? `Unreadable step ${id + 1}` : read;
  const found = text.match(WRITTEN);
  const name = found ? text.replace(found[0], " ").trim() || text : text;
  let time = minutes;
  if (!time && found) {
    const unit = found[2][0].toLowerCase();
    time = Math.round(Number(found[1]) * (unit === "h" ? 60 : unit === "s" ? 1 / 60 : 1) * 100) / 100;
  }
  return { id, name, minutes: time ? String(time) : "", wait: "", kind: "", code, details, written: !!time };
}

// Empty is allowed and means unknown. A number that is given must make sense.
const ready = (steps: Step[]) =>
  steps.length > 0 &&
  steps.every(
    (s) => s.name.trim() && (s.minutes === "" || Number(s.minutes) > 0) && (s.wait === "" || Number(s.wait) >= 0)
  );

export function toDefinition({ source, steps, basis }: Flow) {
  return {
    source,
    basis: basis ?? "document",
    steps: steps.map((s) => ({
      name: s.name.trim(),
      code: s.code,
      cycle: s.minutes === "" ? null : Number(s.minutes),
      wait: s.wait === "" ? null : Number(s.wait),
      cycle_source: s.written ? (basis ? "file" : "document") : "user",
      wait_source: s.waitRead ? "file" : "user",
      kind: s.kind,
      details: s.details,
    })),
  };
}

/** Edit the steps read from a flowchart and analyse them again. */
export default function FlowSteps(props: { flow: Flow; busy: boolean; onChange: (flow: Flow) => void; onAnalyse: () => void }) {
  const { steps, source, basis, notes } = props.flow;
  const set = (next: Step[]) => props.onChange({ ...props.flow, steps: next });
  const change = (id: number, field: "name" | "minutes" | "wait" | "kind", value: string) =>
    set(
      steps.map((s) =>
        s.id === id
          ? {
              ...s,
              [field]: value,
              written: field === "minutes" ? false : s.written,
              waitRead: field === "wait" ? false : s.waitRead,
            }
          : s
      )
    );
  const move = (from: number, to: number) => {
    const copy = [...steps];
    copy.splice(to, 0, ...copy.splice(from, 1));
    set(copy);
  };
  const next = Math.max(-1, ...steps.map((s) => s.id)) + 1;

  return (
    <Card title={`Steps found in ${source}`}>
      <p className="muted">
        Correct the names and enter any times you have measured, then update. Leave a box empty if you do not know the
        value: it is shown as unavailable, never estimated.
      </p>
      {notes?.map((note) => (
        <p className="notice" key={note}>
          {note}
        </p>
      ))}
      {steps.length === 0 && <p className="error">No process steps were detected. Add them below.</p>}
      <div className="steps">
        {steps.length > 0 && (
          <div className="step-row head">
            <span>#</span>
            <span>Step</span>
            <span>Processing (min)</span>
            <span>Wait before (min)</span>
            <span>Type</span>
            <span />
          </div>
        )}
        {steps.map((s, i) => (
          <div className="step-row" key={s.id}>
            <b>{i + 1}</b>
            <input aria-label={`Step ${i + 1} name`} value={s.name} onChange={(e) => change(s.id, "name", e.target.value)} />
            <input
              aria-label={`Step ${i + 1} processing minutes`}
              placeholder="Unknown"
              title={s.written ? (basis ? "Average from the file" : "Written in the document") : undefined}
              type="number"
              min="0"
              step="any"
              value={s.minutes}
              onChange={(e) => change(s.id, "minutes", e.target.value)}
            />
            <input
              aria-label={`Step ${i + 1} waiting minutes`}
              type="number"
              min="0"
              step="any"
              placeholder={i === 0 && !basis ? "—" : "Unknown"}
              title={s.waitRead ? "Average from the file" : undefined}
              disabled={i === 0 && !basis}
              value={i === 0 && !basis ? "" : s.wait}
              onChange={(e) => change(s.id, "wait", e.target.value)}
            />
            <select aria-label={`Step ${i + 1} type`} value={s.kind} onChange={(e) => change(s.id, "kind", e.target.value)}>
              <option value="">Unknown</option>
              <option value="VA">VA · adds value</option>
              <option value="NNVA">NNVA · needed</option>
              <option value="NVA">NVA · waste</option>
            </select>
            <span className="step-actions">
              <button aria-label={`Move step ${i + 1} up`} disabled={i === 0} onClick={() => move(i, i - 1)}>
                <ArrowUp />
              </button>
              <button aria-label={`Move step ${i + 1} down`} disabled={i === steps.length - 1} onClick={() => move(i, i + 1)}>
                <ArrowDown />
              </button>
              <button aria-label={`Remove step ${i + 1}`} onClick={() => set(steps.filter((x) => x.id !== s.id))}>
                <Trash2 />
              </button>
            </span>
          </div>
        ))}
      </div>
      <div className="row left">
        <button
          className="btn"
          onClick={() =>
            set([...steps, toStep("", next)])
          }
        >
          <Plus /> Add step
        </button>
        <button className="btn primary" disabled={!ready(steps) || props.busy} onClick={props.onAnalyse}>
          Update results
        </button>
      </div>
    </Card>
  );
}
