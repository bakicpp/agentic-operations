"""The Claude tool-use loop, exercised against a scripted stand-in for the Anthropic client.

The fake client returns pre-scripted Messages API responses so the loop's control flow (tool
dispatch, parallel tool results, validation retries, refusals, turn budget) can be tested without
network access. Live behaviour is exercised by running the app with AOPS_AGENT_MODE=claude.
"""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest

from app.agent.reasoner import AnalysisRequest, ClaudeReasoner, ReasoningError
from app.agent.tools import ToolResult
from app.config import Settings

INCIDENT = {"id": "INC-1", "title": "t", "service": "orders-api", "severity": "SEV2", "description": "d",
            "detected_at": "2026-12-01T00:00:00Z"}

GOOD_DIAGNOSIS = {
    "summary": "Pool exhaustion", "root_cause": "traffic surge", "confidence": 0.8,
    "evidence": [{"ref": "E1", "source": "get_metrics", "observation": "rps 2.4x"}],
    "proposal": {"action": "scale_service", "service": "orders-api", "target_version": None, "replicas": 12,
                 "flag": None, "flag_enabled": None, "rationale": "r", "expected_outcome": "e"},
    "no_action_reason": None,
}


def tool_use(id_: str, name: str, inp: dict[str, Any]) -> NS:
    return NS(type="tool_use", id=id_, name=name, input=inp)


def response(*blocks: NS, stop: str = "tool_use") -> NS:
    return NS(content=list(blocks), stop_reason=stop, model=None, stop_details=None,
              usage=NS(input_tokens=100, output_tokens=50, cache_read_input_tokens=0, cache_creation_input_tokens=0))


class FakeClient:
    def __init__(self, script: list[NS]) -> None:
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []
        self.beta = NS(messages=NS(create=self._create))

    async def _create(self, **kwargs: Any) -> NS:
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})  # snapshot
        resp = self.script.pop(0)
        resp.model = resp.model or kwargs["model"]  # served by the requested model unless a test says otherwise
        return resp


async def run(script: list[NS], max_turns: int = 6):
    client = FakeClient(script)
    reasoner = ClaudeReasoner(Settings(claude_max_turns=max_turns), client=client)  # type: ignore[arg-type]
    calls: list[tuple[str, dict]] = []
    events: list[str] = []

    async def call_tool(name: str, args: dict) -> ToolResult:
        calls.append((name, args))
        return ToolResult(name, ok=True, data={"x": 1}, evidence_ref=f"E{len(calls)}")

    async def emit(event_type: str, summary: str, payload: dict, latency_ms: float | None = None) -> None:
        events.append(event_type)

    diag, usage = await reasoner.analyze(AnalysisRequest(incident=INCIDENT), call_tool, emit)
    return diag, usage, client, calls, events


