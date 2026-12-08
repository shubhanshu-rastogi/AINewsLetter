// Thin API client for the FastAPI backend. Same-origin paths in dev are proxied
// by Vite (see vite.config.ts); set VITE_API_BASE for a different host.

const BASE = import.meta.env.VITE_API_BASE ?? "";
const TOKEN_KEY = "ainl_token";

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}
export function setToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token);
}
export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY);
}

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {};
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";

  const res = await fetch(`${BASE}${path}`, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });

  if (res.status === 401) {
    clearToken();
    window.dispatchEvent(new CustomEvent("ainl:unauthorized"));
    throw new ApiError(401, "Unauthorized");
  }
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const data = await res.json();
      detail = data.detail ?? JSON.stringify(data);
    } catch {
      /* ignore */
    }
    throw new ApiError(res.status, detail);
  }
  if (res.status === 204) return undefined as T;
  const text = await res.text();
  return (text ? JSON.parse(text) : undefined) as T;
}

// Raw-body upload (e.g. an image file) with the same auth/error handling.
async function upload<T>(path: string, file: Blob): Promise<T> {
  const headers: Record<string, string> = { "Content-Type": file.type || "application/octet-stream" };
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  const res = await fetch(`${BASE}${path}`, { method: "POST", headers, body: file });
  if (res.status === 401) {
    clearToken();
    window.dispatchEvent(new CustomEvent("ainl:unauthorized"));
    throw new ApiError(401, "Unauthorized");
  }
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const data = await res.json();
      detail = data.detail ?? data.error?.message ?? JSON.stringify(data);
    } catch {
      /* ignore */
    }
    throw new ApiError(res.status, detail);
  }
  return (await res.json()) as T;
}

export const api = {
  get: <T>(p: string) => request<T>("GET", p),
  post: <T>(p: string, b?: unknown) => request<T>("POST", p, b ?? {}),
  put: <T>(p: string, b?: unknown) => request<T>("PUT", p, b ?? {}),
};

// ---- Types ----
export type StageState = "pending" | "active" | "done" | "failed" | "interrupted";
export interface Stage {
  key: string;
  label: string;
  state: StageState;
}
export type RunState =
  | "running"
  | "awaiting_review"
  | "interrupted"
  | "completed"
  | "rejected"
  | "failed"
  | "pending";

// Where an issue was published. `url` is the public post (Beehiiv web page /
// LinkedIn post) and is only set when real publishing is enabled.
export interface Publication {
  channel: "beehiiv" | "linkedin" | "email" | string | null;
  status: string | null; // published | failed | retrying | pending
  url: string | null;
  simulated: boolean;
  external_id: string | null;
  published_at: string | null;
  error: string | null;
  retry: RetryEntry | null; // queued automatic retry, when the channel failed transiently
}

