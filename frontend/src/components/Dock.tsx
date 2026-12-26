import { LogOut, type LucideIcon } from "lucide-react";
import { Fragment, useRef, type MouseEvent } from "react";

export type Page =
  | "home" | "upload" | "validation" | "stream" | "future" | "kpis" | "analytics"
  | "insights" | "discovery" | "research" | "diagrams" | "check" | "export" | "accounts";
export type NavItem = { id: Page; label: string; icon: LucideIcon };

const GROW = 24; // extra size directly under the pointer (resting size comes from CSS)
const REACH = 120; // distance over which neighbours also grow
const NEW_GROUP: Page[] = ["stream", "check"]; // a divider is drawn above these

/** Sidebar with macOS Dock style magnification: tiles grow by pointer proximity. */
export default function Dock(props: {
  items: NavItem[];
  active: Page;
  onSelect: (page: Page) => void;
  onLogout: () => void;
}) {
  const list = useRef<HTMLDivElement>(null);

  const resize = (pointer: number | null, horizontal: boolean) => {
    const tiles = list.current?.querySelectorAll<HTMLElement>(".dock-tile") ?? [];
    const still = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    tiles.forEach((tile) => {
      if (pointer !== null && !still) {
        const base = parseFloat(getComputedStyle(tile).getPropertyValue("--base")) || 40;
        const box = tile.getBoundingClientRect();
        const centre = horizontal ? box.left + box.width / 2 : box.top + box.height / 2;
        const distance = Math.abs(pointer - centre);
        const lift = distance < REACH ? Math.cos((distance / REACH) * (Math.PI / 2)) ** 2 : 0;
        tile.style.setProperty("--size", `${base + GROW * lift}px`);
      } else tile.style.removeProperty("--size");
    });
  };

  const onMove = (event: MouseEvent) => {
    const horizontal = window.matchMedia("(max-width: 800px)").matches;
    resize(horizontal ? event.clientX : event.clientY, horizontal);
  };

  const tile = (label: string, Icon: LucideIcon, onClick: () => void, active = false) => (
    <button
      className={`dock-tile ${active ? "active" : ""}`}
      onClick={onClick}
      aria-label={label}
      aria-current={active ? "page" : undefined}
    >
      <Icon />
      <span className="dock-tip">{label}</span>
    </button>
  );
  const item = ({ id, label, icon }: NavItem) => (
    <Fragment key={id}>
      {NEW_GROUP.includes(id) && <i className="dock-divider" aria-hidden="true" />}
      {tile(label, icon, () => props.onSelect(id), props.active === id)}
    </Fragment>
  );

  return (
    <nav className="dock" aria-label="Main">
      <div className="dock-list" ref={list} onMouseMove={onMove} onMouseLeave={() => resize(null, false)}>
        {/* An original peacock-feather eye, for the morpankhi theme. */}
        <svg className="dock-logo" viewBox="0 0 48 48" aria-hidden="true">
          <path d="M24 2C37 8 44 17 44 27c0 11-9 19-20 19S4 38 4 27C4 17 11 8 24 2z" fill="#1fa79a" />
          <ellipse cx="24" cy="28" rx="13" ry="14" fill="#a8ece3" />
          <ellipse cx="24" cy="30" rx="9" ry="10" fill="#0a4f66" />
          <path d="M24 25c5 3 6 6 6 8a6 6 0 01-12 0c0-2 1-5 6-8z" fill="#06202b" />
        </svg>
        {props.items.filter((i) => i.id !== "accounts").map(item)}
        <span className="dock-space" />
        {props.items.filter((i) => i.id === "accounts").map(item)}
        {tile("Sign out", LogOut, props.onLogout)}
      </div>
    </nav>
  );
}
