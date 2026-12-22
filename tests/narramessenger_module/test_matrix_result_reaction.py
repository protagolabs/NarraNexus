"""
@file_name: test_matrix_result_reaction.py
@date: 2026-12-01
@description: The result reaction — when the agent finishes a dm /
group_mention text turn, its Matrix account reacts to the inbound message
with one emoji showing how the turn ended.

Contract locked here:
- Exactly one ``m.reaction`` per turn, sent after the turn, annotating the
  inbound event (``ParsedMessage.message_id``):
  ✅ when the turn produced usable output the person received (reply
  delivered, deliberate silence, or a platform-written reply) — including
  after a NON-fatal runtime error; ❌ when it did not (a fatal runtime
  error, the run raised, an exception escaped the run path, the reply was
  not delivered, or an error left nothing but the error marker).
  Fatal-vs-not is ``run_collector``'s verdict, not the channel's.
  One cell differs by path, on purpose: a non-fatal error after a reply is
  ✅ on streaming (the reply is delivered) and ❌ on atomic (the base
  replaces the reply with its error copy, which is what gets sent).
- No reaction for a circuit-breaker refusal, a cancelled turn, any
  voice-call turn (strict, duplicate claim, or degraded by the streaming
  kill switch), or a message that never reaches the full-agent path
  (group_silent, authorize deny, echo, ingress breaker, no live client).
- The transaction id is derived from (event id, emoji): a transport retry
  cannot produce a second reaction.
- Cosmetic: an error response, a raise, a timeout or a missing client is
  swallowed; the run's return value, the reply, the inbox write and the
  credential are untouched. The worker never waits on the request, the
  request runs on the CURRENT client, and ``stop()`` cancels one in flight.

The real run paths (``_build_and_run_agent`` → streaming / atomic, and the
base ``_run_agent_turn``) run against a fake nio client and a fake runtime;
the circuit breaker is the real one on sqlite.
"""
from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from types import SimpleNamespace
from typing import Callable, Optional
from unittest.mock import AsyncMock

import pytest
from loguru import logger
from nio import (
    RoomGetStateEventError,
    RoomSendError,
    RoomSendResponse,
    RoomTypingResponse,
)

import narranexus.platform.agent_framework.loop.circuit_breaker as cb
from narranexus.platform.agent_runtime.run_collector import RunCollection, RunError
from narranexus.platform.channel.channel_trigger_base import ChannelTriggerBase
from narranexus.platform.channel.message_source_handler import (
    PLATFORM_REPLY_TEXT_KEY,
)
from narranexus.platform.repository.agent_circuit_breaker_repository import (
    AgentCircuitBreakerRepository,
)
from narranexus.platform.schema import CbStatus, ErrorCategory, PausedReason
from narranexus.platform.schema.parsed_message import ChatType, ParsedMessage
from narranexus.platform.schema.runtime_message import MessageType
from narranexus.platform.utils.timezone import utc_now
from narranexus_plugins.narramessenger_module import matrix_trigger as mt
from narranexus_plugins.narramessenger_module._narramessenger_credential_manager import (
    NarramessengerCredential,
)
from narranexus_plugins.narramessenger_module.matrix_trigger import (
    MatrixTrigger,
    _AuthorizeVerdict,
)

AGENT = "agent_x"
ROOM = "!room:matrix.netmind.chat"
EVENT = "$inbound1"
AGENT_MXID = "@agent-abc:matrix.netmind.chat"
USER_MXID = "@alice:matrix.netmind.chat"
THIRD_MXID = "@bob:matrix.netmind.chat"
OK, FAILED = "✅", "❌"
ANSWER = "the answer"
PATHS = ["streaming", "atomic"]
WAIT_LIMIT_SECONDS = 5.0


async def _until(condition: Callable[[], object]) -> None:
    async def _poll() -> None:
        while not condition():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(_poll(), timeout=WAIT_LIMIT_SECONDS)


def _cred() -> NarramessengerCredential:
    return NarramessengerCredential(
        agent_id=AGENT,
        bearer_token="narra-bearer",
        backend_base_url="https://api.netmind.chat",
        matrix_homeserver_url="https://matrix.netmind.chat",
        matrix_user_id=AGENT_MXID,
        matrix_access_token="syt_x",
    )