// One entry in the publication retry queue (drained automatically with backoff).
export interface RetryEntry {
  id: string;
  publication_record_id: string;
  newsletter_id: string;
  channel: string;
  status: "pending" | "processing" | "done" | "abandoned";
  attempt: number;
  max_retries: number;
  next_attempt_at: string | null;
  last_error: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface DrainResult {
  processed: number;
  recovered: number;
  rescheduled: number;
  abandoned: number;
  skipped: number;
}

export interface WorkflowStatus {
  workflow_run_id: string;
  newsletter_id: string | null;
  current_step: string | null;
  approval_status: string | null;
  publish_status: string | null;
  review_session_id: string | null;
  errors: string[];
  next: string[];
  paused: boolean;
  run_state: RunState;
  progress_percent: number;
  current_stage: string | null;
  stages: Stage[];
  publications: Publication[];
  checkpointer: string | null; // postgres | sqlite | memory
}

export interface StartResponse {
  workflow_run_id: string;
  newsletter_id: string;
  issue_number: number;
  run_state: RunState;
  paused: boolean;
}

export interface RunListItem {
  workflow_run_id: string;
  newsletter_id: string | null;
  issue_number: number | null;
  title: string | null;
  newsletter_status: string | null;
  run_state: RunState | null;
  publications: Publication[];
  created_at: string | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface ConfigField {
  key: string;
  label: string;
  type: "string" | "secret" | "bool" | "number" | "select";
  group: string;
  help: string;
  options: string[];
}
export interface ConfigPayload {
  fields: ConfigField[];
  values: Record<string, unknown>;
  secret_set: Record<string, boolean>;
}

export interface NewsletterDraft {
  id: string;
  newsletter_id: string;
  content: Record<string, unknown> | null;
}

// ---- Calls ----
export const Auth = {
  config: () => api.get<{ auth_required: boolean }>("/api/auth/config"),
  login: (token: string) => api.post<{ ok: boolean; auth_required: boolean }>("/api/auth/login", { token }),
  verify: () => api.get<{ ok: boolean }>("/api/auth/verify"),
};

export const Workflows = {
  list: () => api.get<RunListItem[]>("/api/workflows"),
  start: () => api.post<StartResponse>("/api/workflows/newsletter/start"),
  status: (id: string) => api.get<WorkflowStatus>(`/api/workflows/${id}/status`),
  // Continue an interrupted run (backend restarted mid-pipeline) from its last checkpoint.
  resume: (id: string) => api.post<WorkflowStatus>(`/api/workflows/${id}/resume`),
  state: (id: string) => api.get<{ state: Record<string, unknown> }>(`/api/workflows/${id}/state`),
  review: (id: string, approval_status: string, feedback_text?: string) =>
    api.post<WorkflowStatus>(`/api/workflows/${id}/review`, {
      approval_status,
      feedback_items: feedback_text ? [{ feedback_type: "general", feedback_text }] : [],
    }),
};

export const Settings = {
  get: () => api.get<ConfigPayload>("/api/settings"),
  update: (updates: Record<string, unknown>) => api.put<ConfigPayload & { changed: string[] }>("/api/settings", updates),
};

export interface Visual {
  visual_id: string;
  visual_kind: string | null; // cover | carousel_slide | summary_card | ...
  title: string | null;
  generation_method: string | null; // programmatic | ai_image | uploaded
  slide_number: number | null;
  preview_url: string | null;
  width: number | null;
  height: number | null;
  version: number;
}

export interface AIDraftResult {
  newsletter_id: string;
  version: number;
  fields_applied: number;
  visuals_refreshed?: boolean;
}

export const Visuals = {
  list: (newsletterId: string) => api.get<Visual[]>(`/api/visuals/${newsletterId}`),
  uploadCover: (newsletterId: string, file: File) =>
    upload<Record<string, unknown>>(`/api/visuals/${newsletterId}/cover/upload`, file),
  // Re-draw the cover with code (or the AI image model, if enabled).
  regenerateCover: (newsletterId: string) => api.post(`/api/visuals/generate/${newsletterId}/cover`),
  // Re-render carousel + cards from the current text; keeps the cover.
  refresh: (newsletterId: string) => api.post(`/api/visuals/${newsletterId}/refresh`),
};

export const Newsletters = {
  get: (id: string) => api.get<NewsletterDraft>(`/api/newsletters/${id}`),
  // "Use your own chat app": prompt to copy, and import of the pasted reply.
  aiPrompt: (id: string) =>
    api.get<{ prompt: string; sections: string[]; source_articles: number }>(`/api/newsletters/${id}/ai-prompt`),
  importAiDraft: (id: string, response: string) =>
    api.post<AIDraftResult>(`/api/newsletters/${id}/ai-draft`, { response }),
  // Rewrite the draft now with the LLM configured in Settings.
  aiRewrite: (id: string) => api.post<AIDraftResult>(`/api/newsletters/${id}/ai-rewrite`),
  // Public, shareable HTML page for an issue (opens in a new tab).
  htmlUrl: (id: string) => `${BASE}/api/newsletters/${id}/html`,
};

export const Publications = {
  retryQueue: (statuses: string[] = []) =>
    api.get<RetryEntry[]>(
      `/api/publications/retry-queue${statuses.length ? "?" + statuses.map((s) => `status=${s}`).join("&") : ""}`,
    ),
  // Retry every queued publication now (ignores the backoff schedule).
  retryNow: () => api.post<DrainResult>("/api/publications/retry-queue/drain?force=true"),
};

export const Sources = {
  seed: () => api.post<{ created: number; message: string }>("/api/sources/seed"),
};
