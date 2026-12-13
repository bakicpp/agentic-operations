"use client";

import Link from "next/link";
import { useState } from "react";

import { useSession } from "@/lib/session";
import { fmtParams, fmtRelative } from "@/lib/timeline";
import type { Approval } from "@/lib/types";
import { Button, Mono, RiskBadge, cx } from "./ui";

const APPROVE_PERMISSION: Record<string, string> = {
  low: "approve:low",
  medium: "approve:medium",
  high: "approve:high",
};

export function ApprovalCard({
  approval,
  compact = false,
  onDecided,
}: {
  approval: Approval;
  compact?: boolean;
  onDecided?: () => void;
}) {
  const { client, can, actor } = useSession();
  const [mode, setMode] = useState<"idle" | "rejecting">("idle");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const permission = APPROVE_PERMISSION[approval.risk];
  const allowed = permission ? can(permission) : false;
  const pending = approval.status === "pending";

  async function decide(decision: "approve" | "reject") {
    setBusy(true);
    setError(null);
    try {
      await client.decide(approval.id, decision, decision === "reject" ? reason : undefined);
      setMode("idle");
      setReason("");
      onDecided?.();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <article
      className={cx(
        "rounded border p-2.5",
        pending ? "border-amber-900/70 bg-amber-950/10" : "border-zinc-800 bg-zinc-900/30",
      )}
    >
      <div className="flex flex-wrap items-center gap-2">
        <Mono className="text-zinc-100">{approval.action}</Mono>
        <RiskBadge risk={approval.risk} />
        <Link href={`/incidents/${approval.incident_id}`} className="font-mono text-[11px] text-zinc-400 hover:text-zinc-200">
          {approval.incident_id}
        </Link>
        <span className="ml-auto text-[11px] text-zinc-500">{fmtRelative(approval.requested_at)}</span>
      </div>
      <div className="mt-1.5 font-mono text-[12px] text-zinc-300">
        {String(approval.params.service)} {fmtParams(approval.params)}
      </div>
      {!compact && (
        <dl className="mt-2 space-y-1.5 text-[12px]">
          <div>
            <dt className="text-[11px] uppercase tracking-wider text-zinc-500">Rationale</dt>
            <dd className="text-zinc-300">{approval.rationale}</dd>
          </div>
          <div>
            <dt className="text-[11px] uppercase tracking-wider text-zinc-500">Expected outcome</dt>
            <dd className="text-zinc-300">{approval.expected_outcome}</dd>
          </div>
          <div className="flex flex-wrap gap-x-4 gap-y-0.5 text-[11px] text-zinc-500">
            <span>
              approvers: <span className="font-mono text-zinc-400">{approval.required_roles.join(", ") || "none"}</span>
            </span>
            <span title={approval.params_hash}>
              params sha256: <span className="font-mono text-zinc-400">{approval.params_hash.slice(0, 12)}…</span>
            </span>
            <span>proposal #{approval.proposal_index}</span>
          </div>
        </dl>
      )}

      {pending ? (
        <div className="mt-2.5">
          {!allowed && (
            <p className="mb-1.5 text-[11px] text-zinc-500">
              {actor?.name ?? "You"} ({actor?.role}) cannot decide {approval.risk}-risk actions. Requires{" "}
              {approval.required_roles.join(" or ") || "nobody"}.
            </p>
          )}
          {mode === "rejecting" ? (
            <div className="space-y-1.5">
              <textarea
                autoFocus
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                placeholder="Reason (required). The agent uses it to choose an alternative."
                className="h-16 w-full resize-none rounded border border-zinc-700 bg-zinc-950 p-1.5 text-[12px] text-zinc-200 placeholder:text-zinc-600"
              />
              <div className="flex gap-1.5">
                <Button variant="danger" disabled={busy || !reason.trim()} onClick={() => decide("reject")}>
                  Confirm reject
                </Button>
                <Button variant="ghost" onClick={() => setMode("idle")}>
                  Cancel
                </Button>
              </div>
            </div>
          ) : (
            <div className="flex gap-1.5">
              <Button variant="primary" disabled={!allowed || busy} onClick={() => decide("approve")}>
                Approve
              </Button>
              <Button variant="danger" disabled={!allowed || busy} onClick={() => setMode("rejecting")}>
                Reject…
              </Button>
            </div>
          )}
          {error && <p className="mt-1.5 text-[12px] text-red-300">{error}</p>}
        </div>
      ) : (
        <div className="mt-2 text-[12px]">
          <span
            className={cx(
              "font-medium",
              approval.status === "approved" ? "text-emerald-300" : approval.status === "rejected" ? "text-red-300" : "text-zinc-500",
            )}
          >
            {approval.status}
          </span>
          {approval.decided_by && (
            <span className="text-zinc-500">
              {" "}
              by <span className="font-mono text-zinc-400">{approval.decided_by}</span> ({approval.decided_role})
              {approval.decided_at && ` · ${fmtRelative(approval.decided_at)}`}
            </span>
          )}
          {approval.decision_reason && <div className="mt-0.5 text-zinc-400">“{approval.decision_reason}”</div>}
        </div>
      )}
    </article>
  );
}