async def test_tool_loop_to_diagnosis():
    diag, usage, client, calls, events = await run([
        response(NS(type="thinking", thinking="Check changes and saturation."),
                 NS(type="text", text="Checking metrics and deploys."),
                 tool_use("t1", "get_metrics", {"service": "orders-api", "metrics": None, "window_minutes": 60}),
                 tool_use("t2", "get_deployments", {"service": "orders-api", "since_hours": None})),
        response(tool_use("t3", "submit_diagnosis", GOOD_DIAGNOSIS)),
    ])
    assert diag.proposal and diag.proposal.replicas == 12
    assert [c[0] for c in calls] == ["get_metrics", "get_deployments"]
    assert usage.llm_calls == 2 and usage.input_tokens == 200 and usage.output_tokens == 100
    assert events.count("llm.call") == 2 and "agent.reasoning" in events and "agent.note" in events
    # Both tool results go back in ONE user message, matched by tool_use_id.
    second = client.requests[1]["messages"]
    results = second[-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["t1", "t2"]
    # The model is never offered a state-changing tool.
    offered = {t["name"] for t in client.requests[0]["tools"]}
    assert offered == {"get_logs", "get_metrics", "get_deployments", "submit_diagnosis"}
    assert client.requests[0]["thinking"]["type"] == "adaptive"


async def test_invalid_diagnosis_is_returned_as_tool_error_and_retried():
    bad = {**GOOD_DIAGNOSIS, "confidence": 3.5}
    diag, usage, client, _, _ = await run([
        response(tool_use("t1", "submit_diagnosis", bad)),
        response(tool_use("t2", "submit_diagnosis", GOOD_DIAGNOSIS)),
    ])
    err = client.requests[1]["messages"][-1]["content"][0]
    assert err["is_error"] and "Invalid diagnosis" in err["content"]
    assert diag.confidence == 0.8 and usage.llm_calls == 2


async def test_end_turn_without_submission_is_nudged():
    diag, *_ = await run([
        response(NS(type="text", text="I think it's the pool."), stop="end_turn"),
        response(tool_use("t1", "submit_diagnosis", GOOD_DIAGNOSIS)),
    ])
    assert diag.root_cause == "traffic surge"


async def test_refusal_fails_safe():
    r = response(stop="refusal")
    r.stop_details = NS(category="cyber")
    with pytest.raises(ReasoningError, match="declined"):
        await run([r])


async def test_turn_budget_is_bounded():
    loop = [response(tool_use(f"t{i}", "get_logs", {"service": "orders-api"})) for i in range(3)]
    with pytest.raises(ReasoningError, match="no diagnosis after 3"):
        await run(loop, max_turns=3)


async def test_token_budget_is_enforced():
    loop = [response(tool_use(f"t{i}", "get_logs", {"service": "orders-api"})) for i in range(5)]
    client = FakeClient(loop)
    reasoner = ClaudeReasoner(Settings(claude_max_turns=10, claude_max_input_tokens_per_analysis=10_000),
                              client=client)  # type: ignore[arg-type]
    for r in loop:
        r.usage.input_tokens = 6_000

    async def call_tool(name, args):
        return ToolResult(name, ok=True, data={}, evidence_ref="E1")

    async def emit(*a, **k):
        pass

    with pytest.raises(ReasoningError, match="token budget exceeded"):
        await reasoner.analyze(AnalysisRequest(incident=INCIDENT), call_tool, emit)
    assert len(client.requests) == 2


def test_claude_mode_never_falls_back(monkeypatch, tmp_path):
    from app.agent import reasoner as mod
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_FEDERATION_RULE_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(RuntimeError, match="Refusing to start"):
        mod.build_reasoner(Settings(agent_mode="claude"))
    assert mod.build_reasoner(Settings(agent_mode="auto")).name == "heuristic"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    assert mod.build_reasoner(Settings(agent_mode="claude")).name == "claude"


@pytest.mark.parametrize("model,enable,fallback,display", [
    ("claude-opus-5-5", True, True, True),
    ("claude-sonnet-5-5", True, True, True),
    ("claude-sonnet-5-5", False, False, True),  # off by default: only the configured model is billed
    ("claude-haiku-5-5", True, False, True),  # Haiku 5.5 has no server-side fallback
    ("claude-some-future-model", True, False, False),  # unknown: conservative request shape
])
async def test_request_shape_follows_model_profile(model, enable, fallback, display):
    client = FakeClient([response(tool_use("t", "submit_diagnosis", GOOD_DIAGNOSIS))])
    reasoner = ClaudeReasoner(Settings(claude_model=model, claude_server_fallback=enable),
                              client=client)  # type: ignore[arg-type]

    async def noop(*a, **k):
        return None

    await reasoner.analyze(AnalysisRequest(incident=INCIDENT), noop, noop)
    req = client.requests[0]
    assert req["model"] == model
    assert ("fallbacks" in req) is fallback and ("betas" in req) is fallback
    assert ("display" in req["thinking"]) is display and req["thinking"]["type"] == "adaptive"


def test_cost_accounting_uses_cache_rates():
    from app.agent.model_profiles import profile_for
    p = profile_for("claude-opus-5-5")
    # 1M uncached in ($4) + 1M cache read ($0.20) + 1M cache write ($5) + 1M out ($20)
    assert p.cost(input_tokens=1_000_000, cache_read=1_000_000, cache_write=1_000_000,
                  output_tokens=1_000_000) == pytest.approx(29.20)
    assert profile_for("claude-x", input_price=1.0, output_price=2.0).priced
    assert not profile_for("claude-x").priced


async def test_spend_cap_refuses_a_call_that_could_exceed_it():
    client = FakeClient([response(tool_use("t", "submit_diagnosis", GOOD_DIAGNOSIS))])
    # Haiku worst case for one call: 16k output tokens x $0.50/M = $0.008 alone, above a $0.005 cap.
    reasoner = ClaudeReasoner(Settings(claude_max_spend_usd=0.005), client=client)  # type: ignore[arg-type]

    async def noop(*a, **k):
        return None

    with pytest.raises(ReasoningError, match="spend cap"):
        await reasoner.analyze(AnalysisRequest(incident=INCIDENT), noop, noop)
    assert client.requests == []  # refused before anything was sent


async def test_spend_is_tracked_per_call():
    client = FakeClient([response(tool_use("t", "submit_diagnosis", GOOD_DIAGNOSIS))])
    reasoner = ClaudeReasoner(Settings(claude_max_spend_usd=2.0), client=client)  # type: ignore[arg-type]

    async def noop(*a, **k):
        return None

    _, usage = await reasoner.analyze(AnalysisRequest(incident=INCIDENT), noop, noop)
    expected = (100 * 0.10 + 50 * 0.50) / 1e6  # default model: claude-haiku-5-5
    assert usage.cost_usd == pytest.approx(expected) and reasoner.spend.spent_usd == pytest.approx(expected)


def test_default_model_is_haiku_and_premium_needs_opt_in(monkeypatch):
    from app.agent import reasoner as mod
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    assert Settings().claude_model == "claude-haiku-5-5"
    assert mod.build_reasoner(Settings(agent_mode="claude")).model == "claude-haiku-5-5"
    assert mod.build_reasoner(Settings(agent_mode="claude", claude_model="claude-sonnet-5-5")).model == "claude-sonnet-5-5"
    for premium in ("claude-opus-5-5", "claude-fable-5-2"):
        with pytest.raises(RuntimeError, match="premium"):
            mod.build_reasoner(Settings(agent_mode="claude", claude_model=premium))
    ok = mod.build_reasoner(Settings(agent_mode="claude", claude_model="claude-opus-5-5",
                                     claude_allow_premium_models=True))
    assert ok.model == "claude-opus-5-5"


@pytest.mark.parametrize("served", ["claude-opus-5-5", "claude-sonnet-5"])
async def test_response_from_another_model_is_rejected(served):
    r = response(tool_use("t", "submit_diagnosis", GOOD_DIAGNOSIS))
    r.model = served
    reasoner = ClaudeReasoner(Settings(), client=FakeClient([r]))  # type: ignore[arg-type]

    async def noop(*a, **k):
        return None

    with pytest.raises(ReasoningError, match="refusing to continue on a different model"):
        await reasoner.analyze(AnalysisRequest(incident=INCIDENT), noop, noop)


async def test_invalid_submissions_are_audited_with_the_reason():
    too_long = {**GOOD_DIAGNOSIS, "root_cause": "x" * 1500}
    client = FakeClient([
        response(tool_use("a", "submit_diagnosis", too_long)),
        response(tool_use("b", "submit_diagnosis", GOOD_DIAGNOSIS)),
    ])
    events: list[tuple[str, str, dict]] = []

    async def emit(event_type, summary, payload, latency_ms=None):
        events.append((event_type, summary, payload))

    async def call_tool(*a, **k):
        return None

    reasoner = ClaudeReasoner(Settings(), client=client)  # type: ignore[arg-type]
    diag, _ = await reasoner.analyze(AnalysisRequest(incident=INCIDENT), call_tool, emit)
    invalid = [e for e in events if e[0] == "agent.diagnosis_invalid"]
    assert len(invalid) == 1
    _, summary, payload = invalid[0]
    assert payload["reason"] == "validation" and payload["field_lengths"]["root_cause"] == 1500
    assert any("root_cause" in p and "1500" in p for p in payload["problems"]), payload["problems"]
    # The model is told exactly what to fix.
    second_request = client.requests[1]["messages"][-1]["content"][0]["content"]
    assert "root_cause" in second_request and "1200" in second_request
