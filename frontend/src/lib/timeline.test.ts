import assert from "node:assert/strict";
import { test } from "node:test";

import { buildTimeline, fmtDuration, mergeEvents } from "./timeline.ts";
import type { AuditEvent } from "./types.ts";

function ev(seq: number, event_type: string, payload: Record<string, unknown> = {}): AuditEvent {
  return {
    seq,
    id: `id-${seq}`,
    occurred_at: `2026-12-01T00:00:${String(seq).padStart(2, "0")}Z`,
    correlation_id: "c",
    workflow_id: "w",
    incident_id: "INC-1",
    event_type,
    actor_type: "system",
    actor_id: "x",
    summary: event_type,
    payload,
    latency_ms: null,
    hash: `h${seq}`,
    prev_hash: `h${seq - 1}`,
  };
}

test("mergeEvents de-duplicates and sorts by seq", () => {
  const merged = mergeEvents([ev(1, "a"), ev(3, "c")], [ev(2, "b"), ev(3, "c")]);
  assert.deepEqual(
    merged.map((e) => e.seq),
    [1, 2, 3],
  );
});

test("buildTimeline folds a tool call's retry and completion into its start", () => {
  const items = buildTimeline([
    ev(1, "workflow.started"),
    ev(2, "tool.started", { tool: "get_metrics" }),
    ev(3, "tool.retry", { started_seq: 2 }),
    ev(4, "tool.completed", { started_seq: 2 }),
    ev(5, "tool.started", { tool: "get_logs" }),
  ]);
  assert.equal(items.length, 3);
  assert.equal(items[1]!.state, "ok");
  assert.equal(items[1]!.retries.length, 1);
  assert.equal(items[1]!.event.seq, 4);
  assert.equal(items[2]!.state, "running");
});

test("buildTimeline marks failures", () => {
  const items = buildTimeline([ev(1, "tool.started"), ev(2, "tool.failed", { started_seq: 1 }), ev(3, "approval.denied")]);
  assert.equal(items[0]!.state, "error");
  assert.equal(items[1]!.state, "error");
});

test("fmtDuration", () => {
  assert.equal(fmtDuration(250), "250 ms");
  assert.equal(fmtDuration(1500), "1.5 s");
  assert.equal(fmtDuration(null), "—");
});
