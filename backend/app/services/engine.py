"""Workflow engine: starts, resumes and recovers LangGraph workflows; records human decisions."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command
from sqlalchemy import func, select, update

from app.agent.graph import GraphDeps, build_graph
from app.agent.reasoner import Reasoner
from app.agent.tools import ToolRuntime
from app.audit.log import AuditLog
from app.config import Settings
from app.db.models import Approval, Incident, Workflow, utcnow
from app.db.session import Database
from app.domain.enums import ActorType, ApprovalStatus, RiskLevel, WorkflowStatus
from app.policy.engine import Actor, Permission, can_decide
from app.simulation.scenarios import get_scenario

log = logging.getLogger(__name__)


class DomainError(Exception):
    status_code = 400


class NotFound(DomainError):
    status_code = 404


class Forbidden(DomainError):
    status_code = 403


class Conflict(DomainError):
    status_code = 409


class WorkflowEngine:
    def __init__(self, *, db: Database, audit: AuditLog, tools: ToolRuntime, reasoner: Reasoner,
                 settings: Settings, checkpointer: BaseCheckpointSaver) -> None:
        self.db, self.audit, self.tools, self.reasoner, self.settings = db, audit, tools, reasoner, settings
        self.graph = build_graph(GraphDeps(db, audit, tools, reasoner, settings), checkpointer)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------ incidents / start

    async def create_incident(self, scenario_key: str, actor: Actor, *, start: bool = True) -> tuple[Incident, Workflow | None]:
        if not actor.can(Permission.CREATE_INCIDENT):
            raise Forbidden(f"role '{actor.role.value}' cannot create incidents")
        try:
            scenario = get_scenario(scenario_key)
        except KeyError as exc:
            raise NotFound(str(exc)) from exc
        async with self.audit.transaction() as s:
            n = (await s.execute(select(func.count()).select_from(Incident))).scalar_one()
            now = utcnow().replace(microsecond=0)
            inc = Incident(
                id=f"INC-{1001 + n}", scenario_key=scenario.key, title=scenario.title, service=scenario.service,
                severity=scenario.severity, description=scenario.description,
                detected_at=now - timedelta(minutes=1), created_by=actor.id,
                environment=dict(scenario.initial_env, flags=dict(scenario.initial_env["flags"])),
            )
            s.add(inc)
            await s.flush()
            await self.audit.append(s, event_type="incident.created", actor_type=ActorType.HUMAN, actor_id=actor.id,
                                    summary=f"{inc.id} opened: {inc.title} ({inc.severity}, {inc.service})",
                                    payload={"scenario": scenario.key, "role": actor.role.value},
                                    incident_id=inc.id)
        wf = await self.start_workflow(inc.id, actor) if start else None
        return inc, wf

    async def start_workflow(self, incident_id: str, actor: Actor) -> Workflow:
        if not actor.can(Permission.CREATE_INCIDENT):
            raise Forbidden(f"role '{actor.role.value}' cannot start workflows")
        async with self.audit.transaction() as s:
            inc = await s.get(Incident, incident_id)
            if inc is None:
                raise NotFound(f"incident {incident_id} not found")
            active = (await s.execute(select(Workflow).where(
                Workflow.incident_id == incident_id,
                Workflow.status.notin_([w.value for w in WorkflowStatus if w.terminal])))).scalar_one_or_none()
            if active is not None:
                raise Conflict(f"incident {incident_id} already has an active workflow {active.id}")
            wf = Workflow(incident_id=incident_id, status=WorkflowStatus.PENDING.value, current_step="queued",
                          agent_mode=self.reasoner.name, model=self.reasoner.model, started_by=actor.id)
            s.add(wf)
            await s.flush()
            await self.audit.append(
                s, event_type="workflow.started", actor_type=ActorType.HUMAN, actor_id=actor.id,
                summary=f"Agent workflow started for {incident_id} ({self.reasoner.name}"
                        f"{' / ' + self.reasoner.model if self.reasoner.model else ''})",
                payload={"agent_mode": self.reasoner.name, "model": self.reasoner.model},
                correlation_id=wf.correlation_id, workflow_id=wf.id, incident_id=incident_id)
        self._launch(wf.id, self._initial_state(wf))
        return wf

    @staticmethod
    def _initial_state(wf: Workflow) -> dict[str, Any]:
        return {"workflow_id": wf.id, "incident_id": wf.incident_id, "correlation_id": wf.correlation_id,
                "rejected": [], "proposal_index": 0}

    # ------------------------------------------------------------------ approvals

    async def decide(self, approval_id: str, actor: Actor, approve: bool, reason: str | None) -> Approval:
        async with self.audit.transaction() as s:
            approval = await s.get(Approval, approval_id)
            if approval is None:
                raise NotFound(f"approval {approval_id} not found")
            risk = RiskLevel(approval.risk)
            if not can_decide(actor, risk):
                await self.audit.append(
                    s, event_type="approval.denied", actor_type=ActorType.HUMAN, actor_id=actor.id,
                    summary=f"{actor.id} ({actor.role.value}) is not authorized to decide a {risk.value}-risk action",
                    payload={"approval_id": approval_id, "role": actor.role.value, "risk": risk.value},
                    correlation_id=approval.correlation_id, workflow_id=approval.workflow_id,
                    incident_id=approval.incident_id)
                await self.audit.commit(s)
                raise Forbidden(f"role '{actor.role.value}' cannot decide {risk.value}-risk actions "
                                f"(requires {', '.join(approval.required_roles) or 'nobody'})")
            if not approve and not (reason and reason.strip()):
                raise DomainError("a reason is required when rejecting")
            # Compare-and-set: only a pending approval can be decided, exactly once.
            res = await s.execute(
                update(Approval).where(Approval.id == approval_id, Approval.status == ApprovalStatus.PENDING.value)
                .values(status=(ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED).value,
                        decided_by=actor.id, decided_role=actor.role.value, decided_at=utcnow(),
                        decision_reason=(reason or "").strip() or None)
            )
            if res.rowcount != 1:
                raise Conflict(f"approval {approval_id} is already {approval.status}")
            await self.audit.append(
                s, event_type="approval.approved" if approve else "approval.rejected", actor_type=ActorType.HUMAN,
                actor_id=actor.id,
                summary=f"{actor.id} ({actor.role.value}) {'approved' if approve else 'rejected'} "
                        f"{approval.action} {approval.params}" + (f": {reason}" if reason else ""),
                payload={"approval_id": approval_id, "action": approval.action, "params": approval.params,
                         "params_hash": approval.params_hash, "risk": approval.risk, "role": actor.role.value,
                         "reason": reason},
                correlation_id=approval.correlation_id, workflow_id=approval.workflow_id,
                incident_id=approval.incident_id)
            # Reflect the decision immediately; the resumed graph continues from here.
            wf = await s.get(Workflow, approval.workflow_id)
            if wf is not None and wf.status == WorkflowStatus.AWAITING_APPROVAL.value:
                nxt, step = ((WorkflowStatus.EXECUTING, "execute") if approve
                             else (WorkflowStatus.INVESTIGATING, "analyze"))
                wf.status, wf.current_step = nxt.value, step
                await self.audit.append(
                    s, event_type="workflow.status", actor_type=ActorType.SYSTEM, actor_id="workflow-engine",
                    summary=f"Workflow → {nxt.value} ({step})", payload={"status": nxt.value, "step": step},
                    correlation_id=wf.correlation_id, workflow_id=wf.id, incident_id=wf.incident_id)
        async with self.db.session() as s:
            approval = await s.get(Approval, approval_id)
            assert approval is not None
        self._launch(approval.workflow_id, Command(resume={"approval_id": approval_id}))
        return approval

    # ------------------------------------------------------------------ execution

    def _launch(self, workflow_id: str, payload: Any) -> None:
        task = asyncio.create_task(self._drive(workflow_id, payload), name=f"workflow:{workflow_id}")
        self._tasks[workflow_id] = task
        task.add_done_callback(lambda t: self._tasks.pop(workflow_id, None) if self._tasks.get(workflow_id) is t else None)

    async def _drive(self, workflow_id: str, payload: Any) -> None:
        lock = self._locks.setdefault(workflow_id, asyncio.Lock())
        async with lock:
            config = {"configurable": {"thread_id": workflow_id}, "recursion_limit": 60}
            try:
                await self.graph.ainvoke(payload, config)
            except asyncio.CancelledError:
                raise  # shutdown: the checkpoint lets recover() pick this up on the next start
            except Exception as exc:  # noqa: BLE001 - convert any crash into a safe, audited terminal state
                log.exception("workflow %s crashed", workflow_id)
                await self._fail_safe(workflow_id, f"{type(exc).__name__}: {exc}")

    async def _fail_safe(self, workflow_id: str, error: str) -> None:
        async with self.audit.transaction() as s:
            wf = await s.get(Workflow, workflow_id)
            if wf is None or WorkflowStatus(wf.status).terminal:
                return
            wf.status, wf.error, wf.completed_at, wf.current_step = (
                WorkflowStatus.FAILED_SAFE.value, error, utcnow(), "failed")
            wf.outcome = {"status": "failed_safe", "result": "failed_safe", "reason": error}
            await s.execute(update(Approval).where(
                Approval.workflow_id == workflow_id, Approval.status == ApprovalStatus.PENDING.value
            ).values(status=ApprovalStatus.SUPERSEDED.value))
            await self.audit.append(s, event_type="workflow.failed", actor_type=ActorType.SYSTEM,
                                    actor_id="workflow-engine", summary=f"Workflow failed safe: {error}",
                                    payload={"error": error}, correlation_id=wf.correlation_id,
                                    workflow_id=wf.id, incident_id=wf.incident_id)

    async def recover(self) -> list[str]:
        """Resume every non-terminal workflow from its last checkpoint (called on startup)."""
        resumed: list[str] = []
        async with self.db.session() as s:
            wfs = (await s.execute(select(Workflow).where(
                Workflow.status.notin_([w.value for w in WorkflowStatus if w.terminal])))).scalars().all()
        for wf in wfs:
            config = {"configurable": {"thread_id": wf.id}}
            snapshot = await self.graph.aget_state(config)
            if not snapshot.values:
                payload: Any = self._initial_state(wf)  # crashed before the first checkpoint
                action = "restarted from the beginning"
            elif snapshot.interrupts or "await_approval" in (snapshot.next or ()):
                approval_id = snapshot.values.get("approval_id")
                async with self.db.session() as s:
                    approval = await s.get(Approval, approval_id) if approval_id else None
                if approval is not None and approval.status == ApprovalStatus.PENDING.value:
                    continue  # still waiting for a human; nothing to do
                payload, action = Command(resume={"approval_id": approval_id}), "resumed with recorded decision"
            elif snapshot.next:
                payload, action = None, f"resumed at {', '.join(snapshot.next)}"
            else:
                payload, action = None, "re-entered after final checkpoint"
            await self.audit.record(event_type="workflow.recovered", actor_type=ActorType.SYSTEM,
                                    actor_id="workflow-engine", summary=f"Recovered after restart: {action}",
                                    payload={"previous_status": wf.status, "next": list(snapshot.next or ())},
                                    correlation_id=wf.correlation_id, workflow_id=wf.id, incident_id=wf.incident_id)
            if payload is None and not snapshot.next:
                await self._fail_safe(wf.id, "workflow finished without a recorded terminal status")
                continue
            self._launch(wf.id, payload)
            resumed.append(wf.id)
        return resumed

    async def wait_idle(self, timeout: float = 30.0) -> None:
        """Wait until no workflow task is running (tests, graceful shutdown)."""
        deadline = asyncio.get_running_loop().time() + timeout
        while self._tasks:
            if asyncio.get_running_loop().time() > deadline:
                raise TimeoutError(f"workflows still running: {list(self._tasks)}")
            await asyncio.gather(*list(self._tasks.values()), return_exceptions=True)

    async def shutdown(self) -> None:
        for t in list(self._tasks.values()):
            t.cancel()
        await asyncio.gather(*list(self._tasks.values()), return_exceptions=True)
