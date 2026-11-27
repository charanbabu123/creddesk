import { useCallback, useEffect, useState } from "react";
import { ApiError, api, type Assumption } from "../api";
import { Badge } from "../components/PanelView";
import { MetricsPage } from "./MetricsPage";

function parseValue(raw: string, previous: unknown): unknown {
  if (typeof previous === "number") {
    const n = Number(raw);
    if (!Number.isFinite(n)) throw new Error("Enter a number.");
    return n;
  }
  if (typeof previous === "boolean") return raw === "true";
  if (typeof previous === "object" && previous !== null) return JSON.parse(raw) as unknown;
  return raw;
}

function show(value: unknown): string {
  return typeof value === "object" && value !== null ? JSON.stringify(value) : String(value);
}

export function Methodology({ onUnauthorized }: { onUnauthorized: () => void }) {
  const [items, setItems] = useState<Assumption[]>([]);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [message, setMessage] = useState<string | null>(null);

  const load = useCallback(() => {
    api
      .assumptions()
      .then((body) => {
        setItems(body.items);
        setDrafts(Object.fromEntries(body.items.map((i) => [i.key, show(i.value)])));
      })
      .catch((err: unknown) => {
        if (err instanceof ApiError && (err.status === 401 || err.status === 403)) onUnauthorized();
        else setMessage("Could not load assumptions.");
      });
  }, [onUnauthorized]);

  useEffect(load, [load]);

  const save = async (item: Assumption) => {
    try {
      await api.setAssumption(item.key, parseValue(drafts[item.key] ?? "", item.value));
      setMessage(`Saved ${item.key}. Numbers that use it are recomputed on the next page load.`);
      load();
    } catch (err) {
      setMessage(err instanceof Error ? err.message : "Save failed.");
    }
  };

  return (
    <div>
      <MetricsPage
        page="methodology"
        intro="How every number is computed (docs/METHODOLOGY.md), and the assumptions behind cost and impact figures."
        onUnauthorized={onUnauthorized}
      />
      <section className="panel">
        <header className="panel-head">
          <h3>Editable assumptions</h3>
          <Badge label="assumption" />
        </header>
        <p className="note">
          These are assumptions, not measurements. Changing one changes every derived figure that
          uses it, and those figures stay labeled “assumption”.
        </p>
        {message && <p className="muted">{message}</p>}
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Key</th>
                <th>Description</th>
                <th>Value</th>
                <th>Default</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {items.map((item) => (
                <tr key={item.key}>
                  <td>
                    <code>{item.key}</code>
                  </td>
                  <td>{item.description ?? ""}</td>
                  <td>
                    <input
                      aria-label={`Value for ${item.key}`}
                      value={drafts[item.key] ?? ""}
                      onChange={(e) => setDrafts({ ...drafts, [item.key]: e.target.value })}
                    />{" "}
                    {item.unit ?? ""}
                  </td>
                  <td>{show(item.default)}</td>
                  <td>
                    <button onClick={() => void save(item)}>Save</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}
