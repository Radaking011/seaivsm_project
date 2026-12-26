import {
  Activity, BarChart3, FileDown, Lightbulb, Network, FlaskConical, GitCompare, Home as HomeIcon, ShieldCheck, Sparkles,
  Upload as UploadIcon, Users, Workflow,
} from "lucide-react";
import { useEffect, useState } from "react";
import { api, ApiError, type Analysis, type User, type Vsm } from "./api";
import Dock, { type NavItem, type Page } from "./components/Dock";
import type { Flow } from "./components/FlowSteps";
import Topbar from "./components/Topbar";
import Accounts from "./pages/Accounts";
import Analytics from "./pages/Analytics";
import Conformance from "./pages/Conformance";
import Diagrams from "./pages/Diagrams";
import Exports from "./pages/Exports";
import Future, { type Simulation } from "./pages/Future";
import Home from "./pages/Home";
import Discovery from "./pages/Discovery";
import Insights from "./pages/Insights";
import Kpis from "./pages/Kpis";
import ProcessPages from "./pages/ProcessPages";
import Login from "./pages/Login";
import Research from "./pages/Research";
import Upload from "./pages/Upload";
import Validation from "./pages/Validation";
import ValueStream from "./pages/ValueStream";

const NAV: NavItem[] = [
  { id: "home", label: "Dashboard", icon: HomeIcon },
  { id: "upload", label: "Data upload", icon: UploadIcon },
  { id: "validation", label: "Data quality", icon: ShieldCheck },
  { id: "stream", label: "Value stream", icon: Workflow },
  { id: "future", label: "Future state", icon: Sparkles },
  { id: "kpis", label: "KPIs", icon: BarChart3 },
  { id: "analytics", label: "Statistics and AI", icon: Activity },
  { id: "insights", label: "Insights", icon: Lightbulb },
  { id: "research", label: "Research", icon: FlaskConical },
  { id: "discovery", label: "Process discovery", icon: Network },
  { id: "check", label: "Process check", icon: GitCompare },
  { id: "export", label: "Export", icon: FileDown },
];
const ADMIN_NAV: NavItem = { id: "accounts", label: "Accounts", icon: Users };

