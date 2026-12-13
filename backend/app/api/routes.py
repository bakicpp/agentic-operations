from __future__ import annotations

import asyncio
import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import String, cast, func, or_, select
from sse_starlette.sse import EventSourceResponse

from app.api.deps import container, current_actor
from app.api.schemas import (
    ApprovalOut,
    AuditEventOut,
    AuditPage,
    CreateIncidentIn,
    DecisionIn,
    IncidentDetail,
    IncidentOut,
    IncidentSummary,
    WorkflowOut,
)
from app.audit.log import serialize
from app.container import Container
from app.db.models import Approval, AuditEvent, Incident, Workflow
from app.domain.enums import ApprovalStatus, WorkflowStatus
from app.policy.engine import (
    ACTION_CATALOG,
    ACTORS,
    POLICY_VERSION,
    ROLE_PERMISSIONS,
    TOOL_ALLOWLIST,
    Actor,
)
from app.simulation.scenarios import SCENARIOS

router = APIRouter(prefix="/api")
C = Annotated[Container, Depends(container)]
Who = Annotated[Actor, Depends(current_actor)]


@router.get("/health")
async def health(c: C) -> dict[str, Any]:
    return {"status": "ok", "agent_mode": c.reasoner.name, "model": c.reasoner.model}


@router.get("/meta")
async def meta(c: C) -> dict[str, Any]:
    return {
        "agent": {"mode": c.reasoner.name, "model": c.reasoner.model},
        "policy_version": POLICY_VERSION,
        "actors": [{"id": a.id, "name": a.name, "role": a.role.value} for a in ACTORS.values()],
        "roles": {r.value: sorted(p) for r, p in ROLE_PERMISSIONS.items()},
        "actions": [{"action": s.action.value, "risk": s.risk.value, "description": s.description,
                     "reversible": s.reversible} for s in ACTION_CATALOG.values()],
        "tool_allowlist": {phase.value: sorted(tools) for phase, tools in TOOL_ALLOWLIST.items()},
        "scenarios": [{"key": s.key, "title": s.title, "service": s.service, "severity": s.severity,
                       "description": s.description} for s in SCENARIOS.values()],
    }


# ----------------------------------------------------------------------------------- incidents

@router.post("/incidents", status_code=201)
async def create_incident(body: CreateIncidentIn, c: C, actor: Who) -> IncidentSummary:
    inc, wf = await c.engine.create_incident(body.scenario_key, actor)
    return IncidentSummary(incident=IncidentOut.model_validate(inc),
                           workflow=WorkflowOut.model_validate(wf) if wf else None, pending_approvals=0)


@router.get("/incidents")
async def list_incidents(c: C, _: Who, limit: int = Query(50, ge=1, le=200)) -> list[IncidentSummary]:
    async with c.db.session() as s:
        incidents = (await s.execute(select(Incident).order_by(Incident.created_at.desc()).limit(limit))).scalars().all()
        ids = [i.id for i in incidents]
        wfs = (await s.execute(select(Workflow).where(Workflow.incident_id.in_(ids))
                               .order_by(Workflow.created_at))).scalars().all()
        pending = dict((await s.execute(
            select(Approval.incident_id, func.count()).where(
                Approval.incident_id.in_(ids), Approval.status == ApprovalStatus.PENDING.value)
            .group_by(Approval.incident_id))).all())
    latest: dict[str, Workflow] = {w.incident_id: w for w in wfs}
    return [IncidentSummary(incident=IncidentOut.model_validate(i),
                            workflow=WorkflowOut.model_validate(latest[i.id]) if i.id in latest else None,
                            pending_approvals=pending.get(i.id, 0)) for i in incidents]