def _msg(
    *,
    event_id: str = EVENT,
    sender: str = USER_MXID,
    chat_type: ChatType = ChatType.PRIVATE,
    mentions: Optional[list[str]] = None,
    rtc_voice: Optional[dict] = None,
) -> ParsedMessage:
    content: dict = {}
    if mentions is not None:
        content["m.mentions"] = {"user_ids": list(mentions)}
    raw: dict = {
        "kind": "m.room.message.text",
        "body": "hello",
        "_nio_event": SimpleNamespace(source={"content": content}),
    }
    if rtc_voice is not None:
        raw["rtc_voice"] = rtc_voice
    return ParsedMessage(
        message_id=event_id,
        chat_id=ROOM,
        sender_id=sender,
        sender_name=sender,
        content="hello",
        chat_type=chat_type,
        timestamp_ms=1,
        raw=raw,
    )


def _voice(*, degraded: bool = False) -> dict:
    return {
        "rtc_session_id": "" if degraded else "S-1",
        "turn_id": "" if degraded else "T-1",
        "invocation_id": "i",
        "agent_profile_id": "p",
        "voice_instructions": "Be brief.",
        "degraded": degraded,
    }


class _Nio:
    """nio ``AsyncClient`` stand-in.

    ``reaction``: None (accepted), "error" (nio's ``RoomSendError`` response,
    which nio returns instead of raising) or "raise". ``reaction_gate``: when
    set, an ``m.reaction`` waits on it (a homeserver that does not answer).
    ``reply_fails``: replies get a permanent ``M_FORBIDDEN``.
    """

    def __init__(self, *members: str) -> None:
        self.user_id = AGENT_MXID
        self.members = members or (AGENT_MXID, USER_MXID)
        self.reaction: Optional[str] = None
        self.reaction_gate: Optional[asyncio.Event] = None
        self.reply_fails = False
        self.sends: list[dict] = []
        self.closed = 0

    async def room_send(
        self, room_id, message_type, content, tx_id=None,
        ignore_unverified_devices=False,
    ):
        self.sends.append(
            {"room": room_id, "type": message_type, "content": content, "tx_id": tx_id}
        )
        if message_type == "m.reaction":
            if self.reaction_gate is not None:
                await self.reaction_gate.wait()
            if self.reaction == "raise":
                raise RuntimeError("homeserver unreachable")
            if self.reaction == "error":
                return RoomSendError("forbidden", "M_FORBIDDEN")
            return RoomSendResponse("$reaction", room_id)
        if self.reply_fails:
            return RoomSendError("forbidden", "M_FORBIDDEN")
        return RoomSendResponse("$reply", room_id)

    async def room_typing(self, room_id, typing_state=True, timeout=30000):
        return RoomTypingResponse(room_id)

    async def joined_members(self, room_id):
        return SimpleNamespace(
            members=[
                SimpleNamespace(user_id=m, display_name=m.split(":")[0][1:])
                for m in self.members
            ]
        )

    async def room_get_state_event(self, room_id, event_type, state_key=""):
        return RoomGetStateEventError("Event not found.", "M_NOT_FOUND", room_id=room_id)

    async def close(self):
        self.closed += 1

    def reactions(self) -> list[dict]:
        return [s for s in self.sends if s["type"] == "m.reaction"]

    def keys(self) -> list[str]:
        return [s["content"]["m.relates_to"]["key"] for s in self.reactions()]

    def replies(self) -> list[str]:
        return [
            s["content"].get("body", "")
            for s in self.sends
            if s["type"] == "m.room.message"
        ]


class _Builder:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    async def build_prompt(self, _config):
        if self.fail:
            raise RuntimeError("prompt build failed")
        return "prompt"

    async def build_retrieval_anchor(self):
        return None

    def turn_envelope(self):
        return {}


def _reply(text: str = ANSWER):
    return SimpleNamespace(
        message_type=MessageType.PROGRESS,
        details={"tool_name": "narra_reply", "arguments": {"text": text}},
    )


def _platform_reply(text: str = "platform said this"):
    return SimpleNamespace(
        message_type=MessageType.PROGRESS,
        details={"tool_name": "narra_reply", "arguments": {PLATFORM_REPLY_TEXT_KEY: text}},
    )


