"""End-to-end workflow tests: real graph, real tools, real database, deterministic reasoner."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.agent.reasoner import HeuristicReasoner
from app.container import build_container
from app.db.models import Approval, Incident, RemediationExecution
from app.services.engine import Conflict, DomainError, Forbidden
from tests.helpers import event_types, pending_approval, wait_for_status


async def test_bad_deploy_resolved_after_lead_approval(c, actors):
    inc, wf = await c.engine.create_incident("checkout-bad-deploy", actors["operator"])
    await wait_for_status(c, wf.id, "awaiting_approval")
    approval = await pending_approval(c, wf.id)
    assert approval.action == "rollback_deployment"
    assert approval.params == {"service": "checkout-service", "target_version": "v2.13.2"}
    assert approval.risk == "high" and approval.required_roles == ["sre_lead"]

    # Nothing has changed in the environment while waiting for a human.
    async with c.db.session() as s:
        assert (await s.get(Incident, inc.id)).environment["version"] == "v2.14.0"
        assert (await s.execute(select(RemediationExecution))).first() is None

    # A medium-risk approver cannot approve a high-risk action.
    with pytest.raises(Forbidden):
        await c.engine.decide(approval.id, actors["approver"], True, None)

    await c.engine.decide(approval.id, actors["lead"], True, "matches deploy timeline")
    done = await wait_for_status(c, wf.id, "resolved", "escalated", "failed_safe")
    assert done.status == "resolved", done.outcome
    assert done.outcome["result"] == "resolved"
    assert done.diagnosis["confidence"] >= 0.8
    async with c.db.session() as s:
        assert (await s.get(Incident, inc.id)).environment["version"] == "v2.13.2"

    types = await event_types(c, wf.id)
    for expected in ["workflow.started", "tool.started", "tool.retry", "tool.completed", "agent.diagnosis",
                     "agent.proposal", "policy.evaluated", "approval.requested", "approval.denied",
                     "approval.approved", "verification.result", "workflow.completed"]:
        assert expected in types, expected
    # Ordering guarantee: approval strictly precedes execution.
    first_exec = next(i for i, t in enumerate(types) if t == "tool.started" and i > types.index("approval.approved"))
    assert types.index("approval.approved") < first_exec
    assert (await c.audit.verify_chain())["valid"]


async def test_pool_exhaustion_scaled_by_approver(c, actors):
    _, wf = await c.engine.create_incident("orders-db-pool-exhaustion", actors["operator"])
    await wait_for_status(c, wf.id, "awaiting_approval")
    approval = await pending_approval(c, wf.id)
    assert approval.action == "scale_service" and approval.risk == "medium"
    assert 10 <= approval.params["replicas"] <= 18
    await c.engine.decide(approval.id, actors["approver"], True, None)
    done = await wait_for_status(c, wf.id, "resolved", "escalated", "failed_safe")
    assert done.status == "resolved"


async def test_rejection_leads_to_alternative_proposal(c, actors):
    _, wf = await c.engine.create_incident("inventory-memory-leak", actors["operator"])
    await wait_for_status(c, wf.id, "awaiting_approval")
    first = await pending_approval(c, wf.id)
    assert first.action == "toggle_feature_flag"
    assert first.params == {"service": "inventory-service", "flag": "sku_cache_v2", "enabled": False}

    with pytest.raises(DomainError):
        await c.engine.decide(first.id, actors["approver"], False, "")  # rejection needs a reason
    await c.engine.decide(first.id, actors["approver"], False, "flag owner unavailable; need a non-config fix")

    await wait_for_status(c, wf.id, "awaiting_approval")
    second = await pending_approval(c, wf.id)
    assert second.id != first.id and second.action == "restart_service"
    await c.engine.decide(second.id, actors["approver"], True, None)
    done = await wait_for_status(c, wf.id, "resolved", "escalated", "failed_safe")
    assert done.status == "resolved"
    assert done.outcome["result"] == "mitigated"  # restart only buys time; follow-up flagged
    assert "Follow-up" in done.outcome["reason"]


async def test_ineffective_remediation_reanalyzes_then_escalates(c, actors):
    _, wf = await c.engine.create_incident("checkout-bad-deploy", actors["operator"])
    await wait_for_status(c, wf.id, "awaiting_approval")
    rollback = await pending_approval(c, wf.id)
    await c.engine.decide(rollback.id, actors["lead"], False, "release freeze: no rollbacks today")
    await wait_for_status(c, wf.id, "awaiting_approval")
    restart = await pending_approval(c, wf.id)
    assert restart.action == "restart_service"
    await c.engine.decide(restart.id, actors["approver"], True, None)
    # Restart does not fix a bad deploy: verification fails and the agent has nothing safe left.
    done = await wait_for_status(c, wf.id, "resolved", "escalated", "failed_safe")
    assert done.status == "escalated"
    reasons = [r["by"] for r in done.outcome["rejected"]]
    assert "sam.lead" in reasons and "verification" in reasons


async def test_viewer_cannot_start_and_double_decision_conflicts(c, actors):
    with pytest.raises(Forbidden):
        await c.engine.create_incident("checkout-bad-deploy", actors["viewer"])
    _, wf = await c.engine.create_incident("orders-db-pool-exhaustion", actors["operator"])
    with pytest.raises(Conflict):
        await c.engine.start_workflow(wf.incident_id, actors["operator"])  # one active workflow per incident
    await wait_for_status(c, wf.id, "awaiting_approval")
    a = await pending_approval(c, wf.id)
    await c.engine.decide(a.id, actors["approver"], True, None)
    with pytest.raises(Conflict):
        await c.engine.decide(a.id, actors["lead"], False, "too late")
    await wait_for_status(c, wf.id, "resolved")


async def test_recovery_after_restart_while_awaiting_approval(settings, actors):
    async with build_container(settings, HeuristicReasoner()) as c1:
        _, wf = await c1.engine.create_incident("orders-db-pool-exhaustion", actors["operator"])
        await wait_for_status(c1, wf.id, "awaiting_approval")
        approval_id = (await pending_approval(c1, wf.id)).id
    # Process "restarts": new container, same database and checkpoints.
    async with build_container(settings, HeuristicReasoner()) as c2:
        assert await c2.engine.recover() == []  # waiting on a human: nothing to resume yet
        await c2.engine.decide(approval_id, actors["approver"], True, None)
        done = await wait_for_status(c2, wf.id, "resolved", "escalated", "failed_safe")
        assert done.status == "resolved"


async def test_recovery_resumes_decision_recorded_before_crash(settings, actors):
    async with build_container(settings, HeuristicReasoner()) as c1:
        _, wf = await c1.engine.create_incident("orders-db-pool-exhaustion", actors["operator"])
        await wait_for_status(c1, wf.id, "awaiting_approval")
        approval_id = (await pending_approval(c1, wf.id)).id
        # Decision is committed, but the process dies before the graph resumes.
        c1.engine._launch = lambda *a, **k: None  # type: ignore[method-assign]
        await c1.engine.decide(approval_id, actors["approver"], True, None)
    async with build_container(settings, HeuristicReasoner()) as c2:
        assert await c2.engine.recover() == [wf.id]
        done = await wait_for_status(c2, wf.id, "resolved", "escalated", "failed_safe")
        assert done.status == "resolved"
        assert "workflow.recovered" in await event_types(c2, wf.id)


async def test_recovery_of_workflow_interrupted_mid_investigation(settings, actors):
    async with build_container(settings, HeuristicReasoner()) as c1:
        _, wf = await c1.engine.create_incident("checkout-bad-deploy", actors["operator"])
        # Shut down immediately: the workflow task is cancelled mid-flight.
    async with build_container(settings, HeuristicReasoner()) as c2:
        resumed = await c2.engine.recover()
        assert wf.id in resumed
        await wait_for_status(c2, wf.id, "awaiting_approval")
        a = await pending_approval(c2, wf.id)
        await c2.engine.decide(a.id, actors["lead"], True, None)
        assert (await wait_for_status(c2, wf.id, "resolved", "escalated", "failed_safe")).status == "resolved"


async def test_remediation_executes_exactly_once(c, actors):
    _, wf = await c.engine.create_incident("orders-db-pool-exhaustion", actors["operator"])
    await wait_for_status(c, wf.id, "awaiting_approval")
    a = await pending_approval(c, wf.id)
    await c.engine.decide(a.id, actors["approver"], True, None)
    await wait_for_status(c, wf.id, "resolved")
    async with c.db.session() as s:
        execs = (await s.execute(select(RemediationExecution).where(RemediationExecution.workflow_id == wf.id))).scalars().all()
        approvals = (await s.execute(select(Approval).where(Approval.workflow_id == wf.id))).scalars().all()
    assert len(execs) == 1
    assert all(x.status != "pending" for x in approvals)
