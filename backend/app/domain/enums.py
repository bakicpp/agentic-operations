from __future__ import annotations

from enum import StrEnum


class Role(StrEnum):
    VIEWER = "viewer"  # read-only
    OPERATOR = "operator"  # can open incidents / start agent workflows
    APPROVER = "approver"  # can approve low/medium-risk actions
    SRE_LEAD = "sre_lead"  # can approve high-risk actions


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"  # never executable by the agent, even with approval


class WorkflowStatus(StrEnum):
    PENDING = "pending"
    INVESTIGATING = "investigating"
    AWAITING_APPROVAL = "awaiting_approval"
    EXECUTING = "executing"
    VERIFYING = "verifying"
    RESOLVED = "resolved"
    ESCALATED = "escalated"  # terminated safely; handed back to humans
    FAILED_SAFE = "failed_safe"  # unrecoverable error; no further automated action

    @property
    def terminal(self) -> bool:
        return self in {WorkflowStatus.RESOLVED, WorkflowStatus.ESCALATED, WorkflowStatus.FAILED_SAFE}


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"  # workflow terminated before a decision was made


class ActorType(StrEnum):
    AGENT = "agent"
    HUMAN = "human"
    SYSTEM = "system"


class ToolPhase(StrEnum):
    """Workflow phase a tool call happens in; each phase has an explicit allowlist."""

    INVESTIGATE = "investigate"
    EXECUTE = "execute"
    VERIFY = "verify"


class RemediationAction(StrEnum):
    RESTART_SERVICE = "restart_service"
    SCALE_SERVICE = "scale_service"
    ROLLBACK_DEPLOYMENT = "rollback_deployment"
    TOGGLE_FEATURE_FLAG = "toggle_feature_flag"
