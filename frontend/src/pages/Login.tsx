import { Lock } from "lucide-react";
import { useState, type FormEvent } from "react";
import { api, type User } from "../api";

export default function Login({ onSignedIn }: { onSignedIn: (user: User) => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      onSignedIn(await api<User>("/auth/login", { username, password }));
    } catch (problem) {
      setError((problem as Error).message);
      setPassword("");
    } finally {
      setBusy(false);
    }
  };

  return (
    <main className="login">
      <div className="login-hero">
        <span className="brand">SE-AI-VSM</span>
        <h1>See where your production time really goes.</h1>
        <p>Value stream maps, Lean classification and bottleneck evidence, processed on your own computer.</p>
      </div>
      <form className="card login-form" onSubmit={submit}>
        <span className="icon-chip">
          <Lock />
        </span>
        <h2>Sign in</h2>
        <label>
          Username
          <input value={username} onChange={(e) => setUsername(e.target.value)} autoComplete="username" required />
        </label>
        <label>
          Password
          <input type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="current-password" required />
        </label>
        {error && (
          <p className="error" role="alert">
            {error}
          </p>
        )}
        <button className="btn primary" disabled={busy}>
          {busy ? "Signing in…" : "Sign in"}
        </button>
        <p className="muted">No account yet? Run .\run.cmd setup in the project folder.</p>
      </form>
    </main>
  );
}
