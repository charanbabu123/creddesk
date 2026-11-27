// Read-only admin API client (SPEC §24). The admin key lives in sessionStorage only and is sent as
// the X-Admin-Key header; it never appears in a URL.

export type DataLabel = "measured" | "simulated" | "synthetic" | "assumption" | "not_run";

export interface Kpi {
  label: string;
  value: number | null;
  unit?: string | null;
  n?: number | null;
  ci?: [number, number] | null;
  data_label?: DataLabel;
}

export interface Series {
  name: string;
  values: (number | null)[];
}

export interface Panel {
  id: string;
  title: string;
  kind: "kpis" | "table" | "bar" | "line" | "text";
  data_label: DataLabel;
  note?: string | null;
  kpis?: Kpi[];
  columns?: string[];
  rows?: (string | number | boolean | null)[][];
  x?: string[];
  series?: Series[];
  markdown?: string;
}

export interface Page {
  page: string;
  title: string;
  generated_at: string;
  panels: Panel[];
}

export interface Assumption {
  key: string;
  value: unknown;
  default: unknown;
  unit?: string | null;
  description?: string | null;
}

const KEY_STORAGE = "creddesk.adminKey";

export function getAdminKey(): string | null {
  try {
    return sessionStorage.getItem(KEY_STORAGE);
  } catch {
    return null;
  }
}

export function setAdminKey(key: string | null): void {
  try {
    if (key) sessionStorage.setItem(KEY_STORAGE, key);
    else sessionStorage.removeItem(KEY_STORAGE);
  } catch {
    /* storage unavailable: the key lives only for this page view */
  }
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

async function adminFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const key = getAdminKey();
  const headers = new Headers(init.headers);
  if (key) headers.set("X-Admin-Key", key);
  if (init.body) headers.set("Content-Type", "application/json");
  const response = await fetch(path, { ...init, headers, credentials: "same-origin" });
  if (!response.ok) {
    throw new ApiError(response.status, `${response.status} ${response.statusText}`);
  }
  return (await response.json()) as T;
}

export const api = {
  page: (name: string) => adminFetch<Page>(`/metrics/pages/${encodeURIComponent(name)}`),
  assumptions: () => adminFetch<{ items: Assumption[] }>("/metrics/assumptions"),
  setAssumption: (key: string, value: unknown) =>
    adminFetch<unknown>(`/metrics/assumptions/${encodeURIComponent(key)}`, {
      method: "PUT",
      body: JSON.stringify({ value }),
    }),
  kbGaps: (days = 30) => adminFetch<Record<string, unknown>>(`/reports/kb-gaps?days=${days}`),
  checkKey: async (): Promise<boolean> => {
    try {
      await adminFetch("/reports/kb-gaps?days=1");
      return true;
    } catch (err) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return false;
      throw err;
    }
  },
};
