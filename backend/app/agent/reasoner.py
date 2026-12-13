"""Reasoning backends.

``ClaudeReasoner`` runs a manual tool-use loop against Claude via the Anthropic SDK. A manual loop
(rather than an SDK tool runner) is deliberate: every model turn and tool call must be audited,
and only read-only tools are ever offered to the model.

``HeuristicReasoner`` is a deterministic, rule-based analyzer that calls the *same* tools and
derives its conclusion from their outputs (change-point detection + change correlation). It exists
so the system is testable and demoable without an LLM; it is never presented as an LLM.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

import anthropic
from pydantic import ValidationError

from app.agent.model_profiles import KNOWN_MODELS, SpendGuard, SpendLimitReached, is_premium, profile_for
from app.agent.prompts import SUBMIT_DIAGNOSIS_TOOL, SYSTEM_PROMPT, build_user_message
from app.agent.tools import LLM_TOOL_SCHEMAS, ToolResult
from app.config import Settings
from app.domain.enums import RemediationAction
from app.domain.models import Diagnosis, Evidence, RejectedProposal, RemediationProposal

CallTool = Callable[[str, dict[str, Any]], Awaitable[ToolResult]]
Emit = Callable[..., Awaitable[None]]  # emit(event_type, summary, payload, latency_ms=None)


class ReasoningError(RuntimeError):
    """The reasoner could not produce a valid diagnosis (API failure, refusal, budget exhausted)."""


@dataclass
class AnalysisRequest:
    incident: dict[str, Any]
    prior_diagnosis: dict[str, Any] | None = None
    rejected: list[RejectedProposal] = field(default_factory=list)
    note: str | None = None


@dataclass
class Usage:
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: float = 0.0
    cost_usd: float | None = 0.0  # None when the serving model's price is unknown


class Reasoner(Protocol):
    name: str
    model: str | None

    async def analyze(self, req: AnalysisRequest, call_tool: CallTool, emit: Emit) -> tuple[Diagnosis, Usage]: ...


# =============================================================================================
# Claude
# =============================================================================================

class ClaudeReasoner:
    name = "claude"

    def __init__(self, settings: Settings, client: anthropic.AsyncAnthropic | None = None,
                 spend: SpendGuard | None = None) -> None:
        self.settings = settings
        self.model = settings.claude_model
        self.profile = profile_for(self.model, input_price=settings.claude_price_input_per_mtok,
                                   output_price=settings.claude_price_output_per_mtok)
        self.spend = spend or SpendGuard(settings.claude_max_spend_usd)
        self.client = client or anthropic.AsyncAnthropic(timeout=settings.claude_request_timeout_s, max_retries=2)
        self.tools = [{"name": n, **spec} for n, spec in LLM_TOOL_SCHEMAS.items()] + [SUBMIT_DIAGNOSIS_TOOL]

    def _request(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        """Request parameters for the configured model; capability-dependent fields are opt-in."""
        thinking: dict[str, Any] = {"type": "adaptive"}
        if self.profile.thinking_display:
            thinking["display"] = "summarized"  # reasoning summaries appear in the audit timeline
        req: dict[str, Any] = {
            "model": self.model, "max_tokens": self.settings.claude_max_tokens, "system": SYSTEM_PROMPT,
            "messages": messages, "tools": self.tools, "thinking": thinking,
            "output_config": {"effort": self.settings.claude_effort}, "cache_control": {"type": "ephemeral"},
        }
        if self.profile.server_fallback and self.settings.claude_server_fallback:
            # On a safety-classifier decline, the API re-runs the request on a fallback model.
            req["betas"] = ["server-side-fallback-2026-07-01"]
            req["fallbacks"] = "default"
        return req

    async def analyze(self, req: AnalysisRequest, call_tool: CallTool, emit: Emit) -> tuple[Diagnosis, Usage]:
        usage = Usage()
        messages: list[dict[str, Any]] = [{
            "role": "user",
            "content": build_user_message(req.incident, req.prior_diagnosis,
                                          [r.model_dump(mode="json") for r in req.rejected], req.note),
        }]

        rejected_submissions = 0
        for turn in range(1, self.settings.claude_max_turns + 1):
            request = self._request(messages)
            try:
                self.spend.check(self.profile, prompt_tokens=_approx_prompt_tokens(request),
                                 max_output_tokens=self.settings.claude_max_tokens)
            except SpendLimitReached as exc:
                raise ReasoningError(str(exc)) from exc
            t0 = time.perf_counter()
            try:
                resp = await self.client.beta.messages.create(**request)
            except anthropic.AuthenticationError as exc:
                raise ReasoningError(f"Anthropic authentication failed: {exc.message}") from exc
            except anthropic.RateLimitError as exc:
                raise ReasoningError("Anthropic rate limit exceeded after SDK retries") from exc
            except anthropic.APIStatusError as exc:
                raise ReasoningError(f"Anthropic API error {exc.status_code}: {exc.message}") from exc
            except anthropic.APIConnectionError as exc:
                raise ReasoningError(f"Anthropic API unreachable: {exc}") from exc
            except TypeError as exc:
                # The SDK raises TypeError when no credential source can be resolved.
                if "authentication" in str(exc).lower():
                    raise ReasoningError("no Anthropic credentials available (set ANTHROPIC_API_KEY or run "
                                         "`ant auth login`)") from exc
                raise

            latency = (time.perf_counter() - t0) * 1000
            if resp.model != self.model:
                # Never accept a turn served by a different model: it may cost more, and the operator
                # chose this model on purpose. Server-side fallback is off unless explicitly enabled.
                if not (self.settings.claude_server_fallback and _cost_rank(resp.model) <= _cost_rank(self.model)):
                    raise ReasoningError(f"response served by '{resp.model}', not the configured '{self.model}'; "
                                         "refusing to continue on a different model")
            u = resp.usage
            cache_read = getattr(u, "cache_read_input_tokens", 0) or 0
            cache_write = getattr(u, "cache_creation_input_tokens", 0) or 0
            in_tok = (u.input_tokens or 0) + cache_read + cache_write
            # Bill at the model that actually served the turn (a server-side fallback may differ).
            served = KNOWN_MODELS.get(resp.model, self.profile)
            cost = served.cost(input_tokens=u.input_tokens or 0, output_tokens=u.output_tokens or 0,
                               cache_read=cache_read, cache_write=cache_write) if served.priced else None
            if cost is not None:
                self.spend.record(cost)
            usage.llm_calls += 1
            usage.input_tokens += in_tok
            usage.output_tokens += u.output_tokens or 0
            usage.latency_ms += latency
            usage.cost_usd = None if cost is None or usage.cost_usd is None else usage.cost_usd + cost

            tool_uses = [b for b in resp.content if b.type == "tool_use"]
            await emit("llm.call", f"{resp.model} turn {turn}: stop={resp.stop_reason}, "
                       f"{in_tok} in / {u.output_tokens} out tokens, {len(tool_uses)} tool call(s)",
                       {"model": resp.model, "turn": turn, "stop_reason": resp.stop_reason,
                        "input_tokens": in_tok, "output_tokens": u.output_tokens,
                        "uncached_input_tokens": u.input_tokens, "cache_read_input_tokens": cache_read,
                        "cache_creation_input_tokens": cache_write, "cost_usd": cost,
                        "spent_usd_total": round(self.spend.spent_usd, 6),
                        "tool_calls": [b.name for b in tool_uses]},
                       latency_ms=latency)
            if usage.input_tokens > self.settings.claude_max_input_tokens_per_analysis:
                raise ReasoningError(
                    f"token budget exceeded: {usage.input_tokens} input tokens > "
                    f"{self.settings.claude_max_input_tokens_per_analysis} for one analysis")
            for b in resp.content:
                if b.type == "thinking" and getattr(b, "thinking", ""):
                    await emit("agent.reasoning", b.thinking[:280], {"text": b.thinking})
                elif b.type == "text" and b.text.strip():
                    await emit("agent.note", b.text.strip()[:280], {"text": b.text})

            if resp.stop_reason == "refusal":
                details = getattr(resp, "stop_details", None)
                raise ReasoningError(f"model declined the request ({getattr(details, 'category', None)})")
            if resp.stop_reason == "max_tokens":
                raise ReasoningError("model response hit max_tokens before completing")

            messages.append({"role": "assistant", "content": resp.content})

            if resp.stop_reason == "pause_turn":
                continue
            if not tool_uses:
                messages.append({"role": "user", "content": "Call submit_diagnosis to finish."})
                continue

            submit = next((b for b in tool_uses if b.name == "submit_diagnosis"), None)
            investigative = [b for b in tool_uses if b.name != "submit_diagnosis"]
            results = await asyncio.gather(*(call_tool(b.name, dict(b.input)) for b in investigative))
            tool_results: list[dict[str, Any]] = []
            for block, result in zip(investigative, results, strict=True):
                tool_results.append({
                    "type": "tool_result", "tool_use_id": block.id,
                    "content": _json(result.for_model()), "is_error": not result.ok,
                })
            if submit is not None:
                raw = dict(submit.input)
                try:
                    diagnosis = _parse_diagnosis(raw)
                except (ValidationError, ValueError) as exc:
                    problems = _validation_problems(exc)
                    rejected_submissions += 1
                    await emit("agent.diagnosis_invalid",
                               f"submit_diagnosis rejected (attempt {rejected_submissions}): " + "; ".join(problems)[:220],
                               {"turn": turn, "attempt": rejected_submissions, "reason": "validation",
                                "problems": problems, "field_lengths": _field_lengths(raw)})
                    tool_results.append({"type": "tool_result", "tool_use_id": submit.id, "is_error": True,
                                         "content": "Invalid diagnosis, fix and resubmit: " + "; ".join(problems)})
                else:
                    if not investigative:
                        return diagnosis, usage
                    rejected_submissions += 1
                    await emit("agent.diagnosis_invalid",
                               f"submit_diagnosis rejected (attempt {rejected_submissions}): submitted in the same "
                               "turn as other tool calls, before reading their results",
                               {"turn": turn, "attempt": rejected_submissions, "reason": "premature",
                                "pending_tools": [b.name for b in investigative]})
                    tool_results.append({"type": "tool_result", "tool_use_id": submit.id, "is_error": True,
                                         "content": "Submit only after reading the results of your other tool calls."})
            messages.append({"role": "user", "content": tool_results})

        raise ReasoningError(f"no diagnosis after {self.settings.claude_max_turns} model turns")


def _cost_rank(model: str) -> float:
    p = KNOWN_MODELS.get(model)
    return p.output_per_mtok if p and p.output_per_mtok is not None else float("inf")


def _approx_prompt_tokens(request: dict[str, Any]) -> int:
    """Deliberately high estimate of a request's prompt size (~3 chars/token over the JSON)."""
    def plain(v: Any) -> Any:
        return v.model_dump() if hasattr(v, "model_dump") else v
    msgs = [{"role": m["role"], "content": [plain(b) for b in m["content"]] if isinstance(m["content"], list)
             else m["content"]} for m in request["messages"]]
    import json
    size = len(json.dumps([request["system"], request["tools"], msgs], default=str))
    return size // 3 + 500


