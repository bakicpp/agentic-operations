from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.agent.tools import ToolContext
from app.db.models import Approval, AuditEvent, Incident, RemediationExecution, Workflow
from app.domain.enums import ActorType, ToolPhase
from app.domain.models import params_hash
from tests.helpers import pending_approval, wait_for_status


async def _incident_and_workflow(c, actors, scenario="orders-db-pool-exhaustion"):
    inc, wf = await c.engine.create_incident(scenario, actors["operator"])
    await wait_for_status(c, wf.id, "awaiting_approval")
    return inc, wf


def _ctx(wf, phase):
    return ToolContext(wf.id, wf.incident_id, wf.correlation_id, phase)


async def test_execute_not_allowlisted_in_investigation_phase(c, actors):
    _, wf = await _incident_and_workflow(c, actors)
    a = await pending_approval(c, wf.id)
    r = await c.tools.call(_ctx(wf, ToolPhase.INVESTIGATE), "execute_remediation", {"approval_id": a.id})
    assert not r.ok and "not permitted" in r.error
    async with c.db.session() as s:
        assert (await s.execute(select(RemediationExecution))).first() is None
        denied = (await s.execute(select(AuditEvent).where(AuditEvent.event_type == "policy.tool_denied"))).scalars().all()
    assert len(denied) == 1


async def test_execute_without_approval_is_blocked_by_the_tool_itself(c, actors):
    inc, wf = await _incident_and_workflow(c, actors)
    a = await pending_approval(c, wf.id)  # still pending
    r = await c.tools.call(_ctx(wf, ToolPhase.EXECUTE), "execute_remediation", {"approval_id": a.id})
    assert not r.ok and "not 'approved'" in r.error
    async with c.db.session() as s:
        assert (await s.get(Incident, inc.id)).environment["replicas"] == 6
        blocked = (await s.execute(select(AuditEvent).where(AuditEvent.event_type == "policy.execution_blocked"))).scalars().all()
    assert len(blocked) == 1


async def test_tampered_parameters_are_refused(c, actors):
    inc, wf = await _incident_and_workflow(c, actors)
    a = await pending_approval(c, wf.id)
    # Simulate a parameter swap after approval (e.g. a compromised component).
    async with c.db.session() as s:
        row = await s.get(Approval, a.id)
        row.status, row.decided_by, row.decided_role = "approved", "alex.approver", "approver"
        row.params = {**row.params, "replicas": 18}
        await s.commit()
    r = await c.tools.call(_ctx(wf, ToolPhase.EXECUTE), "execute_remediation", {"approval_id": a.id})
    assert not r.ok and "do not match" in r.error


async def test_approval_from_other_workflow_is_refused(c, actors):
    _, wf1 = await _incident_and_workflow(c, actors)
    _, wf2 = await _incident_and_workflow(c, actors, "inventory-memory-leak")
    a1 = await pending_approval(c, wf1.id)
    r = await c.tools.call(_ctx(wf2, ToolPhase.EXECUTE), "execute_remediation", {"approval_id": a1.id})
    assert not r.ok and "different workflow" in r.error


async def test_execution_is_idempotent_under_concurrency(c, actors):
    inc, wf = await _incident_and_workflow(c, actors)
    a = await pending_approval(c, wf.id)
    c.engine._launch = lambda *args, **kw: None  # keep the graph out of it; drive the tool directly
    await c.engine.decide(a.id, actors["approver"], True, None)
    ctx = _ctx(wf, ToolPhase.EXECUTE)
    results = await asyncio.gather(*(c.tools.call(ctx, "execute_remediation", {"approval_id": a.id}) for _ in range(4)))
    assert all(r.ok for r in results)
    assert sum(1 for r in results if not r.data["idempotent_replay"]) == 1
    async with c.db.session() as s:
        assert len((await s.execute(select(RemediationExecution))).scalars().all()) == 1
        assert (await s.get(Incident, inc.id)).environment["replicas"] == a.params["replicas"]


