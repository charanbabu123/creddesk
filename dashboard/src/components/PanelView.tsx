import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type { DataLabel, Kpi, Panel } from "../api";
import { SafeMarkdown } from "./SafeMarkdown";

const LABEL_TEXT: Record<DataLabel, string> = {
  measured: "measured",
  simulated: "simulated",
  synthetic: "synthetic data",
  assumption: "assumption",
  not_run: "not run",
};

export function Badge({ label }: { label: DataLabel | undefined }) {
  const value: DataLabel = label ?? "measured";
  return (
    <span className={`badge badge-${value}`} title={`Data: ${LABEL_TEXT[value]}`}>
      {LABEL_TEXT[value]}
    </span>
  );
}

function formatValue(value: number | null, unit?: string | null): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  if (unit === "%" || unit === "rate") {
    return `${(value * (unit === "rate" ? 100 : 1)).toFixed(1)}%`;
  }
  const text = Math.abs(value) >= 100 ? value.toFixed(0) : value.toFixed(value % 1 ? 3 : 0);
  return unit ? `${text} ${unit}` : text;
}

function formatCi(ci: [number, number], unit?: string | null): string {
  const scale = unit === "rate" ? 100 : 1;
  const suffix = unit === "rate" || unit === "%" ? "%" : "";
  return `95% CI ${(ci[0] * scale).toFixed(1)}–${(ci[1] * scale).toFixed(1)}${suffix}`;
}

function KpiCard({ kpi, panelLabel }: { kpi: Kpi; panelLabel: DataLabel }) {
  return (
    <div className="kpi">
      <div className="kpi-label">{kpi.label}</div>
      <div className="kpi-value">{formatValue(kpi.value, kpi.unit)}</div>
      <div className="kpi-meta">
        {kpi.n !== null && kpi.n !== undefined && <span>n = {kpi.n}</span>}
        {kpi.ci && <span>{formatCi(kpi.ci, kpi.unit)}</span>}
        <Badge label={kpi.data_label ?? panelLabel} />
      </div>
    </div>
  );
}

const COLORS = ["#2563eb", "#d97706", "#059669", "#7c3aed", "#dc2626", "#0891b2"];

function chartData(panel: Panel): Record<string, string | number | null>[] {
  const x = panel.x ?? [];
  return x.map((label, i) => {
    const row: Record<string, string | number | null> = { x: label };
    for (const s of panel.series ?? []) row[s.name] = s.values[i] ?? null;
    return row;
  });
}

function cell(value: string | number | boolean | null): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "number") return Number.isInteger(value) ? String(value) : value.toFixed(3);
  return String(value);
}

export function PanelView({ panel }: { panel: Panel }) {
  const data = panel.kind === "bar" || panel.kind === "line" ? chartData(panel) : [];
  return (
    <section className="panel" aria-labelledby={`panel-${panel.id}`}>
      <header className="panel-head">
        <h3 id={`panel-${panel.id}`}>{panel.title}</h3>
        <Badge label={panel.data_label} />
      </header>
      {panel.data_label === "not_run" && (
        <p className="not-run">Not run yet: no measured result exists for this panel.</p>
      )}
      {panel.kind === "kpis" && (
        <div className="kpis">
          {(panel.kpis ?? []).map((kpi) => (
            <KpiCard key={kpi.label} kpi={kpi} panelLabel={panel.data_label} />
          ))}
        </div>
      )}
      {panel.kind === "table" && (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                {(panel.columns ?? []).map((c) => (
                  <th key={c}>{c}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {(panel.rows ?? []).map((row, i) => (
                <tr key={i}>
                  {row.map((value, j) => (
                    <td key={j}>{cell(value)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
          {(panel.rows ?? []).length === 0 && <p className="muted">No rows.</p>}
        </div>
      )}
      {(panel.kind === "bar" || panel.kind === "line") && data.length > 0 && (
        <div className="chart">
          <ResponsiveContainer width="100%" height={260}>
            {panel.kind === "bar" ? (
              <BarChart data={data}>
                <CartesianGrid strokeDasharray="3 3" stroke="var(--grid)" />
                <XAxis dataKey="x" stroke="var(--muted)" />
                <YAxis stroke="var(--muted)" />
                <Tooltip />
                <Legend />
                {(panel.series ?? []).map((s, i) => (
                  <Bar key={s.name} dataKey={s.name} fill={COLORS[i % COLORS.length]} />
                ))}
              </BarChart>
            ) : (
              <LineChart data={data}>
                <CartesianGrid strokeDasharray="3 3" stroke="var(--grid)" />
                <XAxis dataKey="x" stroke="var(--muted)" />
                <YAxis stroke="var(--muted)" />
                <Tooltip />
                <Legend />
                {(panel.series ?? []).map((s, i) => (
                  <Line
                    key={s.name}
                    dataKey={s.name}
                    stroke={COLORS[i % COLORS.length]}
                    dot={false}
                    connectNulls
                  />
                ))}
              </LineChart>
            )}
          </ResponsiveContainer>
        </div>
      )}
      {(panel.kind === "bar" || panel.kind === "line") && data.length === 0 && (
        <p className="muted">No data points.</p>
      )}
      {panel.kind === "text" && <SafeMarkdown text={panel.markdown ?? ""} />}
      {panel.note && <p className="note">{panel.note}</p>}
    </section>
  );
}