def _validation_problems(exc: Exception) -> list[str]:
    """Readable, model-actionable problems (field path, what is wrong, actual size where relevant)."""
    if isinstance(exc, ValidationError):
        out = []
        for e in exc.errors():
            loc = ".".join(str(x) for x in e["loc"]) or "diagnosis"
            msg = e["msg"]
            if e["type"] in {"string_too_long", "too_long"} and isinstance(e.get("input"), (str, list)):
                msg += f" (got {len(e['input'])})"
            out.append(f"{loc}: {msg}")
        return out
    return [str(exc)]


def _field_lengths(raw: dict[str, Any]) -> dict[str, int]:
    lengths = {k: len(v) for k, v in raw.items() if isinstance(v, str)}
    lengths["evidence_items"] = len(raw.get("evidence") or [])
    proposal = raw.get("proposal")
    if isinstance(proposal, dict):
        lengths.update({f"proposal.{k}": len(v) for k, v in proposal.items() if isinstance(v, str)})
    return lengths


def _parse_diagnosis(raw: dict[str, Any]) -> Diagnosis:
    proposal = raw.get("proposal")
    if proposal is not None:
        proposal = RemediationProposal.model_validate(proposal)
    return Diagnosis.model_validate({**raw, "proposal": proposal})


def _json(value: Any) -> str:
    import json
    return json.dumps(value, default=str, separators=(",", ":"))


