# Live validation log

Runs of the agent against the **real Claude API** (the reasoning is real; the environment it
investigates is simulated, see the README's *What is real and what is simulated*). Every run used
`scripts/live_validation.py` with a hard spend cap of $2 per run, the `orders-db-pool-exhaustion`
scenario, PostgreSQL, and effort `medium`. All runs were on 2026-12-13.

Cost is computed from the token usage the API returned (including cache reads and writes) at the
list prices in `backend/app/agent/model_profiles.py`.

## Ground truth for the scenario

Campaign traffic rises from ~640 to ~1,540 rps over 22 minutes. Each of 6 replicas has a
40-connection pool; at baseline ~110 connections are in use (46%), so each request holds a
connection for ~0.17 s. At the plateau ~266 connections are needed: the pools saturate, requests
wait up to the 3,000 ms acquire timeout, and `/orders/history` returns 504s. The database itself is
healthy (query p99 ~15 ms). The database accepts 550 connections for this service, so 9–13 replicas
fix it (8 is marginal, 14+ exceeds the database budget).

## Run 1 — Opus 5.5, raw metrics

- **Tools (model's choice):** turn 1 in parallel: `get_deployments(72h)`, `get_logs(90m, WARN, 30)`,
  `get_metrics(90m, all)`; turn 2: `get_deployments(720h)` to look further back for changes.
- **Diagnosis:** correct, confidence 0.8, 5 evidence items, all citing real results. Ruled out the
  4-day-old deploy explicitly. Noted it could not see database-side health.
- **Proposal:** `scale_service` 6 → 12, with a capacity estimate. Approved, executed, healthy ×3.
- **Usage:** 3 calls, 47,504 input / 2,407 output tokens, 31.3 s model latency, **$0.1667**. The
  minute-by-minute metric series alone were ~19.5k tokens of cache writes.

## Run 2 — Haiku 5.5, summarized metrics

`get_metrics` now returns aggregated statistics and detected anomalies instead of raw points.

- **Tools:** turn 1 in parallel: `get_deployments(24h)`, `get_logs(60m, WARN, 20)`,
  `get_metrics(60m)`; turn 2: `get_logs(INFO, contains="v3")` to test a feature-flag hypothesis (no hits).
- **Diagnosis:** correct root cause, confidence 0.6. **No proposal:** "Scaling replicas could add
  per-replica pool connections and load the DB further without evidence of DB headroom."
- **Outcome:** escalated to humans. Safe, but a miss against the scenario: the tools did not expose
  the pool size per replica or the database's connection limit.
- **Usage:** 3 calls, 14,822 / 2,279 tokens, 13.8 s, **$0.0020**.

## Run 3 — Sonnet 5.5, capacity data exposed

`get_deployments` now reports runtime config (`db_pool_max_per_replica: 40`) and dependencies
(`orders-db`: `max_connections` 600, 10 reserved, other clients 30 + 10). `get_metrics` gained
database-side metrics.

- **Tools:** one turn, in parallel: `get_deployments(72h)`, `get_metrics(60m)`, `get_logs(60m, WARN, 10)`.
- **Diagnosis:** correct, confidence 0.8. Computed 10 × 40 + 40 = 440 of 590 usable connections.
- **Proposal:** scale 6 → 10. Approved, executed, healthy ×3.
- **Usage:** 2 calls, 8,889 / 1,421 tokens, 11.4 s, **$0.0295**.

## Run 4 — Haiku 5.5 ×5, same data (simulator bug)

| Run | First proposal | Outcome | Calls | Model latency | Cost |
|---|---|---|---|---|---|
| 1 | scale → 9 | escalated | 6 | 39.6 s | $0.0058 |
| 2 | scale → 9 | escalated | 6 | 48.4 s | $0.0080 |
| 3 | scale → 9 | escalated after 3 proposals | 9 | 56.4 s | $0.0087 |
| 4 | scale → 9 | escalated | 10 | 61.8 s | $0.0101 |
| 5 | scale → 9 | escalated | 5 | 31.6 s | $0.0052 |

All five identified the root cause and proposed 9 replicas with the same arithmetic ("about 75%
utilization", "about 400 connections, under the 600 max"). That arithmetic is right. Two simulator
bugs made every run fail:

1. The scenario's success rule was "healthy only with ≥ 10 replicas", which the telemetry did not
   imply.
2. Telemetry did not change after a remediation, so re-investigation still showed saturated pools at
   9 replicas. Haiku reported the contradiction ("connections (283) are below pool capacity (360)")
   and escalated rather than scaling further.

Two harness problems also showed up: the validation script approved every proposal (in run 3 it
approved a speculative flag toggle and a restart at confidence 0.30–0.35), and rejected diagnosis
submissions were not audited (run 4 submitted five times; the likely cause, undisclosed length
limits, could not be confirmed from the trail).

## Fixes before run 5

- Health is derived from the same demand model that generates the telemetry; `verify_health` reads
  the same series as `get_metrics`.
- A simulated clock: a remediation is recorded in the change history and the telemetry after it
  reflects the new state.
- Rejected diagnosis submissions are audited as `agent.diagnosis_invalid` with the reason; the
  length limits are stated in the tool schema.
- The validation approver applies explicit, scenario-specific criteria
  (`scripts/validation_approver.py`) and records its reasoning in the audit trail.
- The system prompt was not changed.

## Run 5 — Haiku 5.5, after the fixes

- **Tools:** turn 1 in parallel: `get_metrics(45m)`, `get_deployments(48h)`, `get_logs(45m, WARN, 20)`;
  turn 2: `get_logs(INFO, contains="v3")`.
- **Diagnosis:** correct, confidence 0.6, 4 evidence items. Flagged `order_history_v3` as an
  unverified secondary hypothesis.
- **Proposal:** scale 6 → 9, with the database budget check (550 available).
- **Approver:** approved. Projected pool utilization 75% at 1,570 rps (limit 80%), 360 ≤ 550
  connections, confidence 0.60 (minimum 0.6), 4 valid evidence refs.
- **Outcome:** executed, healthy ×3 (pool 72–77%, p99 316–325 ms, errors 0.1%). The audited
  health-check values equal `get_metrics` for the same minutes.
- **Usage:** 3 calls, 16,895 / 2,610 tokens, 16.3 s model latency, 19.7 s end to end, **$0.0023**.

## Run 6 — Haiku 5.5 through the dashboard, checkout scenario, human approval

The full demo flow in the browser: the incident was opened from the UI as the operator, and the
approval was given by a person in the UI as `sam.lead` (sre_lead), because a rollback is high risk.

- **Tools:** turn 1 in parallel: `get_deployments(24h)`, `get_metrics(60m)` (first attempt got the
  injected 503 and was retried after 0.2 s), `get_logs(60m, WARN, 10)`; turn 2: `get_deployments(720h)`
  to check whether v2.13.2 also carried a timeout change.
- **Diagnosis:** correct, confidence 0.85. v2.14.0 moved `PAYMENT_GW_TIMEOUT_MS` from 3000 to 500,
  below the payment provider's contracted authorize p99 of 1,200 ms; errors started two minutes after
  the deploy; traffic flat and memory normal, so not a capacity problem. It stated that the link to
  the provider's latency is inferred, not measured.
- **Proposal:** `rollback_deployment` → v2.13.2 (high risk), with reasons why the lower-risk catalog
  actions would not change the configured deadline. Approved in the UI; executed; healthy ×3.
- **Usage:** 3 calls, 14,994 / 2,392 tokens, 14.1 s model latency, **$0.0021**. Mean time to resolve
  1 min 50 s, including the human wait. Audit chain valid (35 events).
- The screenshots in `docs/screenshots/` are from this run.

## Not yet validated

- The checkout scenario's rejection and escalation paths, and the inventory scenario, with a real model.
- The rejection path with a real model.
- Repeated runs after the final fixes (only one Haiku run so far), and therefore an escalation rate
  for the current version.
- Haiku's confidence was exactly the approver's minimum (0.6) in run 5, so some correct proposals may
  be rejected on confidence in repeated runs.