async def test_input_validation_and_transient_retry(c, actors):
    _, wf = await _incident_and_workflow(c, actors, "checkout-bad-deploy")
    ctx = _ctx(wf, ToolPhase.INVESTIGATE)
    bad = await c.tools.call(ctx, "get_logs", {"service": "checkout-service", "since_minutes": 9999})
    assert not bad.ok and "since_minutes" in bad.error
    wrong_service = await c.tools.call(ctx, "get_logs", {"service": "billing"})
    assert not wrong_service.ok and "unknown service" in wrong_service.error
    async with c.db.session() as s:
        retries = (await s.execute(select(AuditEvent).where(AuditEvent.workflow_id == wf.id,
                                                            AuditEvent.event_type == "tool.retry"))).scalars().all()
        w = await s.get(Workflow, wf.id)
    assert len(retries) == 1 and retries[0].payload["tool"] == "get_metrics"  # scenario injects one 503
    assert w.tool_errors >= 1 and w.tool_calls >= 4


async def test_tool_timeout_is_bounded(c, actors):
    _, wf = await _incident_and_workflow(c, actors)
    c.settings.tool_timeout_s = 0.05
    c.settings.sim_tool_latency_ms = 200
    r = await c.tools.call(_ctx(wf, ToolPhase.INVESTIGATE), "get_deployments", {"service": "orders-api"})
    assert not r.ok and r.attempts == c.settings.tool_max_attempts


async def test_audit_chain_and_append_only(c, actors):
    await _incident_and_workflow(c, actors)
    result = await c.audit.verify_chain()
    assert result["valid"] and result["checked"] > 10
    async with c.db.session() as s:
        with pytest.raises((DBAPIError, IntegrityError)):
            await s.execute(text("UPDATE audit_events SET summary = 'x' WHERE seq = 1"))
            await s.commit()
        await s.rollback()
        with pytest.raises((DBAPIError, IntegrityError)):
            await s.execute(text("DELETE FROM audit_events WHERE seq = 1"))
            await s.commit()


async def test_audit_chain_detects_tampering(c, actors):
    await _incident_and_workflow(c, actors)
    # Bypass the database guard (as a privileged attacker could) and edit a record.
    async with c.db.engine.begin() as conn:
        if c.db.is_postgres:
            await conn.execute(text("ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_mutation"))
        else:
            await conn.execute(text("DROP TRIGGER audit_events_no_update"))
        await conn.execute(text("UPDATE audit_events SET summary = 'nothing to see here' WHERE seq = 3"))
    result = await c.audit.verify_chain()
    assert result == {"valid": False, "checked": 2, "broken_at_seq": 3}


async def test_params_hash_matches_approval(c, actors):
    _, wf = await _incident_and_workflow(c, actors)
    a = await pending_approval(c, wf.id)
    assert a.params_hash == params_hash(a.action, a.params)


async def test_events_published_after_commit(c, actors):
    async with c.bus.subscribe() as q:
        await c.audit.record(event_type="test.ping", actor_type=ActorType.SYSTEM, actor_id="t", summary="ping")
        ev = await asyncio.wait_for(q.get(), 1)
    assert ev["event_type"] == "test.ping" and ev["seq"] > 0


async def test_parallel_tool_calls_get_unique_evidence_refs(c, actors):
    _, wf = await _incident_and_workflow(c, actors)
    ctx = _ctx(wf, ToolPhase.INVESTIGATE)
    results = await asyncio.gather(*(c.tools.call(ctx, "get_deployments", {"service": "orders-api"}) for _ in range(6)))
    async with c.db.session() as s:
        refs = [e.payload["evidence_ref"] for e in (await s.execute(select(AuditEvent).where(
            AuditEvent.workflow_id == wf.id, AuditEvent.event_type == "tool.completed"))).scalars()]
    assert len(refs) == len(set(refs))
    assert {r.evidence_ref for r in results} <= set(refs)
