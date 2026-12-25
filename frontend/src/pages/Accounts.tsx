import { useEffect, useState, type FormEvent } from "react";
import { api } from "../api";
import { autoColumns, Card, Table } from "../components/ui";

export default function Accounts() {
  const [data, setData] = useState<{ users: any[]; events: any[] } | null>(null);
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null);
  const [create, setCreate] = useState({ username: "", password: "", confirm: "", admin: false });
  const [target, setTarget] = useState("");
  const [reset, setReset] = useState({ password: "", confirm: "" });

  const load = () => api<typeof data>("/accounts").then(setData);
  useEffect(() => {
    load().catch((p) => setMessage({ ok: false, text: p.message }));
  }, []);

  const selected = target || data?.users[0]?.username || "";

  const change = async (body: object, done: string) => {
    setMessage(null);
    try {
      await api("/accounts", body);
      setMessage({ ok: true, text: done });
      await load();
    } catch (problem) {
      setMessage({ ok: false, text: (problem as Error).message });
    }
  };

  const submitCreate = async (e: FormEvent) => {
    e.preventDefault();
    await change({ action: "create", ...create }, `Created ${create.username}.`);
    setCreate({ ...create, password: "", confirm: "" });
  };

  const submitReset = async (e: FormEvent) => {
    e.preventDefault();
    await change({ action: "reset", username: selected, ...reset }, `Password reset for ${selected}.`);
    setReset({ password: "", confirm: "" });
  };

  const password = (label: string, value: string, set: (v: string) => void) => (
    <label>
      {label}
      <input type="password" autoComplete="new-password" required value={value} onChange={(e) => set(e.target.value)} />
    </label>
  );

  return (
    <>
      <div className="page-title">
        <h1>Account management</h1>
        <p className="muted">Passwords are never stored or shown.</p>
      </div>
      {message && (
        <p className={message.ok ? "success" : "error"} role="status">
          {message.text}
        </p>
      )}
      <Card title="Accounts">
        <Table columns={autoColumns(data?.users ?? [])} rows={data?.users ?? []} />
      </Card>
      <div className="grid">
        <Card title="Create account" className="span-6">
          <form className="form" onSubmit={submitCreate}>
            <label>
              Username
              <input required value={create.username} onChange={(e) => setCreate({ ...create, username: e.target.value })} />
            </label>
            {password("Password (12+ characters)", create.password, (v) => setCreate({ ...create, password: v }))}
            {password("Confirm password", create.confirm, (v) => setCreate({ ...create, confirm: v }))}
            <label className="check">
              <input type="checkbox" checked={create.admin} onChange={(e) => setCreate({ ...create, admin: e.target.checked })} />
              Administrator
            </label>
            <button className="btn primary">Create account</button>
          </form>
        </Card>
        <Card title="Manage account" className="span-6">
          <div className="form">
            <label>
              Account
              <select value={selected} onChange={(e) => setTarget(e.target.value)}>
                {data?.users.map((u) => (
                  <option key={u.username}>{u.username}</option>
                ))}
              </select>
            </label>
            <div className="row">
              <button className="btn" onClick={() => change({ action: "role", username: selected, admin: true }, "Role updated.")}>
                Make administrator
              </button>
              <button className="btn" onClick={() => change({ action: "role", username: selected, admin: false }, "Role updated.")}>
                Make standard user
              </button>
              <button className="btn" onClick={() => change({ action: "enable", username: selected }, "Account enabled.")}>
                Enable
              </button>
              <button className="btn" onClick={() => change({ action: "disable", username: selected }, "Account disabled.")}>
                Disable
              </button>
            </div>
          </div>
          <form className="form divided" onSubmit={submitReset}>
            {password("New password", reset.password, (v) => setReset({ ...reset, password: v }))}
            {password("Confirm new password", reset.confirm, (v) => setReset({ ...reset, confirm: v }))}
            <button className="btn">Reset password</button>
          </form>
        </Card>
      </div>
      <Card title="Recent sign-in events">
        <Table columns={autoColumns(data?.events ?? [])} rows={data?.events ?? []} />
      </Card>
    </>
  );
}
