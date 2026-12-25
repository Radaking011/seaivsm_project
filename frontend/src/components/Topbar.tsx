import { Bell, Download, GitCompare, Home, Moon, Search, Settings, Sun, Workflow } from "lucide-react";
import { useState } from "react";
import type { Analysis } from "../api";
import type { NavItem, Page } from "./Dock";

const TABS = [
  ["home", "Dashboard", Home],
  ["stream", "Value stream", Workflow],
  ["check", "Process check", GitCompare],
] as const;

export default function Topbar(props: {
  page: Page;
  pages: NavItem[];
  data: Analysis | null;
  theme: string;
  setTheme: (theme: string) => void;
  go: (page: Page) => void;
}) {
  const [query, setQuery] = useState("");
  const issues = props.data ? props.data.validation.warning_count + props.data.validation.rejected_count : 0;
  const open = (text: string, exact: boolean) => {
    const wanted = text.trim().toLowerCase();
    const found = props.pages.find((p) =>
      exact ? p.label.toLowerCase() === wanted : p.label.toLowerCase().includes(wanted)
    );
    if (wanted && found) {
      props.go(found.id);
      setQuery("");
    } else setQuery(text);
  };

  return (
    <header className="topbar">
      <nav className="top-tabs" aria-label="Sections">
        {TABS.map(([id, label, Icon]) => (
          <button key={id} aria-current={props.page === id ? "page" : undefined} onClick={() => props.go(id)}>
            <Icon /> {label}
          </button>
        ))}
      </nav>
      <form
        className="search"
        onSubmit={(e) => {
          e.preventDefault();
          open(query, false);
        }}
      >
        <Search />
        <input
          list="pages"
          value={query}
          onChange={(e) => open(e.target.value, true)}
          placeholder="Search for a screen"
          aria-label="Search for a screen"
        />
        <datalist id="pages">
          {props.pages.map((p) => (
            <option key={p.id} value={p.label} />
          ))}
        </datalist>
      </form>
      <div className="spacer" />
      <div className="toggle" role="group" aria-label="Theme">
        <button aria-pressed={props.theme === "light"} onClick={() => props.setTheme("light")}>
          <Sun /> Light
        </button>
        <button aria-pressed={props.theme === "dark"} onClick={() => props.setTheme("dark")}>
          <Moon /> Dark
        </button>
      </div>
      <button className="icon-btn" onClick={() => props.go("validation")} aria-label={`Data quality: ${issues} issues`}>
        <Bell />
        {issues > 0 && <span>{issues}</span>}
      </button>
      {props.pages.some((p) => p.id === "accounts") && (
        <button className="icon-btn" onClick={() => props.go("accounts")} aria-label="Accounts">
          <Settings />
        </button>
      )}
      {props.data?.ok && (
        <a className="btn soft" href="/api/export.xlsx">
          <Download /> Export data <span className="chip">XLSX</span>
        </a>
      )}
      <button className="btn dark" onClick={() => props.go("upload")}>
        New analysis
      </button>
    </header>
  );
}
