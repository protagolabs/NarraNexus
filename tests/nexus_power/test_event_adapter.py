"""
@file_name: test_event_adapter.py
@author: Bin Liang
@date: 2026-07-29
@description: LegacyEventAdapter monologue stamping.

text_delta (the framework's assistant text = monologue) must carry
``monologue: true`` on its legacy thinking_item so the platform can
route it into ``final_output`` (reasoning persistence, fallback
decisions). thinking_delta (provider CoT) must NOT carry the flag —
CoT never enters final_output on any driver.
"""
from __future__ import annotations

import pytest

from narranexus_plugins.frameworks_nexus_power.core.contracts.events import (
    TYPE_ERROR,
    TYPE_TEXT_DELTA,
    TYPE_THINKING_DELTA,
    LoopEvent,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.event_adapter import (
    LegacyEventAdapter,
)


def _translate_one(event_type: str) -> dict:
    event = LoopEvent(
        track="ui",
        seq=0,
        type=event_type,
        payload={"text": "hello", "monologue": True},
    )
    out = LegacyEventAdapter().translate(event)
    assert len(out) == 1
    return out[0]["item"]


def test_text_delta_thinking_item_is_stamped_monologue():
    item = _translate_one(TYPE_TEXT_DELTA)
    assert item["type"] == "thinking_item"
    assert item["content"] == "hello"
    assert item.get("monologue") is True


def test_thinking_delta_stays_unstamped():
    item = _translate_one(TYPE_THINKING_DELTA)
    assert item["type"] == "thinking_item"
    assert item["content"] == "hello"
    assert not item.get("monologue")


def test_type_error_defaults_to_fatal_when_the_loop_did_not_say():
    """``fatal`` is framework-reported: it means "this turn is terminal
    AND nothing was delivered this turn", not merely "this turn ended".
    loop.py's ``_fail`` always sets the key explicitly (from
    ``not self._turn_delivered()``), but if a payload arrives without one
    the adapter must default to the conservative ``True`` -- every
    TYPE_ERROR this framework's loop emits closes the turn with
    EndReason.ERROR right after, unlike claude/codex's inline API errors
    which can be absorbed mid-stream (B-05/#127). ``fatal: true`` tells
    response_processor to classify it severity="fatal" instead of the
    generic "recoverable" default."""
    event = LoopEvent(
        track="ui",
        seq=0,
        type=TYPE_ERROR,
        payload={"error_type": "output_truncated", "message": "boom", "retryable": False},
    )
    out = LegacyEventAdapter().translate(event)
    assert len(out) == 1
    assert out[0]["data"]["fatal"] is True


def test_type_error_fatal_false_is_passed_through():
    """When loop.py explicitly reports ``fatal: False`` (the turn already
    delivered output (an expressive call, or plain text on a turn with no
    expression tool) before this failure
    landed), the adapter must not override it back to True -- that
    would erase response_processor's ability to tell
    "recovered_after_reply" apart from a genuinely empty run."""
    event = LoopEvent(
        track="ui",
        seq=0,
        type=TYPE_ERROR,
        payload={
            "error_type": "output_truncated",
            "message": "boom",
            "retryable": False,
            "fatal": False,
        },
    )
    out = LegacyEventAdapter().translate(event)
    assert len(out) == 1
    assert out[0]["data"]["fatal"] is False


@pytest.mark.asyncio
async def test_turn_usage_survives_the_runner_and_executor_hops_into_platform_state():
    """The cloud path, minus sockets: the runner's NDJSON line, the adapter's
    line parser, the executor's HTTP frame and the remote driver's frame
    reader, then the platform's ResponseProcessor. The disjoint buckets must
    arrive as sent (the platform prices them into cost_records), and no
    runner-side price rides along."""
    import json

    from narranexus.platform.agent_framework.loop.remote_driver import RemoteAgentLoopDriver
    from narranexus.platform.agent_runtime.execution_state import ExecutionState
    from narranexus.platform.agent_runtime.response_processor import ResponseProcessor
    from narranexus_plugins.frameworks_nexus_power.adapter.nexus_agent import NexusAgent
    from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.session.event_log import (
        ndjson_line,
    )
    from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.session.turn_ledger import (
        TurnLedger,
    )
    from narranexus_plugins.frameworks_nexus_power.core.contracts.events import EndReason, Usage
    from narranexus_plugins.frameworks_nexus_power.core.contracts.model import ModelEvent

    ledger = TurnLedger("t1")
    ledger.record_model_event(ModelEvent(kind="done", payload={
        "stop_reason": "end_turn",
        "usage": Usage(input_tokens=50, output_tokens=7, cache_read_tokens=9_000,
                       cache_creation_tokens=400),
    }))
    done = ledger.close_turn(EndReason.NO_MORE_ACTIONS, model="m")

    driver = RemoteAgentLoopDriver(framework="nexus_power", working_path="/tmp",
                                   executor_url="http://exec:8020")
    processor, state = ResponseProcessor(), ExecutionState()
    for legacy in LegacyEventAdapter().translate(done):
        runner_line = json.loads(ndjson_line({"event": legacy}))           # runner stdout
        event = NexusAgent._line_to_event(runner_line)                     # executor side
        frame = json.dumps({"event": event}, default=str).encode()         # executor HTTP
        relayed = await driver._handle_frame(frame, None)                  # orchestrator
        for processed in processor.process(relayed, state):
            state = processor.apply_state_update(state, processed)

    assert (state.input_tokens, state.output_tokens) == (50, 7)
    assert (state.cache_read_tokens, state.cache_creation_tokens) == (9_000, 400)
    assert state.total_cost_usd == 0
