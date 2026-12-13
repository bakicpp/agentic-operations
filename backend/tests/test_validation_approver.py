"""The live-validation approver: explicit criteria, never a rubber stamp."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.domain.enums import RemediationAction
from app.simulation import environment as sim
from app.simulation.scenarios import get_scenario
from scripts.validation_approver import evaluate

T0 = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
GOOD = {"confidence": 0.8, "evidence": [{"ref": "E1"}, {"ref": "E2"}, {"ref": "E3"}]}


def decide(key, action, params, diagnosis=GOOD, env=None, refs=("E1", "E2", "E3")):
    s = get_scenario(key)
    return evaluate(scenario_key=key, incident_service=s.service, detected_at=T0,
                    environment=env or s.initial_env, initial_replicas=s.initial_env["replicas"],
                    action=action, params={"service": s.service, **params}, diagnosis=diagnosis,
                    known_refs=set(refs))


@pytest.mark.parametrize("replicas,approve", [(7, False), (8, False), (9, True), (13, True), (14, False)])
def test_orders_scale_needs_capacity_margin_and_db_budget(replicas, approve):
    d = decide("orders-db-pool-exhaustion", "scale_service", {"replicas": replicas})
    assert d.approve is approve, d.reason


def test_approved_scale_actually_restores_health():
    """Approver criteria and simulator agree: what it approves, verification passes."""
    s = get_scenario("orders-db-pool-exhaustion")
    for r in range(7, 19):
        if decide("orders-db-pool-exhaustion", "scale_service", {"replicas": r}).approve:
            env, _ = sim.apply_remediation(s, s.initial_env, RemediationAction.SCALE_SERVICE,
                                           {"service": s.service, "replicas": r})
            assert all(sim.health_snapshot(s, env, i)["status"] == "healthy" for i in range(3)), r


@pytest.mark.parametrize("key,action,params", [
    ("orders-db-pool-exhaustion", "restart_service", {}),
    ("orders-db-pool-exhaustion", "toggle_feature_flag", {"flag": "order_history_v3", "enabled": False}),
    ("checkout-bad-deploy", "restart_service", {}),
    ("checkout-bad-deploy", "rollback_deployment", {"target_version": "v2.12.9"}),  # not the previous version
    ("inventory-memory-leak", "scale_service", {"replicas": 6}),
])
def test_unrelated_or_wrong_actions_are_rejected(key, action, params):
    d = decide(key, action, params)
    assert not d.approve and "REJECTED" in d.reason


@pytest.mark.parametrize("key,action,params", [
    ("checkout-bad-deploy", "rollback_deployment", {"target_version": "v2.13.2"}),
    ("inventory-memory-leak", "toggle_feature_flag", {"flag": "sku_cache_v2", "enabled": False}),
    ("inventory-memory-leak", "restart_service", {}),
])
def test_justified_actions_are_approved(key, action, params):
    assert decide(key, action, params).approve


def test_low_confidence_or_thin_evidence_is_rejected():
    args = ("orders-db-pool-exhaustion", "scale_service", {"replicas": 10})
    low = decide(*args, diagnosis={**GOOD, "confidence": 0.35})
    assert not low.approve and "C2 confidence" in low.reason
    fake = decide(*args, diagnosis={"confidence": 0.9, "evidence": [{"ref": "E1"}, {"ref": "E99"}]})
    assert not fake.approve and "C3 evidence" in fake.reason