@router.get("/incidents/{incident_id}")
async def get_incident(incident_id: str, c: C, _: Who) -> IncidentDetail:
    async with c.db.session() as s:
        inc = await s.get(Incident, incident_id)
        if inc is None:
            raise HTTPException(404, f"incident {incident_id} not found")
        wfs = (await s.execute(select(Workflow).where(Workflow.incident_id == incident_id)
                               .order_by(Workflow.created_at))).scalars().all()
        approvals = (await s.execute(select(Approval).where(Approval.incident_id == incident_id)
                                     .order_by(Approval.requested_at))).scalars().all()
    return IncidentDetail(incident=IncidentOut.model_validate(inc),
                          workflow=WorkflowOut.model_validate(wfs[-1]) if wfs else None,
                          workflows=[WorkflowOut.model_validate(w) for w in wfs],
                          approvals=[ApprovalOut.model_validate(a) for a in approvals])


@router.post("/incidents/{incident_id}/workflows", status_code=201)
async def restart_workflow(incident_id: str, c: C, actor: Who) -> WorkflowOut:
    wf = await c.engine.start_workflow(incident_id, actor)
    return WorkflowOut.model_validate(wf)


@router.get("/workflows/{workflow_id}/events")
async def workflow_events(workflow_id: str, c: C, _: Who) -> list[AuditEventOut]:
    async with c.db.session() as s:
        rows = (await s.execute(select(AuditEvent).where(AuditEvent.workflow_id == workflow_id)
                                .order_by(AuditEvent.seq))).scalars().all()
    return [AuditEventOut(**serialize(e)) for e in rows]


# ----------------------------------------------------------------------------------- approvals

@router.get("/approvals")
async def list_approvals(c: C, _: Who, status: str | None = Query(None)) -> list[ApprovalOut]:
    async with c.db.session() as s:
        q = select(Approval).order_by(Approval.requested_at.desc()).limit(200)
        if status:
            q = q.where(Approval.status == status)
        rows = (await s.execute(q)).scalars().all()
    return [ApprovalOut.model_validate(a) for a in rows]


@router.post("/approvals/{approval_id}/decision")
async def decide(approval_id: str, body: DecisionIn, c: C, actor: Who) -> ApprovalOut:
    approval = await c.engine.decide(approval_id, actor, body.decision == "approve", body.reason)
    return ApprovalOut.model_validate(approval)


# ----------------------------------------------------------------------------------- audit

@router.get("/audit")
async def search_audit(
    c: C, _: Who,
    q: str | None = Query(None, max_length=200),
    event_type: str | None = Query(None, max_length=48, description="exact type or prefix ending in '.'"),
    actor_type: str | None = None,
    actor_id: str | None = None,
    correlation_id: str | None = None,
    incident_id: str | None = None,
    before: int | None = Query(None, description="return events with seq < before (pagination)"),
    limit: int = Query(100, ge=1, le=500),
) -> AuditPage:
    stmt = select(AuditEvent).order_by(AuditEvent.seq.desc()).limit(limit + 1)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(AuditEvent.summary.ilike(like), AuditEvent.event_type.ilike(like),
                              AuditEvent.actor_id.ilike(like), AuditEvent.incident_id.ilike(like),
                              cast(AuditEvent.payload, String).ilike(like)))
    if event_type:
        stmt = stmt.where(AuditEvent.event_type.startswith(event_type) if event_type.endswith(".")
                          else AuditEvent.event_type == event_type)
    for col, val in ((AuditEvent.actor_type, actor_type), (AuditEvent.actor_id, actor_id),
                     (AuditEvent.correlation_id, correlation_id), (AuditEvent.incident_id, incident_id)):
        if val:
            stmt = stmt.where(col == val)
    if before:
        stmt = stmt.where(AuditEvent.seq < before)
    async with c.db.session() as s:
        rows = (await s.execute(stmt)).scalars().all()
    more = len(rows) > limit
    rows = rows[:limit]
    return AuditPage(items=[AuditEventOut(**serialize(e)) for e in rows],
                     next_before=rows[-1].seq if more and rows else None)


@router.get("/audit/verify")
async def verify_audit(c: C, _: Who) -> dict[str, Any]:
    return await c.audit.verify_chain()


