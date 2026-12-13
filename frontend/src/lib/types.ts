export type WorkflowStatus =
  | "pending"
  | "investigating"
  | "awaiting_approval"
  | "executing"
  | "verifying"
  | "resolved"
  | "escalated"
  | "failed_safe";

export type Risk = "low" | "medium" | "high" | "critical";

export interface Actor {
  id: string;
  name: string;
  role: "viewer" | "operator" | "approver" | "sre_lead";
}

export interface Meta {
  agent: { mode: string; model: string | null };
  policy_version: string;
  actors: Actor[];
  roles: Record<string, string[]>;
  actions: { action: string; risk: Risk; description: string; reversible: boolean }[];
  tool_allowlist: Record<string, string[]>;
  scenarios: { key: string; title: string; service: string; severity: string; description: string }[];
}

export interface Incident {
  id: string;
  scenario_key: string;
  title: string;
  service: string;
  severity: string;
  description: string;
  detected_at: string;
  created_by: string;
  created_at: string;
  environment: {
    version: string;
    replicas: number;
    flags: Record<string, boolean>;
    restarts?: number;
    [k: string]: unknown;
  };
}

export interface Evidence {
  ref: string;
  source: string;
  observation: string;
}

export interface Proposal {
  action: string;
  service: string;
  target_version: string | null;
  replicas: number | null;
  flag: string | null;
  flag_enabled: boolean | null;
  rationale: string;
  expected_outcome: string;
}

export interface Diagnosis {
  summary: string;
  root_cause: string;
  confidence: number;
  evidence: Evidence[];
  proposal: Proposal | null;
  no_action_reason: string | null;
}

export interface Outcome {
  status: WorkflowStatus;
  result: string;
  reason: string;
  rejected?: { action: string; params: Record<string, unknown>; reason: string; by: string }[];
  proposals?: number;
  verification?: { overall: string; checks: string[] } | null;
}

export interface Workflow {
  id: string;
  incident_id: string;
  correlation_id: string;
  status: WorkflowStatus;
  current_step: string | null;
  agent_mode: string;
  model: string | null;
  diagnosis: Diagnosis | null;
  outcome: Outcome | null;
  error: string | null;
  proposal_count: number;
  llm_calls: number;
  llm_input_tokens: number;
  llm_output_tokens: number;
  llm_latency_ms: number;
  tool_calls: number;
  tool_errors: number;
  started_by: string;
  created_at: string;
  updated_at: string;
  completed_at: string | null;
}

export interface Approval {
  id: string;
  workflow_id: string;
  incident_id: string;
  correlation_id: string;
  proposal_index: number;
  action: string;
  params: Record<string, unknown>;
  params_hash: string;
  risk: Risk;
  required_roles: string[];
  rationale: string;
  expected_outcome: string;
  status: "pending" | "approved" | "rejected" | "superseded";
  requested_at: string;
  decided_by: string | null;
  decided_role: string | null;
  decided_at: string | null;
  decision_reason: string | null;
}

export interface IncidentSummary {
  incident: Incident;
  workflow: Workflow | null;
  pending_approvals: number;
}

export interface IncidentDetail {
  incident: Incident;
  workflow: Workflow | null;
  workflows: Workflow[];
  approvals: Approval[];
}

export interface AuditEvent {
  seq: number;
  id: string;
  occurred_at: string;
  correlation_id: string | null;
  workflow_id: string | null;
  incident_id: string | null;
  event_type: string;
  actor_type: "agent" | "human" | "system";
  actor_id: string;
  summary: string;
  payload: Record<string, any>;
  latency_ms: number | null;
  hash: string;
  prev_hash: string;
}

export interface Overview {
  workflows_by_status: Partial<Record<WorkflowStatus, number>>;
  active: number;
  pending_approvals: Approval[];
  agent: {
    mode: string;
    model: string | null;
    llm_calls: number;
    input_tokens: number;
    output_tokens: number;
    avg_llm_latency_ms: number | null;
  };
  tools: { calls: number; errors: number; avg_latency_ms: number | null; max_latency_ms: number | null };
  mean_time_to_resolve_s: number | null;
}
