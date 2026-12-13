"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";

import { ApprovalCard } from "@/components/ApprovalCard";
import { Button, Empty, ErrorNote, Mono, Panel, SeverityBadge, Stat, StatusBadge } from "@/components/ui";
import { useLiveReload, useSession } from "@/lib/session";
import { fmtDuration, fmtNumber, fmtRelative } from "@/lib/timeline";
import type { IncidentSummary, Overview } from "@/lib/types";

export default function OverviewPage() {
  const { client, meta, can } = useSession();
  const router = useRouter();
  const [overview, setOverview] = useState<Overview | null>(null);
  const [incidents, setIncidents] = useState<IncidentSummary[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [creating, setCreating] = useState<string | null>(null);
  const [, tick] = useState(0);

  const load = useCallback(() => {
    Promise.all([client.overview(), client.incidents()])
      .then(([o, i]) => {
        setOverview(o);
        setIncidents(i);
        setError(null);
      })
      .catch((e: Error) => setError(e.message));
  }, [client]);
  useEffect(load, [load]);
  useLiveReload(load, (e) => !e.event_type.startsWith("tool.started"));
  useEffect(() => {
    const t = setInterval(() => tick((n) => n + 1), 5000); // keep relative times fresh
    return () => clearInterval(t);
  }, []);

  async function createIncident(key: string) {
    setCreating(key);
    try {
      const res = await client.createIncident(key);
      router.push(`/incidents/${res.incident.id}`);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setCreating(null);
    }
  }

  const byStatus = overview?.workflows_by_status ?? {};
  const totalTokens = overview ? overview.agent.input_tokens + overview.agent.output_tokens : null;

  return (
    <div className="space-y-4">
      {error && <ErrorNote>{error}</ErrorNote>}

      <div className="grid grid-cols-2 gap-2 md:grid-cols-4 xl:grid-cols-8">
        <Stat label="Active workflows" value={overview?.active ?? "—"} />
        <Stat label="Pending approvals" value={overview?.pending_approvals.length ?? "—"} tone={overview?.pending_approvals.length ? "warn" : undefined} />
        <Stat label="Resolved" value={byStatus.resolved ?? 0} tone="good" />
        <Stat label="Escalated / failed" value={(byStatus.escalated ?? 0) + (byStatus.failed_safe ?? 0)} tone={(byStatus.failed_safe ?? 0) > 0 ? "bad" : undefined} />
        <Stat label="Mean time to resolve" value={overview?.mean_time_to_resolve_s != null ? fmtDuration(overview.mean_time_to_resolve_s * 1000) : "—"} hint="incl. human wait" />
        <Stat label="Tool calls" value={fmtNumber(overview?.tools.calls)} hint={overview ? `${overview.tools.errors} errors · avg ${fmtDuration(overview.tools.avg_latency_ms)}` : undefined} tone={overview?.tools.errors ? "warn" : undefined} />
        <Stat label="LLM calls" value={fmtNumber(overview?.agent.llm_calls)} hint={overview?.agent.avg_llm_latency_ms ? `avg ${fmtDuration(overview.agent.avg_llm_latency_ms)}` : overview?.agent.mode === "heuristic" ? "heuristic mode (no LLM)" : undefined} />
        <Stat label="Tokens (in / out)" value={totalTokens ? fmtNumber(totalTokens) : "—"} hint={overview ? `${fmtNumber(overview.agent.input_tokens)} / ${fmtNumber(overview.agent.output_tokens)}` : undefined} />
      </div>

      <div className="grid gap-4 xl:grid-cols-[1fr_380px]">
        <Panel title="Incidents" bodyClassName="p-0">
          {incidents.length === 0 ? (
            <Empty>No incidents yet. Open one from a simulated scenario.</Empty>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left">
                <thead className="text-[11px] uppercase tracking-wider text-zinc-500">
                  <tr className="border-b border-zinc-800">
                    <th className="px-3 py-2 font-medium">Incident</th>
                    <th className="px-3 py-2 font-medium">Sev</th>
                    <th className="px-3 py-2 font-medium">Service</th>
                    <th className="px-3 py-2 font-medium">Workflow</th>
                    <th className="px-3 py-2 font-medium">Step</th>
                    <th className="px-3 py-2 text-right font-medium">Proposals</th>
                    <th className="px-3 py-2 text-right font-medium">Tools</th>
                    <th className="px-3 py-2 text-right font-medium">Tokens</th>
                    <th className="px-3 py-2 text-right font-medium">Opened</th>
                  </tr>
                </thead>
                <tbody>
                  {incidents.map(({ incident, workflow, pending_approvals }) => (
                    <tr
                      key={incident.id}
                      onClick={() => router.push(`/incidents/${incident.id}`)}
                      className="cursor-pointer border-b border-zinc-800/70 hover:bg-zinc-900"
                    >
                      <td className="px-3 py-2">
                        <Link href={`/incidents/${incident.id}`} className="font-mono text-zinc-100">
                          {incident.id}
                        </Link>
                        <div className="text-zinc-400">{incident.title}</div>
                      </td>
                      <td className="px-3 py-2"><SeverityBadge severity={incident.severity} /></td>
                      <td className="px-3 py-2"><Mono className="text-zinc-300">{incident.service}</Mono></td>
                      <td className="px-3 py-2">
                        <div className="flex items-center gap-2">
                          <StatusBadge status={workflow?.status} />
                          {pending_approvals > 0 && <span className="text-[11px] text-amber-300">{pending_approvals} pending</span>}
                        </div>
                      </td>
                      <td className="px-3 py-2"><Mono className="text-zinc-400">{workflow?.current_step ?? "—"}</Mono></td>
                      <td className="px-3 py-2 text-right font-mono tabular-nums">{workflow?.proposal_count ?? 0}</td>
                      <td className="px-3 py-2 text-right font-mono tabular-nums">
                        {workflow?.tool_calls ?? 0}
                        {workflow?.tool_errors ? <span className="text-amber-400"> ({workflow.tool_errors}✕)</span> : null}
                      </td>
                      <td className="px-3 py-2 text-right font-mono tabular-nums text-zinc-400">
                        {workflow ? fmtNumber(workflow.llm_input_tokens + workflow.llm_output_tokens) : "—"}
                      </td>
                      <td className="px-3 py-2 text-right text-zinc-500">{fmtRelative(incident.created_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Panel>

        <div className="space-y-4">
          <Panel title={`Pending approvals (${overview?.pending_approvals.length ?? 0})`}>
            {overview?.pending_approvals.length ? (
              <div className="space-y-2">
                {overview.pending_approvals.map((a) => (
                  <ApprovalCard key={a.id} approval={a} compact onDecided={load} />
                ))}
              </div>
            ) : (
              <Empty>Nothing waiting for a decision.</Empty>
            )}
          </Panel>

          <Panel title="Simulate incident">
            {!can("incident:create") && (
              <p className="mb-2 text-[12px] text-zinc-500">Your role cannot open incidents. Switch to an operator or above.</p>
            )}
            <ul className="space-y-2">
              {meta?.scenarios.map((s) => (
                <li key={s.key} className="flex items-start justify-between gap-3 rounded border border-zinc-800 p-2">
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <SeverityBadge severity={s.severity} />
                      <span className="truncate text-zinc-200">{s.title}</span>
                    </div>
                    <div className="mt-0.5 font-mono text-[11px] text-zinc-500">{s.service}</div>
                  </div>
                  <Button
                    disabled={!can("incident:create") || creating !== null}
                    onClick={() => createIncident(s.key)}
                  >
                    {creating === s.key ? "Opening…" : "Open"}
                  </Button>
                </li>
              ))}
            </ul>
          </Panel>
        </div>
      </div>
    </div>
  );
}
