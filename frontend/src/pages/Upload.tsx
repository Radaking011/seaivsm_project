import { UploadCloud } from "lucide-react";
import { useState } from "react";
import { api, DOCUMENT_TYPES, PICTURE_TYPES, TABLE_TYPES, type Analysis, type FoundStep, type Preview } from "../api";
import FlowSteps, { toDefinition, toStep, type Flow } from "../components/FlowSteps";
import { Card, Table } from "../components/ui";

const FIELDS: [string, string][] = [
  ["case_id", "Order ID *"],
  ["activity", "Activity / operation *"],
  ["start_time", "Start time"],
  ["end_time", "End time"],
  ["duration_minutes", "Duration / cycle time (minutes)"],
  ["wait_minutes", "Waiting / queue time (minutes)"],
  ["product_family", "Product family"],
  ["machine_id", "Machine / workstation"],
  ["operator_id", "Operator ID"],
];

type Found = { steps: FoundStep[]; tables: { name: string; rows: number; columns: string[]; csv: string }[]; pictures: string[] };

const isTable = (name: string) => TABLE_TYPES.split(",").some((type) => name.toLowerCase().endsWith(type));

export default function Upload(props: {
  onAnalysed: (data: Analysis) => void;
  openDiagrams: () => void;
  flow: Flow | null;
  setFlow: (flow: Flow | null) => void;
  loadSample: () => void;
  busy: boolean;
}) {
  const [file, setFile] = useState<File | null>(null);
  const [source, setSource] = useState<File | null>(null);
  const [found, setFound] = useState<Found | null>(null);
  const { flow, setFlow } = props;
  const [preview, setPreview] = useState<Preview | null>(null);
  const [mapping, setMapping] = useState<Record<string, string>>({});
  const [error, setError] = useState("");
  const [working, setWorking] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [text, setText] = useState("");

  const run = async (task: () => Promise<void>) => {
    setWorking(true);
    setError("");
    try {
      await task();
    } catch (problem) {
      setError((problem as Error).message);
    } finally {
      setWorking(false);
    }
  };

  // A routing or process-flow sheet: steps without timestamps, handled like a flowchart.
  const openSteps = async (name: string, steps: FoundStep[]) => {
    setFile(null);
    setPreview(null);
    const next = { source: name, steps: steps.map((s, i) => toStep(s.name, i, s.minutes, s.code, s.details)) };
    setFlow(next);
    await analyseFlow(next);
  };

  // A log table: show its columns so they can be mapped before analysing.
  const openTable = async (table: File) => {
    setFile(table);
    setPreview(null);
    const form = new FormData();
    form.append("file", table);
    const result = await api<Preview>("/preview", form);
    if (result.steps.length) return openSteps(table.name, result.steps);
    setFlow(null);
    setPreview(result);
    setMapping(result.mapping);
  };

  const analyseFlow = async (next: Flow) => props.onAnalysed(await api<Analysis>("/process", toDefinition(next)));

  // Cycle times without timestamps: average them per operation and treat that as the process.
  const analyseTimes = () =>
    run(async () => {
      const form = new FormData();
      form.append("file", file!);
      form.append("mapping", JSON.stringify(mapping));
      const found = await api<{ steps: { name: string; minutes: number; wait: number | null }[]; notes: string[] }>(
        "/step-times",
        form
      );
      const next: Flow = {
        source: file!.name,
        basis: "step_times",
        notes: found.notes,
        steps: found.steps.map((s, i) => ({
          ...toStep(s.name, i),
          name: s.name,
          minutes: String(s.minutes),
          wait: s.wait === null ? "" : String(s.wait),
          written: true,
          waitRead: s.wait !== null,
        })),
      };
      setFlow(next);
      await analyseFlow(next);
    });

  // A flowchart is analysed straight away, so every screen fills in as it does for a log.
  const readFlowchart = async (document: File, index: number) => {
    const form = new FormData();
    form.append("file", document);
    form.append("index", String(index));
    setFile(null);
    setPreview(null);
    setFlow(null);
    await api("/diagram/extract", form);
    const names = await api<string[]>("/diagram/steps");
    const next = { source: document.name, steps: names.map((n, i) => toStep(n, i)), picture: true };
    setFlow(next);
    if (next.steps.length) await analyseFlow(next);
  };

  // A process written out in words: steps and stated times are read by rules on this computer.
  const readText = () =>
    run(async () => {
      const found = await api<{ steps: { name: string; minutes: number | null; wait: number | null }[] }>(
        "/text-process",
        { text }
      );
      setFile(null);
      setFound(null);
      setPreview(null);
      const next: Flow = {
        source: "Typed process description",
        steps: found.steps.map((s, i) => ({
          ...toStep(s.name, i, s.minutes),
          name: s.name,
          wait: s.wait === null ? "" : String(s.wait),
        })),
      };
      setFlow(next);
      await analyseFlow(next);
    });

  const choose = (chosen?: File) => {
    if (!chosen) return;
    setSource(chosen);
    setFile(null);
    setFound(null);
    setPreview(null);
    run(async () => {
      if (isTable(chosen.name)) return openTable(chosen);
      const form = new FormData();
      form.append("file", chosen);
      const result = await api<Found>("/intake", form);
      if (result.steps.length) return openSteps(chosen.name, result.steps);
      if (!result.tables.length && result.pictures.length === 1) return readFlowchart(chosen, 0);
      if (!result.tables.length && !result.pictures.length)
        throw new Error("No table or picture was found in this file.");
      setFound(result);
    });
  };

  const analyseReadings = () =>
    run(async () => {
      const form = new FormData();
      form.append("file", file!);
      setFlow(null);
      props.onAnalysed(await api<Analysis>("/measure", form));
    });

  const analyse = () =>
    run(async () => {
      const form = new FormData();
      form.append("file", file!);
      form.append("mapping", JSON.stringify({ ...mapping, wait_minutes: undefined }));
      setFlow(null);
      props.onAnalysed(await api<Analysis>("/analyze", form));
    });

  // Without an order and an operation there is no process to map, only readings to summarise.
  const isTimes = Boolean(mapping.activity && mapping.duration_minutes && !mapping.start_time && !mapping.end_time);
  const isLog = !isTimes && Boolean(mapping.case_id && mapping.activity);

  return (
    <>
      <div className="page-title">
        <h1>Data upload</h1>
        <p className="muted">Files are analysed in memory on this computer.</p>
      </div>
      <label
        className={`card drop ${dragging ? "over" : ""}`}
        onDragOver={(e) => {
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragging(false);
          choose(e.dataTransfer.files[0]);
        }}
      >
        <UploadCloud />
        <b>{source ? source.name : "Drop a production log or flowchart here"}</b>
        <span className="muted">or click to browse (CSV up to 50 MB, other files up to 25 MB)</span>
        <span className="formats">
          <i>CSV · Excel</i>
          <i>PDF</i>
          <i>Word</i>
          <i>Images: PNG, JPG, BMP, TIFF, WEBP, HEIC and more</i>
        </span>
        <input
          type="file"
          accept={`${TABLE_TYPES},${DOCUMENT_TYPES},${PICTURE_TYPES}`}
          onChange={(e) => {
            choose(e.target.files?.[0]);
            e.target.value = "";
          }}
        />
      </label>
      <button className="link" onClick={props.loadSample} disabled={props.busy}>
        Or load the built-in CNC sample dataset
      </button>
      <details className="card">
        <summary>Or describe the process in words</summary>
        <textarea
          rows={6}
          value={text}
          aria-label="Process description"
          placeholder={"Cut the bar stock 5 min\nWait 30 min, then CNC turning takes 12 min\nInspect the part"}
          onChange={(e) => setText(e.target.value)}
        />
        <p className="muted">One step per line, or joined with "then". Only times you write are used.</p>
        <button className="btn primary" onClick={readText} disabled={working || text.trim().length < 3}>
          Read the steps
        </button>
      </details>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {working && <p className="muted">Working…</p>}
      {found && (
        <div className="grid">
          <Card title="Tables found (production log)" className="span-6">
            {found.tables.length === 0 && <p className="muted">No tables could be read from this file.</p>}
            <ul className="stack pick">
              {found.tables.map((t) => (
                <li key={t.name}>
                  <button
                    aria-pressed={file?.name === `${t.name}.csv`}
                    disabled={working}
                    onClick={() => run(() => openTable(new File([t.csv], `${t.name}.csv`, { type: "text/csv" })))}
                  >
                    <b>{t.name}</b>
                    <small>
                      {t.rows} rows · {t.columns.join(", ")}
                    </small>
                  </button>
                </li>
              ))}
            </ul>
          </Card>
          <Card title="Pages and pictures (flowchart)" className="span-6">
            {found.pictures.length === 0 && <p className="muted">No pictures in this file.</p>}
            <ul className="stack pick">
              {found.pictures.map((name, index) => (
                <li key={name}>
                  <button disabled={working} onClick={() => run(() => readFlowchart(source!, index))}>
                    <b>{name}</b>
                    <small>Read as a flowchart</small>
                  </button>
                </li>
              ))}
            </ul>
          </Card>
        </div>
      )}
      {flow && (
        <>
          <FlowSteps flow={flow} busy={working} onChange={setFlow} onAnalyse={() => run(() => analyseFlow(flow))} />
          {flow.picture && (
            <details className="card detection">
              <summary>What was detected on the picture</summary>
              <img className="diagram" src={`/api/diagram/overlay.png?v=${flow.source}`} alt={`Detected regions on ${flow.source}`} />
              <button className="link" onClick={props.openDiagrams}>
                Edit the diagram's connections
              </button>
            </details>
          )}
        </>
      )}
      {preview && (
        <>
          <Card title="Preview">
            <Table columns={preview.columns.map((c) => [c, c])} rows={preview.rows} />
          </Card>
          <Card title="Column mapping">
            {preview.notes.map((n) => (
              <p className="muted" key={n}>
                {n}
              </p>
            ))}
            {Object.keys(preview.suggestions).length > 0 && (
              <div className="notice" role="status">
                <b>Please check these suggestions</b> before analysing:
                <ul>
                  {Object.entries(preview.suggestions).map(([field, s]) => (
                    <li key={field}>
                      {FIELDS.find(([key]) => key === field)?.[1].replace(" *", "") ?? field}: <b>{s.column}</b> ({s.reason})
                    </li>
                  ))}
                </ul>
              </div>
            )}
            <div className="fields">
              {FIELDS.map(([key, label]) => (
                <label key={key}>
                  {label}
                  <select value={mapping[key] ?? ""} onChange={(e) => setMapping({ ...mapping, [key]: e.target.value })}>
                    <option value="">Not mapped</option>
                    {key === "case_id" && <option value="__single_order__">All rows are one order</option>}
                    {preview.columns.map((c) => (
                      <option key={c}>{c}</option>
                    ))}
                  </select>
                </label>
              ))}
            </div>
            {isTimes && (
              <p className="notice" role="status">
                <b>Times without start and end dates.</b> They are averaged per operation into a value stream. Order lead
                times cannot be measured, and you can rearrange the steps afterwards.
              </p>
            )}
            {!isLog && !isTimes && (
              <p className="notice" role="status">
                <b>This file will be analysed as readings</b> (statistics and charts). For a value stream map it must be a
                production log: choose{" "}
                {[!mapping.case_id && "Order ID", !mapping.activity && "Activity / operation"].filter(Boolean).join(" and ")}{" "}
                above, with start and end times or a start time and a duration.
              </p>
            )}
            <button className="btn primary" onClick={isTimes ? analyseTimes : isLog ? analyse : analyseReadings} disabled={working}>
              Analyze dataset
            </button>
            {(isLog || isTimes) && (
              <>
                {" "}
                <button className="btn" onClick={analyseReadings} disabled={working}>
                  Analyse as measurements
                </button>
              </>
            )}
          </Card>
        </>
      )}
    </>
  );
}
