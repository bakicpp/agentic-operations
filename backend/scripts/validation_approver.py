"""A rule-based stand-in for the human approver, used only by scripts/live_validation.py.

It is not part of the product: the dashboard approval flow is unchanged and always needs a person.
In live validation it replaces "approve everything" with explicit criteria an on-call approver
would check before signing off, and every decision goes through WorkflowEngine.decide, so the
backend's RBAC and approval binding still apply and the reason lands in the audit trail.

The approver sees only what an engineer could look at: the proposal, the agent's diagnosis and
cited evidence, and the same read-only telemetry the agent used. It never reads the scenario's
ground truth (``root_cause_hint`` / ``expected_fix``).

Criteria
--------
Every proposal (all scenarios):
  C1  targets the incident's own service
  C2  diagnosis confidence >= 0.6
  C3  cites >= 2 evidence refs that exist among this workflow's tool results

Scenario-specific (which actions an approver accepts, and the check each must pass):
  checkout-bad-deploy        rollback_deployment: a deploy landed <= 30 min before the earliest anomaly
                             onset and the target is the version that ran before it.
                             toggle_feature_flag: a change to that flag landed <= 30 min before onset
                             and the proposal restores its previous value.
  inventory-memory-leak      toggle_feature_flag: as above.
                             restart_service: accepted only as mitigation of a detected memory anomaly.
  orders-db-pool-exhaustion  scale_service: projected pool utilization at current traffic <= 80%
                             (Little's law on the pre-incident baseline, keeping a margin below the 85%
                             SLO), and the new pool total fits the database's connection budget.
Any other action for a scenario is rejected as not addressing the observed failure mode.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.simulation import environment as sim
from app.simulation.scenarios import get_scenario

MIN_CONFIDENCE = 0.6
MIN_EVIDENCE_REFS = 2
CHANGE_WINDOW = timedelta(minutes=30)
MAX_PROJECTED_POOL_UTILIZATION = 0.80

ACCEPTED_ACTIONS: dict[str, set[str]] = {
    "checkout-bad-deploy": {"rollback_deployment", "toggle_feature_flag"},
    "inventory-memory-leak": {"toggle_feature_flag", "restart_service"},
    "orders-db-pool-exhaustion": {"scale_service"},
}


@dataclass
class Decision:
    approve: bool
    checks: list[tuple[str, bool, str]] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str) -> bool:
        self.checks.append((name, ok, detail))
        return ok

    @property
    def reason(self) -> str:
        failed = [f"{n}: {d}" for n, ok, d in self.checks if not ok]
        if failed:
            return "Validation approver REJECTED. Failed criteria: " + " | ".join(failed)
        return "Validation approver approved. Criteria met: " + " | ".join(f"{n}: {d}" for n, _, d in self.checks)


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _earliest_onset(metrics: dict[str, Any]) -> datetime | None:
    onsets = [_ts(m["onset"]) for m in metrics["metrics"].values() if m.get("onset")]
    return min(onsets) if onsets else None


def evaluate(*, scenario_key: str, incident_service: str, detected_at: datetime, environment: dict[str, Any],
             initial_replicas: int, action: str, params: dict[str, Any], diagnosis: dict[str, Any] | None,
             known_refs: set[str]) -> Decision:
    d = Decision(approve=False)
    scenario = get_scenario(scenario_key)
    diagnosis = diagnosis or {}

    d.check("C1 service", params.get("service") == incident_service,
            f"targets {params.get('service')} (incident service {incident_service})")
    conf = float(diagnosis.get("confidence") or 0)
    d.check("C2 confidence", conf >= MIN_CONFIDENCE, f"{conf:.2f} (minimum {MIN_CONFIDENCE})")
    cited = {e.get("ref") for e in diagnosis.get("evidence", [])}
    valid = cited & known_refs
    d.check("C3 evidence", len(valid) >= MIN_EVIDENCE_REFS,
            f"{len(valid)} valid ref(s) {sorted(valid)} of {len(cited)} cited (minimum {MIN_EVIDENCE_REFS})")

    accepted = ACCEPTED_ACTIONS.get(scenario_key, set())
    if not d.check("S0 action fits failure mode", action in accepted,
                   f"{action} {'is' if action in accepted else 'is not'} among {sorted(accepted)}"):
        return _finish(d)

    deps = sim.query_deployments(scenario, detected_at, environment, since_hours=336)
    mets = sim.query_metrics(scenario, detected_at, metrics=None, window_minutes=180, env=environment)
    onset = _earliest_onset(mets)

    if action in {"rollback_deployment", "toggle_feature_flag"}:
        if onset is None:
            d.check("S1 change correlation", False, "no anomaly onset detected")
            return _finish(d)
        near = [c for c in deps["changes"] if c["kind"] != "remediation"
                and onset - CHANGE_WINDOW <= _ts(c["timestamp"]) <= onset + timedelta(minutes=2)]
        if action == "rollback_deployment":
            deploys = sorted((c for c in deps["changes"] if c["kind"] == "deploy"), key=lambda c: c["timestamp"])
            hit = next((c for c in near if c["kind"] == "deploy"), None)
            prev = None
            if hit:
                idx = [c["id"] for c in deploys].index(hit["id"])
                prev = deploys[idx - 1]["version"] if idx > 0 else None
            d.check("S1 deploy precedes onset", hit is not None,
                    f"{hit['version']} at {hit['timestamp']}, onset {onset:%H:%M}Z" if hit
                    else f"no deploy within 30 min before onset {onset:%H:%M}Z")
            d.check("S2 rollback target", prev is not None and params.get("target_version") == prev,
                    f"target {params.get('target_version')}, previous version {prev}")
        else:
            flag = params.get("flag")
            hit = next((c for c in near if c["kind"] == "config_change"
                        and (c.get("details") or {}).get("flag") == flag), None)
            d.check("S1 flag change precedes onset", hit is not None,
                    f"{flag} changed at {hit['timestamp']}, onset {onset:%H:%M}Z" if hit
                    else f"no change to {flag} within 30 min before onset {onset:%H:%M}Z")
            if hit:
                restore = bool(hit["details"].get("from"))
                d.check("S2 restores previous value", params.get("enabled") == restore,
                        f"sets {flag}={params.get('enabled')}, value before the change was {restore}")

    elif action == "restart_service":
        mem = mets["metrics"].get("memory_pct", {})
        d.check("S1 memory anomaly (mitigation only)", bool(mem.get("anomaly")),
                f"memory_pct {mem.get('baseline')} -> {mem.get('current')}, pattern {mem.get('pattern')}")

    elif action == "scale_service":
        m = mets["metrics"]
        pool = deps["current"]["runtime_config"].get("db_pool_max_per_replica")
        db = next((x for x in deps.get("dependencies", {}).values() if "max_connections" in x), None)
        target = int(params.get("replicas") or 0)
        if not d.check("S1 capacity data", bool(pool and db and "db_pool_utilization_pct" in m),
                       "pool size, database limit and pool utilization available"):
            return _finish(d)
        hold = m["db_pool_utilization_pct"]["baseline"] / 100 * initial_replicas * pool / m["rps"]["baseline"]
        rps = max(m["rps"]["current"], m["rps"]["max"])  # size for the peak seen, not a dip
        projected = rps * hold / (target * pool)
        d.check("S2 projected pool utilization", projected <= MAX_PROJECTED_POOL_UTILIZATION,
                f"{projected:.0%} at {rps:.0f} rps with {target}x{pool} (max {MAX_PROJECTED_POOL_UTILIZATION:.0%})")
        others = sum(c["pool_max"] for c in db.get("other_clients", []))
        budget = db["max_connections"] - db.get("reserved_superuser_connections", 0) - others
        d.check("S3 database connection budget", target * pool <= budget,
                f"{target}x{pool}={target * pool} vs {budget} available")

    return _finish(d)


def _finish(d: Decision) -> Decision:
    d.approve = all(ok for _, ok, _ in d.checks)
    return d