FATAL = "fatal"
# Read from the collector, so a severity added there is covered here too.
NON_FATAL = list(RunCollection._NON_FATAL_SEVERITIES)


def _error_event(severity: str = FATAL):
    return SimpleNamespace(
        message_type=MessageType.ERROR, error_type="Boom", error_message="boom",
        severity=severity,
    )


def _tool_item(arguments: dict) -> dict:
    return {"item": {"type": "tool_call_item", "tool_name": "narra_reply",
                     "arguments": arguments}}


class _Runtime:
    """Runtime client double for both paths.

    ``scenario`` picks the turn: "reply", "silent", "platform", "error",
    "reply_then_error", "raise" or "hang" (never ends; for cancellation).
    ``severity`` is the severity of the error the error scenarios report.
    Streaming only: "reply_fatal_then_recoverable" (a fatal followed by a
    less informed recoverable frame) and "reply_then_raise".
    """

    def __init__(self) -> None:
        self.scenario = "reply"
        self.severity = FATAL
        self.calls = 0

    def run_stream(self, **_kw):
        self.calls += 1
        scenario, severity = self.scenario, self.severity

        async def _gen():
            if scenario == "reply":
                yield _reply()
            elif scenario == "platform":
                yield _platform_reply()
            elif scenario == "error":
                yield _error_event(severity)
            elif scenario == "reply_then_error":
                yield _reply()
                yield _error_event(severity)
            elif scenario == "reply_fatal_then_recoverable":
                yield _reply()
                yield _error_event(FATAL)
                yield _error_event("recoverable")
            elif scenario == "raise":
                raise RuntimeError("transport crashed mid-stream")
            elif scenario == "reply_then_raise":
                yield _reply()
                raise RuntimeError("transport crashed after the reply")
            elif scenario == "hang":
                await asyncio.Event().wait()

        return _gen()

    async def run_and_collect(self, **_kw):
        self.calls += 1
        scenario = self.scenario
        if scenario == "raise":
            raise RuntimeError("runtime crashed")
        if scenario == "hang":
            await asyncio.Event().wait()
        error = RunError(error_type="Boom", error_message="boom", severity=self.severity)
        return {
            "reply": RunCollection(raw_items=[_tool_item({"text": ANSWER})]),
            "silent": RunCollection(),
            "platform": RunCollection(raw_items=[
                _tool_item({"content": "platform said this",
                            PLATFORM_REPLY_TEXT_KEY: "platform said this"}),
            ]),
            "error": RunCollection(error=error),
            "reply_then_error": RunCollection(
                raw_items=[_tool_item({"text": ANSWER})], error=error
            ),
        }[scenario]


@pytest.fixture(autouse=True)
def _fresh_refusal_windows():
    ChannelTriggerBase._circuit_refusal_windows.clear()
    yield
    ChannelTriggerBase._circuit_refusal_windows.clear()


class _Harness:
    def __init__(self, monkeypatch, db, *members: str) -> None:
        self.monkeypatch = monkeypatch
        self.db = db
        self.client = _Nio(*members)
        self.runtime = _Runtime()
        self.t = t = MatrixTrigger()
        t._db = db
        cred = _cred()
        self.key = t._subscriber_key(cred)
        t._clients[self.key] = self.client  # type: ignore[assignment]
        t._subscriber_creds[self.key] = cred
        self.builder = _Builder()
        monkeypatch.setattr(t, "create_context_builder", lambda *a, **k: self.builder)
        monkeypatch.setattr(t, "_resolve_agent_owner", AsyncMock(return_value="owner"))
        monkeypatch.setattr(
            "narranexus.platform.agent_runtime.client.get_agent_runtime_client",
            lambda: self.runtime,
        )
        # The raw-aiohttp sender (streaming error marker, voice live delivery).
        self.raw_sends: list[dict] = []

        async def _raw_send(*, homeserver, token, room_id, content, txn_id=None):
            self.raw_sends.append(content)
            return f"$raw{len(self.raw_sends)}"

        monkeypatch.setattr(mt, "matrix_room_send", _raw_send)

    def path(self, name: str) -> None:
        self.t.STREAMING_ENABLED = name == "streaming"

    async def run(self, message: Optional[ParsedMessage] = None) -> str:
        return await self.t._build_and_run_agent(
            _cred(), message or _msg(), USER_MXID, attachments=None
        )

    async def settled(self) -> None:
        await _until(lambda: not self.t._result_reactions._tasks)


