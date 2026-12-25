"""Real-time cost accounting and execution guardrails (stdlib only)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


def compute_request_cost_usd(
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens: int = 0,
    pricing: dict[str, Any] | None = None,
) -> float:
    """Compute USD cost for one request; returns 0.0 when pricing is missing or zero."""
    if not isinstance(pricing, dict) or not pricing:
        return 0.0
    inp_rate = float(pricing.get("input_per_1m_usd") or 0.0)
    cached_rate = float(pricing.get("cached_input_per_1m_usd", inp_rate) or 0.0)
    out_rate = float(pricing.get("output_per_1m_usd") or 0.0)
    if inp_rate <= 0.0 and cached_rate <= 0.0 and out_rate <= 0.0:
        return 0.0
    total_in = max(0, int(input_tokens or 0))
    cached = max(0, min(total_in, int(cached_input_tokens or 0)))
    uncached = max(0, total_in - cached)
    out = max(0, int(output_tokens or 0))
    usd = (uncached * inp_rate + cached * cached_rate + out * out_rate) / 1_000_000.0
    return round(usd, 8)


def validate_guardrails(data: dict[str, Any] | None) -> dict[str, Any]:
    """Validate project/run guardrail thresholds (0 disables a limit)."""
    if data is None:
        return {
            "max_cost_usd": 0.0,
            "max_step_seconds": 0.0,
            "max_step_tokens": 0,
            "circuit_breaker_repeats": 0,
        }
    if not isinstance(data, dict):
        raise ValueError("guardrails must be an object")
    allowed = {
        "max_cost_usd",
        "max_step_seconds",
        "max_step_tokens",
        "circuit_breaker_repeats",
    }
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(f"Unsupported guardrails field(s): {', '.join(sorted(unknown))}")

    def _nonneg_float(key: str) -> float:
        val = data.get(key, 0.0)
        if type(val) is bool or not isinstance(val, (int, float)) or val < 0:
            raise ValueError(f"guardrails.{key} must be a non-negative number")
        return float(val)

    def _nonneg_int(key: str) -> int:
        val = data.get(key, 0)
        if type(val) is not int or val < 0:
            raise ValueError(f"guardrails.{key} must be a non-negative integer")
        return val

    return {
        "max_cost_usd": _nonneg_float("max_cost_usd"),
        "max_step_seconds": _nonneg_float("max_step_seconds"),
        "max_step_tokens": _nonneg_int("max_step_tokens"),
        "circuit_breaker_repeats": _nonneg_int("circuit_breaker_repeats"),
    }


@dataclass(frozen=True)
class GuardrailsConfig:
    max_cost_usd: float = 0.0
    max_step_seconds: float = 0.0
    max_step_tokens: int = 0
    circuit_breaker_repeats: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "GuardrailsConfig":
        clean = validate_guardrails(data)
        return cls(**clean)


class RunGuardrails:
    """Enforce cost, per-step time/token budgets, and tool-loop circuit breaking."""

    def __init__(self, config: GuardrailsConfig | None = None) -> None:
        self.config = config or GuardrailsConfig()
        self._last_sig: str | None = None
        self._last_state: tuple[str, Any] | None = None
        self._repeat_count: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "RunGuardrails":
        return cls(GuardrailsConfig.from_dict(data))

    def check_cost(self, total_cost_usd: float) -> None:
        limit = self.config.max_cost_usd
        if limit > 0.0 and float(total_cost_usd or 0.0) >= limit:
            from .providers import ProviderError

            raise ProviderError(
                f"Cost budget exceeded: ${float(total_cost_usd):.4f} >= ${limit:.4f}",
                False,
                kind="cost_budget",
            )

    def check_step_timeout(self, step_elapsed_s: float) -> None:
        limit = self.config.max_step_seconds
        if limit > 0.0 and float(step_elapsed_s or 0.0) > limit:
            from .providers import ProviderError

            raise ProviderError(
                f"Step time limit exceeded: {float(step_elapsed_s):.2f}s > {limit:.2f}s",
                False,
                kind="step_timeout",
            )

    def check_step_tokens(self, step_tokens: int) -> None:
        limit = self.config.max_step_tokens
        if limit > 0 and int(step_tokens or 0) > limit:
            from .providers import ProviderError

            raise ProviderError(
                f"Step token budget exceeded: {int(step_tokens)} > {limit}",
                False,
                kind="step_token_budget",
            )

    def observe_tool_turn(
        self,
        signature: str,
        workspace_rev: str,
        verification_digest: Any = None,
    ) -> None:
        """Track consecutive identical tool-call turns without progress.

        Never feed Phase Done Guard, LowCoverageGuard, or Diff Audit rejections here,
        preserving CompletionLoop's host_verify trigger at guard_count == 3.
        """
        threshold = self.config.circuit_breaker_repeats
        if threshold <= 0:
            return
        state = (workspace_rev, verification_digest)
        if state != self._last_state:
            self._last_state = state
            self._last_sig = signature
            self._repeat_count = 1
            return
        if signature == self._last_sig:
            self._repeat_count += 1
        else:
            self._last_sig = signature
            self._repeat_count = 1
        if self._repeat_count >= threshold:
            from .providers import ProviderError

            raise ProviderError(
                f"Tool loop circuit breaker tripped after {self._repeat_count} identical turns without progress",
                False,
                kind="circuit_breaker",
            )