export default function App() {
  const [user, setUser] = useState<User | null | undefined>(undefined);
  const [page, setPage] = useState<Page>("home");
  const [data, setData] = useState<Analysis | null>(null);
  const [vsm, setVsm] = useState<Vsm | null>(null);
  const [busy, setBusy] = useState(false);
  const [flow, setFlow] = useState<Flow | null>(null);
  const [simulation, setSimulation] = useState<Simulation | null>(null);
  const [error, setError] = useState("");
  const [theme, setTheme] = useState(() => localStorage.getItem("theme") ?? "light");

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem("theme", theme);
  }, [theme]);

  useEffect(() => {
    api<User>("/auth/me")
      .then(setUser)
      .catch(() => setUser(null));
  }, []);

  useEffect(() => {
    if (user) api<Analysis | null>("/analysis").then(setData).catch(fail);
  }, [user]);

  useEffect(() => {
    setVsm(null);
    setSimulation(null);
    if (data?.ok && data.kind === "log") api<Vsm>("/vsm").then(setVsm).catch(fail);
  }, [data]);

  function fail(problem: Error) {
    if (problem instanceof ApiError && problem.status === 401) signedOut();
    else setError(problem.message);
  }

  function signedOut() {
    setUser(null);
    setData(null);
    setFlow(null);
    setPage("home");
  }

  const logout = () => api("/auth/logout", null, true).finally(signedOut);

  const analysed = (result: Analysis) => {
    setData(result);
    setPage(result.kind === "measurement" ? "analytics" : result.ok ? "stream" : "validation");
    window.scrollTo({ top: 0 });
  };

  const loadSample = () => {
    setBusy(true);
    setError("");
    api<Analysis>("/sample", null, true)
      .then((result) => {
        setFlow(null);
        analysed(result);
      })
      .catch(fail)
      .finally(() => setBusy(false));
  };

  const go = (next: Page) => {
    setError("");
    setPage(next);
    window.scrollTo({ top: 0 });
  };

  if (user === undefined) return <p className="loading">Loading…</p>;
  if (user === null) return <Login onSignedIn={setUser} />;

  const needsData = ["validation", "stream", "future", "kpis", "check", "export", "analytics", "insights", "discovery"].includes(page);
  const needsValid = needsData && page !== "validation";
  // A document has no event log, so these screens show its operations instead.
  const document_ = data?.kind === "process" && ["home", "validation", "stream", "future", "kpis", "check", "export", "insights", "discovery"].includes(page);
  const log = data?.kind === "log" ? data : null;
  // Readings have statistics and an export, but no process behind them.
  const readings = data?.kind === "measurement";
  const isAdmin = user.role === "Administrator";
  const pages = isAdmin ? [...NAV, ADMIN_NAV] : NAV;

  return (
    <div className="shell">
      <Dock items={pages} active={page} onSelect={go} onLogout={logout} />
      <div className="main">
        <Topbar page={page} pages={pages} data={data} theme={theme} setTheme={setTheme} go={go} />
        <main className="content">
          {error && (
            <p className="error" role="alert">
              {error}
            </p>
          )}
          {data && data.warnings.length > 0 && !["upload", "research", "accounts", "diagrams"].includes(page) && (
            <div className="notice" role="status">
              <b>Data quality.</b>
              <ul>
                {data.warnings.map((w) => (
                  <li key={w}>{w}</li>
                ))}
              </ul>
            </div>
          )}
          {page === "home" && !document_ && !readings && (
            <Home username={user.username} data={data} vsm={vsm} busy={busy} go={go} loadSample={loadSample} />
          )}
          {page === "upload" && <Upload
              onAnalysed={analysed}
              openDiagrams={() => go("diagrams")}
              flow={flow}
              setFlow={setFlow}
              loadSample={loadSample}
              busy={busy}
            />}
          {needsData && !data && (
            <div className="card empty">
              <h2>No dataset yet</h2>
              <button className="btn primary" onClick={() => go("upload")}>
                Upload data
              </button>
            </div>
          )}
          {readings && data && ["home", "validation", "stream", "future", "kpis", "check", "insights", "discovery"].includes(page) && (
            <div className="card empty">
              <h2>This file holds readings, not a production log</h2>
              <p className="muted">A value stream needs an order and an operation for each row.</p>
              <button className="btn primary" onClick={() => go("analytics")}>
                Open the statistics
              </button>
            </div>
          )}
          {page === "analytics" && data?.ok && <Analytics key={data.filename} data={data} />}
          {page === "export" && readings && <Exports />}
          {document_ && data && <ProcessPages page={page} data={data} onChanged={setData} go={go} />}
          {page === "validation" && log && <Validation data={log} />}
          {needsValid && log && !log.ok && (
            <p className="error">This dataset has no valid records. Check Data quality.</p>
          )}
          {page === "stream" && log?.ok && <ValueStream key={log.filename} data={log} />}
          {page === "kpis" && log?.ok && <Kpis data={log} />}
          {page === "future" && log?.ok && (
            <Future data={log} vsm={vsm} simulation={simulation} onSimulated={setSimulation} />
          )}
          {page === "export" && log?.ok && <Exports />}
          {page === "insights" && log?.ok && <Insights key={log.filename} />}
          {page === "discovery" && log?.ok && <Discovery key={log.filename} />}
          {page === "research" && <Research />}
          {page === "diagrams" && <Diagrams />}
          {page === "check" && log?.ok && <Conformance openUpload={() => go("upload")} />}
          {page === "accounts" && isAdmin && <Accounts />}
        </main>
      </div>
    </div>
  );
}
