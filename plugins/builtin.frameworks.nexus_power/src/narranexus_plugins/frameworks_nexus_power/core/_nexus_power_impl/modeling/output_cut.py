"""
@file_name: output_cut.py
@author: Bin Liang
@date: 2026-12-02
@description: What to do with a step the output cap may have severed —
the loop's one truncation decision, kept out of the phase machine.

Two shapes, two repairs:
  - nothing at all (no text, no call) under a truncating stop_reason: a
    thinking-by-default model spent the whole budget on hidden reasoning
    (measured 2026-09-08, NetMind DeepSeek-V4-Pro). Replay ONCE per turn
    with a doubled floor, but only if doubling can actually ask for more
    (a pinned ``max_tokens`` or a ceiling already at the floor would send
    a byte-identical request). An empty step needs no corroboration:
    nothing else explains it.
  - text and no call: the reply (or the monologue before an intended call)
    was cut. Ask for the rest with the prefill-continuation instruction.
    stop_reason alone is NOT trusted here — gateways have reported stop
    reasons that contradict the bytes (see ``unparsed_call_result``) — so
    the step's reported output_tokens must reach the budget sent; a
    provider that reports no usage (0) falls back to stop_reason alone.
    This corroboration can only UNDER-detect, never over-detect: a gateway
    that silently lowers the cap below what we requested, or usage that
    excludes reasoning tokens while the cap includes them, reads as "not
    cut" and falls back to the pre-fix clean finish.
    The continuation re-arms after every uncut step; only a continuation
    that is itself cut again is exhausted.

An exhausted verdict is reported by the loop only where the turn would
otherwise close as NO_MORE_ACTIONS: a steering message or the mute-turn
nudge still gets its step (the platform is never the interrupter), and
only a later step that produces something settles it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from narranexus_plugins.frameworks_nexus_power.core.contracts.model import (
    ModelRequest,
    ProviderProfile,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.modeling.profiles import (
    requested_max_tokens,
)

#: Stop reasons that admit the output cap severed the response.
TRUNCATING_STOP_REASONS = frozenset({"length", "max_tokens"})


@dataclass(frozen=True)
class OutputCut:
    action: Literal["replay", "continue", "exhausted"]
    floor_multiplier: int = 1  # replay: the next request's floor multiplier
    message: str = ""          # exhausted: the OUTPUT_TRUNCATED error text


def judge_output_cut(
    profile: ProviderProfile,
    request: ModelRequest,
    *,
    had_text: bool,
    had_calls: bool,
    stop_reason: str,
    output_tokens: int,
    budget_retried: bool,
    continuing: bool,
) -> OutputCut | None:
    """``None`` for a step the cap did not sever (the usual case)."""
    if had_calls or stop_reason not in TRUNCATING_STOP_REASONS:
        return None

    def budget(multiplier: int) -> int:
        # The same function the model client used: what was really sent.
        return requested_max_tokens(
            profile, request.params.extra, request.input_tokens_estimate,
            floor_multiplier=multiplier,
        )

    sent = budget(request.floor_multiplier)
    if not had_text:
        doubled = request.floor_multiplier * 2
        if not budget_retried and budget(doubled) > sent:
            return OutputCut("replay", floor_multiplier=doubled)
        return OutputCut("exhausted", message=(
            "model output truncated: thinking exhausted the output budget "
            f"(max_tokens={sent})"
        ))
    if output_tokens and output_tokens < sent:
        return None  # the stop_reason is not corroborated by the usage
    if not continuing:
        return OutputCut("continue")
    return OutputCut("exhausted", message=(
        "model output truncated: the reply was cut again after a "
        f"continuation (max_tokens={sent})"
    ))
