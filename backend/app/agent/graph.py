"""The incident workflow as a LangGraph state machine.

    analyze ──► policy_gate ──► await_approval ──► execute ──► verify ──► finalize
       ▲             │  denied        │ rejected                  │ degraded
       └─────────────┴────────────────┴───────────────────────────┘   (bounded by max_proposals)

* ``analyze`` is the only node where a model reasons, and it only has read-only tools.
* ``policy_gate`` validates the proposal against code-defined policy and opens an approval record.
* ``await_approval`` suspends the graph with ``interrupt()``. The checkpoint is persisted, so the
  process can stop and the workflow resumes when a human decides. On resume, the decision is
  read from the database (the source of truth), never from the resume payload.
* ``execute`` calls ``execute_remediation``, which independently re-validates the approval.
* Every node writes its status transitions and results to the audit log.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from sqlalchemy import select, update

from app.agent.reasoner import AnalysisRequest, Reasoner, ReasoningError
from app.agent.tools import ToolContext, ToolRuntime
from app.audit.log import AuditLog
from app.config import Settings
from app.db.models import Approval, Incident, Workflow, utcnow
from app.db.session import Database
from app.domain.enums import ActorType, ApprovalStatus, ToolPhase, WorkflowStatus
from app.domain.models import RejectedProposal, RemediationProposal
from app.policy.engine import evaluate_proposal
from app.simulation.scenarios import get_scenario


class WorkflowState(TypedDict, total=False):
    workflow_id: str
    incident_id: str
    correlation_id: str
    diagnosis: dict[str, Any] | None
    proposal: dict[str, Any] | None
    proposal_index: int
    rejected: list[dict[str, Any]]
    note: str | None
    approval_id: str | None
    execution: dict[str, Any] | None
    verification: dict[str, Any] | None
    final_status: str | None
    final_reason: str | None


@dataclass
class GraphDeps:
    db: Database
    audit: AuditLog
    tools: ToolRuntime
    reasoner: Reasoner
    settings: Settings


def build_graph(deps: GraphDeps, checkpointer: BaseCheckpointSaver | None):
    db, audit, settings = deps.db, deps.audit, deps.settings
    agent_actor = f"agent:{deps.reasoner.model or deps.reasoner.name}"

    def base(state: WorkflowState) -> dict[str, Any]:
        return {"correlation_id": state["correlation_id"], "workflow_id": state["workflow_id"],
                "incident_id": state["incident_id"]}

    async def set_status(state: WorkflowState, status: WorkflowStatus, step: str, **fields: Any) -> None:
        async with audit.transaction() as s:
            wf = await s.get(Workflow, state["workflow_id"])
            assert wf is not None
            changed = wf.status != status.value
            wf.status, wf.current_step = status.value, step
            for k, v in fields.items():
                setattr(wf, k, v)
            if changed:
                await audit.append(s, event_type="workflow.status", actor_type=ActorType.SYSTEM,
                                   actor_id="workflow-engine", summary=f"Workflow → {status.value} ({step})",
                                   payload={"status": status.value, "step": step}, **base(state))

    def ctx(state: WorkflowState, phase: ToolPhase) -> ToolContext:
        return ToolContext(state["workflow_id"], state["incident_id"], state["correlation_id"], phase)

    def give_up_or_retry(state: WorkflowState, rejected: list[dict[str, Any]], note: str) -> dict[str, Any]:
        if state.get("proposal_index", 0) >= settings.max_proposals:
            return {"rejected": rejected, "note": note, "final_status": WorkflowStatus.ESCALATED.value,
                    "final_reason": f"{note} Proposal budget ({settings.max_proposals}) exhausted; handing off to on-call."}
        return {"rejected": rejected, "note": note, "final_status": None}

    # ------------------------------------------------------------------------------------- nodes

    async def analyze(state: WorkflowState) -> dict[str, Any]:
        await set_status(state, WorkflowStatus.INVESTIGATING, "analyze")
        async with db.session() as s:
            inc = await s.get(Incident, state["incident_id"])
            assert inc is not None
        incident = {"id": inc.id, "title": inc.title, "service": inc.service, "severity": inc.severity,
                    "description": inc.description, "detected_at": inc.detected_at.isoformat()}
        req = AnalysisRequest(
            incident=incident, prior_diagnosis=state.get("diagnosis"),
            rejected=[RejectedProposal.model_validate(r) for r in state.get("rejected", [])],
            note=state.get("note"),
        )

        async def call_tool(name: str, args: dict[str, Any]):
            return await deps.tools.call(ctx(state, ToolPhase.INVESTIGATE), name, args)

        async def emit(event_type: str, summary: str, payload: dict[str, Any], latency_ms: float | None = None) -> None:
            await audit.record(event_type=event_type, actor_type=ActorType.AGENT, actor_id=agent_actor,
                               summary=summary, payload=payload, latency_ms=latency_ms, **base(state))

        try:
            diagnosis, usage = await deps.reasoner.analyze(req, call_tool, emit)
        except ReasoningError as exc:
            await emit("agent.error", f"Reasoning failed: {exc}", {"error": str(exc)})
            return {"final_status": WorkflowStatus.FAILED_SAFE.value, "final_reason": f"Reasoning failed: {exc}"}

        index = state.get("proposal_index", 0) + (1 if diagnosis.proposal else 0)
        async with audit.transaction() as s:
            wf = await s.get(Workflow, state["workflow_id"])
            assert wf is not None
            wf.diagnosis = diagnosis.model_dump(mode="json")
            wf.proposal_count = index
            wf.llm_calls += usage.llm_calls
            wf.llm_input_tokens += usage.input_tokens
            wf.llm_output_tokens += usage.output_tokens
            wf.llm_latency_ms += usage.latency_ms
            await audit.append(
                s, event_type="agent.diagnosis", actor_type=ActorType.AGENT, actor_id=agent_actor,
                summary=f"Root cause ({diagnosis.confidence:.0%}): {diagnosis.root_cause}",
                payload={"diagnosis": diagnosis.model_dump(mode="json"), "usage": usage.__dict__}, **base(state))
            if diagnosis.proposal:
                p = diagnosis.proposal
                await audit.append(
                    s, event_type="agent.proposal", actor_type=ActorType.AGENT, actor_id=agent_actor,
                    summary=f"Proposes {p.action.value} {p.params()}",
                    payload={"proposal": p.model_dump(mode="json"), "proposal_index": index}, **base(state))
        if diagnosis.proposal is None:
            return {"diagnosis": diagnosis.model_dump(mode="json"), "proposal": None,
                    "final_status": WorkflowStatus.ESCALATED.value,
                    "final_reason": diagnosis.no_action_reason or "Agent found no safe remediation."}
        return {"diagnosis": diagnosis.model_dump(mode="json"), "proposal": diagnosis.proposal.model_dump(mode="json"),
                "proposal_index": index, "final_status": None, "approval_id": None}

    async def policy_gate(state: WorkflowState) -> dict[str, Any]:
        proposal = RemediationProposal.model_validate(state["proposal"])
        async with db.session() as s:
            inc = await s.get(Incident, state["incident_id"])
            assert inc is not None
        known_versions = {d.version for d in get_scenario(inc.scenario_key).deployments if d.version}
        decision = evaluate_proposal(proposal, incident_service=inc.service, environment=inc.environment,
                                     known_versions=known_versions)
        await audit.record(
            event_type="policy.evaluated", actor_type=ActorType.SYSTEM, actor_id="policy-engine",
            summary=(f"{proposal.action.value}: risk={decision.risk.value}, "
                     + ("approval required from " + "/".join(r.value for r in decision.approver_roles)
                        if decision.allowed else "DENIED: " + "; ".join(decision.reasons))),
            payload={"proposal": proposal.model_dump(mode="json"), "decision": decision.as_dict()}, **base(state))

        if not decision.allowed:
            rejected = state.get("rejected", []) + [RejectedProposal(
                action=proposal.action, params=proposal.params(), reason="; ".join(decision.reasons), by="policy",
            ).model_dump(mode="json")]
            return give_up_or_retry(state, rejected, "The previous proposal was denied by policy.")

        index = state["proposal_index"]
        async with audit.transaction() as s:
            existing = (await s.execute(select(Approval).where(
                Approval.workflow_id == state["workflow_id"], Approval.proposal_index == index))).scalar_one_or_none()
            if existing is None:
                existing = Approval(
                    workflow_id=state["workflow_id"], incident_id=state["incident_id"],
                    correlation_id=state["correlation_id"], proposal_index=index, action=proposal.action.value,
                    params=proposal.params(), params_hash=proposal.fingerprint(), risk=decision.risk.value,
                    required_roles=[r.value for r in decision.approver_roles], rationale=proposal.rationale,
                    expected_outcome=proposal.expected_outcome, status=ApprovalStatus.PENDING.value,
                )
                s.add(existing)
                await s.flush()
                await audit.append(
                    s, event_type="approval.requested", actor_type=ActorType.SYSTEM, actor_id="workflow-engine",
                    summary=f"Approval requested: {proposal.action.value} {proposal.params()} "
                            f"(risk {decision.risk.value})",
                    payload={"approval_id": existing.id, "action": proposal.action.value, "params": proposal.params(),
                             "risk": decision.risk.value, "required_roles": existing.required_roles,
                             "params_hash": existing.params_hash}, **base(state))
            approval_id = existing.id
        await set_status(state, WorkflowStatus.AWAITING_APPROVAL, "await_approval")
        return {"approval_id": approval_id, "final_status": None}

    async def await_approval(state: WorkflowState) -> dict[str, Any]:
        # Suspends here until a human decides; the checkpoint survives process restarts.
        interrupt({"approval_id": state["approval_id"], "reason": "human approval required"})
        async with db.session() as s:
            approval = await s.get(Approval, state["approval_id"])
            assert approval is not None
        if approval.status == ApprovalStatus.APPROVED:
            return {"final_status": None, "note": None}
        if approval.status == ApprovalStatus.REJECTED:
            rejected = state.get("rejected", []) + [RejectedProposal(
                action=approval.action, params=approval.params,
                reason=approval.decision_reason or "rejected without reason", by=approval.decided_by or "unknown",
            ).model_dump(mode="json")]
            return give_up_or_retry(
                state, rejected,
                f"A human approver ({approval.decided_by}) rejected the previous proposal: "
                f"{approval.decision_reason or 'no reason given'}. Propose a different remediation or none.")
        # Still pending (spurious resume): wait again.
        return {"final_status": "__wait__"}

    async def execute(state: WorkflowState) -> dict[str, Any]:
        await set_status(state, WorkflowStatus.EXECUTING, "execute")
        result = await deps.tools.call(ctx(state, ToolPhase.EXECUTE), "execute_remediation",
                                       {"approval_id": state["approval_id"]})
        if not result.ok:
            return {"final_status": WorkflowStatus.FAILED_SAFE.value,
                    "final_reason": f"Remediation execution failed: {result.error}. No further automated action."}
        return {"execution": result.data, "final_status": None}

    async def verify(state: WorkflowState) -> dict[str, Any]:
        await set_status(state, WorkflowStatus.VERIFYING, "verify")
        async with db.session() as s:
            inc = await s.get(Incident, state["incident_id"])
            assert inc is not None
        statuses: list[str] = []
        last: dict[str, Any] | None = None
        for i in range(settings.verify_checks):
            if i:
                await asyncio.sleep(settings.verify_interval_s)
            r = await deps.tools.call(ctx(state, ToolPhase.VERIFY), "verify_health",
                                      {"service": inc.service, "check_index": i})
            if not r.ok:
                statuses.append("unknown")
                continue
            last = r.data
            statuses.append(r.data["status"])
        if statuses and all(s == "healthy" for s in statuses):
            overall = "healthy"
        elif "degraded" in statuses or not last:
            overall = "degraded"
        else:
            overall = "at_risk"
        verification = {"overall": overall, "checks": statuses, "last": last}
        await audit.record(event_type="verification.result", actor_type=ActorType.SYSTEM, actor_id="workflow-engine",
                           summary=f"Post-remediation health: {overall} ({', '.join(statuses)})",
                           payload=verification, **base(state))
        if overall == "healthy":
            return {"verification": verification, "final_status": WorkflowStatus.RESOLVED.value,
                    "final_reason": "Remediation executed and all health checks pass."}
        if overall == "at_risk":
            warn = "; ".join((last or {}).get("warnings", [])) or "residual risk"
            return {"verification": verification, "final_status": WorkflowStatus.RESOLVED.value,
                    "final_reason": f"Mitigated: SLOs restored but {warn}. Follow-up required."}
        rejected = state.get("rejected", []) + [RejectedProposal(
            action=state["proposal"]["action"], params=RemediationProposal.model_validate(state["proposal"]).params(),
            reason="executed but service health remained degraded", by="verification",
        ).model_dump(mode="json")]
        out = give_up_or_retry(state, rejected,
                               "The previous remediation was executed but health checks still fail. "
                               "Re-examine the evidence; the root cause may be different.")
        return {"verification": verification, **out}

    async def finalize(state: WorkflowState) -> dict[str, Any]:
        status = WorkflowStatus(state.get("final_status") or WorkflowStatus.ESCALATED.value)
        reason = state.get("final_reason") or ""
        verification = state.get("verification") or {}
        result = ("mitigated" if status is WorkflowStatus.RESOLVED and verification.get("overall") == "at_risk"
                  else status.value)
        outcome = {
            "status": status.value, "result": result, "reason": reason,
            "diagnosis": state.get("diagnosis"), "execution": state.get("execution"),
            "verification": verification or None, "rejected": state.get("rejected", []),
            "proposals": state.get("proposal_index", 0),
        }
        async with audit.transaction() as s:
            await s.execute(update(Approval).where(
                Approval.workflow_id == state["workflow_id"], Approval.status == ApprovalStatus.PENDING.value
            ).values(status=ApprovalStatus.SUPERSEDED.value))
            wf = await s.get(Workflow, state["workflow_id"])
            assert wf is not None
            wf.status, wf.current_step, wf.outcome, wf.completed_at = status.value, "done", outcome, utcnow()
            if status is WorkflowStatus.FAILED_SAFE:
                wf.error = reason
            await audit.append(s, event_type="workflow.completed", actor_type=ActorType.SYSTEM,
                               actor_id="workflow-engine", summary=f"Workflow {status.value}: {reason}",
                               payload=outcome, **base(state))
        return {}

    # ------------------------------------------------------------------------------------- edges

    def after_analyze(state: WorkflowState) -> Literal["policy_gate", "finalize"]:
        return "finalize" if state.get("final_status") else "policy_gate"

    def after_policy(state: WorkflowState) -> Literal["await_approval", "analyze", "finalize"]:
        if state.get("final_status"):
            return "finalize"
        return "await_approval" if state.get("approval_id") else "analyze"

    def after_approval(state: WorkflowState) -> Literal["execute", "analyze", "finalize", "await_approval"]:
        fs = state.get("final_status")
        if fs == "__wait__":
            return "await_approval"
        if fs:
            return "finalize"
        rejected_now = state.get("note") is not None
        return "analyze" if rejected_now else "execute"

    def after_execute(state: WorkflowState) -> Literal["verify", "finalize"]:
        return "finalize" if state.get("final_status") else "verify"

    def after_verify(state: WorkflowState) -> Literal["analyze", "finalize"]:
        return "finalize" if state.get("final_status") else "analyze"

    g = StateGraph(WorkflowState)
    g.add_node("analyze", analyze)
    g.add_node("policy_gate", policy_gate)
    g.add_node("await_approval", await_approval)
    g.add_node("execute", execute)
    g.add_node("verify", verify)
    g.add_node("finalize", finalize)
    g.add_edge(START, "analyze")
    g.add_conditional_edges("analyze", after_analyze)
    g.add_conditional_edges("policy_gate", after_policy)
    g.add_conditional_edges("await_approval", after_approval)
    g.add_conditional_edges("execute", after_execute)
    g.add_conditional_edges("verify", after_verify)
    g.add_edge("finalize", END)
    return g.compile(checkpointer=checkpointer)
