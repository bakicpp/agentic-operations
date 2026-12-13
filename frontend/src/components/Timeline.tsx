"use client";

import type { TimelineItem } from "@/lib/timeline";
import { fmtDuration, fmtTime } from "@/lib/timeline";
import { Disclosure, JsonView, Sparkline, cx } from "./ui";

const ACTOR_STYLE: Record<string, string> = {
  agent: "text-sky-300",
  human: "text-amber-200",
  system: "text-zinc-400",
};

const SLO: Record<string, number> = { error_rate_pct: 1, p99_latency_ms: 800, memory_pct: 85, db_pool_utilization_pct: 85 };

function label(item: TimelineItem): string {
  if (item.kind === "tool") return String(item.started?.payload.tool ?? "tool");
  return item.event.event_type;
}

type MetricSummary = {
  unit: string;
  baseline: number;
  current: number;
  anomaly: boolean;
  onset?: string;
  pattern?: string;
  shape: number[];
  series?: { v: number }[];
};

function MetricsPreview({ result }: { result: any }) {
  const metrics = result?.metrics as Record<string, MetricSummary> | undefined;
  if (!metrics) return null;
  return (
    <div className="mt-1.5 grid grid-cols-1 gap-x-4 gap-y-1 sm:grid-cols-2">
      {Object.entries(metrics).map(([name, m]) => (
        <div key={name} className="flex items-center justify-between gap-2" title={m.anomaly ? `onset ${m.onset} · ${m.pattern}` : "no anomaly"}>
          <span className={`truncate font-mono text-[11px] ${m.anomaly ? "text-amber-300" : "text-zinc-400"}`}>{name}</span>
          <span className="flex items-center gap-2">
            <Sparkline values={m.series ? m.series.map((p) => p.v) : m.shape} width={90} height={18} threshold={SLO[name]} />
            <span className="w-24 text-right font-mono text-[11px] tabular-nums text-zinc-300">
              {m.baseline}→{m.current}
              {m.unit === "%" ? "%" : ""}
            </span>
          </span>
        </div>
      ))}
    </div>
  );
}

function LogsPreview({ result }: { result: any }) {
  const patterns = result?.top_patterns as { level: string; pattern: string; count: number }[] | undefined;
  if (!patterns?.length) return null;
  return (
    <ul className="mt-1.5 space-y-0.5">
      {patterns.slice(0, 4).map((p, i) => (
        <li key={i} className="flex gap-2 font-mono text-[11px]">
          <span className={p.level === "ERROR" ? "text-red-400" : "text-amber-400"}>{p.level}</span>
          <span className="w-8 shrink-0 text-right tabular-nums text-zinc-500">×{p.count}</span>
          <span className="truncate text-zinc-300">{p.pattern}</span>
        </li>
      ))}
    </ul>
  );
}

export function Timeline({ items, highlightRef }: { items: TimelineItem[]; highlightRef?: string | null }) {
  return (
    <ol className="relative">
      {items.map((item) => {
        const ev = item.event;
        const ref: string | undefined = ev.payload?.evidence_ref;
        const result = ev.payload?.result;
        const tool = item.started?.payload.tool;
        return (
          <li
            key={item.key}
            id={ref ? `evidence-${ref}` : undefined}
            className={cx(
              "grid grid-cols-[64px_14px_1fr] gap-2 border-b border-zinc-800/60 py-2 last:border-0",
              ref && ref === highlightRef && "bg-zinc-800/40",
            )}
          >
            <time className="pt-0.5 font-mono text-[11px] tabular-nums text-zinc-500">{fmtTime(item.at)}</time>
            <span className="flex justify-center pt-1.5">
              <span
                className={cx(
                  "h-2 w-2 rounded-full",
                  item.state === "running" && "animate-pulse bg-sky-400",
                  item.state === "ok" && "bg-emerald-500",
                  item.state === "error" && "bg-red-500",
                  item.state === "info" && (ev.actor_type === "human" ? "bg-amber-400" : "bg-zinc-600"),
                )}
              />
            </span>
            <div className="min-w-0">
              <div className="flex flex-wrap items-baseline gap-x-2">
                <span className={cx("font-mono text-[12px]", item.kind === "tool" ? "text-zinc-100" : "text-zinc-300")}>
                  {label(item)}
                </span>
                {ref && <span className="rounded bg-zinc-800 px-1 font-mono text-[10px] text-zinc-300">{ref}</span>}
                <span className={cx("text-[11px]", ACTOR_STYLE[ev.actor_type])}>{ev.actor_id}</span>
                {item.retries.length > 0 && (
                  <span className="text-[11px] text-amber-400">{item.retries.length} retr{item.retries.length > 1 ? "ies" : "y"}</span>
                )}
                {ev.latency_ms != null && (
                  <span className="ml-auto font-mono text-[11px] tabular-nums text-zinc-500">{fmtDuration(ev.latency_ms)}</span>
                )}
              </div>
              <p className={cx("mt-0.5 break-words text-[12px]", item.state === "error" ? "text-red-300" : "text-zinc-400")}>
                {item.state === "running" ? item.started?.summary + " …" : ev.summary}
              </p>
              {item.retries.map((r) => (
                <p key={r.seq} className="text-[11px] text-amber-400/80">
                  ↻ {r.summary}
                </p>
              ))}
              {tool === "get_metrics" && item.state === "ok" && <MetricsPreview result={result} />}
              {tool === "get_logs" && item.state === "ok" && <LogsPreview result={result} />}
              {(item.state !== "running" && Object.keys(ev.payload ?? {}).length > 0) && (
                <div className="mt-1">
                  <Disclosure summary={item.kind === "tool" ? "arguments & result" : "payload"}>
                    <JsonView value={item.kind === "tool" ? { args: ev.payload.args, result: ev.payload.result ?? ev.payload.error } : ev.payload} />
                  </Disclosure>
                </div>
              )}
            </div>
          </li>
        );
      })}
    </ol>
  );
}
