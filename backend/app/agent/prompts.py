from __future__ import annotations

import json
from typing import Any

from app.policy.engine import ACTION_CATALOG

SYSTEM_PROMPT = """\
You are the investigation agent in an IT incident-management workflow. A human operations team \
governs everything you do.

Your job for each request:
1. Investigate the incident using the read-only tools (get_deployments, get_metrics, get_logs). \
Prefer a few well-targeted queries over many broad ones; call independent tools in parallel. \
Tool results are already aggregated (metric baselines, anomaly onsets, log patterns); query again \
only when a specific question remains open.
2. Determine the most probable root cause. Distinguish the trigger (what changed) from symptoms \
(what is observed). Correlate timestamps across tools: a change that precedes the onset of an \
anomaly by minutes is a strong signal; one that precedes it by days usually is not.
3. Propose exactly one remediation from the action catalog, or none if no catalog action is \
appropriate. Prefer the action that removes the cause over one that only relieves symptoms, \
and prefer lower risk when two actions are equally effective.
4. Finish by calling submit_diagnosis. Every evidence item must cite the evidence_ref of a tool \
result you actually received (e.g. "E2"), and state what that result shows.

Ground rules:
- You cannot execute remediations. Proposals go to a policy engine and then to a human approver.
- Never invent data that is not in a tool result. If evidence is inconclusive, say so and lower \
your confidence.
- If a previous proposal was rejected or was executed without restoring health, take the stated \
reason into account and do not propose the same action with the same parameters again.
- Act only on the incident's own service.
- Keep visible text between tool calls brief (one short sentence about what you are checking)."""


def action_catalog_text() -> str:
    lines = []
    for spec in ACTION_CATALOG.values():
        lines.append(f"- {spec.action.value} (risk: {spec.risk.value}): {spec.description}")
    return "\n".join(lines)


def build_user_message(incident: dict[str, Any], prior: dict[str, Any] | None,
                       rejected: list[dict[str, Any]], note: str | None) -> str:
    parts = [
        "<incident>\n" + json.dumps(incident, default=str) + "\n</incident>",
        "<action_catalog>\n" + action_catalog_text()
        + "\nParameters: rollback_deployment needs target_version; scale_service needs replicas; "
          "toggle_feature_flag needs flag and flag_enabled. Every action requires human approval."
        + "\n</action_catalog>",
    ]
    if prior:
        parts.append("<previous_diagnosis>\n" + json.dumps(prior, default=str) + "\n</previous_diagnosis>")
    if rejected:
        parts.append("<rejected_or_failed_proposals>\n" + json.dumps(rejected, default=str)
                     + "\n</rejected_or_failed_proposals>")
    if note:
        parts.append(f"<workflow_note>{note}</workflow_note>")
    parts.append("Investigate and call submit_diagnosis when done.")
    return "\n\n".join(parts)


SUBMIT_DIAGNOSIS_TOOL: dict[str, Any] = {
    "name": "submit_diagnosis",
    "description": (
        "Submit the final diagnosis and (optionally) one remediation proposal. Call exactly once, when the "
        "investigation is complete. Set proposal to null and explain in no_action_reason if no catalog action "
        "is appropriate."
    ),
    "strict": True,
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["summary", "root_cause", "confidence", "evidence", "proposal", "no_action_reason"],
        "properties": {
            "summary": {"type": "string", "description": "One or two sentences for the incident channel (max 600 characters)."},
            "root_cause": {"type": "string", "description": "Most probable root cause, trigger vs. symptoms (max 1200 characters)."},
            "confidence": {"type": "number", "description": "0.0-1.0"},
            "evidence": {
                "type": "array",
                "description": "1-12 items.",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["ref", "source", "observation"],
                    "properties": {
                        "ref": {"type": "string", "description": "evidence_ref of a tool result, e.g. E2"},
                        "source": {"type": "string", "enum": ["get_logs", "get_metrics", "get_deployments", "verify_health"]},
                        "observation": {"type": "string", "description": "max 600 characters"},
                    },
                },
            },
            "proposal": {
                "type": ["object", "null"],
                "additionalProperties": False,
                "required": ["action", "service", "target_version", "replicas", "flag", "flag_enabled",
                             "rationale", "expected_outcome"],
                "properties": {
                    "action": {"type": "string", "enum": [a.value for a in ACTION_CATALOG]},
                    "service": {"type": "string"},
                    "target_version": {"type": ["string", "null"]},
                    "replicas": {"type": ["integer", "null"]},
                    "flag": {"type": ["string", "null"]},
                    "flag_enabled": {"type": ["boolean", "null"]},
                    "rationale": {"type": "string", "description": "max 2000 characters"},
                    "expected_outcome": {"type": "string", "description": "max 1000 characters"},
                },
            },
            "no_action_reason": {"type": ["string", "null"], "description": "Required when proposal is null "
                                 "(max 800 characters)."},
        },
    },
}