# =============================================================================================
# Deterministic heuristic analyzer
# =============================================================================================

@dataclass
class _Candidate:
    score: float
    proposal: RemediationProposal
    root_cause: str
    evidence: list[Evidence]


class HeuristicReasoner:
    """Rule-based analysis over real tool outputs. No LLM, fully deterministic."""

    name = "heuristic"
    model = None

    async def analyze(self, req: AnalysisRequest, call_tool: CallTool, emit: Emit) -> tuple[Diagnosis, Usage]:
        service = req.incident["service"]
        await emit("agent.note", "Collecting change history, metrics and error logs.", {})
        deps, mets, logs = await asyncio.gather(
            call_tool("get_deployments", {"service": service, "since_hours": 336}),
            call_tool("get_metrics", {"service": service, "metrics": None, "window_minutes": 180}),
            call_tool("get_logs", {"service": service, "since_minutes": 60, "level": "WARN", "limit": 20}),
        )
        failed = [r for r in (deps, mets, logs) if not r.ok]
        if failed:
            raise ReasoningError("required telemetry unavailable: " + "; ".join(f"{r.tool}: {r.error}" for r in failed))

        candidates = self._candidates(service, deps, mets, logs)
        rejected_exact = {(r.action, _canon(r.params)) for r in req.rejected}
        rejected_actions_by_human = {r.action for r in req.rejected if r.by not in {"policy", "verification"}}
        viable = [c for c in candidates
                  if (c.proposal.action, _canon(c.proposal.params())) not in rejected_exact
                  and c.proposal.action not in rejected_actions_by_human]
        viable.sort(key=lambda c: c.score, reverse=True)

        onset_ev = self._onset_evidence(mets)
        if not viable:
            diag = Diagnosis(
                summary=f"No remaining safe remediation for {service}; escalating to on-call.",
                root_cause=candidates[0].root_cause if candidates else "Inconclusive from available telemetry.",
                confidence=0.3,
                evidence=[onset_ev] if onset_ev else [Evidence(ref=mets.evidence_ref or "E0", source="get_metrics",
                                                              observation="Telemetry reviewed.")],
                proposal=None,
                no_action_reason="All candidate actions were rejected or proved ineffective.",
            )
            return diag, Usage()

        best = viable[0]
        evidence = ([onset_ev] if onset_ev else []) + best.evidence
        diag = Diagnosis(
            summary=f"{service}: {best.root_cause.split('.')[0]}.",
            root_cause=best.root_cause,
            confidence=round(best.score, 2),
            evidence=evidence[:12],
            proposal=best.proposal,
        )
        return diag, Usage()

    # -- analysis helpers --

    def _onset_evidence(self, mets: ToolResult) -> Evidence | None:
        onset = _earliest_onset(mets.data or {})
        if onset is None:
            return None
        name, ts, first, last = onset
        return Evidence(ref=mets.evidence_ref or "", source="get_metrics",
                        observation=f"{name} departs from baseline at {ts} ({first} → {last}).")

    def _candidates(self, service: str, deps: ToolResult, mets: ToolResult, logs: ToolResult) -> list[_Candidate]:
        d, m, lg = deps.data or {}, mets.data or {}, logs.data or {}
        onset = _earliest_onset(m)
        onset_ts = _parse(onset[1]) if onset else None
        current = d["current"]
        out: list[_Candidate] = []
        patterns = " ".join(p["pattern"].lower() for p in lg.get("top_patterns", []))
        top_pattern = lg["top_patterns"][0]["pattern"] if lg.get("top_patterns") else None
        log_ev = Evidence(ref=logs.evidence_ref or "", source="get_logs",
                          observation=f"Dominant error pattern: {top_pattern}") if top_pattern else None

        for change in d["changes"]:
            if onset_ts is None:
                break
            delta_min = (onset_ts - _parse(change["timestamp"])).total_seconds() / 60
            if not (-2 <= delta_min <= 30):
                continue
            if change["kind"] == "deploy" and change["version"] == current["version"]:
                previous = _previous_version(d["changes"], change)
                if previous:
                    ev = [Evidence(ref=deps.evidence_ref or "", source="get_deployments",
                                   observation=f"{change['version']} deployed {delta_min:.0f} min before onset: "
                                               f"{change['summary']} {change.get('details') or ''}".strip())]
                    out.append(_Candidate(0.9 if log_ev else 0.8, RemediationProposal(
                        action=RemediationAction.ROLLBACK_DEPLOYMENT, service=service, target_version=previous,
                        rationale=f"Anomaly began {delta_min:.0f} min after {change['version']} was deployed; "
                                  f"{previous} was stable before it.",
                        expected_outcome=f"Error rate and latency return to pre-{change['version']} baseline.",
                    ), f"Regression introduced by deployment {change['version']} ({change['summary']}).",
                        ev + ([log_ev] if log_ev else [])))
            if change["kind"] == "config_change" and change.get("details", {}).get("flag"):
                flag = change["details"]["flag"]
                if current["feature_flags"].get(flag) == change["details"].get("to"):
                    ev = [Evidence(ref=deps.evidence_ref or "", source="get_deployments",
                                   observation=f"Flag {flag} changed to {change['details'].get('to')} "
                                               f"{delta_min:.0f} min before onset ({change['change_ref']}).")]
                    out.append(_Candidate(0.85, RemediationProposal(
                        action=RemediationAction.TOGGLE_FEATURE_FLAG, service=service, flag=flag,
                        flag_enabled=bool(change["details"].get("from")),
                        rationale=f"Degradation started {delta_min:.0f} min after {flag} was switched; reverting "
                                  "the flag removes the trigger without a redeploy.",
                        expected_outcome="Resource usage and error rate return to baseline.",
                    ), f"Behaviour enabled by feature flag {flag} ({change['summary']}).",
                        ev + ([log_ev] if log_ev else [])))

        rps = m.get("metrics", {}).get("rps")
        if rps and rps["baseline"] > 0:
            ratio = rps["current"] / rps["baseline"]
            if ratio >= 1.6 and ("pool" in patterns or "connection" in patterns):
                replicas = int(current["replicas"])
                target = min(20, int(replicas * 3), math.ceil(replicas * ratio * 1.1))
                db_cap = _max_replicas_for_db(d)
                if db_cap is not None:
                    target = min(target, db_cap)
                ev = [Evidence(ref=mets.evidence_ref or "", source="get_metrics",
                               observation=f"rps rose {ratio:.1f}x ({rps['baseline']} → {rps['current']}).")]
                out.append(_Candidate(0.8, RemediationProposal(
                    action=RemediationAction.SCALE_SERVICE, service=service, replicas=target,
                    rationale=f"Traffic is {ratio:.1f}x baseline and connection pools are saturated; scaling "
                              f"{replicas}→{target} restores per-replica headroom.",
                    expected_outcome="Pool utilization below 85% and p99 latency within SLO.",
                ), f"Traffic surge ({ratio:.1f}x) exhausted per-replica database connection pools.",
                    ev + ([log_ev] if log_ev else [])))

        mem = m.get("metrics", {}).get("memory_pct")
        if mem and mem["max"] >= 90:
            out.append(_Candidate(0.5, RemediationProposal(
                action=RemediationAction.RESTART_SERVICE, service=service,
                rationale="Memory near limit; a rolling restart frees heap and buys time.",
                expected_outcome="Immediate relief; recurrence likely if a leak persists.",
            ), "Memory exhaustion (possible leak).",
                [Evidence(ref=mets.evidence_ref or "", source="get_metrics",
                          observation=f"memory_pct peaked at {mem['max']}%.")]))

        out.append(_Candidate(0.3, RemediationProposal(
            action=RemediationAction.RESTART_SERVICE, service=service,
            rationale="Generic mitigation when no specific trigger was identified.",
            expected_outcome="Possible relief if the fault is transient process state.",
        ), "Inconclusive; no correlated change found.",
            [log_ev] if log_ev else [Evidence(ref=mets.evidence_ref or "", source="get_metrics",
                                              observation="Telemetry reviewed; no correlated change.")]))
        # De-duplicate identical proposals, keeping the highest score.
        seen: dict[tuple[str, str], _Candidate] = {}
        for c in out:
            k = (c.proposal.action.value, _canon(c.proposal.params()))
            if k not in seen or seen[k].score < c.score:
                seen[k] = c
        return list(seen.values())


