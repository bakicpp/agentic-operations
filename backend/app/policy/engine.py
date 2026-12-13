"""Policy engine: who may do what, how risky each action is, and which tools each phase may call.

The policy is code (versioned, reviewed, tested), not a prompt. The agent cannot change it, and
every decision it makes is recorded in the audit log with the policy version.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.domain.enums import RemediationAction, RiskLevel, Role, ToolPhase
from app.domain.models import RemediationProposal

POLICY_VERSION = "2026-12-01.1"


# --- Role-based permissions ----------------------------------------------------------------

class Permission:
    READ = "read"
    CREATE_INCIDENT = "incident:create"
    APPROVE_LOW = "approve:low"
    APPROVE_MEDIUM = "approve:medium"
    APPROVE_HIGH = "approve:high"


ROLE_PERMISSIONS: dict[Role, frozenset[str]] = {
    Role.VIEWER: frozenset({Permission.READ}),
    Role.OPERATOR: frozenset({Permission.READ, Permission.CREATE_INCIDENT}),
    Role.APPROVER: frozenset({Permission.READ, Permission.CREATE_INCIDENT, Permission.APPROVE_LOW,
                              Permission.APPROVE_MEDIUM}),
    Role.SRE_LEAD: frozenset({Permission.READ, Permission.CREATE_INCIDENT, Permission.APPROVE_LOW,
                              Permission.APPROVE_MEDIUM, Permission.APPROVE_HIGH}),
}

APPROVAL_PERMISSION: dict[RiskLevel, str | None] = {
    RiskLevel.LOW: Permission.APPROVE_LOW,
    RiskLevel.MEDIUM: Permission.APPROVE_MEDIUM,
    RiskLevel.HIGH: Permission.APPROVE_HIGH,
    RiskLevel.CRITICAL: None,  # nobody can approve agent execution of a critical action
}


@dataclass(frozen=True)
class Actor:
    id: str
    name: str
    role: Role

    def can(self, permission: str) -> bool:
        return permission in ROLE_PERMISSIONS[self.role]


# Demo identity directory. A real deployment would resolve identities from SSO/OIDC claims.
ACTORS: dict[str, Actor] = {
    a.id: a
    for a in (
        Actor("dana.viewer", "Dana Ruiz", Role.VIEWER),
        Actor("omar.operator", "Omar Haddad", Role.OPERATOR),
        Actor("alex.approver", "Alex Kim", Role.APPROVER),
        Actor("sam.lead", "Sam Okafor", Role.SRE_LEAD),
    )
}


def roles_allowed_to_approve(risk: RiskLevel) -> list[Role]:
    perm = APPROVAL_PERMISSION[risk]
    if perm is None:
        return []
    return [r for r, perms in ROLE_PERMISSIONS.items() if perm in perms]


# --- Action catalog and risk classification ---------------------------------------------------

@dataclass(frozen=True)
class ActionSpec:
    action: RemediationAction
    risk: RiskLevel
    description: str
    reversible: bool
    state_changing: bool = True


ACTION_CATALOG: dict[RemediationAction, ActionSpec] = {
    RemediationAction.TOGGLE_FEATURE_FLAG: ActionSpec(
        RemediationAction.TOGGLE_FEATURE_FLAG, RiskLevel.LOW,
        "Enable or disable an existing feature flag for the incident's service.", reversible=True),
    RemediationAction.RESTART_SERVICE: ActionSpec(
        RemediationAction.RESTART_SERVICE, RiskLevel.MEDIUM,
        "Rolling restart of all replicas of the incident's service.", reversible=True),
    RemediationAction.SCALE_SERVICE: ActionSpec(
        RemediationAction.SCALE_SERVICE, RiskLevel.MEDIUM,
        "Change the replica count of the incident's service (bounded).", reversible=True),
    RemediationAction.ROLLBACK_DEPLOYMENT: ActionSpec(
        RemediationAction.ROLLBACK_DEPLOYMENT, RiskLevel.HIGH,
        "Roll the service back to a previously deployed version.", reversible=True),
}

MAX_REPLICAS = 20
MAX_SCALE_FACTOR = 3.0  # never scale beyond 3x the current replica count in one step


# --- Tool allowlists ------------------------------------------------------------------------

# The LLM is only ever *offered* the investigate-phase tools. execute_remediation is invoked by the
# workflow engine after approval and is not in any list the model can see.
TOOL_ALLOWLIST: dict[ToolPhase, frozenset[str]] = {
    ToolPhase.INVESTIGATE: frozenset({"get_logs", "get_metrics", "get_deployments"}),
    ToolPhase.EXECUTE: frozenset({"execute_remediation"}),
    ToolPhase.VERIFY: frozenset({"verify_health"}),
}

STATE_CHANGING_TOOLS = frozenset({"execute_remediation"})


def tool_allowed(phase: ToolPhase, tool: str) -> bool:
    return tool in TOOL_ALLOWLIST[phase]


# --- Proposal evaluation --------------------------------------------------------------------

@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    risk: RiskLevel
    requires_approval: bool
    approver_roles: list[Role]
    reasons: list[str]
    policy_version: str = POLICY_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed, "risk": self.risk.value, "requires_approval": self.requires_approval,
            "approver_roles": [r.value for r in self.approver_roles], "reasons": self.reasons,
            "policy_version": self.policy_version,
        }


def evaluate_proposal(proposal: RemediationProposal, *, incident_service: str, environment: dict[str, Any],
                      known_versions: set[str]) -> PolicyDecision:
    spec = ACTION_CATALOG[proposal.action]
    reasons: list[str] = []

    # Blast radius: the agent may only act on the service the incident is about.
    if proposal.service != incident_service:
        reasons.append(f"service '{proposal.service}' is outside incident scope ('{incident_service}')")

    if proposal.action is RemediationAction.SCALE_SERVICE:
        current = int(environment["replicas"])
        if proposal.replicas is None:
            reasons.append("scale_service requires 'replicas'")
        else:
            if proposal.replicas > MAX_REPLICAS:
                reasons.append(f"replicas {proposal.replicas} exceeds hard limit {MAX_REPLICAS}")
            if proposal.replicas > current * MAX_SCALE_FACTOR:
                reasons.append(f"replicas {proposal.replicas} exceeds {MAX_SCALE_FACTOR}x current ({current})")
            if proposal.replicas == current:
                reasons.append("replicas equals current count (no-op)")
    elif proposal.action is RemediationAction.ROLLBACK_DEPLOYMENT:
        if not proposal.target_version:
            reasons.append("rollback_deployment requires 'target_version'")
        elif proposal.target_version not in known_versions:
            reasons.append(f"target_version '{proposal.target_version}' has no deployment record")
        elif proposal.target_version == environment["version"]:
            reasons.append(f"target_version '{proposal.target_version}' is already running")
    elif proposal.action is RemediationAction.TOGGLE_FEATURE_FLAG:
        if not proposal.flag or proposal.flag_enabled is None:
            reasons.append("toggle_feature_flag requires 'flag' and 'flag_enabled'")
        elif proposal.flag not in environment["flags"]:
            reasons.append(f"feature flag '{proposal.flag}' does not exist")
        elif environment["flags"][proposal.flag] == proposal.flag_enabled:
            reasons.append(f"feature flag '{proposal.flag}' is already {proposal.flag_enabled}")

    approver_roles = roles_allowed_to_approve(spec.risk)
    if spec.risk is RiskLevel.CRITICAL:
        reasons.append("critical-risk actions are never executed by the agent")

    return PolicyDecision(
        allowed=not reasons,
        risk=spec.risk,
        requires_approval=spec.state_changing,  # every state-changing action, regardless of risk
        approver_roles=approver_roles,
        reasons=reasons,
    )


def can_decide(actor: Actor, risk: RiskLevel) -> bool:
    perm = APPROVAL_PERMISSION[risk]
    return perm is not None and actor.can(perm)
