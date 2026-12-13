from __future__ import annotations

import pytest

from app.domain.enums import RemediationAction, RiskLevel, Role, ToolPhase
from app.domain.models import RemediationProposal
from app.policy.engine import (
    ACTION_CATALOG,
    ACTORS,
    can_decide,
    evaluate_proposal,
    roles_allowed_to_approve,
    tool_allowed,
)

ENV = {"version": "v2.14.0", "replicas": 6, "flags": {"sku_cache_v2": True}}


def proposal(**kw) -> RemediationProposal:
    base = {"action": RemediationAction.RESTART_SERVICE, "service": "checkout-service", "rationale": "r",
            "expected_outcome": "e"}
    return RemediationProposal(**{**base, **kw})


def evaluate(p: RemediationProposal):
    return evaluate_proposal(p, incident_service="checkout-service", environment=ENV,
                             known_versions={"v2.13.2", "v2.14.0"})


def test_every_state_changing_action_requires_approval():
    for action in ACTION_CATALOG:
        params = {"replicas": 8} if action is RemediationAction.SCALE_SERVICE else {}
        if action is RemediationAction.ROLLBACK_DEPLOYMENT:
            params = {"target_version": "v2.13.2"}
        if action is RemediationAction.TOGGLE_FEATURE_FLAG:
            params = {"flag": "sku_cache_v2", "flag_enabled": False}
        d = evaluate(proposal(action=action, **params))
        assert d.allowed, d.reasons
        assert d.requires_approval


def test_risk_classification_and_approver_roles():
    assert ACTION_CATALOG[RemediationAction.ROLLBACK_DEPLOYMENT].risk is RiskLevel.HIGH
    assert roles_allowed_to_approve(RiskLevel.HIGH) == [Role.SRE_LEAD]
    assert set(roles_allowed_to_approve(RiskLevel.MEDIUM)) == {Role.APPROVER, Role.SRE_LEAD}
    assert roles_allowed_to_approve(RiskLevel.CRITICAL) == []


@pytest.mark.parametrize("actor_id,risk,expected", [
    ("dana.viewer", RiskLevel.LOW, False),
    ("omar.operator", RiskLevel.MEDIUM, False),
    ("alex.approver", RiskLevel.MEDIUM, True),
    ("alex.approver", RiskLevel.HIGH, False),
    ("sam.lead", RiskLevel.HIGH, True),
    ("sam.lead", RiskLevel.CRITICAL, False),
])
def test_can_decide(actor_id, risk, expected):
    assert can_decide(ACTORS[actor_id], risk) is expected


def test_out_of_scope_service_denied():
    d = evaluate(proposal(service="billing-service"))
    assert not d.allowed and "outside incident scope" in d.reasons[0]


@pytest.mark.parametrize("replicas,fragment", [(21, "hard limit"), (19, "3.0x"), (6, "no-op")])
def test_scale_bounds(replicas, fragment):
    d = evaluate(proposal(action=RemediationAction.SCALE_SERVICE, replicas=replicas))
    assert not d.allowed and any(fragment in r for r in d.reasons)


@pytest.mark.parametrize("version,fragment", [("v9.9.9", "no deployment record"), ("v2.14.0", "already running"),
                                              (None, "requires")])
def test_rollback_validation(version, fragment):
    d = evaluate(proposal(action=RemediationAction.ROLLBACK_DEPLOYMENT, target_version=version))
    assert not d.allowed and any(fragment in r for r in d.reasons)


def test_flag_validation():
    assert not evaluate(proposal(action=RemediationAction.TOGGLE_FEATURE_FLAG, flag="nope", flag_enabled=False)).allowed
    assert not evaluate(proposal(action=RemediationAction.TOGGLE_FEATURE_FLAG, flag="sku_cache_v2",
                                 flag_enabled=True)).allowed


def test_tool_allowlists_separate_phases():
    assert tool_allowed(ToolPhase.INVESTIGATE, "get_logs")
    assert not tool_allowed(ToolPhase.INVESTIGATE, "execute_remediation")
    assert tool_allowed(ToolPhase.EXECUTE, "execute_remediation")
    assert not tool_allowed(ToolPhase.EXECUTE, "get_logs")
    assert not tool_allowed(ToolPhase.VERIFY, "execute_remediation")


def test_params_hash_binds_exact_parameters():
    a = proposal(action=RemediationAction.SCALE_SERVICE, replicas=8)
    b = proposal(action=RemediationAction.SCALE_SERVICE, replicas=9)
    c = proposal(action=RemediationAction.SCALE_SERVICE, replicas=8, rationale="different words")
    assert a.fingerprint() != b.fingerprint()
    assert a.fingerprint() == c.fingerprint()  # rationale text does not change what gets executed