def _earliest_onset(m: dict[str, Any]) -> tuple[str, str, float, float] | None:
    best: tuple[str, str, float, float] | None = None
    for name, stats in m.get("metrics", {}).items():
        ts = stats.get("onset")
        if ts and (best is None or ts < best[1]):
            best = (name, ts, stats["baseline"], stats["current"])
    return best


def _max_replicas_for_db(d: dict[str, Any]) -> int | None:
    """Largest replica count whose connection pools still fit the database's max_connections."""
    pool = d["current"].get("runtime_config", {}).get("db_pool_max_per_replica")
    db = next((x for x in d.get("dependencies", {}).values() if "max_connections" in x), None)
    if not pool or db is None:
        return None
    others = sum(c["pool_max"] for c in db.get("other_clients", []))
    return (db["max_connections"] - db.get("reserved_superuser_connections", 0) - others) // pool


def _previous_version(changes: list[dict[str, Any]], change: dict[str, Any]) -> str | None:
    deploys = sorted((c for c in changes if c["kind"] == "deploy"), key=lambda c: c["timestamp"])
    for i, c in enumerate(deploys):
        if c["id"] == change["id"] and i > 0:
            return deploys[i - 1]["version"]
    return None


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _canon(params: dict[str, Any]) -> str:
    import json
    return json.dumps(params, sort_keys=True)


