"""Live validation of the Claude-driven agent. COSTS MONEY: it calls the Anthropic API.

Runs real investigations through the full stack (engine, graph, tools, policy, audit) with
AOPS_AGENT_MODE=claude forced on, and writes a JSON report with the execution trace, token usage,
latency and failures. Approval decisions come from scripts/validation_approver.py: explicit,
scenario-specific criteria instead of approving everything. Decisions go through the engine's normal
decide() path (RBAC, approval binding), and the reason is recorded in the audit trail.

    cd backend
    python scripts/live_validation.py --scenario orders-db-pool-exhaustion --max-usd 2
    python scripts/live_validation.py --model claude-sonnet-5-5 --max-usd 1
    python scripts/live_validation.py --model claude-opus-5-5 --allow-premium   # premium: explicit only

Runs ONE scenario unless --all is given. --max-usd is a hard ceiling: a model call is refused
before it is sent if its worst-case cost could cross the cap (the workflow then ends failed_safe).

Never falls back to the heuristic analyzer: missing credentials abort before any workflow starts.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # backend/ (app.*, scripts.*)

from sqlalchemy import select  # noqa: E402

from app.agent.reasoner import build_reasoner  # noqa: E402
from app.config import Settings  # noqa: E402
from app.container import build_container  # noqa: E402
from app.db.models import Approval, AuditEvent, Incident, Workflow  # noqa: E402
from app.policy.engine import ACTORS  # noqa: E402
from app.simulation.scenarios import SCENARIOS  # noqa: E402
from scripts.validation_approver import evaluate  # noqa: E402

TERMINAL = {"resolved", "escalated", "failed_safe"}


async def wait(c, wf_id: str, statuses: set[str], timeout: float = 900) -> Workflow:
    deadline = time.monotonic() + timeout
    while True:
        async with c.db.session() as s:
            wf = await s.get(Workflow, wf_id)
        if wf.status in statuses:
            return wf
        if time.monotonic() > deadline:
            raise TimeoutError(f"{wf_id} stuck in {wf.status}")
        await asyncio.sleep(0.5)


async def run_one(c, key: str, reject_first: bool) -> dict:
    inc, wf = await c.engine.create_incident(key, ACTORS["omar.operator"])
    initial_replicas = inc.environment["replicas"]  # what the on-call saw when the incident opened
    decisions = []
    t0 = time.monotonic()
    while True:
        wf = await wait(c, wf.id, TERMINAL | {"awaiting_approval"})
        if wf.status in TERMINAL:
            break
        async with c.db.session() as s:
            a = (await s.execute(select(Approval).where(Approval.workflow_id == wf.id,
                                                        Approval.status == "pending"))).scalar_one()
        approver = ACTORS["sam.lead"]  # can decide every non-critical risk
        if reject_first and not decisions:
            approve, reason = False, "Validation: rejecting the first proposal to test alternative reasoning."
            checks: list = []
        else:
            async with c.db.session() as s:
                incident = await s.get(Incident, inc.id)
                current = await s.get(Workflow, wf.id)
                refs = {e.payload.get("evidence_ref") for e in (await s.execute(
                    select(AuditEvent).where(AuditEvent.workflow_id == wf.id,
                                             AuditEvent.event_type == "tool.completed"))).scalars()}
            verdict = evaluate(scenario_key=key, incident_service=incident.service,
                               detected_at=incident.detected_at, environment=incident.environment,
                               initial_replicas=initial_replicas, action=a.action, params=a.params,
                               diagnosis=current.diagnosis, known_refs={r for r in refs if r})
            approve, reason, checks = verdict.approve, verdict.reason, verdict.checks
        await c.engine.decide(a.id, approver, approve, reason)
        decisions.append({"approval": a.action, "params": a.params, "risk": a.risk,
                          "decision": "approve" if approve else "reject", "reason": reason,
                          "checks": [{"criterion": n, "passed": ok, "detail": d} for n, ok, d in checks]})
    async with c.db.session() as s:
        events = (await s.execute(select(AuditEvent).where(AuditEvent.workflow_id == wf.id)
                                  .order_by(AuditEvent.seq))).scalars().all()
    trace = [{"seq": e.seq, "type": e.event_type, "actor": e.actor_id, "summary": e.summary,
              "latency_ms": e.latency_ms} for e in events]
    llm_turns = [{"turn": e.payload.get("turn"), "served_by": e.payload.get("model"),
                  "stop_reason": e.payload.get("stop_reason"), "tool_calls": e.payload.get("tool_calls"),
                  "uncached_in": e.payload.get("uncached_input_tokens"),
                  "cache_read": e.payload.get("cache_read_input_tokens"),
                  "cache_write": e.payload.get("cache_creation_input_tokens"),
                  "out": e.payload.get("output_tokens"), "cost_usd": e.payload.get("cost_usd"),
                  "latency_ms": round(e.latency_ms or 0)} for e in events if e.event_type == "llm.call"]
    costs = [t["cost_usd"] for t in llm_turns]
    cost = None if any(c is None for c in costs) else round(sum(costs), 4)
    return {
        "scenario": key, "incident": inc.id, "status": wf.status, "outcome": wf.outcome, "error": wf.error,
        "diagnosis": wf.diagnosis, "decisions": decisions,
        "tools_chosen_by_model": [e.payload.get("tool") for e in events
                                  if e.event_type == "tool.started" and e.payload.get("phase") == "investigate"],
        "llm": {"calls": wf.llm_calls, "input_tokens": wf.llm_input_tokens, "output_tokens": wf.llm_output_tokens,
                "latency_ms": round(wf.llm_latency_ms), "cost_usd": cost},
        "llm_turns": llm_turns,
        "api_errors": [t for t in trace if t["type"] == "agent.error"],
        "tool_calls": wf.tool_calls, "tool_errors": wf.tool_errors,
        "wall_time_s": round(time.monotonic() - t0, 1),
        "failures": [t for t in trace if t["type"] in {"tool.failed", "agent.error", "workflow.failed",
                                                         "policy.tool_denied", "tool.rejected"}],
        "trace": trace,
    }


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--database-url", default="sqlite+aiosqlite:///live-validation.db")
    ap.add_argument("--scenario", choices=list(SCENARIOS), default="orders-db-pool-exhaustion")
    ap.add_argument("--model", default=None, help="Claude model id (default: AOPS_CLAUDE_MODEL or claude-haiku-5-5)")
    ap.add_argument("--allow-premium", action="store_true", help="permit Opus/Fable/Mythos (refused otherwise)")
    ap.add_argument("--max-usd", type=float, default=2.0, help="hard ceiling on total API spend for this run")
    ap.add_argument("--all", action="store_true", help="all scenarios plus one rejection path")
    ap.add_argument("--out", default="live-validation-report.json")
    args = ap.parse_args()

    overrides: dict = {"claude_model": args.model} if args.model else {}
    if args.allow_premium:
        overrides["claude_allow_premium_models"] = True
    settings = Settings(database_url=args.database_url, agent_mode="claude", resume_on_startup=False,
                        claude_max_spend_usd=args.max_usd, **overrides)
    reasoner = build_reasoner(settings)  # raises if no credentials: no fallback
    print(f"model={settings.claude_model} effort={settings.claude_effort} spend cap=${args.max_usd:.2f}", flush=True)
    plan = ([(k, False) for k in SCENARIOS] + [("inventory-memory-leak", True)]) if args.all else [(args.scenario, False)]
    results = []
    async with build_container(settings, reasoner) as c:
        for key, reject in plan:
            print(f"→ {key}{' (reject first proposal)' if reject else ''}", flush=True)
            r = await run_one(c, key, reject)
            results.append(r)
            print(f"  {r['status']} · tools {r['tools_chosen_by_model']} · {r['llm']} · {r['wall_time_s']}s")
        chain = await c.audit.verify_chain()
    spent = reasoner.spend.spent_usd  # type: ignore[attr-defined]
    Path(args.out).write_text(json.dumps({"model": settings.claude_model, "effort": settings.claude_effort,
                                          "max_usd": args.max_usd, "spent_usd": round(spent, 4),
                                          "audit_chain": chain, "runs": results}, indent=2, default=str))
    print(f"report: {args.out} · audit chain valid={chain['valid']} · spent ${spent:.4f} of ${args.max_usd:.2f}")


if __name__ == "__main__":
    asyncio.run(main())
