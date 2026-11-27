import { useEffect, useState } from "react";
import { ApiError, api } from "../api";
import { Badge } from "../components/PanelView";

type Row = Record<string, unknown>;

function cell(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (Array.isArray(value)) return value.map(cell).join(", ");
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function Table({ title, rows }: { title: string; rows: Row[] }) {
  const columns = Array.from(new Set(rows.flatMap((r) => Object.keys(r))));
  return (
    <section className="panel">
      <header className="panel-head">
        <h3>{title.replace(/_/g, " ")}</h3>
        <Badge label="measured" />
      </header>
      {rows.length === 0 ? (
        <p className="muted">Nothing to report.</p>
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                {columns.map((c) => (
                  <th key={c}>{c.replace(/_/g, " ")}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, i) => (
                <tr key={i}>
                  {columns.map((c) => (
                    <td key={c}>{cell(row[c])}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

export function KbGaps({ onUnauthorized }: { onUnauthorized: () => void }) {
  const [report, setReport] = useState<Record<string, unknown> | null>(null);
  const [days, setDays] = useState(30);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api
      .kbGaps(days)
      .then(setReport)
      .catch((err: unknown) => {
        if (err instanceof ApiError && (err.status === 401 || err.status === 403)) onUnauthorized();
        else setError("Could not load the KB gap report.");
      });
  }, [days, onUnauthorized]);

  const counts = (report?.counts ?? {}) as Record<string, number>;
  const lists = Object.entries(report ?? {}).filter(([, v]) => Array.isArray(v)) as [
    string,
    Row[],
  ][];

  return (
    <div>
      <div className="page-head">
        <h2>Knowledge-base gaps</h2>
        <label>
          Window{" "}
          <select value={days} onChange={(e) => setDays(Number(e.target.value))}>
            {[7, 30, 90].map((d) => (
              <option key={d} value={d}>
                {d} days
              </option>
            ))}
          </select>
        </label>
      </div>
      <p className="intro">
        Questions the knowledge base could not answer, topics with no article, and stale or thin
        documents. Recommendations are for a human writer; nothing is published automatically.
      </p>
      {error && <p className="error">{error}</p>}
      <section className="panel">
        <header className="panel-head">
          <h3>Summary</h3>
          <Badge label="measured" />
        </header>
        <div className="kpis">
          {Object.entries(counts).map(([k, v]) => (
            <div className="kpi" key={k}>
              <div className="kpi-label">{k.replace(/_/g, " ")}</div>
              <div className="kpi-value">{v}</div>
            </div>
          ))}
        </div>
      </section>
      {lists.map(([name, rows]) => (
        <Table key={name} title={name} rows={rows} />
      ))}
    </div>
  );
}
