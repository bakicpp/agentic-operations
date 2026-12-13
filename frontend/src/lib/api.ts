import type {
  Approval,
  AuditEvent,
  IncidentDetail,
  IncidentSummary,
  Meta,
  Overview,
} from "./types";

export const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

async function request<T>(actorId: string, path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_URL}${path}`, {
    ...init,
    headers: { "Content-Type": "application/json", "X-Actor-Id": actorId, ...(init?.headers ?? {}) },
    cache: "no-store",
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(res.status, detail);
  }
  return res.json() as Promise<T>;
}

export function api(actorId: string) {
  return {
    meta: () => request<Meta>(actorId, "/api/meta"),
    overview: () => request<Overview>(actorId, "/api/overview"),
    incidents: () => request<IncidentSummary[]>(actorId, "/api/incidents"),
    incident: (id: string) => request<IncidentDetail>(actorId, `/api/incidents/${encodeURIComponent(id)}`),
    createIncident: (scenario_key: string) =>
      request<IncidentSummary>(actorId, "/api/incidents", {
        method: "POST",
        body: JSON.stringify({ scenario_key }),
      }),
    restartWorkflow: (incidentId: string) =>
      request(actorId, `/api/incidents/${encodeURIComponent(incidentId)}/workflows`, { method: "POST" }),
    workflowEvents: (id: string) => request<AuditEvent[]>(actorId, `/api/workflows/${id}/events`),
    approvals: (status?: string) =>
      request<Approval[]>(actorId, `/api/approvals${status ? `?status=${status}` : ""}`),
    decide: (id: string, decision: "approve" | "reject", reason?: string) =>
      request<Approval>(actorId, `/api/approvals/${id}/decision`, {
        method: "POST",
        body: JSON.stringify({ decision, reason: reason || null }),
      }),
    audit: (params: Record<string, string | number | undefined>) => {
      const q = new URLSearchParams();
      for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== "") q.set(k, String(v));
      return request<{ items: AuditEvent[]; next_before: number | null }>(actorId, `/api/audit?${q}`);
    },
    verifyAudit: () =>
      request<{ valid: boolean; checked: number; head?: string; broken_at_seq?: number }>(
        actorId,
        "/api/audit/verify",
      ),
  };
}

export function streamUrl(actorId: string, opts: { workflowId?: string; after?: number } = {}): string {
  const q = new URLSearchParams({ actor: actorId });
  if (opts.workflowId) q.set("workflow_id", opts.workflowId);
  if (opts.after !== undefined) q.set("after", String(opts.after));
  return `${API_URL}/api/stream?${q}`;
}
