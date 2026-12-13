"use client";

import { useCallback, useEffect, useState } from "react";

import { ApprovalCard } from "@/components/ApprovalCard";
import { Empty, ErrorNote, Panel, RiskBadge } from "@/components/ui";
import { useLiveReload, useSession } from "@/lib/session";
import type { Approval } from "@/lib/types";

export default function ApprovalsPage() {
  const { client, meta, actor } = useSession();
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    client
      .approvals()
      .then((a) => {
        setApprovals(a);
        setError(null);
      })
      .catch((e: Error) => setError(e.message));
  }, [client]);
  useEffect(load, [load]);
  useLiveReload(load, (e) => e.event_type.startsWith("approval.") || e.event_type === "workflow.completed");

  const pending = approvals.filter((a) => a.status === "pending");
  const decided = approvals.filter((a) => a.status !== "pending");

  return (
    <div className="grid gap-4 xl:grid-cols-[1fr_1fr_340px]">
      {error && <div className="xl:col-span-3"><ErrorNote>{error}</ErrorNote></div>}
      <Panel title={`Awaiting decision (${pending.length})`}>
        {pending.length ? (
          <div className="space-y-2">
            {pending.map((a) => <ApprovalCard key={a.id} approval={a} onDecided={load} />)}
          </div>
        ) : (
          <Empty>No pending approvals.</Empty>
        )}
      </Panel>
      <Panel title={`Decision history (${decided.length})`}>
        {decided.length ? (
          <div className="space-y-2">
            {decided.map((a) => <ApprovalCard key={a.id} approval={a} />)}
          </div>
        ) : (
          <Empty>No decisions yet.</Empty>
        )}
      </Panel>
      <Panel title="Policy">
        <p className="text-[12px] text-zinc-400">
          Every state-changing action requires explicit human approval. The required role depends on the
          action&apos;s risk class. Approval is bound to a SHA-256 of the exact parameters; the execution tool
          re-verifies it before acting.
        </p>
        <p className="mt-2 text-[12px] text-zinc-500">
          You are <span className="text-zinc-300">{actor?.name}</span> (<span className="font-mono">{actor?.role}</span>).
        </p>
        <table className="mt-3 w-full text-[12px]">
          <tbody>
            {meta?.actions.map((a) => (
              <tr key={a.action} className="border-t border-zinc-800">
                <td className="py-1.5 font-mono text-zinc-300">{a.action}</td>
                <td className="py-1.5 text-right"><RiskBadge risk={a.risk} /></td>
              </tr>
            ))}
          </tbody>
        </table>
        <div className="mt-3 space-y-1 border-t border-zinc-800 pt-2 text-[12px]">
          {meta &&
            Object.entries(meta.roles).map(([role, perms]) => (
              <div key={role} className="flex justify-between gap-2">
                <span className="font-mono text-zinc-300">{role}</span>
                <span className="text-right text-zinc-500">{perms.filter((p) => p.startsWith("approve")).map((p) => p.split(":")[1]).join(", ") || "—"}</span>
              </div>
            ))}
        </div>
      </Panel>
    </div>
  );
}