@pytest.fixture
def h(monkeypatch, db_client):
    async def _db():
        return db_client

    monkeypatch.setattr(cb, "get_db_client", _db)
    return _Harness(monkeypatch, db_client)


async def _pause(db) -> None:
    await AgentCircuitBreakerRepository(db).upsert_state(AGENT, {
        "cb_status": CbStatus.PAUSED.value,
        "paused_reason": PausedReason.AUTH.value,
        "failure_category": ErrorCategory.AUTH.value,
        "consecutive_failure_count": 3,
        "cooldown_until": utc_now() + timedelta(minutes=5),
    })


# ────────────────────────────────────────────────────────────────────
# Outcome → reaction, on both paths
# ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_delivered_reply_reacts_ok(h, path):
    h.path(path)
    out = await h.run()
    await h.settled()
    assert out == ANSWER
    assert h.client.replies() == [ANSWER]
    assert h.client.keys() == [OK]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_deliberate_silence_reacts_ok(h, path):
    h.path(path)
    h.runtime.scenario = "silent"
    out = await h.run()
    await h.settled()
    assert out == ""
    assert h.client.replies() == []
    assert h.client.keys() == [OK]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_platform_written_reply_reacts_ok(h, path):
    h.path(path)
    h.runtime.scenario = "platform"
    out = await h.run()
    await h.settled()
    assert out == "platform said this"
    assert h.client.keys() == [OK]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("scenario", ["error", "reply_then_error", "raise"])
async def test_fatal_runtime_failure_reacts_failed(h, path, scenario):
    """A FATAL runtime error — even after a reply went out — or a runtime
    that raised is a failed turn, on both paths."""
    h.path(path)
    h.runtime.scenario = scenario
    await h.run()
    await h.settled()
    assert h.client.keys() == [FAILED]


@pytest.mark.asyncio
@pytest.mark.parametrize("severity", NON_FATAL)
async def test_non_fatal_error_after_a_delivered_reply_reacts_ok_on_streaming(h, severity):
    """The agent answered and the person got the answer: a non-fatal frame
    (absorbed hiccup, or a verdict that a reply already went out) is not a
    failure."""
    h.runtime.scenario, h.runtime.severity = "reply_then_error", severity
    out = await h.run()
    await h.settled()
    assert out == ANSWER
    assert h.client.replies() == [ANSWER]
    assert h.raw_sends == []  # no error marker
    assert h.client.keys() == [OK]


@pytest.mark.asyncio
@pytest.mark.parametrize("severity", NON_FATAL)
async def test_non_fatal_error_after_a_reply_reacts_failed_on_atomic(h, severity):
    """The base replaces the reply with its error copy on ANY error, and the
    atomic path sends that copy: the person sees an error, so ❌ matches."""
    h.path("atomic")
    h.runtime.scenario, h.runtime.severity = "reply_then_error", severity
    out = await h.run()
    await h.settled()
    assert out != ANSWER
    assert h.client.replies() == [out]
    assert h.client.keys() == [FAILED]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("severity", NON_FATAL)
async def test_non_fatal_error_with_no_reply_reacts_failed(h, path, severity):
    """Nothing was said and the person is shown an error (the streaming error
    marker, the atomic error copy): ❌, whatever the severity."""
    h.path(path)
    h.runtime.scenario, h.runtime.severity = "error", severity
    await h.run()
    await h.settled()
    if path == "streaming":
        assert [c.get("body") for c in h.raw_sends] == [h.t.STREAM_ERROR_MARKER]
    else:
        assert len(h.client.replies()) == 1
    assert h.client.keys() == [FAILED]


@pytest.mark.asyncio
async def test_stream_raising_after_the_reply_is_fatal(h):
    """The reply went out, then the transport crashed: no verdict says the
    turn finished, so it counts as fatal."""
    h.runtime.scenario = "reply_then_raise"
    out = await h.run()
    await h.settled()
    assert out == ANSWER
    assert h.client.replies() == [ANSWER]
    assert h.client.keys() == [FAILED]


