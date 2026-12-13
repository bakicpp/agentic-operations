"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useCallback, useEffect, useMemo, useState } from "react";

import { ApprovalCard } from "@/components/ApprovalCard";
import { Timeline } from "@/components/Timeline";
import { Button, Empty, ErrorNote, KV, Mono, Panel, SeverityBadge, StatusBadge, cx } from "@/components/ui";
import { useLiveReload, useSession } from "@/lib/session";
import { buildTimeline, fmtDuration, fmtNumber, fmtParams, mergeEvents } from "@/lib/timeline";
import type { AuditEvent, IncidentDetail } from "@/lib/types";

export default function IncidentPage() {
  const { id } = useParams<{ id: string }>();
  const { client, subscribe, can } = useSession();
  const [detail, setDetail] = useState<IncidentDetail | null>(null);
  const [events, setEvents] = useState<AuditEvent[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [highlight, setHighlight] = useState<string | null>(null);
  const [selectedWf, setSelectedWf] = useState<string | null>(null);

  const workflowId = selectedWf ?? detail?.workflow?.id ?? null;

  const loadDetail = useCallback(() => {
    client
      .incident(id)
      .then((d) => {
        setDetail(d);
        setError(null);
      })
      .catch((e: Error) => setError(e.message));
  }, [client, id]);
  useEffect(loadDetail, [loadDetail]);
  useLiveReload(loadDetail, (e) => e.incident_id === id && !e.event_type.startsWith("tool.started"));

  // Timeline: live events are merged into REST history; duplicates collapse on seq.
  useEffect(() => {
    if (!workflowId) return;
    let cancelled = false;
    setEvents([]);
    const unsub = subscribe((e) => {
      if (e.workflow_id === workflowId) setEvents((prev) => mergeEvents(prev, [e]));
    });
    client
      .workflowEvents(workflowId)
      .then((hist) => !cancelled && setEvents((prev) => mergeEvents(prev, hist)))
      .catch((e: Error) => setError(e.message));
    return () => {
      cancelled = true;
      unsub();
    };
  }, [client, subscribe, workflowId]);

  const timeline = useMemo(() => buildTimeline(events), [events]);
  const wf = detail?.workflows.find((w) => w.id === workflowId) ?? detail?.workflow ?? null;
  const approvals = detail?.approvals.filter((a) => a.workflow_id === workflowId) ?? [];
  const diagnosis = wf?.diagnosis;
  const inc = detail?.incident;

  function jumpTo(ref: string) {
    setHighlight(ref);
    document.getElementById(`evidence-${ref}`)?.scrollIntoView({ behavior: "smooth", block: "center" });
  }

  if (error && !detail) return <ErrorNote>{error}</ErrorNote>;
  if (!detail || !inc) return <Empty>Loading…</Empty>;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <div className="flex items-center gap-2 text-[12px] text-zinc-500">
            <Link href="/" className="hover:text-zinc-300">Overview</Link>
            <span>/</span>
            <Mono>{inc.id}</Mono>
          </div>
          <h1 className="mt-1 flex flex-wrap items-center gap-2 text-lg font-semibold text-zinc-100">
            {inc.title}
            <SeverityBadge severity={inc.severity} />
            <StatusBadge status={wf?.status} />
          </h1>
          <p className="mt-1 max-w-3xl text-zinc-400">{inc.description}</p>
        </div>
        <div className="flex items-center gap-2">
          {detail.workflows.length > 1 && (
            <select
              value={workflowId ?? ""}
              onChange={(e) => setSelectedWf(e.target.value)}
              className="h-7 rounded border border-zinc-700 bg-zinc-900 px-1.5 text-[12px]"
            >
              {detail.workflows.map((w, i) => (
                <option key={w.id} value={w.id}>
                  run {i + 1} · {w.status}
                </option>
              ))}
            </select>
          )}
          {wf && ["resolved", "escalated", "failed_safe"].includes(wf.status) && can("incident:create") && (
            <Button onClick={() => client.restartWorkflow(inc.id).then(() => { setSelectedWf(null); loadDetail(); })}>
              Re-run agent
            </Button>
          )}
        </div>
      </div>

      <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_420px]">
        <Panel
          title={`Execution timeline (${events.length} events)`}
          actions={wf && <Mono className="text-[11px] text-zinc-500">correlation {wf.correlation_id}</Mono>}
          bodyClassName="py-1"
        >
          {timeline.length ? <Timeline items={timeline} highlightRef={highlight} /> : <Empty>Waiting for events…</Empty>}
        </Panel>

        <div className="space-y-4">
          {wf?.outcome && (
            <Panel title="Outcome">
              <div className="flex items-center gap-2">
                <StatusBadge status={wf.outcome.status} />
                <Mono className="text-zinc-400">{wf.outcome.result}</Mono>
              </div>
              <p className="mt-1.5 text-zinc-300">{wf.outcome.reason}</p>
              {wf.outcome.rejected && wf.outcome.rejected.length > 0 && (
                <ul className="mt-2 space-y-1 border-t border-zinc-800 pt-2 text-[12px]">
                  {wf.outcome.rejected.map((r, i) => (
                    <li key={i} className="text-zinc-400">
                      <Mono className="text-zinc-300">{r.action} {fmtParams(r.params)}</Mono> — {r.reason}{" "}
                      <span className="text-zinc-500">({r.by})</span>
                    </li>
                  ))}
                </ul>
              )}
            </Panel>
          )}

          <Panel title="Diagnosis">
            {diagnosis ? (
              <div className="space-y-2.5">
                <div>
                  <div className="text-[11px] uppercase tracking-wider text-zinc-500">Probable root cause</div>
                  <p className="text-zinc-100">{diagnosis.root_cause}</p>
                </div>
                <div className="flex items-center gap-2">
                  <span className="text-[11px] uppercase tracking-wider text-zinc-500">Confidence</span>
                  <div className="h-1.5 flex-1 rounded bg-zinc-800">
                    <div
                      className={cx("h-1.5 rounded", diagnosis.confidence >= 0.75 ? "bg-emerald-500" : diagnosis.confidence >= 0.5 ? "bg-amber-500" : "bg-red-500")}
                      style={{ width: `${Math.round(diagnosis.confidence * 100)}%` }}
                    />
                  </div>
                  <Mono className="tabular-nums">{Math.round(diagnosis.confidence * 100)}%</Mono>
                </div>
                <div>
                  <div className="mb-1 text-[11px] uppercase tracking-wider text-zinc-500">Evidence</div>
                  <ul className="space-y-1">
                    {diagnosis.evidence.map((e, i) => (
                      <li key={i} className="flex gap-2 text-[12px]">
                        <button
                          type="button"
                          onClick={() => jumpTo(e.ref)}
                          className="h-fit shrink-0 rounded bg-zinc-800 px-1 font-mono text-[10px] text-zinc-300 hover:bg-zinc-700"
                          title={`Show ${e.source} result in timeline`}
                        >
                          {e.ref}
                        </button>
                        <span className="text-zinc-300">{e.observation}</span>
                      </li>
                    ))}
                  </ul>
                </div>
                {diagnosis.proposal ? (
                  <div className="rounded border border-zinc-800 p-2">
                    <div className="text-[11px] uppercase tracking-wider text-zinc-500">Latest proposal</div>
                    <Mono className="text-zinc-100">
                      {diagnosis.proposal.action} {diagnosis.proposal.service}
                    </Mono>
                    <p className="mt-1 text-[12px] text-zinc-400">{diagnosis.proposal.rationale}</p>
                  </div>
                ) : (
                  diagnosis.no_action_reason && <p className="text-[12px] text-orange-300">No action: {diagnosis.no_action_reason}</p>
                )}
              </div>
            ) : (
              <Empty>{wf ? "Agent is investigating…" : "No workflow."}</Empty>
            )}
          </Panel>

          <Panel title={`Approvals (${approvals.length})`}>
            {approvals.length ? (
              <div className="space-y-2">
                {[...approvals].reverse().map((a) => (
                  <ApprovalCard key={a.id} approval={a} onDecided={loadDetail} />
                ))}
              </div>
            ) : (
              <Empty>No action proposed yet.</Empty>
            )}
          </Panel>

          <Panel title="Environment (simulated)">
            <dl className="text-[12px]">
              <KV k="service">{inc.service}</KV>
              <KV k="version">{inc.environment.version}</KV>
              <KV k="replicas">{inc.environment.replicas}</KV>
              <KV k="restarts">{inc.environment.restarts ?? 0}</KV>
              {Object.entries(inc.environment.flags).map(([f, v]) => (
                <KV key={f} k={`flag ${f}`}>
                  <span className={v ? "text-emerald-300" : "text-zinc-500"}>{String(v)}</span>
                </KV>
              ))}
            </dl>
          </Panel>

          {wf && (
            <Panel title="Observability">
              <dl className="text-[12px]">
                <KV k="agent">{wf.model ?? wf.agent_mode}</KV>
                <KV k="LLM calls">{wf.llm_calls}</KV>
                <KV k="tokens in / out">
                  {fmtNumber(wf.llm_input_tokens)} / {fmtNumber(wf.llm_output_tokens)}
                </KV>
                <KV k="LLM latency (total)">{fmtDuration(wf.llm_latency_ms)}</KV>
                <KV k="tool calls / errors">
                  {wf.tool_calls} / <span className={wf.tool_errors ? "text-amber-300" : ""}>{wf.tool_errors}</span>
                </KV>
                <KV k="proposals">{wf.proposal_count}</KV>
                <KV k="started by">{wf.started_by}</KV>
                <KV k="wall time">
                  {fmtDuration(new Date(wf.completed_at ?? wf.updated_at).getTime() - new Date(wf.created_at).getTime())}
                </KV>
              </dl>
              {wf.error && <p className="mt-2 text-[12px] text-red-300">{wf.error}</p>}
            </Panel>
          )}
        </div>
      </div>
    </div>
  );
}
