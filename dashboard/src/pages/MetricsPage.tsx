import { useEffect, useState } from "react";
import { ApiError, api, type Page } from "../api";
import { PanelView } from "../components/PanelView";

interface Props {
  page: string;
  intro: string;
  onUnauthorized: () => void;
}

export function MetricsPage({ page, intro, onUnauthorized }: Props) {
  const [data, setData] = useState<Page | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    api
      .page(page)
      .then((p) => !cancelled && setData(p))
      .catch((err: unknown) => {
        if (cancelled) return;
        if (err instanceof ApiError && (err.status === 401 || err.status === 403)) onUnauthorized();
        else setError(err instanceof Error ? err.message : "Request failed");
      })
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
    };
  }, [page, onUnauthorized]);

  return (
    <div>
      <div className="page-head">
        <h2>{data?.title ?? page}</h2>
        {data && <span className="muted">Generated {new Date(data.generated_at).toLocaleString()}</span>}
      </div>
      <p className="intro">{intro}</p>
      {loading && <p className="muted">Loading…</p>}
      {error && <p className="error">Could not load this page: {error}</p>}
      <div className="panels">
        {data?.panels.map((panel) => <PanelView key={panel.id} panel={panel} />)}
      </div>
    </div>
  );
}
