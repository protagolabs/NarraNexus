"""
@file_name: test_broken_stream_resume.py
@author: Bin Liang
@date: 2026-12-02
@description: A stream that breaks after emitting text is resumed by
continuation instead of replayed.

The broken attempt's text has already reached the consumer and cannot be
recalled, so the loop keeps it as a fragment and the retry asks for the
rest (the output-cap continuation's request shape). Scripted model, the
production ``StepRetry`` with virtual sleeps; the real-litellm, real-socket
versions are in test_provider_error_retry.py.
"""

import asyncio
import dataclasses

import pytest
from loguru import logger

from narranexus.contracts.agent_events import DATA_TYPE_REPLY_DELTA
from narranexus_plugins.frameworks_nexus_power.core.contracts.events import (
    TYPE_COMPACTION,
    TYPE_ERROR,
    TYPE_TEXT_DELTA,
    TYPE_TURN_DONE,
)
from narranexus_plugins.frameworks_nexus_power.core.contracts.model import (
    ModelEvent,
    ProviderProfile,
)
from narranexus_plugins.frameworks_nexus_power.core.contracts.tooling import (
    ToolAnnotations,
    ToolSpec,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.event_adapter import (
    LegacyEventAdapter,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.harness.expression import (
    ExpressionContract,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.harness.steering import (
    QueueSteeringInlet,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.loop import (
    CONTINUE_PREFILL,
    NexusPowerLoop,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.modeling.compaction import (
    ToolResultPruner,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.modeling.projector import (
    PassthroughProjector,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.session.error_classifier import (
    StepRetry,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.session.turn_ledger import (
    TurnLedger,
)
from tests.nexus_power.test_loop_e2e import (
    _THINKING_PROFILE,
    FakeModel,
    FakeTools,
    SteerDuringStep,
    _assembly,
    _done,
    _text,
    _thinking,
    _use,
)


class ServiceUnavailableError(Exception):
    """Classified by class name like litellm's (MidStreamFallbackError is
    one): SERVER_ERROR, retryable."""


def _broken():
    return ServiceUnavailableError("stream reset mid-response")


def _start(call_id, name, index=0):
    return ModelEvent(kind="tool_use_start", content_index=index,
                      payload={"call_index": index, "call_id": call_id, "tool_name": name})


def _arg(text, index=0):
    return ModelEvent(kind="arg_delta", content_index=index,
                      payload={"call_index": index, "text": text})


class _Flag:
    def __init__(self):
        self.set = False

    def requested(self):
        return self.set


async def _run(model, *, tools=None, expression=(), cancel=None, cancel_after_ticks=None,
               **overrides):
    """One real loop turn: production StepRetry (zero jitter, virtual sleep)
    and the production per-step tail shape; ``overrides`` replace seats."""
    cancel = cancel or _Flag()
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        if cancel_after_ticks is not None and len(slept) >= cancel_after_ticks:
            cancel.set = True

    assembly = dataclasses.replace(
        _assembly(model, tools or FakeTools(), cancel=cancel,
                  expression=ExpressionContract(frozenset(expression))),
        projector=PassthroughProjector([{"role": "user", "content": "hi"}], lambda: "tail"),
        retry=StepRetry(cancel=cancel, rng=lambda: 0.0, sleep=sleep),
        **overrides,
    )
    ledger = TurnLedger("t1")
    events = [e async for e in NexusPowerLoop(assembly, ledger).run_turn()]
    return events, ledger


def _deltas(events):
    return [e.payload["text"] for e in events if e.type == TYPE_TEXT_DELTA]


def _replies(ledger):
    return [m for m in ledger.provider_messages() if m.get("role") == "assistant"]


def _error(events):
    return next(e for e in events if e.type == TYPE_ERROR)


@pytest.mark.asyncio
async def test_text_then_a_break_is_resumed_not_replayed():
    model = FakeModel([[_text("Hello "), _text("wor"), _broken()],
                       [_text("ld."), _done(stop="end_turn")]])
    events, ledger = await _run(model)

    assert _deltas(events) == ["Hello ", "wor", "ld."]
    resumed = model.requests[1]
    assert resumed.messages[-3:] == [
        {"role": "assistant", "content": "Hello wor"},
        {"role": "user", "content": CONTINUE_PREFILL},
        {"role": "system", "content": "tail"},
    ]
    assert resumed.continued == len(resumed.messages) - 3
    assert [m["content"] for m in _replies(ledger)] == ["Hello world."]
    assert events[-1].payload["end_reason"] == "NO_MORE_ACTIONS"
    assert events[-1].payload["continuations"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("emitted", [
    [_thinking("hidden CoT")],
    [_text("\n\n")],
    [_start("c1", "bash"), _arg('{"command":"l')],
])
async def test_a_break_with_no_visible_text_still_replays(emitted):
    """CoT only, whitespace only, or only a half-streamed call: nothing to
    resume from, so the step replays as before."""
    model = FakeModel([[*emitted, _broken()], [_text("ok"), _done(stop="end_turn")]])
    events, ledger = await _run(model, tools=FakeTools([ToolSpec(name="bash", description="",
                                                                 input_schema={})]))

    assert model.requests[1].messages == model.requests[0].messages
    assert model.requests[1].continued is None
    assert [m["content"] for m in _replies(ledger)] == ["ok"]
    assert events[-1].payload["continuations"] == 0


@pytest.mark.asyncio
async def test_text_before_a_half_streamed_call_is_kept_and_the_call_dropped():
    """The half call never ran and has no result: it is dropped, the text
    before it resumed, and the call the resumed step makes runs once and
    folds into the same message."""
    tools = FakeTools([ToolSpec(name="bash", description="", input_schema={})])
    model = FakeModel([
        [_text("Let me check."), _start("c1", "bash"), _arg('{"command":"l'), _broken()],
        [_start("c2", "bash"), _use("c2", "bash", {"command": "ls"}), _done()],
        [_done(stop="end_turn")],
    ])
    events, ledger = await _run(model, tools=tools)

    assert _deltas(events) == ["Let me check."]
    assert [c.id for c in tools.executed] == ["c2"]
    assert [m["role"] for m in ledger.provider_messages()] == ["assistant", "tool"]
    (message,) = _replies(ledger)
    assert message["content"] == "Let me check."
    assert [c["id"] for c in message["tool_calls"]] == ["c2"]


@pytest.mark.asyncio
async def test_a_half_streamed_reply_still_reaches_the_consumer_once_per_attempt():
    """Out of scope here, pinned so a change is noticed: no signal retracts
    the broken attempt's half reply argument (c1) from a live consumer; the
    completed call (c2) is the authoritative one. The monologue before it
    is resumed, not repeated."""
    reply = ToolSpec(name="mcp__chat__reply", description="", input_schema={},
                     annotations=ToolAnnotations(expressive=True))
    model = FakeModel([
        [_text("Answering."), _start("c1", "mcp__chat__reply"), _arg('{"content":"Hel'),
         _broken()],
        [_start("c2", "mcp__chat__reply"), _arg('{"content":"Hello!"}'),
         _use("c2", "mcp__chat__reply", {"content": "Hello!"}), _done()],
        [_done(stop="end_turn")],
    ])
    events, _ = await _run(model, tools=FakeTools([reply]), expression=("mcp__chat__reply",))

    legacy = [d for e in events for d in LegacyEventAdapter().translate(e)]
    replies = [(d["data"]["call_id"], d["data"]["delta"]) for d in legacy
               if d.get("data", {}).get("type") == DATA_TYPE_REPLY_DELTA]
    assert replies == [("c1", "Hel"), ("c2", "Hello!")]
    assert _deltas(events) == ["Answering."]


@pytest.mark.asyncio
async def test_a_restart_from_the_beginning_shows_what_a_replay_showed():
    """Worst case: the model ignores the instruction and writes the whole
    reply again. The consumer receives what today's replay delivered; the
    repeat also lands in this turn's ledger."""
    model = FakeModel([[_text("Hello wor"), _broken()],
                       [_text("Hello world."), _done(stop="end_turn")]])
    events, ledger = await _run(model)

    assert _deltas(events) == ["Hello wor", "Hello world."]
    assert [m["content"] for m in _replies(ledger)] == ["Hello worHello world."]


@pytest.mark.asyncio
async def test_resumes_spend_the_steps_retry_budget():
    """A resume is a retry like a replay: it uses the step's attempts and
    the backoff escalates. A provider that breaks after one new token every
    time gets exactly the budget (3 requests), then the step fails with its
    own category. Every character reached the consumer once; the fragments
    of the retried attempts are committed, so on a plain-text turn the
    failure is not fatal. The last attempt was not retried, so its text is
    discarded like any failed step's."""
    model = FakeModel([[_text(token), _broken()] for token in ("a", "b", "c", "d")])
    waits: list[float] = []
    delay_for = StepRetry.delay_for

    def recorded(policy, attempt, error=None):
        waits.append(delay_for(policy, attempt, error))
        return waits[-1]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(StepRetry, "delay_for", recorded)
        events, ledger = await _run(model)

    assert len(model.requests) == 3
    assert waits == [0.5, 1.0]  # equal-jitter floor of a 1 s, then a 2 s ceiling
    assert _deltas(events) == ["a", "b", "c"]
    error = _error(events)
    assert error.payload["error_type"] == "server_error"
    assert error.payload["fatal"] is False
    assert [m["content"] for m in _replies(ledger)] == ["ab"]
    assert [e.type for e in events].count(TYPE_TURN_DONE) == 1


@pytest.mark.asyncio
async def test_two_breaks_then_success_is_one_clean_reply():
    model = FakeModel([[_text("Hel"), _broken()],
                       [_text("lo wor"), _broken()],
                       [_text("ld."), _done(stop="end_turn")]])
    events, ledger = await _run(model)

    assert len(model.requests) == 3
    assert _deltas(events) == ["Hel", "lo wor", "ld."]
    assert TYPE_ERROR not in [e.type for e in events]
    assert [m["content"] for m in _replies(ledger)] == ["Hello world."]
    assert events[-1].payload["continuations"] == 2


@pytest.mark.asyncio
async def test_a_resume_that_writes_nothing_closes_with_the_fragment():
    """The model, asked for the rest, adds nothing and ends normally: its
    answer is that the fragment is complete (a stream can break after the
    last text but before the finish frame). The turn closes cleanly with
    the fragment as the reply; nothing is reported."""
    model = FakeModel([[_text("Hello wor"), _broken()], [_done(stop="end_turn")]])
    events, ledger = await _run(model)

    assert TYPE_ERROR not in [e.type for e in events]
    assert events[-1].payload["end_reason"] == "NO_MORE_ACTIONS"
    assert [m["content"] for m in _replies(ledger)] == ["Hello wor"]
    assert events[-1].payload["empty_continuations"] == 1


_FULL = 1_000_000  # usage far above any budget: a corroborated cap cut


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [
    [_text("Hello wor"), _broken()],                        # broken-stream resume
    [_text("Hello wor"), _done(out=_FULL, stop="max_tokens")],  # cap-cut continuation
], ids=["resume", "cap_cut"])
async def test_an_empty_continuation_is_counted_and_logged(first):
    """Diagnostics only: the step that was asked for the rest added
    nothing. The turn still closes cleanly with the text it has."""
    model = FakeModel([first, [_done(stop="end_turn")]])
    warnings: list[str] = []
    sink = logger.add(lambda message: warnings.append(str(message)), level="WARNING")
    try:
        events, _ = await _run(model)
    finally:
        logger.remove(sink)

    assert model.requests[1].continued is not None
    assert events[-1].payload["end_reason"] == "NO_MORE_ACTIONS"
    assert events[-1].payload["empty_continuations"] == 1
    assert [w for w in warnings if "empty continuation: thread t1, model fake-model" in w]


@pytest.mark.asyncio
async def test_a_thinking_exhausted_resume_is_reported_as_truncated_not_counted():
    """A resumed step whose hidden thinking ate the whole budget is the
    existing empty-step shape: replayed with a doubled floor, then reported
    as OUTPUT_TRUNCATED. It is not an empty continuation (the model did not
    end; the cap stopped it), so it is not counted."""
    model = FakeModel([[_text("Hello wor"), _broken()],
                       [_thinking("long CoT"), _done(stop="max_tokens")],
                       [_thinking("longer CoT"), _done(stop="max_tokens")]],
                      profile=_THINKING_PROFILE)
    events, _ = await _run(model)

    assert len(model.requests) == 3
    assert model.requests[2].floor_multiplier == 2
    assert _error(events).payload["error_type"] == "output_truncated"
    assert events[-1].payload["empty_continuations"] == 0


@pytest.mark.asyncio
async def test_an_empty_step_that_was_not_a_continuation_is_not_counted():
    """An ordinary empty step, and an empty step a steer redirected after a
    cap cut (the continuation flag is still up, but the request did not ask
    for the rest), are not empty continuations."""
    plain = FakeModel([[_done(stop="end_turn")]])
    events, _ = await _run(plain)
    assert events[-1].payload["empty_continuations"] == 0

    queue: asyncio.Queue = asyncio.Queue()
    await queue.put({"role": "user", "content": "answer this instead"})
    steered = FakeModel([[_text("a long reply, cut"), _done(out=_FULL, stop="max_tokens")],
                         [_done(stop="end_turn")]])
    events, _ = await _run(steered, steering=QueueSteeringInlet(queue))
    assert steered.requests[1].continued is None
    assert events[-1].payload["empty_continuations"] == 0


class _RecordingLog:
    def __init__(self):
        self.events = []

    async def append(self, event):
        self.events.append(event)


@pytest.mark.asyncio
async def test_the_fallback_closure_reports_empty_continuations_too():
    """A turn whose consumer stops early is closed by run_turn's finally
    fallback; that turn_done carries the diagnostic like any other."""
    queue: asyncio.Queue = asyncio.Queue()
    model = SteerDuringStep([[_text("Hello wor"), _broken()],
                             [_done(stop="end_turn")],
                             [_text("still going"), _done(stop="end_turn")]],
                            queue, at=1, text="one more thing")
    log = _RecordingLog()
    assembly = dataclasses.replace(
        _assembly(model, FakeTools(), expression=ExpressionContract(frozenset())),
        steering=QueueSteeringInlet(queue), log=log,
        retry=StepRetry(rng=lambda: 0.0, sleep=lambda seconds: asyncio.sleep(0)),
    )
    turn = NexusPowerLoop(assembly, TurnLedger("t1")).run_turn()
    async for event in turn:
        if event.type == TYPE_TEXT_DELTA and event.payload["text"] == "still going":
            break
    await turn.aclose()

    (done,) = [e for e in log.events if e.type == TYPE_TURN_DONE]
    assert done.payload["end_reason"] == "ERROR"
    assert done.payload["empty_continuations"] == 1


@pytest.mark.asyncio
async def test_a_prefill_rejection_of_the_resumed_request_keeps_it_a_continuation():
    model = FakeModel([[_text("Hello "), _broken()],
                       [Exception("must end with a user message")],
                       [_text("world."), _done(stop="end_turn")]])
    events, ledger = await _run(model)

    assert len(model.requests) == 3
    for request in model.requests[1:]:
        assert request.messages[-3:-1] == [
            {"role": "assistant", "content": "Hello "},
            {"role": "user", "content": CONTINUE_PREFILL},
        ]
        assert [m["content"] for m in request.messages].count(CONTINUE_PREFILL) == 1
    assert [m["content"] for m in _replies(ledger)] == ["Hello world."]


class ContextWindowExceededError(Exception):
    """Classified by class name like litellm's: CONTEXT_OVERFLOW."""


@pytest.mark.asyncio
async def test_an_overflow_of_the_resumed_request_compacts_and_stays_a_continuation():
    tools = FakeTools([ToolSpec(name="bash", description="", input_schema={})])
    model = FakeModel([
        [_use("c1", "bash", {"command": "ls"}), _done()],
        [_text("Hello "), _broken()],
        [ContextWindowExceededError("context length exceeded")],
        [_text("world."), _done(stop="end_turn")],
    ])
    events, ledger = await _run(
        model, tools=tools,
        compaction=ToolResultPruner(keep_recent_results=0, min_prunable_chars=1))

    assert TYPE_COMPACTION in [e.type for e in events]
    assert len(model.requests) == 4
    assert model.requests[3].messages[-3:-1] == [
        {"role": "assistant", "content": "Hello "},
        {"role": "user", "content": CONTINUE_PREFILL},
    ]
    assert [m["content"] for m in _replies(ledger)][-1] == "Hello world."


@pytest.mark.asyncio
async def test_resumed_monologue_is_not_delivery_on_an_expression_turn():
    """With an expression tool the text is monologue nobody receives: a
    kept fragment does not make the turn delivered."""
    model = FakeModel([[_text("thinking aloud"), _broken()]] * 3)
    events, _ = await _run(model, tools=FakeTools([ToolSpec(
        name="mcp__chat__reply", description="", input_schema={},
        annotations=ToolAnnotations(expressive=True))]), expression=("mcp__chat__reply",))

    assert _error(events).payload["fatal"] is True


@pytest.mark.asyncio
async def test_a_cancel_during_the_wait_before_a_resume_interrupts():
    """Stop during the retry wait: no second request, INTERRUPTED with no
    error event. The fragment is committed (as streamed deltas are on any
    cancel)."""
    model = FakeModel([[_text("Hello "), _broken()], [_text("never sent"), _done()]])
    events, ledger = await _run(model, cancel_after_ticks=1)

    assert len(model.requests) == 1
    assert TYPE_ERROR not in [e.type for e in events]
    assert events[-1].payload["end_reason"] == "INTERRUPTED"
    assert [m["content"] for m in _replies(ledger)] == ["Hello "]


@pytest.mark.asyncio
async def test_a_second_break_after_a_resume_folds_into_the_same_message():
    model = FakeModel([[_text("Hello "), _broken()],
                       [_text("wor"), _broken()],
                       [_text("ld."), _done(stop="end_turn")]])
    events, ledger = await _run(model)

    assert _deltas(events) == ["Hello ", "wor", "ld."]
    assert model.requests[2].messages[-3]["content"] == "Hello wor"
    assert [m["content"] for m in _replies(ledger)] == ["Hello world."]
    assert events[-1].payload["continuations"] == 2


@pytest.mark.asyncio
async def test_a_resume_cut_by_the_output_cap_is_continued_again():
    model = FakeModel([[_text("Hello "), _broken()],
                       [_text("wor"), _done(out=_FULL, stop="max_tokens")],
                       [_text("ld."), _done(stop="end_turn")]])
    events, ledger = await _run(model)

    assert len(model.requests) == 3
    assert model.requests[2].messages[-2] == {"role": "user", "content": CONTINUE_PREFILL}
    assert [m["content"] for m in _replies(ledger)] == ["Hello world."]
    assert events[-1].payload["continuations"] == 2


_KEEP = ProviderProfile(name="deepseek-like", thinking_replay="keep", context_window=100_000)
_STRIP = ProviderProfile(name="openai-like", thinking_replay="strip", context_window=100_000)


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", [_KEEP, _STRIP], ids=["keep", "strip"])
async def test_the_fragments_partial_cot_is_kept_with_it(profile):
    """The CoT streamed before the break produced the kept text, so it
    folds with it; whether it is SENT is the profile's thinking_replay."""
    model = FakeModel([[_thinking("plan A"), _text("Hello "), _broken()],
                       [_thinking("plan B"), _text("world."), _done(stop="end_turn")]],
                      profile=profile)
    _, ledger = await _run(model)

    fragment = model.requests[1].messages[-3]
    assert fragment["content"] == "Hello "
    if profile is _KEEP:
        assert fragment["reasoning_content"] == "plan A"
    else:
        assert "reasoning_content" not in fragment
    (message,) = _replies(ledger)
    assert message["reasoning_content"] == "plan A\n\nplan B"


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", [_KEEP, _STRIP], ids=["keep", "strip"])
async def test_cot_without_text_is_discarded_with_the_replayed_step(profile):
    model = FakeModel([[_thinking("abandoned"), _broken()],
                       [_thinking("used"), _text("ok"), _done(stop="end_turn")]],
                      profile=profile)
    _, ledger = await _run(model)

    assert model.requests[1].messages == model.requests[0].messages
    (message,) = _replies(ledger)
    assert message["reasoning_content"] == "used"
