# Demo guide

Start the stack (`docker compose up --build`, or the local steps in the README) and open
<http://localhost:3000>. The header shows the agent (the model id, e.g. `claude-haiku-5-5`, in Claude mode,
or `heuristic`), the policy version, and whether the live SSE connection is up.

**Real vs. simulated.** In Claude mode the investigation, diagnosis and proposal come from a real
model call, so the exact tools, wording and numbers vary between runs. The services, telemetry and
the effect of each remediation are simulated. In heuristic mode everything is deterministic and the
walkthrough below plays out exactly as written; with Claude, the paths are the likely ones, not
guaranteed.

## 1. Capacity: connection pool exhaustion (recommended opener)

1. Acting as **Omar Haddad (operator)**, open *Orders API latency and timeouts* from **Simulate incident**.
2. Watch the timeline fill in from real events: model turns (`llm.call` with tokens, latency and cost),
   the tool calls the model chose, and its reasoning summaries.
3. The **Diagnosis** panel shows the root cause (campaign traffic saturating the per-replica DB pools;
   the database itself healthy), confidence and evidence. Click an evidence ref (`E1`…) to jump to the
   tool result it cites.
4. The proposal is `scale_service` (medium risk), typically 6 → 9–13 replicas with a capacity
   calculation against the database's connection budget. Approve and Reject are disabled for Omar.
5. Switch to **Alex Kim (approver)** and open **Approvals**. Approve. Execution, three health checks
   against the updated telemetry, then `workflow.completed: resolved`.

## 2. High-risk action: bad deploy

1. Open *Checkout error rate above SLO*. The first `get_metrics` attempt gets an injected **503** and
   is retried with backoff.
2. The justified proposal is `rollback_deployment → v2.13.2`, **high risk**. As **Alex**, approval is
   still disabled: high risk requires `sre_lead`.
3. Switch to **Sam Okafor (sre_lead)** and approve.

## 3. Rejection, then an alternative: memory leak

1. Open *Inventory pods OOMKilled repeatedly*. The evidence ties the OOMs to feature flag
   `sku_cache_v2`, enabled 5 minutes before onset; the justified proposal turns it off (**low risk**).
2. As **Alex**, click **Reject…** and give a reason (required), e.g. *"Flag owner unavailable; need a
   non-config fix"*.
3. The agent re-analyzes with your reason in context. A restart is a likely alternative.
4. If you approve a restart, verification reports `at_risk`: SLOs pass, but memory is climbing again.
   The outcome is **resolved / mitigated, follow-up required**.

## 4. Ineffective fix, then escalation

1. Open the checkout scenario again. As **Sam**, reject the rollback ("release freeze").
2. Approve whatever alternative is proposed (e.g. a restart). Verification fails, because nothing
   but the rollback undoes the bad config, and the agent re-investigates with the post-change
   telemetry in view. With no safe option left it **escalates** to humans.

## 5. Audit and recovery

- **Audit** page: filter by *Approvals*, *Tool calls* or *Agent reasoning*, search any text, expand a
  row to see its payload, `hash` and `prev_hash`. **Verify hash chain** recomputes every hash.
- Leave a workflow in *Awaiting approval*, stop the API, start it again, then approve. The workflow
  resumes from its Postgres checkpoint.
- In `psql`, `UPDATE audit_events SET summary='x' WHERE seq=1;` fails: the table is append-only.
