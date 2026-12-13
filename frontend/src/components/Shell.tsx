"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useCallback, useEffect, useState } from "react";

import { useLiveReload, useSession } from "@/lib/session";
import { cx } from "./ui";

const NAV = [
  { href: "/", label: "Overview" },
  { href: "/approvals", label: "Approvals" },
  { href: "/audit", label: "Audit" },
];

export function Shell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const { meta, actor, setActorId, connected, client, metaError } = useSession();
  const [pending, setPending] = useState<number | null>(null);

  const loadPending = useCallback(() => {
    client
      .approvals("pending")
      .then((a) => setPending(a.length))
      .catch(() => setPending(null));
  }, [client]);
  useEffect(loadPending, [loadPending]);
  useLiveReload(loadPending, (e) => e.event_type.startsWith("approval.") || e.event_type === "workflow.completed");

  return (
    <div className="flex min-h-screen flex-col">
      <header className="sticky top-0 z-10 flex h-11 items-center gap-6 border-b border-zinc-800 bg-zinc-950/95 px-4 backdrop-blur">
        <div className="flex items-center gap-2">
          <span className="h-3 w-3 rounded-sm border border-zinc-500" aria-hidden />
          <span className="text-[13px] font-semibold tracking-tight text-zinc-100">Agentic Ops</span>
          <span className="text-[11px] text-zinc-500">IT Incident Management</span>
        </div>
        <nav className="flex items-center gap-1">
          {NAV.map((n) => {
            const active = n.href === "/" ? pathname === "/" || pathname.startsWith("/incidents") : pathname.startsWith(n.href);
            return (
              <Link
                key={n.href}
                href={n.href}
                className={cx(
                  "flex h-7 items-center gap-1.5 rounded px-2.5 text-[12px]",
                  active ? "bg-zinc-800 text-zinc-100" : "text-zinc-400 hover:text-zinc-200",
                )}
              >
                {n.label}
                {n.href === "/approvals" && pending ? (
                  <span className="rounded bg-amber-900/70 px-1 font-mono text-[10px] text-amber-200">{pending}</span>
                ) : null}
              </Link>
            );
          })}
        </nav>
        <div className="ml-auto flex items-center gap-4 text-[12px]">
          {meta && (
            <span className="hidden text-zinc-500 md:inline">
              agent <span className="font-mono text-zinc-300">{meta.agent.model ?? meta.agent.mode}</span>
              <span className="mx-1.5 text-zinc-700">·</span>
              policy <span className="font-mono text-zinc-300">{meta.policy_version}</span>
            </span>
          )}
          <span className="flex items-center gap-1.5 text-zinc-400" title="Server-Sent Events connection">
            <span className={cx("h-1.5 w-1.5 rounded-full", connected ? "bg-emerald-400" : "bg-red-500")} />
            {connected ? "live" : "offline"}
          </span>
          <label className="flex items-center gap-2 text-zinc-500">
            acting as
            <select
              value={actor?.id ?? ""}
              onChange={(e) => setActorId(e.target.value)}
              className="h-7 rounded border border-zinc-700 bg-zinc-900 px-1.5 text-zinc-200"
            >
              {meta?.actors.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.name} — {a.role}
                </option>
              ))}
            </select>
          </label>
        </div>
      </header>
      {metaError && (
        <div className="border-b border-red-900 bg-red-950/50 px-4 py-1.5 text-[12px] text-red-300">
          Backend unreachable: {metaError}
        </div>
      )}
      <main className="mx-auto w-full max-w-[1600px] flex-1 px-4 py-4">{children}</main>
    </div>
  );
}
