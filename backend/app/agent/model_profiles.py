"""Per-model request capabilities and pricing, so the agent isn't tied to one Claude model.

Set the model with ``AOPS_CLAUDE_MODEL``. Known models get the right request shape and pricing;
an unknown model id is still usable, with a conservative request shape (no fallback beta), but a
spend cap then needs explicit prices (``AOPS_CLAUDE_PRICE_INPUT_PER_MTOK`` / ``..._OUTPUT_...``).

Prices are USD per million tokens for the Claude API (first party), as of 2026-11. Check current
pricing before relying on these numbers for budgeting.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelProfile:
    model: str
    input_per_mtok: float | None
    output_per_mtok: float | None
    cache_read_per_mtok: float | None = None
    cache_write_multiplier: float = 1.25  # 5-minute TTL write premium over base input
    server_fallback: bool = False  # accepts `fallbacks: "default"` (server-side-fallback beta)
    thinking_display: bool = True  # accepts thinking.display ("summarized")
    # Some models charge more beyond a prompt-size threshold.
    long_context_threshold: int | None = None
    long_input_per_mtok: float | None = None
    long_output_per_mtok: float | None = None

    @property
    def priced(self) -> bool:
        return self.input_per_mtok is not None and self.output_per_mtok is not None

    def _rates(self, prompt_tokens: int) -> tuple[float, float]:
        assert self.input_per_mtok is not None and self.output_per_mtok is not None
        if self.long_context_threshold and prompt_tokens > self.long_context_threshold:
            return (self.long_input_per_mtok or self.input_per_mtok, self.long_output_per_mtok or self.output_per_mtok)
        return self.input_per_mtok, self.output_per_mtok

    def cost(self, *, input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0) -> float:
        """USD for one request. ``input_tokens`` is the uncached remainder, as the API reports it."""
        prompt = input_tokens + cache_read + cache_write
        inp, out = self._rates(prompt)
        read = self.cache_read_per_mtok if self.cache_read_per_mtok is not None else inp * 0.1
        return (input_tokens * inp + cache_write * inp * self.cache_write_multiplier
                + cache_read * read + output_tokens * out) / 1_000_000

    def worst_case_cost(self, *, prompt_tokens: int, max_output_tokens: int) -> float:
        """Upper bound for a request of this size: whole prompt written to cache, full output."""
        inp, out = self._rates(prompt_tokens)
        return (prompt_tokens * inp * max(1.0, self.cache_write_multiplier) + max_output_tokens * out) / 1_000_000


KNOWN_MODELS: dict[str, ModelProfile] = {
    p.model: p
    for p in (
        ModelProfile("claude-opus-5-5", 4.00, 20.00, 0.20, server_fallback=True),
        ModelProfile("claude-opus-5", 5.00, 25.00, 0.50, server_fallback=True),
        ModelProfile("claude-sonnet-5-5", 2.00, 10.00, 0.10, server_fallback=True),
        ModelProfile("claude-sonnet-5", 2.00, 10.00, 0.20),
        ModelProfile("claude-haiku-5-5", 0.10, 0.50, 0.01, long_context_threshold=100_000,
                     long_input_per_mtok=0.50, long_output_per_mtok=2.50),
        ModelProfile("claude-fable-5-2", 8.00, 40.00, 0.20, server_fallback=True),
        ModelProfile("claude-fable-5-1", 10.00, 50.00, 0.25, server_fallback=True),
        ModelProfile("claude-opus-4-8", 5.00, 25.00, 0.50),
    )
}


PREMIUM_FAMILIES = ("claude-opus", "claude-fable", "claude-mythos")


def is_premium(model: str) -> bool:
    """Opus/Fable/Mythos tiers: never used unless explicitly allowed."""
    return model.startswith(PREMIUM_FAMILIES)


def profile_for(model: str, *, input_price: float | None = None, output_price: float | None = None) -> ModelProfile:
    """Profile for ``model``. Explicit prices override the table (e.g. negotiated or updated rates)."""
    base = KNOWN_MODELS.get(model) or ModelProfile(model, None, None, server_fallback=False, thinking_display=False)
    if input_price is None and output_price is None:
        return base
    return ModelProfile(
        model, input_price if input_price is not None else base.input_per_mtok,
        output_price if output_price is not None else base.output_per_mtok,
        base.cache_read_per_mtok, base.cache_write_multiplier, base.server_fallback, base.thinking_display,
    )


class SpendLimitReached(RuntimeError):
    pass


class SpendGuard:
    """Process-wide API spend ceiling. A call is refused unless its worst case still fits the cap."""

    def __init__(self, max_usd: float | None) -> None:
        self.max_usd = max_usd
        self.spent_usd = 0.0
        self.calls = 0

    def check(self, profile: ModelProfile, *, prompt_tokens: int, max_output_tokens: int) -> None:
        if self.max_usd is None:
            return
        if not profile.priced:
            raise SpendLimitReached(f"no pricing known for '{profile.model}'; set AOPS_CLAUDE_PRICE_*_PER_MTOK "
                                    "to use a spend cap with this model")
        worst = profile.worst_case_cost(prompt_tokens=prompt_tokens, max_output_tokens=max_output_tokens)
        if self.spent_usd + worst > self.max_usd:
            raise SpendLimitReached(
                f"spend cap ${self.max_usd:.2f}: spent ${self.spent_usd:.4f}, next call could cost up to "
                f"${worst:.4f} (~{prompt_tokens} prompt tokens + {max_output_tokens} max output)")

    def record(self, usd: float) -> None:
        self.spent_usd += usd
        self.calls += 1
