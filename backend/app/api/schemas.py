"""API request/response models."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class CreateIncidentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario_key: str = Field(min_length=1, max_length=64)


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]
    reason: str | None = Field(default=None, max_length=1000)


class ApprovalOut(_Out):
    id: str
    workflow_id: str
    incident_id: str
    correlation_id: str
    proposal_index: int
    action: str
    params: dict[str, Any]
    params_hash: str
    risk: str
    required_roles: list[str]
    rationale: str
    expected_outcome: str
    status: str
    requested_at: datetime
    decided_by: str | None
    decided_role: str | None
    decided_at: datetime | None
    decision_reason: str | None


class WorkflowOut(_Out):
    id: str
    incident_id: str
    correlation_id: str
    status: str
    current_step: str | None
    agent_mode: str
    model: str | None
    diagnosis: dict[str, Any] | None
    outcome: dict[str, Any] | None
    error: str | None
    proposal_count: int
    llm_calls: int
    llm_input_tokens: int
    llm_output_tokens: int
    llm_latency_ms: float
    tool_calls: int
    tool_errors: int
    started_by: str
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None


class IncidentOut(_Out):
    id: str
    scenario_key: str
    title: str
    service: str
    severity: str
    description: str
    detected_at: datetime
    created_by: str
    created_at: datetime
    environment: dict[str, Any]


class IncidentSummary(BaseModel):
    incident: IncidentOut
    workflow: WorkflowOut | None
    pending_approvals: int


class IncidentDetail(BaseModel):
    incident: IncidentOut
    workflow: WorkflowOut | None
    workflows: list[WorkflowOut]
    approvals: list[ApprovalOut]


class AuditEventOut(BaseModel):
    seq: int
    id: str
    occurred_at: str
    correlation_id: str | None
    workflow_id: str | None
    incident_id: str | None
    event_type: str
    actor_type: str
    actor_id: str
    summary: str
    payload: dict[str, Any]
    latency_ms: float | None
    hash: str
    prev_hash: str


class AuditPage(BaseModel):
    items: list[AuditEventOut]
    next_before: int | None