@pytest.mark.asyncio
async def test_fatal_stays_failed_when_a_recoverable_frame_follows(h):
    """Fatality is sticky: a later, less informed recoverable frame does not
    turn a fatal turn into a success."""
    h.runtime.scenario = "reply_fatal_then_recoverable"
    await h.run()
    await h.settled()
    assert h.client.replies() == [ANSWER]
    assert h.client.keys() == [FAILED]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_undelivered_reply_reacts_failed(h, path):
    h.path(path)
    h.client.reply_fails = True
    out = await h.run()
    await h.settled()
    assert out == ANSWER  # the inbox still records what the agent said
    assert h.client.replies() == [ANSWER]
    assert h.client.keys() == [FAILED]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_exception_escaping_the_run_reacts_failed_and_propagates(h, path):
    h.path(path)
    h.builder.fail = True
    with pytest.raises(RuntimeError, match="prompt build failed"):
        await h.run()
    await h.settled()
    assert h.runtime.calls == 0
    assert h.client.keys() == [FAILED]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_circuit_refusal_gets_no_reaction(h, path):
    """The gate already sent a throttled refusal; a reaction per refused
    message would bypass that throttle."""
    h.path(path)
    await _pause(h.db)
    out = await h.run()
    assert "paused" in out.lower()
    assert h.runtime.calls == 0
    assert h.client.replies() == [out]  # the refusal itself, once
    assert not h.t._result_reactions._tasks
    assert h.client.reactions() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_cancelled_turn_gets_no_reaction(h, path):
    h.path(path)
    h.runtime.scenario = "hang"
    turn = asyncio.create_task(h.run())
    await _until(lambda: h.runtime.calls)
    await asyncio.sleep(0.01)
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    assert not h.t._result_reactions._tasks
    assert h.client.reactions() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_each_turn_reacts_to_its_own_message_once(h, path):
    h.path(path)
    await h.run(_msg(event_id="$a"))
    h.runtime.scenario = "error"
    await h.run(_msg(event_id="$b"))
    await h.settled()
    targets = [
        (s["content"]["m.relates_to"]["event_id"], s["content"]["m.relates_to"]["key"])
        for s in h.client.reactions()
    ]
    assert sorted(targets) == [("$a", OK), ("$b", FAILED)]


# ────────────────────────────────────────────────────────────────────
# Voice-call turns: never
# ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["reply", "error"])
async def test_voice_turn_gets_no_reaction(h, scenario):
    h.runtime.scenario = scenario
    await h.run(_msg(rtc_voice=_voice()))
    assert h.runtime.calls == 1
    assert not h.t._result_reactions._tasks
    assert h.client.reactions() == []


@pytest.mark.asyncio
async def test_voice_turn_dropped_as_duplicate_gets_no_reaction(h):
    h.monkeypatch.setattr(h.t, "_claim_voice_turn", AsyncMock(return_value=False))
    assert await h.run(_msg(rtc_voice=_voice())) == ""
    assert h.runtime.calls == 0
    assert not h.t._result_reactions._tasks
    assert h.client.reactions() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["reply", "error"])
async def test_voice_turn_degraded_by_the_kill_switch_gets_no_reaction(h, scenario):
    """STREAMING_ENABLED=False runs a voice turn as plain text on the atomic
    path; it is still a call turn (the typing hook skips it too)."""
    h.path("atomic")
    h.runtime.scenario = scenario
    await h.run(_msg(rtc_voice=_voice()))
    assert h.runtime.calls == 1
    assert len(h.client.replies()) == 1  # the answer / error text still goes out
    assert not h.t._result_reactions._tasks
    assert h.client.reactions() == []


# ────────────────────────────────────────────────────────────────────
# Wire format and idempotency
# ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_wire_content_annotates_the_inbound_event(h):
    await h.run()
    await h.settled()
    (sent,) = h.client.reactions()
    assert sent["room"] == ROOM
    assert sent["type"] == "m.reaction"
    assert sent["content"] == {
        "m.relates_to": {"rel_type": "m.annotation", "event_id": EVENT, "key": OK}
    }


