# Demo recording plan (3–5 minutes)

A single take of the orders scenario with a real model and a real human approval, plus short cuts to
governance and audit. Target length: about 4 minutes.

## Before recording

- Fresh database (`dropdb agentic_ops && createdb agentic_ops`, or `docker compose down -v`), so the
  overview starts empty and incident IDs start at INC-1001.
- `AOPS_AGENT_MODE=claude`, `AOPS_CLAUDE_MODEL=claude-haiku-5-5`, `AOPS_CLAUDE_MAX_SPEND_USD=2`.
  One take costs under $0.01; budget a few takes.
- Do one rehearsal run first: with a real model, wording and replica counts vary between runs.
- Browser at 1440×900 or larger, zoom 100%, dark OS theme, bookmarks bar hidden, no other tabs.
- Acting as **Omar Haddad (operator)** at the start.
- Never show `.env`, a terminal with environment variables, or the Anthropic console.

## Script

| Time | Screen | Action | Narration (key points) |
|---|---|---|---|
| 0:00–0:25 | Overview (empty) | Point at the header: `agent claude-haiku-5-5`, policy version, live indicator | "One AI agent runs incident response under human control. The reasoning is a real Claude model; the services and telemetry are a simulated environment, so nothing real is changed." |
| 0:25–0:40 | Overview | Under **Simulate incident**, open *Orders API latency and timeouts* | "An alert fires during a promotional campaign: latency and timeouts on the orders API." |
| 0:40–1:40 | Incident detail | Let the timeline fill in. Expand one `get_metrics` result and the reasoning summary | "Nothing here is pre-scripted: the model chose these three tools and ran them in parallel. Every model turn is logged with tokens, latency and cost. The tools return analysis, not raw data: baselines, anomaly onsets, capacity limits." |
| 1:40–2:20 | Incident detail, Diagnosis panel | Click an evidence ref (`E1`) to jump to its tool result | "The diagnosis separates trigger from symptoms: campaign traffic saturated the per-replica DB pools; the database itself is healthy. Every claim cites a tool result it actually received." |
| 2:20–2:45 | Incident detail, proposal | Show Approve disabled for Omar. Hover the risk badge | "The agent can only propose. Policy classified this as medium risk and requires an approver. The agent has no tool that changes anything." |
| 2:45–3:20 | Approvals | Switch to **Alex Kim (approver)**, open **Approvals**, read the capacity math, click **Approve** | "A human makes the call. The approval is bound to the exact parameters: if they changed, execution would be blocked." |
| 3:20–3:50 | Incident detail | Watch execution, three health checks, `resolved` | "The backend re-checks the approval before executing, then verifies health three times against the updated telemetry." |
| 3:50–4:30 | Audit | Filter *Approvals*, expand the approval row (hash, prev_hash), click **Verify hash chain** | "Every step is in an append-only, hash-chained audit log with one correlation ID per workflow." |
| 4:30–4:45 | Overview | Show the resolved incident and the agent's token and latency figures (per-turn cost is in the incident timeline's `llm.call` events) | "About fifteen seconds of model time and well under a cent per investigation with Haiku." |

## Optional cut-ins (if time allows)

- **RBAC:** on the checkout scenario, the rollback is high risk: Alex cannot approve it, Sam can.
- **Rejection:** reject a proposal with a reason and show the agent re-planning with that reason.

## Screenshots to capture

All in Claude mode with `claude-haiku-5-5`, saved to `docs/screenshots/`:

| File | State |
|---|---|
| `overview.png` | Overview after the run: the incident resolved, agent token and latency figures populated |
| `incident.png` | Incident detail with the timeline, the diagnosis and the decided approval |
| `approvals.png` | Approval Center with a **pending** proposal, acting as an approver |
| `audit.png` | Audit Explorer, filtered to the workflow, one row expanded, chain verified |

## Avoid

- Claiming the agent fixed a real system, or calling the results a benchmark (see
  `docs/validation.md`: most results are single runs on one scenario).
- Recording in heuristic mode without saying so on screen.