def build_reasoner(settings: Settings) -> Reasoner:
    """Select the reasoning backend. ``claude`` never falls back: missing credentials stop startup."""
    import logging
    log = logging.getLogger(__name__)
    has_creds = _has_anthropic_credentials()
    if settings.agent_mode in {"claude", "auto"} and is_premium(settings.claude_model) \
            and not settings.claude_allow_premium_models:
        raise RuntimeError(f"AOPS_CLAUDE_MODEL={settings.claude_model} is a premium model. Set "
                           "AOPS_CLAUDE_ALLOW_PREMIUM_MODELS=true to use it on purpose, or pick "
                           "claude-haiku-5-5 (default) or claude-sonnet-5-5.")
    if settings.agent_mode == "claude":
        if not has_creds:
            raise RuntimeError("AOPS_AGENT_MODE=claude but no Anthropic credentials were found "
                               "(ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, or an `ant auth login` profile). "
                               "Refusing to start rather than falling back to the heuristic analyzer.")
        return ClaudeReasoner(settings)
    if settings.agent_mode == "auto" and has_creds:
        return ClaudeReasoner(settings)
    if settings.agent_mode == "auto":
        log.warning("AOPS_AGENT_MODE=auto and no Anthropic credentials found: using the deterministic "
                    "HEURISTIC analyzer (no LLM). Set AOPS_AGENT_MODE=claude to require Claude.")
    return HeuristicReasoner()


def _has_anthropic_credentials() -> bool:
    """Mirror the SDK's credential sources: env key/token, an `ant` profile, or workload identity."""
    import os
    from pathlib import Path
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return True
    if os.environ.get("ANTHROPIC_FEDERATION_RULE_ID") and os.environ.get("ANTHROPIC_ORGANIZATION_ID"):
        return True
    return os.environ.get("ANTHROPIC_PROFILE") is not None or (Path.home() / ".config" / "anthropic").exists()
