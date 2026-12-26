export interface ChatMessage {
  id: number;
  sender: "agent" | "customer" | "human_desk" | "system";
  text: string;
  language?: string | null;
  created_at?: string | null;
}

export interface QuickReplyChip {
  label: string;
  value: string;
  kind: string;
}

export interface ChatSession {
  conversation_id: string;
  awb: string;
  ndr_id: string;
  brand: string;
  reason_code: string;
  cod_amount: number;
  language: string;
  preferred_language?: string | null;
  state: string;
  outcome_action?: string | null;
  taken_over_by?: string | null;
  quick_replies?: QuickReplyChip[];
  messages: ChatMessage[];
}

export interface SampleNdr {
  awb: string;
  ndr_id: string;
  brand: string;
  reason_code: string;
  cod_amount: number;
  preferred_language?: string | null;
  customer_name_masked: string;
  customer_phone_masked: string;
  city: string;
}

export interface OpsConversationRow {
  id: string;
  awb: string;
  ndr_id: string;
  brand: string;
  reason_code: string;
  cod_amount: number;
  attempt_no: number;
  customer_name_masked: string;
  customer_phone_masked: string;
  city: string;
  language: string;
  preferred_language?: string | null;
  state: string;
  pending_action?: string | null;
  outcome_action?: string | null;
  taken_over_by?: string | null;
  reminder_sent_at?: string | null;
  handoff_reason?: string | null;
  message_count: number;
  created_at?: string | null;
  resolved_at?: string | null;
  updated_at?: string | null;
}

export interface OpsMetrics {
  note: string;
  contacted: number;
  resolved: number;
  outcome_captured_pct: number;
  active: number;
  handed_off: number;
  opted_out: number;
  closed: number;
  median_time_to_resolve_minutes: number | null;
  median_ndr_to_resolve_minutes: number | null;
  total_llm_calls: number;
  total_tokens: number;
  total_cost_inr: number;
  cost_per_outcome_inr: number;
  by_state: Record<string, number>;
  by_outcome: Record<string, number>;
  by_reason: Record<string, number>;
  by_language: Record<string, number>;
  by_brand: Record<string, number>;
}

const TOKEN_KEY = "dellivery_ops_token";

export function getOpsToken(): string | null {
  return sessionStorage.getItem(TOKEN_KEY);
}

export function setOpsToken(token: string | null): void {
  if (token) {
    sessionStorage.setItem(TOKEN_KEY, token);
  } else {
    sessionStorage.removeItem(TOKEN_KEY);
  }
}

async function apiFetch<T>(url: string, opts: RequestInit = {}, auth = false): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...((opts.headers as Record<string, string>) || {}),
  };
  if (auth) {
    const tok = getOpsToken();
    if (tok) headers["Authorization"] = `Bearer ${tok}`;
  }
  const res = await fetch(url, { ...opts, headers });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const j = await res.json();
      detail = j.detail || detail;
    } catch {
      // ignore
    }
    const err: any = new Error(detail);
    err.status = res.status;
    throw err;
  }
  return res.json();
}

export const api = {
  health: () => apiFetch<any>("/health"),

  // Customer Chat
  sampleNdrs: () => apiFetch<{ items: SampleNdr[] }>("/api/chat/sample-ndrs"),
  openChat: (payload: {
    awb?: string;
    reason_code?: string;
    language?: string | null;
    customer_name?: string;
  }) => apiFetch<ChatSession>("/api/chat/conversations", { method: "POST", body: JSON.stringify(payload) }),
  getChat: (id: string) => apiFetch<ChatSession>(`/api/chat/conversations/${id}`),
  sendChatMessage: (id: string, text: string) =>
    apiFetch<any>(`/api/chat/conversations/${id}/messages`, {
      method: "POST",
      body: JSON.stringify({ text }),
    }),

  // Ops Console
  opsLogin: (username: string, password: string) =>
    apiFetch<{ access_token: string; username: string }>("/api/ops/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    }),
  opsMe: () => apiFetch<{ username: string; features: Record<string, boolean>; eval_hooks: boolean }>("/api/ops/me", {}, true),
  opsConversations: (params: Record<string, string>) => {
    const qs = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v) qs.set(k, v);
    });
    return apiFetch<{ total: number; items: OpsConversationRow[]; facets: any }>(
      `/api/ops/conversations?${qs.toString()}`,
      {},
      true
    );
  },
  opsConversationDetail: (id: string) => apiFetch<any>(`/api/ops/conversations/${id}`, {}, true),
  opsTakeover: (id: string) => apiFetch<any>(`/api/ops/conversations/${id}/takeover`, { method: "POST" }, true),
  opsRelease: (id: string) => apiFetch<any>(`/api/ops/conversations/${id}/release`, { method: "POST" }, true),
  opsReply: (id: string, text: string) =>
    apiFetch<any>(`/api/ops/conversations/${id}/reply`, { method: "POST", body: JSON.stringify({ text }) }, true),
  opsMetrics: () => apiFetch<OpsMetrics>("/api/ops/metrics", {}, true),
  opsPoll: () => apiFetch<any>("/api/ops/poll?max_pages=2", { method: "POST" }, true),
  opsBrands: () => apiFetch<any>("/api/ops/brands", {}, true),
  opsUpdateBrand: (
    brand: string,
    payload: { tone: string; allowed_actions: string[]; languages: string[]; voice_enabled: boolean }
  ) =>
    apiFetch<any>(`/api/ops/brands/${encodeURIComponent(brand)}`, {
      method: "PUT",
      body: JSON.stringify(payload),
    }, true),
  opsPreviewBrand: (payload: {
    brand: string;
    tone: string;
    reason_code: string;
    preferred_language: string | null;
  }) =>
    apiFetch<any>("/api/ops/brands/preview", { method: "POST", body: JSON.stringify(payload) }, true),
  opsFailureDemo: (fault_type: "lost_response" | "http_500" | "http_429", slot = "afternoon") =>
    apiFetch<any>("/api/ops/failure-demo", { method: "POST", body: JSON.stringify({ fault_type, slot }) }, true),
};
