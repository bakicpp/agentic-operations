"""Typed domain objects shared by the agent, policy engine and API."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.enums import RemediationAction


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RemediationProposal(StrictModel):
    """A state-changing action the agent wants to take. Never executed without approval."""

    action: RemediationAction
    service: str = Field(min_length=1, max_length=64)
    target_version: str | None = Field(default=None, max_length=32)
    replicas: int | None = Field(default=None, ge=1, le=50)
    flag: str | None = Field(default=None, max_length=64)
    flag_enabled: bool | None = None
    rationale: str = Field(min_length=1, max_length=2000)
    expected_outcome: str = Field(min_length=1, max_length=1000)

    def params(self) -> dict[str, Any]:
        """Only the fields that affect execution. Hashed and bound to the approval."""
        p: dict[str, Any] = {"service": self.service}
        if self.action is RemediationAction.ROLLBACK_DEPLOYMENT:
            p["target_version"] = self.target_version
        elif self.action is RemediationAction.SCALE_SERVICE:
            p["replicas"] = self.replicas
        elif self.action is RemediationAction.TOGGLE_FEATURE_FLAG:
            p["flag"] = self.flag
            p["enabled"] = self.flag_enabled
        return p

    def fingerprint(self) -> str:
        return params_hash(self.action, self.params())


def params_hash(action: str, params: dict[str, Any]) -> str:
    canonical = json.dumps({"action": str(action), "params": params}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class Evidence(StrictModel):
    ref: str = Field(description="Evidence id of the tool result this cites, e.g. 'E2'", max_length=16)
    source: Literal["get_logs", "get_metrics", "get_deployments", "verify_health"]
    observation: str = Field(min_length=1, max_length=600)


class Diagnosis(StrictModel):
    summary: str = Field(min_length=1, max_length=600)
    root_cause: str = Field(min_length=1, max_length=1200)
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[Evidence] = Field(min_length=1, max_length=12)
    proposal: RemediationProposal | None = None
    no_action_reason: str | None = Field(default=None, max_length=800)

    @model_validator(mode="after")
    def _proposal_or_reason(self) -> "Diagnosis":
        if self.proposal is None and not self.no_action_reason:
            raise ValueError("a diagnosis without a proposal must explain why (no_action_reason)")
        return self


class RejectedProposal(StrictModel):
    action: RemediationAction
    params: dict[str, Any]
    reason: str
    by: str  # actor id, or "policy" / "verification"
