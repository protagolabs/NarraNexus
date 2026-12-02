"""
@file_name: turn_ledger.py
@author: Bin Liang
@date: 2026-07-29
@description: TurnLedger — the turn's single source of truth.

Three invariants are guaranteed BY CONSTRUCTION (no runtime policing —
illegal paths simply do not exist as methods):

  1. tool_use/tool_result pairing — an interruption can only close open
     calls through ``synthesize_interrupted_results``;
  2. role alternation in the projected provider messages — assistant
     blocks fold at step boundaries, a step that follows a text-only
     assistant message (the loop's continuation of cut text) folds into
     that message, tool messages follow their calls;
  3. seq monotonicity — this class is the only seq allocator.

"Entry is schema": ``entries()`` rows persist verbatim as future
``nexus_events`` rows; resume is ``TurnLedger(thread, base=prefix)``.
Compaction only APPENDS ``TYPE_COMPACTION`` replacement entries; the
projected view substitutes replaced spans while the log keeps history.
"""

from __future__ import annotations

from typing import Any, Sequence

from narranexus_plugins.frameworks_nexus_power.core.contracts.events import (
    TYPE_COMPACTION,
    TYPE_PLAN,
    TYPE_STEP_DONE,
    TYPE_TEXT_DELTA,
    TYPE_THINKING_DELTA,
    TYPE_TOOL_ARG_DELTA,
    TYPE_TOOL_RESULT,
    TYPE_TOOL_USE,
    TYPE_TOOL_USE_START,
    TYPE_TURN_DONE,
    EndReason,
    LedgerEntry,
    LoopEvent,
    Usage,
)
from narranexus_plugins.frameworks_nexus_power.core.contracts.model import (
    ModelEvent,
    ProviderMessage,
)
from narranexus_plugins.frameworks_nexus_power.core.contracts.tooling import (
    ToolCall,
    ToolResult,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.modeling.compaction import (
    projected_chars,
)

_INTERRUPTED_RESULT_TEXT = "Interrupted: {reason}. This call did not run."


class TurnLedger:
    """Accumulates one turn's events and projects the provider view.

    Satisfies the read-only ``LedgerView`` protocol; write methods are
    called only by the loop (read/write separation by convention of
    injection, enforced by the protocols handed to strategies).
    """

    def __init__(self, thread_id: str, base: Sequence[LedgerEntry] = ()) -> None:
        self._thread_id = thread_id
        self._entries: list[LedgerEntry] = list(base)
        self._seq = (max((e.seq for e in self._entries), default=-1)) + 1
        self._open: dict[str, ToolCall] = {}
        self._usage = Usage()
        self._last_context_tokens = 0
        self._steps = 0
        # Projection state: provider messages appended this turn, plus the
        # seq -> message-index map compaction substitution keys off.
        self._turn_messages: list[ProviderMessage] = []
        self._result_msg_index: dict[int, int] = {}
        self._replacement: dict[int, str] = {}
        # Current-step accumulation (folded into one assistant message at
        # step_done so role alternation holds).
        self._step_text: list[str] = []
        self._step_calls: list[ToolCall] = []
        # Provider chain-of-thought streamed this step. Folded into the
        # assistant message as ``reasoning_content`` because DeepSeek's
        # thinking mode rejects the next request of a tool round unless
        # the CoT that produced the tool calls comes back verbatim
        # (400 "reasoning_content ... must be passed back"). Whether a
        # provider actually receives it is the projector's call
        # (``ProviderProfile.thinking_replay``); the ledger keeps it.
        self._step_thinking: list[str] = []

    # ------------------------------------------------------------------
    # Write side (loop only)
    # ------------------------------------------------------------------

    def record_model_event(self, ev: ModelEvent) -> list[LoopEvent]:
        """Record one model event; return the loop events to emit."""
        kind = ev.kind
        if kind == "text_delta":
            text = str(ev.payload.get("text", ""))
            self._step_text.append(text)
            return [self._emit("ui", TYPE_TEXT_DELTA, {"text": text, "monologue": True})]
        if kind == "thinking_delta":
            text = str(ev.payload.get("text", ""))
            self._step_thinking.append(text)
            return [
                self._emit("ui", TYPE_THINKING_DELTA, {"text": text, "monologue": True})
            ]
        if kind == "tool_use":
            call = ToolCall(
                id=str(ev.payload["call_id"]),
                name=str(ev.payload["tool_name"]),
                args=dict(ev.payload.get("args") or {}),
            )
            if call.id in self._open:
                raise ValueError(f"duplicate tool_use call_id {call.id!r}")
            self._open[call.id] = call
            self._step_calls.append(call)
            return [
                self._emit(
                    "model",
                    TYPE_TOOL_USE,
                    {"call_id": call.id, "tool_name": call.name, "args": call.args},
                )
            ]
        if kind == "done":
            usage = ev.payload.get("usage") or Usage()
            if not isinstance(usage, Usage):
                usage = Usage(**dict(usage))
            self._usage = self._usage + usage
            if usage.context_tokens:
                self._last_context_tokens = usage.context_tokens
            self._fold_step_message()
            self._steps += 1
            return [
                self._emit(
                    "ui",
                    TYPE_STEP_DONE,
                    {
                        "step_index": self._steps - 1,
                        "stop_reason": str(ev.payload.get("stop_reason", "")),
                    },
                    usage=usage,
                )
            ]
        if kind == "tool_use_start":
            # Name-first: tell the UI immediately instead of letting the
            # screen sit blank while the arguments stream. No ledger
            # state — the truth lands with the subsequent tool_use.
            return [
                self._emit(
                    "ui",
                    TYPE_TOOL_USE_START,
                    {
                        "call_id": str(ev.payload.get("call_id", "")),
                        "tool_name": str(ev.payload.get("tool_name", "")),
                    },
                )
            ]
        # arg_delta carries no ledger state in v1; the loop forwards
        # argument-field deltas via record_arg_field_delta.
        return []

    def record_arg_field_delta(
        self,
        call_index: int,
        field_path: str,
        text: str,
        *,
        call_id: str = "",
        tool_name: str = "",
        expressive: bool = False,
    ) -> LoopEvent:
        """A streamed argument-field fragment (ui track only).

        ``expressive`` marks the reply being written live (an expression
        tool's argument) — the adapter turns those into reply deltas and
        drops the rest.
        """
        return self._emit(
            "ui",
            TYPE_TOOL_ARG_DELTA,
            {
                "call_index": call_index,
                "call_id": call_id,
                "tool_name": tool_name,
                "field_path": field_path,
                "text": text,
                "expressive": expressive,
            },
        )

    def record_plan(self, steps: list[dict[str, Any]], note: str = "") -> LoopEvent:
        """The agent's plan snapshot (ui track; replace-on-write).

        Plans live on the ui track because they are presentation and
        re-injected prompt state, not context-rebuilding history — the
        model already sees its plan through the prompt's plan section.
        """
        return self._emit("ui", TYPE_PLAN, {"steps": list(steps), "note": note})

    def record_tool_result(self, call_id: str, result: ToolResult) -> list[LoopEvent]:
        """Pair one result with its open call (unknown/duplicate raises —
        an invariant breach is a programming error, never swallowed)."""
        if call_id not in self._open:
            raise ValueError(f"tool_result for unknown call_id {call_id!r}")
        del self._open[call_id]
        text = result.as_text()
        event = self._emit(
            "model",
            TYPE_TOOL_RESULT,
            {
                "call_id": call_id,
                "ok": result.ok,
                "content": text,
                "error": result.error,
                "synthetic": result.synthetic,
                # Descriptors only: nothing replays the log into a provider
                # request, so image bytes there would only bloat the NDJSON
                # truth file and the subprocess stdout stream.
                **({"images": [image.describe() for image in result.images]} if result.images else {}),
            },
        )
        self._result_msg_index[event.seq] = len(self._turn_messages)
        content = ([{"type": "text", "text": text}, *(image.as_content() for image in result.images)]
                   if result.images else text)
        self._turn_messages.append({"role": "tool", "tool_call_id": call_id, "content": content})
        return [event]

    def discard_step(self) -> tuple[str, str]:
        """Throw away the step currently being streamed.

        A retried MODEL_STREAM has to start from the same ledger state as
        the attempt it replaces. Without this, an error arriving MID-
        stream left the first attempt's text and tool calls behind: the
        replay appended its text a second time and re-emitted the same
        ``call_id``, which the duplicate guard in ``record_model_event``
        turns into a hard failure whenever ``StepRetry`` (the production
        retry seat) replays such a step.

        Only the UNCOMMITTED step is affected — ``_fold_step_message``
        has not run, so no message has been produced yet, and calls from
        earlier steps already carry their results.

        Returns the discarded ``(text, thinking)``: the loop may keep the
        text after all (``keep_fragment``) when it resumes the step.
        """
        discarded = "".join(self._step_text), "".join(self._step_thinking)
        for call in self._step_calls:
            self._open.pop(call.id, None)
        self._step_calls = []
        self._step_text = []
        self._step_thinking = []
        return discarded

    def keep_fragment(self, text: str, thinking: str) -> None:
        """Commit what ``discard_step`` returned for a broken attempt — its
        text and the CoT behind it, never its calls — as a text-only
        assistant message: the message the loop's resumed step continues
        and folds into. The text was already streamed, so what is stored
        matches what the consumer received.

        Precondition: called directly after ``discard_step()``, with the
        non-blank text it returned — no step open, so no call can ride
        along unanswered and no CoT is left behind for the next step.
        """
        assert text.strip() and not self._step_calls and not self._step_text, (
            "keep_fragment must directly follow discard_step()")
        self._step_text, self._step_thinking = [text], [thinking]
        self._fold_step_message()

    def synthesize_interrupted_results(self, reason: str) -> list[LoopEvent]:
        """Close every open call with a synthetic result so pairing holds
        on any interruption path."""
        events: list[LoopEvent] = []
        for call_id in list(self._open):
            events.extend(
                self.record_tool_result(
                    call_id,
                    ToolResult(
                        call_id=call_id,
                        ok=False,
                        error=_INTERRUPTED_RESULT_TEXT.format(reason=reason),
                        synthetic=True,
                    ),
                )
            )
        return events

    def record_steering(self, messages: Sequence[ProviderMessage]) -> None:
        """Append injected user messages (append-only; P4 consumer)."""
        self._turn_messages.extend(dict(m) for m in messages)

    def apply_compaction(self, entries: Sequence[LedgerEntry]) -> list[LoopEvent]:
        """Append compaction replacement entries and register substitutions.

        Incoming seqs are placeholders — this ledger re-allocates them
        (it is the only seq authority).
        """
        events: list[LoopEvent] = []
        for entry in entries:
            payload = dict(entry.payload)
            event = self._emit("model", TYPE_COMPACTION, payload)
            lo = int(payload["replaces_from_seq"])
            hi = int(payload["replaces_to_seq"])
            summary = str(payload["summary"])
            for seq in range(lo, hi + 1):
                if seq in self._result_msg_index:
                    self._replacement[seq] = summary
            events.append(event)
        return events

    def close_turn(
        self,
        end_reason: EndReason,
        *,
        model: str,
        structured_output: Any = None,
        cost_usd: float | None = None,
        continuations: int = 0,
        empty_continuations: int = 0,
    ) -> LoopEvent:
        """Turn closure — the billing chain's single data source; every
        termination path must emit exactly one of these. ``continuations``
        (times the loop decided to continue: cap cuts and broken-stream
        resumes) and ``empty_continuations`` (continuation steps that added
        nothing and were not stopped by the output cap) are diagnostics: a long reply is continued as often as it
        is cut, never capped."""
        self._fold_step_message()
        return self._emit(
            "model",
            TYPE_TURN_DONE,
            {
                "end_reason": end_reason.name,
                "model": model,
                "num_steps": self._steps,
                "structured_output": structured_output,
                "cost_usd": cost_usd,
                "continuations": continuations,
                "empty_continuations": empty_continuations,
            },
            usage=self._usage,
        )

    # ------------------------------------------------------------------
    # Read side (LedgerView)
    # ------------------------------------------------------------------

    def entries(self) -> Sequence[LedgerEntry]:
        return tuple(self._entries)

    def open_tool_calls(self) -> Sequence[ToolCall]:
        return tuple(self._open.values())

    def total_usage(self) -> Usage:
        return self._usage

    @property
    def thread_id(self) -> str:
        return self._thread_id

    def last_context_tokens(self) -> int:
        return self._last_context_tokens

    def num_steps(self) -> int:
        return self._steps

    def replaced_seqs(self) -> frozenset[int]:
        return frozenset(self._replacement)

    def result_seq_sizes(self) -> list[tuple[int, int]]:
        """(seq, projected content length) per unreplaced tool result,
        oldest first — the compaction policy's shopping list."""
        sizes: list[tuple[int, int]] = []
        for seq, idx in self._result_msg_index.items():
            if seq in self._replacement:
                continue
            sizes.append((seq, projected_chars([self._turn_messages[idx]])))
        return sorted(sizes)

    def provider_messages(self) -> list[ProviderMessage]:
        """This turn's appended messages with compaction substitutions."""
        out: list[ProviderMessage] = []
        replaced_indexes = {
            self._result_msg_index[seq]: summary
            for seq, summary in self._replacement.items()
        }
        for idx, message in enumerate(self._turn_messages):
            if idx in replaced_indexes:
                message = {**message, "content": replaced_indexes[idx]}
            out.append(message)
        return out

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _fold_step_message(self) -> None:
        """Fold the current step's text + calls into one assistant message.

        When the previous turn message is an assistant message without
        tool calls, this step continues it (the loop asked for the rest of
        cut text; nothing else puts two steps back to back without a user
        or tool message between them), so the step folds INTO that message:
        text appended, this step's calls attached, and reasoning joined in
        order with a blank line between the steps' CoTs — every step that
        wrote part of this message's text contributes its own reasoning,
        unlike an empty step's abandoned CoT, which is discarded. This
        turn's projection then holds the reply as one message and roles keep
        alternating on every route; cross-turn history is rebuilt from the
        event log by ``history_projection``, which folds consecutive
        monologue the same way. A message that already carries tool calls is
        never extended — its results follow it. The merged message replaces
        the old one rather than mutating it, since earlier requests still
        hold the old dict."""
        if not self._step_text and not self._step_calls:
            return
        message: ProviderMessage = {"role": "assistant"}
        text = "".join(self._step_text)
        thinking = "".join(self._step_thinking)
        previous = self._turn_messages[-1] if self._turn_messages else {}
        continues = previous.get("role") == "assistant" and not previous.get("tool_calls")
        if continues:
            text = (previous.get("content") or "") + text
            thinking = "\n\n".join(
                part for part in (previous.get("reasoning_content") or "", thinking) if part
            )
        message["content"] = text if text else None
        if thinking:
            message["reasoning_content"] = thinking
        if self._step_calls:
            import json

            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(call.args, ensure_ascii=False),
                    },
                }
                for call in self._step_calls
            ]
        if continues:
            self._turn_messages[-1] = message
        else:
            self._turn_messages.append(message)
        self._step_text = []
        self._step_calls = []
        self._step_thinking = []

    def _emit(
        self,
        track: str,
        type_: str,
        payload: dict[str, Any],
        *,
        usage: Usage | None = None,
    ) -> LoopEvent:
        seq = self._seq
        self._seq += 1
        entry = LedgerEntry(seq=seq, track=track, type=type_, payload=payload, usage=usage)  # type: ignore[arg-type]
        self._entries.append(entry)
        return LoopEvent(track=track, seq=seq, type=type_, payload=payload, usage=usage)  # type: ignore[arg-type]
