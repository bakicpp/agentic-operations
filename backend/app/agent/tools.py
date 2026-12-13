"""Agent tools and the runtime that executes them.

Every call goes through ``ToolRuntime.call``, which enforces, in order:
  1. the phase allowlist (policy),
  2. strict input validation (pydantic),
  3. a per-attempt timeout and bounded retries with exponential backoff for transient failures,
  4. audit events for start / retry / completion / failure, with latency and attempts.
``execute_remediation`` additionally re-checks the approval record in the database itself, so
it cannot run without a valid, matching human approval even if called outside the graph.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.audit.log import AuditLog
from app.config import Settings
from app.db.models import Approval, AuditEvent, Incident, RemediationExecution, Workflow
from app.db.session import Database
from app.domain.enums import (
    ActorType,
    ApprovalStatus,
    RemediationAction,
    RiskLevel,
    Role,
    ToolPhase,
)
from app.domain.models import params_hash
from app.policy.engine import Actor, can_decide, tool_allowed
from app.simulation import environment as sim
from app.simulation.scenarios import get_scenario


class TransientToolError(RuntimeError):
    """A failure worth retrying (simulated upstream hiccup, timeout)."""


class ApprovalRequiredError(PermissionError):
    """execute_remediation was called without a valid approval."""


# --- Input models --------------------------------------------------------------------------

class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GetLogsIn(_In):
    service: str = Field(min_length=1, max_length=64)
    since_minutes: int = Field(default=30, ge=1, le=180)
    level: Literal["DEBUG", "INFO", "WARN", "ERROR"] | None = None
    contains: str | None = Field(default=None, max_length=120)
    limit: int = Field(default=10, ge=1, le=50)


class GetMetricsIn(_In):
    service: str = Field(min_length=1, max_length=64)
    metrics: list[str] | None = Field(default=None, max_length=10)
    window_minutes: int = Field(default=30, ge=5, le=180)
    resolution: Literal["summary", "series"] | None = None  # None = summary



class GetDeploymentsIn(_In):
    service: str = Field(min_length=1, max_length=64)
    since_hours: int = Field(default=336, ge=1, le=720)


class ExecuteRemediationIn(_In):
    approval_id: str = Field(min_length=36, max_length=36)


class VerifyHealthIn(_In):
    service: str = Field(min_length=1, max_length=64)
    check_index: int = Field(default=0, ge=0, le=20)


# --- JSON schemas offered to the LLM (investigate phase only) ------------------------------
# Hand-written so they stay strict-mode compatible: every property required, optional ones nullable.

LLM_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "get_logs": {
        "description": (
            "Query recent application logs for a service. Returns level counts, the most frequent "
            "WARN/ERROR message patterns (with counts and first-seen times) and the newest matching lines. "
            "The patterns usually carry the signal; ask for more lines only if you need specific examples. "
            "Use 'level' for a minimum severity and 'contains' for a case-insensitive substring filter."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "service": {"type": "string", "description": "Service name, e.g. the incident's service."},
                "since_minutes": {"type": ["integer", "null"], "description": "Look-back window, 1-180 (default 30)."},
                "level": {"type": ["string", "null"], "description": "Minimum level: DEBUG, INFO, WARN or ERROR."},
                "contains": {"type": ["string", "null"], "description": "Substring filter on message/logger."},
                "limit": {"type": ["integer", "null"], "description": "Max lines returned, 1-50 (default 10)."},
            },
            "required": ["service", "since_minutes", "level", "contains", "limit"],
            "additionalProperties": False,
        },
    },
    "get_metrics": {
        "description": (
            "Analyze a service's metrics (error_rate_pct, p99_latency_ms, rps, cpu_pct, memory_pct and "
            "service-specific ones). Per metric: pre-anomaly baseline, current, min/max, % change, whether "
            "an anomaly was detected with its onset time and pattern (step, gradual, sawtooth), SLO status, "
            "and a coarse shape (12 bucket averages across the window, oldest first). Onsets and baselines use "
            "3h of history, so an anomaly that started before the window is still reported. "
            "anomalies_by_onset lists anomalous metrics, earliest first. Pass metrics=null for every metric. "
            "Set resolution='series' only if you need raw 1-minute points (much larger)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "metrics": {"type": ["array", "null"], "items": {"type": "string"}},
                "window_minutes": {"type": ["integer", "null"], "description": "5-180 (default 30)."},
                "resolution": {"type": ["string", "null"], "description": "'summary' (default) or 'series'."},
            },
            "required": ["service", "metrics", "window_minutes", "resolution"],
            "additionalProperties": False,
        },
    },
    "get_deployments": {
        "description": (
            "List recent deployments and configuration changes (including feature-flag changes) for a "
            "service, newest first, plus the current state: running version, replica count, feature flags "
            "and runtime configuration (e.g. per-replica connection pool size), the versions available to "
            "roll back to, and the service's dependencies with their published capacity limits."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "since_hours": {"type": ["integer", "null"], "description": "1-720 (default 336)."},
            },
            "required": ["service", "since_hours"],
            "additionalProperties": False,
        },
    },
}

INPUT_MODELS: dict[str, type[_In]] = {
    "get_logs": GetLogsIn,
    "get_metrics": GetMetricsIn,
    "get_deployments": GetDeploymentsIn,
    "execute_remediation": ExecuteRemediationIn,
    "verify_health": VerifyHealthIn,
}


# --- Runtime -------------------------------------------------------------------------------

@dataclass
class ToolContext:
    workflow_id: str
    incident_id: str
    correlation_id: str
    phase: ToolPhase


@dataclass
class ToolResult:
    tool: str
    ok: bool
    data: dict[str, Any] | None = None
    error: str | None = None
    evidence_ref: str | None = None
    latency_ms: float = 0.0
    attempts: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def for_model(self) -> dict[str, Any]:
        """What the LLM sees: the full result minus fields that cost tokens without adding signal."""
        if not self.ok:
            return {"error": self.error}
        data = dict(self.data or {})
        if self.tool == "get_logs":
            # Log lines as compact strings; the service and the window are implied by the request.
            data["entries"] = [f"{e['timestamp'][11:19]} {e['level']} {e['logger']}: {e['message']}"
                               for e in data.get("entries", [])]
            for p in data.get("top_patterns", []):
                p["first_seen"] = p["first_seen"][11:19]
            data.pop("service", None)
        elif self.tool in {"get_metrics", "get_deployments"}:
            data.pop("service", None)
        return {"evidence_ref": self.evidence_ref, **data}


def _summarize(tool: str, data: dict[str, Any]) -> str:
    if tool == "get_logs":
        top = data["top_patterns"][0]["pattern"][:90] if data["top_patterns"] else "no WARN/ERROR patterns"
        return f"{data['total_matched']} log lines {data['counts_by_level']}; top: {top}"
    if tool == "get_metrics":
        ms = data["metrics"]
        names = data.get("anomalies_by_onset") or list(ms)
        parts = [f"{k} {ms[k]['baseline']}→{ms[k]['current']}" + (f" (onset {ms[k]['onset'][11:16]}Z)" if ms[k].get("onset") else "")
                 for k in names[:4]]
        return ("anomalies: " if data.get("anomalies_by_onset") else "no anomalies; ") + "; ".join(parts)
    if tool == "get_deployments":
        latest = data["changes"][0] if data["changes"] else None
        tail = f"latest {latest['kind']} {latest.get('version') or ''} {latest['summary'][:60]}" if latest else "no changes"
        return f"running {data['current']['version']} x{data['current']['replicas']}; {tail}"
    if tool == "execute_remediation":
        return data.get("message", "executed") + (" (idempotent replay)" if data.get("idempotent_replay") else "")
    if tool == "verify_health":
        failing = [c["metric"] for c in data["checks"] if not c["passed"]]
        return f"status={data['status']}" + (f"; failing: {', '.join(failing)}" if failing else "; all SLOs passing")
    return "ok"


class ToolRuntime:
    def __init__(self, db: Database, audit: AuditLog, settings: Settings) -> None:
        self.db = db
        self.audit = audit
        self.settings = settings
        self._transient_budget: dict[tuple[str, str], int] = {}
        self._impls: dict[str, Callable[[ToolContext, Any], Awaitable[dict[str, Any]]]] = {
            "get_logs": self._get_logs,
            "get_metrics": self._get_metrics,
            "get_deployments": self._get_deployments,
            "execute_remediation": self._execute_remediation,
            "verify_health": self._verify_health,
        }

    async def call(self, ctx: ToolContext, tool: str, raw_args: dict[str, Any]) -> ToolResult:
        base = {"correlation_id": ctx.correlation_id, "workflow_id": ctx.workflow_id, "incident_id": ctx.incident_id}

        if tool not in self._impls or not tool_allowed(ctx.phase, tool):
            await self.audit.record(
                event_type="policy.tool_denied", actor_type=ActorType.SYSTEM, actor_id="policy-engine",
                summary=f"Tool '{tool}' is not allowlisted for phase '{ctx.phase.value}'",
                payload={"tool": tool, "phase": ctx.phase.value, "args": raw_args}, **base,
            )
            return ToolResult(tool, ok=False, error=f"tool '{tool}' is not permitted in phase '{ctx.phase.value}'")

        try:
            args = INPUT_MODELS[tool].model_validate({k: v for k, v in raw_args.items() if v is not None})
        except ValidationError as exc:
            msg = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
            await self.audit.record(
                event_type="tool.rejected", actor_type=ActorType.SYSTEM, actor_id="tool-runtime",
                summary=f"{tool}: invalid input ({msg})", payload={"tool": tool, "args": raw_args, "error": msg}, **base,
            )
            return ToolResult(tool, ok=False, error=f"invalid input: {msg}")

        actor_type = ActorType.SYSTEM if tool in {"execute_remediation", "verify_health"} else ActorType.AGENT
        actor_id = "workflow-engine" if actor_type is ActorType.SYSTEM else "agent"
        started = await self.audit.record(
            event_type="tool.started", actor_type=actor_type, actor_id=actor_id,
            summary=f"{tool}({_fmt_args(args.model_dump(exclude_none=True))})",
            payload={"tool": tool, "phase": ctx.phase.value, "args": args.model_dump(exclude_none=True)}, **base,
        )

        t0 = time.perf_counter()
        attempts = 0
        last_error = ""
        while attempts < self.settings.tool_max_attempts:
            attempts += 1
            try:
                data = await asyncio.wait_for(self._impls[tool](ctx, args), timeout=self.settings.tool_timeout_s)
            except (TransientToolError, TimeoutError) as exc:
                last_error = str(exc) or "timed out"
                if attempts < self.settings.tool_max_attempts:
                    backoff = self.settings.tool_backoff_base_s * (2 ** (attempts - 1))
                    await self.audit.record(
                        event_type="tool.retry", actor_type=ActorType.SYSTEM, actor_id="tool-runtime",
                        summary=f"{tool} attempt {attempts} failed ({last_error}); retrying in {backoff:.1f}s",
                        payload={"tool": tool, "attempt": attempts, "error": last_error, "backoff_s": backoff,
                                 "started_seq": started["seq"]}, **base,
                    )
                    await asyncio.sleep(backoff)
                    continue
                break
            except (sim.SimulationError, ApprovalRequiredError) as exc:
                last_error = str(exc)
                break
            except Exception as exc:  # unexpected: record and surface as a tool failure
                last_error = f"{type(exc).__name__}: {exc}"
                break
            else:
                latency = (time.perf_counter() - t0) * 1000
                ref = await self._finish(
                    ctx, failed=False, assign_ref=True,
                    event_type="tool.completed", actor_type=actor_type, actor_id=actor_id,
                    summary=f"{tool} → {_summarize(tool, data)}",
                    payload={"tool": tool, "phase": ctx.phase.value, "args": args.model_dump(exclude_none=True),
                             "attempts": attempts, "result": data,
                             "started_seq": started["seq"]},
                    latency_ms=latency, **base,
                )
                return ToolResult(tool, ok=True, data=data, evidence_ref=ref, latency_ms=latency, attempts=attempts)

        latency = (time.perf_counter() - t0) * 1000
        await self._finish(
            ctx, failed=True,
            event_type="tool.failed", actor_type=actor_type, actor_id=actor_id,
            summary=f"{tool} failed after {attempts} attempt(s): {last_error}",
            payload={"tool": tool, "phase": ctx.phase.value, "args": args.model_dump(exclude_none=True),
                     "attempts": attempts, "error": last_error, "started_seq": started["seq"]},
            latency_ms=latency, **base,
        )
        return ToolResult(tool, ok=False, error=last_error, latency_ms=latency, attempts=attempts)

    # -- helpers --

    async def _finish(self, ctx: ToolContext, *, failed: bool, assign_ref: bool = False, **event: Any) -> str | None:
        """Record the terminal tool event and bump the workflow's observability counters atomically.

        Evidence refs (E1, E2, ...) are assigned under the audit lock, so parallel tool calls in the
        same workflow can never receive the same ref.
        """
        ref: str | None = None
        async with self.audit.transaction() as s:
            await self.audit.lock(s)
            if assign_ref:
                n = (await s.execute(
                    select(func.count()).select_from(AuditEvent).where(
                        AuditEvent.workflow_id == ctx.workflow_id, AuditEvent.event_type == "tool.completed")
                )).scalar_one()
                ref = f"E{n + 1}"
                event["payload"] = {**event["payload"], "evidence_ref": ref}
            await s.execute(update(Workflow).where(Workflow.id == ctx.workflow_id).values(
                tool_calls=Workflow.tool_calls + 1,
                tool_errors=Workflow.tool_errors + (1 if failed else 0),
            ))
            await self.audit.append(s, **event)
        return ref

    async def _incident(self, ctx: ToolContext) -> Incident:
        async with self.db.session() as s:
            inc = await s.get(Incident, ctx.incident_id)
            if inc is None:
                raise sim.SimulationError(f"incident {ctx.incident_id} not found")
            return inc

    async def _simulate_io(self, ctx: ToolContext, tool: str) -> None:
        await asyncio.sleep(self.settings.sim_tool_latency_ms / 1000)
        inc = await self._incident(ctx)
        budget_key = (ctx.workflow_id, tool)
        if budget_key not in self._transient_budget:
            self._transient_budget[budget_key] = get_scenario(inc.scenario_key).flaky_tools.get(tool, 0)
        if self._transient_budget[budget_key] > 0:
            self._transient_budget[budget_key] -= 1
            raise TransientToolError("upstream returned 503 Service Unavailable")

    def _check_service(self, inc: Incident, service: str) -> None:
        if service != inc.service:
            raise sim.SimulationError(f"unknown service '{service}' (this incident concerns '{inc.service}')")

    # -- read-only tools --

    async def _get_logs(self, ctx: ToolContext, a: GetLogsIn) -> dict[str, Any]:
        await self._simulate_io(ctx, "get_logs")
        inc = await self._incident(ctx)
        self._check_service(inc, a.service)
        return sim.query_logs(get_scenario(inc.scenario_key), inc.detected_at, since_minutes=a.since_minutes,
                              level=a.level, contains=a.contains, limit=a.limit, env=inc.environment)

    async def _get_metrics(self, ctx: ToolContext, a: GetMetricsIn) -> dict[str, Any]:
        await self._simulate_io(ctx, "get_metrics")
        inc = await self._incident(ctx)
        self._check_service(inc, a.service)
        return sim.query_metrics(get_scenario(inc.scenario_key), inc.detected_at, metrics=a.metrics,
                                 window_minutes=a.window_minutes, resolution=a.resolution or "summary",
                                 env=inc.environment)

    async def _get_deployments(self, ctx: ToolContext, a: GetDeploymentsIn) -> dict[str, Any]:
        await self._simulate_io(ctx, "get_deployments")
        inc = await self._incident(ctx)
        self._check_service(inc, a.service)
        return sim.query_deployments(get_scenario(inc.scenario_key), inc.detected_at, inc.environment,
                                     since_hours=a.since_hours)

    async def _verify_health(self, ctx: ToolContext, a: VerifyHealthIn) -> dict[str, Any]:
        await self._simulate_io(ctx, "verify_health")
        inc = await self._incident(ctx)
        self._check_service(inc, a.service)
        return sim.health_snapshot(get_scenario(inc.scenario_key), inc.environment, a.check_index,
                                   detected_at=inc.detected_at)

    # -- the only state-changing tool --

    async def _execute_remediation(self, ctx: ToolContext, a: ExecuteRemediationIn) -> dict[str, Any]:
        await asyncio.sleep(self.settings.sim_tool_latency_ms / 1000)
        async with self.audit.transaction() as s:
            approval = await s.get(Approval, a.approval_id)
            problem = _approval_problem(approval, ctx)
            if problem:
                await self.audit.append(
                    s, event_type="policy.execution_blocked", actor_type=ActorType.SYSTEM, actor_id="policy-engine",
                    summary=f"Remediation blocked: {problem}",
                    payload={"approval_id": a.approval_id, "reason": problem},
                    correlation_id=ctx.correlation_id, workflow_id=ctx.workflow_id, incident_id=ctx.incident_id,
                )
                # Commit the audit record of the block, then refuse.
                await self.audit.commit(s)
                raise ApprovalRequiredError(problem)
            assert approval is not None
            key = f"{ctx.workflow_id}:{approval.id}:{approval.params_hash}"
            existing = (await s.execute(
                select(RemediationExecution).where(RemediationExecution.idempotency_key == key)
            )).scalar_one_or_none()
            if existing is not None:
                return {**existing.result, "idempotent_replay": True, "execution_id": existing.id}

            inc = await s.get(Incident, ctx.incident_id, with_for_update=self.db.is_postgres)
            assert inc is not None
            scenario = get_scenario(inc.scenario_key)
            new_env, result = sim.apply_remediation(scenario, inc.environment, RemediationAction(approval.action),
                                                    approval.params, by=f"{approval.decided_by} (approved {approval.id[:8]})")
            inc.environment = new_env
            execution = RemediationExecution(idempotency_key=key, workflow_id=ctx.workflow_id, approval_id=approval.id,
                                             action=approval.action, params=approval.params, result=result)
            s.add(execution)
            try:
                await s.flush()
            except IntegrityError:  # a concurrent executor won the race; return its result
                await s.rollback()
                async with self.db.session() as s2:
                    winner = (await s2.execute(
                        select(RemediationExecution).where(RemediationExecution.idempotency_key == key)
                    )).scalar_one()
                    return {**winner.result, "idempotent_replay": True, "execution_id": winner.id}
            return {**result, "action": approval.action, "params": approval.params, "execution_id": execution.id,
                    "idempotency_key": key, "environment_after": new_env, "idempotent_replay": False}


def _approval_problem(approval: Approval | None, ctx: ToolContext) -> str | None:
    if approval is None:
        return "approval record not found"
    if approval.workflow_id != ctx.workflow_id:
        return "approval belongs to a different workflow"
    if approval.status != ApprovalStatus.APPROVED:
        return f"approval status is '{approval.status}', not 'approved'"
    if params_hash(approval.action, approval.params) != approval.params_hash:
        return "action parameters do not match what was approved"
    if not approval.decided_role or not can_decide(
        Actor(approval.decided_by or "?", "", Role(approval.decided_role)), RiskLevel(approval.risk)
    ):
        return "approver's role is not authorized for this risk level"
    return None


def _fmt_args(args: dict[str, Any]) -> str:
    return ", ".join(f"{k}={v!r}" for k, v in args.items())