# ----------------------------------------------------------------------------------- overview

@router.get("/overview")
async def overview(c: C, _: Who) -> dict[str, Any]:
    async with c.db.session() as s:
        by_status = dict((await s.execute(select(Workflow.status, func.count()).group_by(Workflow.status))).all())
        totals = (await s.execute(select(
            func.coalesce(func.sum(Workflow.llm_calls), 0), func.coalesce(func.sum(Workflow.llm_input_tokens), 0),
            func.coalesce(func.sum(Workflow.llm_output_tokens), 0), func.coalesce(func.sum(Workflow.llm_latency_ms), 0),
            func.coalesce(func.sum(Workflow.tool_calls), 0), func.coalesce(func.sum(Workflow.tool_errors), 0),
        ))).one()
        tool_latency = (await s.execute(select(func.avg(AuditEvent.latency_ms), func.max(AuditEvent.latency_ms))
                                        .where(AuditEvent.event_type == "tool.completed"))).one()
        pending = (await s.execute(select(Approval).where(Approval.status == ApprovalStatus.PENDING.value)
                                   .order_by(Approval.requested_at))).scalars().all()
        resolved = (await s.execute(select(Workflow.created_at, Workflow.completed_at)
                                    .where(Workflow.status == WorkflowStatus.RESOLVED.value))).all()
    durations = [(b - a).total_seconds() for a, b in resolved if a and b]
    llm_calls, tin, tout, llm_ms, tcalls, terrs = totals
    return {
        "workflows_by_status": by_status,
        "active": sum(v for k, v in by_status.items() if not WorkflowStatus(k).terminal),
        "pending_approvals": [ApprovalOut.model_validate(a).model_dump(mode="json") for a in pending],
        "agent": {
            "mode": c.reasoner.name, "model": c.reasoner.model, "llm_calls": llm_calls, "input_tokens": tin,
            "output_tokens": tout, "avg_llm_latency_ms": round(llm_ms / llm_calls, 1) if llm_calls else None,
        },
        "tools": {"calls": tcalls, "errors": terrs,
                  "avg_latency_ms": round(tool_latency[0], 1) if tool_latency[0] else None,
                  "max_latency_ms": round(tool_latency[1], 1) if tool_latency[1] else None},
        "mean_time_to_resolve_s": round(sum(durations) / len(durations), 1) if durations else None,
    }


# ----------------------------------------------------------------------------------- live stream

@router.get("/stream")
async def stream(request: Request, c: C, _: Who, workflow_id: str | None = None,
                 after: int | None = Query(None, description="replay events with seq > after")) -> EventSourceResponse:
    """Server-Sent Events of committed audit events. Supports resume via Last-Event-ID."""
    last_event_id = request.headers.get("last-event-id")
    start_after = int(last_event_id) if last_event_id and last_event_id.isdigit() else after

    def matches(ev: dict[str, Any]) -> bool:
        return workflow_id is None or ev["workflow_id"] == workflow_id

    async def gen():
        async with c.bus.subscribe() as queue:  # subscribe first so nothing falls between replay and live
            last_sent = start_after or 0
            if start_after is not None:
                async with c.db.session() as s:
                    stmt = select(AuditEvent).where(AuditEvent.seq > start_after).order_by(AuditEvent.seq).limit(1000)
                    if workflow_id:
                        stmt = stmt.where(AuditEvent.workflow_id == workflow_id)
                    for e in (await s.execute(stmt)).scalars():
                        last_sent = e.seq
                        yield {"id": str(e.seq), "event": "audit", "data": json.dumps(serialize(e))}
            while True:
                if await request.is_disconnected():
                    return
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=15)
                except TimeoutError:
                    continue
                if ev["seq"] <= last_sent or not matches(ev):
                    continue
                last_sent = ev["seq"]
                yield {"id": str(ev["seq"]), "event": "audit", "data": json.dumps(ev)}

    return EventSourceResponse(gen(), ping=10)
