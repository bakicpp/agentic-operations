"use client";

import { useState } from "react";

import type { Risk, WorkflowStatus } from "@/lib/types";

export function cx(...parts: (string | false | null | undefined)[]): string {
  return parts.filter(Boolean).join(" ");
}

const STATUS_STYLE: Record<WorkflowStatus, { label: string; cls: string; dot: string }> = {
  pending: { label: "Queued", cls: "text-zinc-300 border-zinc-700", dot: "bg-zinc-400" },
  investigating: { label: "Investigating", cls: "text-sky-300 border-sky-900", dot: "bg-sky-400 animate-pulse" },
  awaiting_approval: { label: "Awaiting approval", cls: "text-amber-300 border-amber-900", dot: "bg-amber-400" },
  executing: { label: "Executing", cls: "text-violet-300 border-violet-900", dot: "bg-violet-400 animate-pulse" },
  verifying: { label: "Verifying", cls: "text-sky-300 border-sky-900", dot: "bg-sky-400 animate-pulse" },
  resolved: { label: "Resolved", cls: "text-emerald-300 border-emerald-900", dot: "bg-emerald-400" },
  escalated: { label: "Escalated", cls: "text-orange-300 border-orange-900", dot: "bg-orange-400" },
  failed_safe: { label: "Failed safe", cls: "text-red-300 border-red-900", dot: "bg-red-400" },
};

export function StatusBadge({ status }: { status: WorkflowStatus | null | undefined }) {
  if (!status) return <span className="text-zinc-500">—</span>;
  const s = STATUS_STYLE[status];
  return (
    <span className={cx("inline-flex items-center gap-1.5 rounded border px-1.5 py-0.5 text-[11px] font-medium", s.cls)}>
      <span className={cx("h-1.5 w-1.5 rounded-full", s.dot)} />
      {s.label}
    </span>
  );
}

const RISK_STYLE: Record<Risk, string> = {
  low: "text-zinc-300 border-zinc-700",
  medium: "text-amber-300 border-amber-900",
  high: "text-red-300 border-red-900",
  critical: "text-red-200 border-red-700 bg-red-950",
};

export function RiskBadge({ risk }: { risk: Risk }) {
  return (
    <span className={cx("rounded border px-1.5 py-0.5 text-[11px] font-medium uppercase tracking-wide", RISK_STYLE[risk])}>
      {risk} risk
    </span>
  );
}

export function SeverityBadge({ severity }: { severity: string }) {
  const cls =
    severity === "SEV1"
      ? "bg-red-950 text-red-300 border-red-900"
      : severity === "SEV2"
        ? "bg-orange-950/60 text-orange-300 border-orange-900"
        : "text-zinc-300 border-zinc-700";
  return <span className={cx("rounded border px-1.5 py-0.5 font-mono text-[11px]", cls)}>{severity}</span>;
}

export function Panel({
  title,
  actions,
  children,
  className,
  bodyClassName,
}: {
  title?: React.ReactNode;
  actions?: React.ReactNode;
  children: React.ReactNode;
  className?: string;
  bodyClassName?: string;
}) {
  return (
    <section className={cx("rounded-md border border-zinc-800 bg-zinc-900/40", className)}>
      {title !== undefined && (
        <header className="flex h-9 items-center justify-between border-b border-zinc-800 px-3">
          <h2 className="text-[11px] font-semibold uppercase tracking-wider text-zinc-400">{title}</h2>
          {actions}
        </header>
      )}
      <div className={cx("p-3", bodyClassName)}>{children}</div>
    </section>
  );
}

export function Stat({ label, value, hint, tone }: { label: string; value: React.ReactNode; hint?: string; tone?: "warn" | "bad" | "good" }) {
  return (
    <div className="min-w-0 rounded-md border border-zinc-800 bg-zinc-900/40 px-3 py-2">
      <div className="truncate text-[11px] uppercase tracking-wider text-zinc-500">{label}</div>
      <div
        className={cx(
          "mt-0.5 font-mono text-lg tabular-nums",
          tone === "warn" ? "text-amber-300" : tone === "bad" ? "text-red-300" : tone === "good" ? "text-emerald-300" : "text-zinc-100",
        )}
      >
        {value}
      </div>
      {hint && <div className="truncate text-[11px] text-zinc-500">{hint}</div>}
    </div>
  );
}

export function KV({ k, children }: { k: string; children: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-3 py-0.5">
      <dt className="shrink-0 text-zinc-500">{k}</dt>
      <dd className="min-w-0 truncate text-right font-mono text-zinc-200">{children}</dd>
    </div>
  );
}

export function Mono({ children, className }: { children: React.ReactNode; className?: string }) {
  return <span className={cx("font-mono text-[12px]", className)}>{children}</span>;
}

export function JsonView({ value, maxHeight = 320 }: { value: unknown; maxHeight?: number }) {
  return (
    <pre
      className="overflow-auto rounded border border-zinc-800 bg-zinc-950 p-2 font-mono text-[11px] leading-relaxed text-zinc-300"
      style={{ maxHeight }}
    >
      {JSON.stringify(value, null, 2)}
    </pre>
  );
}

export function Disclosure({ summary, children }: { summary: React.ReactNode; children: React.ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <div>
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        className="text-[11px] text-zinc-500 hover:text-zinc-300"
        aria-expanded={open}
      >
        {open ? "▾" : "▸"} {summary}
      </button>
      {open && <div className="mt-1.5">{children}</div>}
    </div>
  );
}

export function Sparkline({ values, width = 120, height = 24, threshold }: { values: number[]; width?: number; height?: number; threshold?: number }) {
  if (values.length < 2) return null;
  const min = Math.min(...values, threshold ?? Infinity);
  const max = Math.max(...values, threshold ?? -Infinity);
  const span = max - min || 1;
  const x = (i: number) => (i / (values.length - 1)) * width;
  const y = (v: number) => height - 2 - ((v - min) / span) * (height - 4);
  const d = values.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(" ");
  return (
    <svg width={width} height={height} className="overflow-visible" aria-hidden>
      {threshold !== undefined && (
        <line x1={0} x2={width} y1={y(threshold)} y2={y(threshold)} stroke="#7f1d1d" strokeDasharray="2 2" />
      )}
      <path d={d} fill="none" stroke="#a1a1aa" strokeWidth={1.25} />
    </svg>
  );
}

export function Empty({ children }: { children: React.ReactNode }) {
  return <div className="py-6 text-center text-zinc-500">{children}</div>;
}

export function ErrorNote({ children }: { children: React.ReactNode }) {
  return <div className="rounded border border-red-900 bg-red-950/40 px-3 py-2 text-red-300">{children}</div>;
}

export function Button({
  children,
  variant = "default",
  className,
  ...props
}: React.ButtonHTMLAttributes<HTMLButtonElement> & { variant?: "default" | "primary" | "danger" | "ghost" }) {
  return (
    <button
      {...props}
      className={cx(
        "inline-flex h-7 items-center gap-1.5 rounded border px-2.5 text-[12px] font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-40",
        variant === "primary" && "border-emerald-800 bg-emerald-900/50 text-emerald-200 hover:bg-emerald-900",
        variant === "danger" && "border-red-900 bg-red-950/50 text-red-200 hover:bg-red-950",
        variant === "default" && "border-zinc-700 bg-zinc-800/60 text-zinc-200 hover:bg-zinc-800",
        variant === "ghost" && "border-transparent text-zinc-400 hover:text-zinc-200",
        className,
      )}
    >
      {children}
    </button>
  );
}
