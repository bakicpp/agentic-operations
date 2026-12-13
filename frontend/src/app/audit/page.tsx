"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import { Button, Empty, ErrorNote, JsonView, Panel, cx } from "@/components/ui";
import { useSession } from "@/lib/session";
import { fmtDuration } from "@/lib/timeline";
import type { AuditEvent } from "@/lib/types";

const TYPE_FILTERS = [
  { value: "", label: "All events" },
  { value: "tool.", label: "Tool calls" },
  { value: "agent.", label: "Agent reasoning" },
  { value: "llm.", label: "LLM calls" },
  { value: "approval.", label: "Approvals" },
  { value: "policy.", label: "Policy" },
  { value: "workflow.", label: "Workflow" },
  { value: "incident.", label: "Incidents" },
];

export default function AuditPage() {
  const { client } = useSession();
  const [q, setQ] = useState("");
  const [eventType, setEventType] = useState("");
  const [actorType, setActorType] = useState("");
  const [items, setItems] = useState<AuditEvent[]>([]);
  const [nextBefore, setNextBefore] = useState<number | null>(null);
  const [expanded, setExpanded] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [chain, setChain] = useState<string | null>(null);

  const search = useCallback(
    (before?: number) => {
      client
        .audit({ q, event_type: eventType, actor_type: actorType, before, limit: 100 })
        .then((page) => {
          setItems((prev) => (before ? [...prev, ...page.items] : page.items));
          setNextBefore(page.next_before);
          setError(null);
        })
        .catch((e: Error) => setError(e.message));
    },
    [client, q, eventType, actorType],
  );

  useEffect(() => {
    if (!q) {
      search(); // filters and the initial load apply immediately; only typing is debounced
      return;
    }
    const t = setTimeout(() => search(), 250);
    return () => clearTimeout(t);
  }, [search, q]);

  async function verify() {
    setChain("verifying…");
    try {
      const r = await client.verifyAudit();
      setChain(r.valid ? `chain intact · ${r.checked} records · head ${r.head?.slice(0, 12)}…` : `CHAIN BROKEN at seq ${r.broken_at_seq}`);
    } catch (e) {
      setChain((e as Error).message);
    }
  }

  return (
    <Panel
      title="Audit explorer"
      actions={
        <div className="flex items-center gap-3">
          {chain && <span className={cx("font-mono text-[11px]", chain.startsWith("CHAIN") ? "text-red-300" : "text-emerald-300")}>{chain}</span>}
          <Button onClick={verify}>Verify hash chain</Button>
        </div>
      }
      bodyClassName="p-0"
    >
      <div className="flex flex-wrap items-center gap-2 border-b border-zinc-800 p-3">
        <input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder="Search summaries, actors, incidents, payloads…"
          className="h-7 min-w-[280px] flex-1 rounded border border-zinc-700 bg-zinc-950 px-2 text-[12px] text-zinc-200 placeholder:text-zinc-600"
        />
        <select value={eventType} onChange={(e) => setEventType(e.target.value)} className="h-7 rounded border border-zinc-700 bg-zinc-900 px-1.5 text-[12px]">
          {TYPE_FILTERS.map((f) => (
            <option key={f.value} value={f.value}>{f.label}</option>
          ))}
        </select>
        <select value={actorType} onChange={(e) => setActorType(e.target.value)} className="h-7 rounded border border-zinc-700 bg-zinc-900 px-1.5 text-[12px]">
          <option value="">Any actor</option>
          <option value="agent">Agent</option>
          <option value="human">Human</option>
          <option value="system">System</option>
        </select>
      </div>
      {error && <div className="p-3"><ErrorNote>{error}</ErrorNote></div>}
      {items.length === 0 ? (
        <Empty>No matching events.</Empty>
      ) : (
        <table className="w-full text-left text-[12px]">
          <thead className="text-[11px] uppercase tracking-wider text-zinc-500">
            <tr className="border-b border-zinc-800">
              <th className="px-3 py-2 font-medium">Seq</th>
              <th className="px-3 py-2 font-medium">Time (UTC)</th>
              <th className="px-3 py-2 font-medium">Event</th>
              <th className="px-3 py-2 font-medium">Actor</th>
              <th className="px-3 py-2 font-medium">Incident</th>
              <th className="px-3 py-2 font-medium">Summary</th>
              <th className="px-3 py-2 text-right font-medium">Latency</th>
            </tr>
          </thead>
          <tbody>
            {items.map((e) => (
              <FragmentRow key={e.seq} e={e} open={expanded === e.seq} onToggle={() => setExpanded(expanded === e.seq ? null : e.seq)} />
            ))}
          </tbody>
        </table>
      )}
      {nextBefore && (
        <div className="border-t border-zinc-800 p-2 text-center">
          <Button variant="ghost" onClick={() => search(nextBefore)}>Load older</Button>
        </div>
      )}
    </Panel>
  );
}

function FragmentRow({ e, open, onToggle }: { e: AuditEvent; open: boolean; onToggle: () => void }) {
  const actorCls = e.actor_type === "agent" ? "text-sky-300" : e.actor_type === "human" ? "text-amber-200" : "text-zinc-400";
  return (
    <>
      <tr onClick={onToggle} className={cx("cursor-pointer border-b border-zinc-800/60 hover:bg-zinc-900", open && "bg-zinc-900")}>
        <td className="px-3 py-1.5 font-mono tabular-nums text-zinc-500">{e.seq}</td>
        <td className="whitespace-nowrap px-3 py-1.5 font-mono tabular-nums text-zinc-400">{e.occurred_at.slice(0, 19).replace("T", " ")}</td>
        <td className="px-3 py-1.5 font-mono text-zinc-200">{e.event_type}</td>
        <td className={cx("whitespace-nowrap px-3 py-1.5", actorCls)}>{e.actor_id}</td>
        <td className="px-3 py-1.5 font-mono">
          {e.incident_id ? (
            <Link href={`/incidents/${e.incident_id}`} onClick={(ev) => ev.stopPropagation()} className="text-zinc-300 hover:text-zinc-100">
              {e.incident_id}
            </Link>
          ) : (
            <span className="text-zinc-600">—</span>
          )}
        </td>
        <td className="max-w-[640px] truncate px-3 py-1.5 text-zinc-400">{e.summary}</td>
        <td className="px-3 py-1.5 text-right font-mono tabular-nums text-zinc-500">{e.latency_ms != null ? fmtDuration(e.latency_ms) : ""}</td>
      </tr>
      {open && (
        <tr className="border-b border-zinc-800 bg-zinc-950">
          <td colSpan={7} className="px-3 py-2">
            <div className="mb-1.5 grid gap-x-6 gap-y-0.5 font-mono text-[11px] text-zinc-500 md:grid-cols-2">
              <span>id {e.id}</span>
              <span>correlation {e.correlation_id ?? "—"}</span>
              <span>prev_hash {e.prev_hash}</span>
              <span>hash {e.hash}</span>
            </div>
            <p className="mb-1.5 text-zinc-300">{e.summary}</p>
            <JsonView value={e.payload} maxHeight={420} />
          </td>
        </tr>
      )}
    </>
  );
}
