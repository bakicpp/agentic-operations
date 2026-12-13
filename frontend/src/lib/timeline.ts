import type { AuditEvent } from "./types";

/** A timeline row: a tool call collapses its started/retry/completed events into one entry. */
export interface TimelineItem {
  key: string;
  kind: "tool" | "event";
  seq: number;
  at: string;
  event: AuditEvent; // the latest event for this item
  started?: AuditEvent;
  retries: AuditEvent[];
  state: "running" | "ok" | "error" | "info";
}

const ERROR_TYPES = new Set([
  "tool.failed",
  "tool.rejected",
  "policy.tool_denied",
  "policy.execution_blocked",
  "approval.denied",
  "agent.error",
  "agent.diagnosis_invalid",
  "workflow.failed",
]);

/** Merge an event into a seq-sorted, de-duplicated list (SSE replay can overlap REST history). */
export function mergeEvents(existing: AuditEvent[], incoming: AuditEvent[]): AuditEvent[] {
  if (incoming.length === 0) return existing;
  const bySeq = new Map(existing.map((e) => [e.seq, e]));
  for (const e of incoming) bySeq.set(e.seq, e);
  return [...bySeq.values()].sort((a, b) => a.seq - b.seq);
}

export function buildTimeline(events: AuditEvent[]): TimelineItem[] {
  const items: TimelineItem[] = [];
  const toolByStart = new Map<number, TimelineItem>();
  for (const ev of events) {
    const startedSeq: number | undefined = ev.payload?.started_seq;
    if (ev.event_type === "tool.started") {
      const item: TimelineItem = {
        key: `tool-${ev.seq}`,
        kind: "tool",
        seq: ev.seq,
        at: ev.occurred_at,
        event: ev,
        started: ev,
        retries: [],
        state: "running",
      };
      toolByStart.set(ev.seq, item);
      items.push(item);
      continue;
    }
    if (startedSeq !== undefined && toolByStart.has(startedSeq)) {
      const item = toolByStart.get(startedSeq)!;
      if (ev.event_type === "tool.retry") item.retries.push(ev);
      else {
        item.event = ev;
        item.state = ev.event_type === "tool.completed" ? "ok" : "error";
      }
      continue;
    }
    items.push({
      key: `ev-${ev.seq}`,
      kind: "event",
      seq: ev.seq,
      at: ev.occurred_at,
      event: ev,
      retries: [],
      state: ERROR_TYPES.has(ev.event_type) ? "error" : "info",
    });
  }
  return items;
}

export function fmtDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "—";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`;
  return `${Math.floor(ms / 60_000)}m ${Math.round((ms % 60_000) / 1000)}s`;
}

export function fmtTime(iso: string): string {
  const d = new Date(iso);
  return d.toISOString().slice(11, 19);
}

export function fmtRelative(iso: string, now: number = Date.now()): string {
  const s = Math.max(0, Math.round((now - new Date(iso).getTime()) / 1000));
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

export function fmtNumber(n: number | null | undefined): string {
  if (n === null || n === undefined) return "—";
  return new Intl.NumberFormat("en-US").format(n);
}

export function fmtParams(params: Record<string, unknown>): string {
  return Object.entries(params)
    .filter(([k]) => k !== "service")
    .map(([k, v]) => `${k}=${String(v)}`)
    .join(" ");
}
