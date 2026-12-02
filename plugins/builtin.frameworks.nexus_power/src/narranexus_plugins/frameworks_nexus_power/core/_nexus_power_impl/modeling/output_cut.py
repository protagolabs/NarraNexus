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
    the step's reported output_tokens must reach the budget sent. No usage
    means no corroboration, so no continuation. This can only UNDER-detect,
    never over-detect: a provider that reports no usage, a gateway that
    silently lowers the cap below what we requested, or usage that excludes
    reasoning tokens while the cap includes them, all read as "not cut" and
    finish as before the fix.
    A corroborated cut is continued while the model makes progress, judged
    on the step's OWN text: whitespace only, or text that already occurs
    VERBATIM in the message being continued (a model repeating itself),
    is not progress — the turn then finishes normally, and that step's
    text (the repeat) is kept in the message it continued: where plain
    text is the reply, the user sees the passage twice. It is kept
    because it was already streamed, so what is stored matches what the
    UI showed. Near-repeats (a counter, changed case or spacing) are
    new text and keep being continued. Progress is continued however often
    it is cut: there is no count (binding rule #14). What bounds a model
    that keeps writing new text is the context window: the input grows
    with every continuation until the provider overflows; the default
    compactor prunes only tool results, so once none are left the turn
    ends with a CONTEXT_OVERFLOW error (non-fatal if the turn already
    delivered something — see the loop's ``_fail``).
    A continuation that wrote nothing at all is the empty shape above.

An exhausted verdict is reported by the loop only where the turn would
otherwise close as NO_MORE_ACTIONS: a steering message or the mute-turn
nudge still gets its step (the platform is never the interrupter), and
only a later step that produces something settles it.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from loguru import logger

from narranexus_plugins.frameworks_nexus_power.core.contracts.model import (
    ModelRequest,
    ProviderProfile,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.modeling.profiles import (
    requested_max_tokens,
)

#: Stop reasons that admit the output cap severed the response.
TRUNCATING_STOP_REASONS = frozenset({"length", "max_tokens"})


class CutAction(Enum):
    REPLAY = "replay"        # an empty step: replay it with a doubled floor
    CONTINUE = "continue"    # cut text: ask for the rest
    EXHAUSTED = "exhausted"  # an empty step no larger request can fix


@dataclass(frozen=True)
class OutputCut:
    action: CutAction
    floor_multiplier: int = 1  # replay: the next request's floor multiplier
    message: str = ""          # exhausted: the OUTPUT_TRUNCATED error text


def judge_output_cut(
    profile: ProviderProfile,
    request: ModelRequest,
    *,
    text: str,
    had_calls: bool,
    stop_reason: str,
    output_tokens: int,
    budget_retried: bool,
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
    if not text:
        doubled = request.floor_multiplier * 2
        if not budget_retried and budget(doubled) > sent:
            return OutputCut(CutAction.REPLAY, floor_multiplier=doubled)
        return OutputCut(CutAction.EXHAUSTED, message=(
            "model output truncated: thinking exhausted the output budget "
            f"(max_tokens={sent})"
        ))
    if output_tokens < sent:
        logger.info(
            f"output cut not continued: stop_reason={stop_reason!r} but "
            f"output_tokens={output_tokens} < max_tokens={sent} (uncorroborated)"
        )
        return None
    new = text.strip()
    if not new or new in _continued_text(request):
        logger.info("output cut not continued: the step wrote nothing new")
        return None
    return OutputCut(CutAction.CONTINUE)


def _continued_text(request: ModelRequest) -> str:
    """The text of the message this step continued ("" for a first cut).

    Read off the request as sent — before this step's own text was folded
    into that message — so a repeat is measured against what came before.
    """
    if request.continued is None:
        return ""
    content = request.messages[request.continued].get("content")
    if isinstance(content, list):
        return "".join(
            str(block.get("text", "")) for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return content if isinstance(content, str) else ""