@pytest.mark.asyncio
async def test_transaction_id_is_derived_from_event_and_emoji(monkeypatch, db_client):
    async def _db():
        return db_client

    monkeypatch.setattr(cb, "get_db_client", _db)

    async def _txn(event_id: str, scenario: str) -> str:
        h = _Harness(monkeypatch, db_client)
        h.runtime.scenario = scenario
        await h.run(_msg(event_id=event_id))
        await h.settled()
        (sent,) = h.client.reactions()
        return sent["tx_id"]

    first = await _txn("$a", "reply")
    assert first  # never left to nio's random uuid4
    assert await _txn("$a", "reply") == first  # same input → same txn id
    assert await _txn("$a", "error") != first  # another emoji
    assert await _txn("$b", "reply") != first  # another event


@pytest.mark.asyncio
async def test_message_without_event_id_gets_no_reaction(h):
    out = await h.run(_msg(event_id=""))
    assert out == ANSWER
    assert not h.t._result_reactions._tasks
    assert h.client.reactions() == []


@pytest.mark.asyncio
async def test_reaction_that_cannot_be_scheduled_leaves_the_turn_alone(h):
    """Scheduling runs in the turn's ``finally``: an event id that cannot be
    encoded (lone surrogate) must not cost the turn its result."""
    out = await h.run(_msg(event_id="$bad\ud800"))
    assert out == ANSWER
    assert h.client.replies() == [ANSWER]
    assert h.client.reactions() == []


# ────────────────────────────────────────────────────────────────────
# Cosmetic: failures are swallowed, the worker never waits
# ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", ["error", "raise"])
async def test_failed_reaction_is_swallowed(h, fail):
    h.client.reaction = fail
    disable = AsyncMock()
    h.monkeypatch.setattr(h.t, "disable_credential", disable)
    warnings: list[str] = []
    sink = logger.add(warnings.append, level="WARNING")
    try:
        out = await h.run()
        await h.settled()
    finally:
        logger.remove(sink)
    # Swallowed by the sender itself, not left to the task's crash backstop.
    assert not [w for w in warnings if "result reaction task" in w]
    assert out == ANSWER
    assert h.client.replies() == [ANSWER]
    assert h.client.keys() == [OK]  # attempted once, never retried
    disable.assert_not_awaited()
    assert h.key in h.t._clients


@pytest.mark.asyncio
async def test_reaction_request_is_bounded(h):
    h.t.REACTION_REQUEST_TIMEOUT_SECONDS = 0.05  # on the instance, after construction
    h.client.reaction_gate = asyncio.Event()  # never answers
    assert await h.run() == ANSWER
    await h.settled()  # gave up after the bound instead of hanging
    assert h.client.keys() == [OK]


@pytest.mark.asyncio
async def test_no_live_client_skips_the_reaction(h):
    created = []
    h.monkeypatch.setattr(mt, "AsyncClient", lambda *a, **k: created.append(a))
    assert await h.run() == ANSWER
    # The subscribe loop tears down before the background send starts.
    h.t._clients.pop(h.key)
    await h.settled()
    assert h.client.reactions() == []
    assert created == []


@pytest.mark.asyncio
async def test_slow_homeserver_never_holds_the_worker(h):
    h.client.reaction_gate = asyncio.Event()  # never answers
    start = time.monotonic()
    out = await h.run()
    elapsed = time.monotonic() - start
    assert out == ANSWER
    assert elapsed < 0.5, f"turn took {elapsed:.2f}s"
    await _until(lambda: h.client.reactions())
    assert h.t._result_reactions._tasks  # still in flight, off the worker
    h.client.reaction_gate.set()
    await h.settled()


@pytest.mark.asyncio
async def test_stop_cancels_a_reaction_in_flight(h):
    h.client.reaction_gate = asyncio.Event()  # never answers
    await h.run()
    await _until(lambda: h.client.reactions())
    (task,) = h.t._result_reactions._tasks

    await asyncio.wait_for(h.t.stop(), timeout=WAIT_LIMIT_SECONDS)
    assert task.cancelled()
    assert not h.t._result_reactions._tasks
    # Unregistered before the task is awaited: the cancelled request sees a
    # retired client and closes it, then stop() closes it again.
    assert h.client.closed == 2


