import { useCallback, useEffect, useState, type FormEvent } from "react";
import { NavLink, Navigate, Route, Routes } from "react-router";
import { api, getAdminKey, setAdminKey } from "./api";
import { KbGaps } from "./pages/KbGaps";
import { MetricsPage } from "./pages/MetricsPage";
import { Methodology } from "./pages/Methodology";
import { Portal } from "./pages/Portal";

const PAGES: { path: string; page: string; label: string; intro: string }[] = [
  {
    path: "overview",
    page: "overview",
    label: "Overview",
    intro:
      "Headline impact: automation rate, wrong-auto-reply rate, true deflection, field agreement, " +
      "reopen rate, SLA attainment, turnaround and cost per ticket. Every number carries its sample " +
      "size, a 95% interval where it is a rate, and a data label.",
  },
  {
    path: "quality",
    page: "quality",
    label: "Quality",
    intro:
      "Eval gates from the latest report, confusion matrices, retrieval and answer quality, field " +
      "agreement and reviewer feedback.",
  },
  {
    path: "support",
    page: "support",
    label: "Support analytics",
    intro:
      "Changelog-based support metrics (reopen, SLA attainment, turnaround, first response, " +
      "handoffs), split by AI mode versus human-only handling.",
  },
  {
    path: "intel",
    page: "intel",
    label: "Product intelligence",
    intro:
      "Clusters of resolved tickets by root cause (product defect, process gap, KB gap), scored by " +
      "volume, handle time and tier, with the Jira issue each one maps to.",
  },
  {
    path: "deflection",
    page: "deflection",
    label: "Deflection & discovery",
    intro:
      "The help-widget funnel (sessions, resolved and confirmed, escalated, abandoned) and true " +
      "deflection, plus the ticket-discovery opportunity report.",
  },
  {
    path: "cost",
    page: "cost",
    label: "Cost, latency & TCO",
    intro:
      "Model comparison on the self-hosted gateway models: accuracy, latency p50/p95, throughput " +
      "and cost per 1,000 tickets. GPU cost is an assumption.",
  },
];

function Login({ onLogin }: { onLogin: () => void }) {
  const [key, setKey] = useState("");
  const [error, setError] = useState<string | null>(null);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setAdminKey(key.trim());
    try {
      if (await api.checkKey()) onLogin();
      else {
        setAdminKey(null);
        setError("That key was not accepted.");
      }
    } catch {
      setAdminKey(null);
      setError("The API is not reachable.");
    }
  };
  return (
    <form className="login" onSubmit={(e) => void submit(e)}>
      <h2>CredDesk admin</h2>
      <p className="muted">Enter the admin API key. It is kept for this browser tab only.</p>
      <input
        type="password"
        autoComplete="off"
        aria-label="Admin API key"
        value={key}
        onChange={(e) => setKey(e.target.value)}
      />
      <button className="primary" type="submit" disabled={!key.trim()}>
        Sign in
      </button>
      {error && <p className="error">{error}</p>}
    </form>
  );
}

type Theme = "light" | "dark";

function useTheme(): [Theme, () => void] {
  const initial = ((): Theme => {
    try {
      const saved = localStorage.getItem("creddesk.theme");
      if (saved === "light" || saved === "dark") return saved;
    } catch {
      /* ignore */
    }
    return window.matchMedia?.("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  })();
  const [theme, setTheme] = useState<Theme>(initial);
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try {
      localStorage.setItem("creddesk.theme", theme);
    } catch {
      /* ignore */
    }
  }, [theme]);
  return [theme, () => setTheme(theme === "dark" ? "light" : "dark")];
}

function Admin() {
  const [authed, setAuthed] = useState(() => Boolean(getAdminKey()));
  const [theme, toggleTheme] = useTheme();
  const logout = useCallback(() => {
    setAdminKey(null);
    setAuthed(false);
  }, []);

  return (
    <div className="layout">
      <nav className="sidebar">
        <h1>CredDesk</h1>
        {PAGES.map((p) => (
          <NavLink key={p.path} to={`/${p.path}`}>
            {p.label}
          </NavLink>
        ))}
        <NavLink to="/methodology">Methodology & assumptions</NavLink>
        <NavLink to="/kb-gaps">KB gaps</NavLink>
        <hr />
        <NavLink to="/portal">Provider portal (widget demo)</NavLink>
        <div className="sidebar-foot">
          <button onClick={toggleTheme}>{theme === "dark" ? "Light theme" : "Dark theme"}</button>
          {authed && <button onClick={logout}>Sign out</button>}
          <p className="fineprint">
            Independent portfolio project. Synthetic data; simulated and assumed numbers are labeled.
          </p>
        </div>
      </nav>
      <main className="content">
        {!authed ? (
          <Login onLogin={() => setAuthed(true)} />
        ) : (
          <Routes>
            <Route path="/" element={<Navigate to="/overview" replace />} />
            {PAGES.map((p) => (
              <Route
                key={p.path}
                path={`/${p.path}`}
                element={<MetricsPage page={p.page} intro={p.intro} onUnauthorized={logout} />}
              />
            ))}
            <Route path="/methodology" element={<Methodology onUnauthorized={logout} />} />
            <Route path="/kb-gaps" element={<KbGaps onUnauthorized={logout} />} />
            <Route path="*" element={<Navigate to="/overview" replace />} />
          </Routes>
        )}
      </main>
    </div>
  );
}

export function App() {
  return (
    <Routes>
      <Route path="/portal" element={<Portal />} />
      <Route path="/*" element={<Admin />} />
    </Routes>
  );
}