@pytest.mark.asyncio
async def test_reaction_goes_through_the_current_client(h):
    old = h.client
    new = _Nio()
    assert await h.run() == ANSWER
    h.t._clients[h.key] = new  # reconnect before the background send starts
    await h.settled()
    assert old.replies() == [ANSWER]
    assert old.reactions() == []
    assert [s["content"]["m.relates_to"]["key"] for s in new.reactions()] == [OK]
    assert new.closed == 0  # the live client is never closed


# ────────────────────────────────────────────────────────────────────
# Wiring — the real _process_message
# ────────────────────────────────────────────────────────────────────


class _Pipeline(_Harness):
    """Real ``_process_message`` down to the real run paths; only the
    authorize-event call, the ingress breaker, the silent buffer and the
    inbox write are stubbed."""

    def __init__(self, monkeypatch, db, *members, allow=True, admitted=True):
        super().__init__(monkeypatch, db, *members)
        t = self.t
        t.TYPING_REFRESH_SECONDS = 30.0
        self.authorize = AsyncMock(return_value=_AuthorizeVerdict(allow=allow))
        self.enqueue_silent = AsyncMock()
        self.inbox = AsyncMock()
        monkeypatch.setattr(t, "_authorize_event", self.authorize)
        monkeypatch.setattr(t, "_send_matrix_notice", AsyncMock())
        monkeypatch.setattr(t, "_enqueue_silent", self.enqueue_silent)
        monkeypatch.setattr(t, "_ingress_admitted", AsyncMock(return_value=admitted))
        monkeypatch.setattr(t, "_inbox_recorder", SimpleNamespace(record_turn=self.inbox))

    async def process(self, message: ParsedMessage) -> None:
        await self.t._process_message(_cred(), message)
        await _until(lambda: not self.t._typing_pumps)


@pytest.fixture
def pipeline(monkeypatch, db_client):
    async def _db():
        return db_client

    monkeypatch.setattr(cb, "get_db_client", _db)

    def _make(*members, **kw):
        return _Pipeline(monkeypatch, db_client, *members, **kw)

    return _make


@pytest.mark.asyncio
async def test_authorized_dm_turn_reacts_through_the_pipeline(pipeline):
    p = pipeline(AGENT_MXID, USER_MXID)
    await p.process(_msg())
    await p.settled()
    assert p.client.keys() == [OK]
    p.inbox.assert_awaited_once()
    assert p.inbox.await_args.kwargs["outbound_text"] == ANSWER


@pytest.mark.asyncio
async def test_group_mention_turn_reacts_through_the_pipeline(pipeline):
    p = pipeline(AGENT_MXID, USER_MXID, THIRD_MXID)
    await p.process(_msg(chat_type=ChatType.GROUP, mentions=[AGENT_MXID]))
    await p.settled()
    p.enqueue_silent.assert_not_awaited()
    assert p.client.keys() == [OK]


@pytest.mark.asyncio
async def test_reaction_failure_leaves_the_inbox_write_alone(pipeline):
    p = pipeline(AGENT_MXID, USER_MXID)
    p.client.reaction = "raise"
    await p.process(_msg())
    await p.settled()
    p.inbox.assert_awaited_once()
    assert p.inbox.await_args.kwargs["outbound_text"] == ANSWER


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["group_silent", "denied", "ingress_dropped", "echo", "no_live_client"]
)
async def test_message_off_the_full_agent_path_gets_no_reaction(pipeline, case):
    if case == "group_silent":
        p = pipeline(AGENT_MXID, USER_MXID, THIRD_MXID)
        message = _msg(chat_type=ChatType.GROUP)
    else:
        p = pipeline(
            AGENT_MXID, USER_MXID,
            allow=case != "denied", admitted=case != "ingress_dropped",
        )
        message = _msg(sender=AGENT_MXID if case == "echo" else USER_MXID)
    if case == "no_live_client":
        p.t._clients.pop(p.key)
    await p.process(message)
    assert p.runtime.calls == 0
    assert not p.t._result_reactions._tasks
    assert p.client.reactions() == []
