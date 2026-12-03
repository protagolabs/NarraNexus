"""
@file_name: test_thinking_setting.py
@author: Bin Liang
@date: 2026-12-02
@description: The agent slot's thinking setting reaches the provider on
the wire, for both NexusPower routes.

The defect this locks: a slot set to "off" left every NexusPower agent
thinking. The adapter compared the slot against a value it never holds,
nothing read the result, and litellm (``drop_params``) silently removes
``thinking`` / ``reasoning_effort`` for a model id its catalog does not
know, such as ``deepseek-ai/DeepSeek-V4-Pro`` on either route. A test on
our own request dict would pass while the provider still received
nothing, so every assertion here is on the BYTES a raw-socket fake
provider received from the production model client (``LiteLLMModelClient``
over the real ``LitellmClient``). The executor test runs the cloud path:
provider configs serialized into the ``/agent-loop`` body, re-applied in a
fresh context, and the turn served by the real runner subprocess.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import socket
import threading

import litellm
import pytest
from loguru import logger

from narranexus.platform.agent_framework.api_config import (
    ClaudeConfig,
    CodexConfig,
    OpenAIConfig,
    set_user_config,
)
from narranexus.platform.agent_framework.llm.litellm_client import LitellmClient
from narranexus.platform.agent_runtime.executor_protocol import (
    apply_provider_configs,
    build_agent_loop_request,
)
from narranexus_plugins.frameworks_nexus_power.adapter import nexus_agent
from narranexus_plugins.frameworks_nexus_power.core.contracts.errors import ErrorType
from narranexus_plugins.frameworks_nexus_power.core.contracts.model import (
    ModelParams,
    ModelRequest,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.modeling.model_client import (
    LiteLLMModelClient,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.modeling.profiles import (
    resolve_profile,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.session.error_classifier import (
    DefaultErrorClassifier,
)
from tests.nexus_power.test_provider_error_retry import (
    _ANTHROPIC_DELTA,
    _ANTHROPIC_PREFIX,
    _OPENAI_DELTA,
    _anthropic_finish,
    _bind_neutral_listener,
    _openai_finish,
    _read_request,
)

# Thinking-capable ids litellm's catalog does not know: the silent-drop case.
_DEEPSEEK = "deepseek-ai/DeepSeek-V4-Pro"
_OFF_ON_THE_WIRE = {
    "anthropic": ("thinking", {"type": "disabled"}),
    "openai": ("reasoning_effort", "none"),
}
_THINKING_KEYS = ("thinking", "reasoning_effort")

# mode -> request bodies received (cleared by each test that reads them).
_BODIES: dict[str, list[dict]] = {}

# A refusal of the disable parameter, in each route's own error shape.
_REFUSALS = {
    "anthropic": "thinking.type: Input should be 'enabled'",
    "openai": "Unsupported value: 'reasoning_effort' does not support 'none' with this model.",
}


def _error(status: int, message: str, anthropic: bool,
           kind: str = "invalid_request_error") -> bytes:
    body = json.dumps(
        {"type": "error", "error": {"type": kind, "message": message}}
        if anthropic else
        {"error": {"message": message, "type": kind, "code": None}}
    ).encode()
    return (f"HTTP/1.1 {status} Error\r\ncontent-type: application/json\r\n"
            f"content-length: {len(body)}\r\nconnection: close\r\n\r\n").encode() + body


def _reply(anthropic: bool) -> bytes:
    frames = ([*_ANTHROPIC_PREFIX, _ANTHROPIC_DELTA % b"ok", *_anthropic_finish()]
              if anthropic else [_OPENAI_DELTA % b"ok", *_openai_finish()])
    chunks = b"".join(b"%x\r\n%s\r\n" % (len(f), f) for f in frames)
    return (b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
            b"transfer-encoding: chunked\r\nconnection: close\r\n\r\n" + chunks + b"0\r\n\r\n")


def _midstream_refusal(anthropic: bool) -> bytes:
    """One streamed delta, then an in-stream error the classifier reads as
    INVALID_REQUEST: the provider already produced (and billed) output."""
    message = _REFUSALS["anthropic" if anthropic else "openai"]
    if anthropic:
        error = (b'event: error\ndata: ' + json.dumps({"type": "error", "error": {
            "type": "invalid_request_error", "message": message}}).encode() + b"\n\n")
        frames = [*_ANTHROPIC_PREFIX, _ANTHROPIC_DELTA % b"ok", error]
    else:
        error = b"data: " + json.dumps({"error": {
            "message": message, "type": "invalid_request_error", "code": 400}}).encode() + b"\n\n"
        frames = [_OPENAI_DELTA % b"ok", error]
    chunks = b"".join(b"%x\r\n%s\r\n" % (len(f), f) for f in frames)
    return (b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
            b"transfer-encoding: chunked\r\nconnection: close\r\n\r\n" + chunks + b"0\r\n\r\n")


# 400s while the body carries the disable parameter, a reply without it.
# ``flaky`` names neither the parameter nor reasoning (an upstream hiccup);
# the other two are the refusals measured through the dev gateway.
_WORDED_REFUSALS = {
    "flaky": "messages.0.content: field required",
    "mandatory": "Reasoning is mandatory for this endpoint and cannot be disabled.",
    "noeffort": "claude-opus-5-5 does not support reasoning effort \"none\"; "
                "use low, medium, high, xhigh or max",
}


# Rejections the loop repairs itself, in each provider's wording.
_LOOP_REPAIRED = {
    "overflow": "prompt is too long: 210000 tokens > 200000 maximum",
    "prefill": "This model does not support assistant message prefill.",
    "image": "This model does not support image input.",
}


def _answer(conn: socket.socket) -> None:
    """Modes (first path segment):
    ``ok``      — streams a short reply;
    ``refuse``  — 400 naming the parameter while the body carries a thinking
                  key, a reply otherwise (a route that cannot disable thinking);
    ``denied``  — the same refusal, then 403 without the parameter;
    ``reject``  — 400 for an unrelated reason, every time;
    ``worded-reject`` — a 400 naming the parameter, every time;
    ``echo`` / ``echo-tail`` / ``echo-refusal`` — while the body carries a
                  thinking key, a 400 echoing the model id, whole or without its
                  vendor segment (unrelated) / whole (a real refusal);
    ``midstream``— a delta, then an in-stream invalid-request error;
    ``overflow`` / ``prefill`` / ``image`` — a 400 the loop repairs itself."""
    try:
        path, raw = _read_request(conn)
        if not path:
            return
        mode = path.strip("/").split("/")[0]
        anthropic = path.endswith("/messages")
        body = json.loads(raw)
        _BODIES.setdefault(mode, []).append(body)
        carries = any(key in body for key in _THINKING_KEYS)
        if mode in ("echo", "echo-tail", "echo-refusal") and carries:
            model_group = body.get("model", "")
            if mode == "echo-tail":  # an upstream that names the model without its vendor
                model_group = model_group.rsplit("/", 1)[-1]
            text = ("No deployments matched the request." if mode != "echo-refusal"
                    else "Reasoning is mandatory for this endpoint and cannot be disabled.")
            conn.sendall(_error(400, f"{text} Received Model Group={model_group}", anthropic))
        elif mode in _WORDED_REFUSALS and carries:
            conn.sendall(_error(400, _WORDED_REFUSALS[mode], anthropic))
        elif mode in ("refuse", "denied") and carries:
            conn.sendall(_error(400, _REFUSALS["anthropic" if anthropic else "openai"], anthropic))
        elif mode == "denied":
            conn.sendall(_error(403, "Not allowed", anthropic, kind="permission_error"))
        elif mode == "worded-reject":
            conn.sendall(_error(400, "thinking / reasoning_effort: unexpected field in this request", anthropic))
        elif mode == "reject":
            conn.sendall(_error(400, "messages.0.content: field required", anthropic))
        elif mode == "midstream":
            conn.sendall(_midstream_refusal(anthropic))
        elif mode in _LOOP_REPAIRED:
            conn.sendall(_error(400, _LOOP_REPAIRED[mode], anthropic))
        else:
            conn.sendall(_reply(anthropic))
    finally:
        conn.close()


@pytest.fixture(scope="module")
def provider_port():
    listener = _bind_neutral_listener()
    listener.listen(32)

    def serve() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            conn.settimeout(5)
            threading.Thread(target=_answer, args=(conn,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    yield listener.getsockname()[1]
    listener.close()


def _base_url(port: int, mode: str, route: str) -> str:
    return f"http://127.0.0.1:{port}/{mode}" + ("/v1" if route == "openai" else "")


def _client(model: str, route: str) -> LiteLLMModelClient:
    return LiteLLMModelClient(resolve_profile(model, route),
                              LitellmClient(default_timeout_s=20))


async def _step(client: LiteLLMModelClient, port: int, mode: str, route: str,
                model: str, thinking: str, extra: dict | None = None) -> list[str]:
    params = ModelParams(model=model, provider=route, api_key="sk-test",
                         base_url=_base_url(port, mode, route), thinking=thinking,  # type: ignore[arg-type]
                         extra=dict(extra or {}))
    request = ModelRequest(messages=[{"role": "user", "content": "hi"}], tools=[], params=params)
    return [ev.kind async for ev in client.stream_step(request)]


async def _bodies_for(port: int, route: str, model: str, thinking: str,
                      extra: dict | None = None, mode: str = "ok") -> list[dict]:
    _BODIES.pop(mode, None)
    await _step(_client(model, route), port, mode, route, model, thinking, extra)
    return _BODIES.pop(mode)


# ---- off reaches the provider ---------------------------------------------

@pytest.mark.parametrize(("route", "model"), [
    ("anthropic", _DEEPSEEK), ("anthropic", "claude-sonnet-4-5"),
    ("openai", _DEEPSEEK), ("openai", "gpt-5.1"), ("openai", "claude-sonnet-4-5"),
])
async def test_off_reaches_the_provider_on_both_routes(provider_port, route, model):
    [body] = await _bodies_for(provider_port, route, model, "off")
    key, value = _OFF_ON_THE_WIRE[route]
    assert body[key] == value
    # One way of saying it per route: the other route's vocabulary would be
    # an unknown field there (litellm forwards it verbatim when allowed).
    other = "reasoning_effort" if route == "anthropic" else "thinking"
    assert other not in body


@pytest.mark.parametrize("route", ["anthropic", "openai"])
@pytest.mark.parametrize("thinking", ["", "on"])
async def test_on_and_unset_send_no_thinking_parameter(provider_port, route, thinking):
    # Unchanged from before this fix: the provider's own default applies.
    [body] = await _bodies_for(provider_port, route, _DEEPSEEK, thinking)
    assert not any(key in body for key in _THINKING_KEYS)


@pytest.mark.parametrize(("route", "model"), [
    ("anthropic", "claude-sonnet-4-5"), ("anthropic", "claude-opus-4-6"),
    ("openai", "claude-sonnet-4-5"),
])
async def test_off_wins_over_the_fast_mode_reasoning_effort(provider_port, route, model):
    # Fast mode puts reasoning_effort="low" into the extras; on the anthropic
    # route litellm maps that to an ENABLED thinking budget (adaptive thinking
    # plus an output_config effort on Opus 4.6). The user's "off" must not
    # be turned back on by it, nor leave half of that mapping behind.
    [body] = await _bodies_for(provider_port, route, model, "off",
                               extra={"reasoning_effort": "low"})
    key, value = _OFF_ON_THE_WIRE[route]
    assert body[key] == value
    if route == "anthropic":
        assert "reasoning_effort" not in body and "output_config" not in body


async def test_fast_mode_alone_is_untouched(provider_port):
    # Control: with the slot on/unset the fast-mode knob is today's request.
    [body] = await _bodies_for(provider_port, "anthropic", "claude-sonnet-4-5", "",
                               extra={"reasoning_effort": "low"})
    assert body["thinking"]["type"] == "enabled"


# ---- fail-safe: a route that cannot disable thinking -----------------------

@pytest.mark.parametrize("route", ["anthropic", "openai"])
async def test_a_refused_disable_falls_back_to_todays_request_for_the_turn(provider_port, route):
    _BODIES.pop("refuse", None)
    client = _client(_DEEPSEEK, route)
    kinds = await _step(client, provider_port, "refuse", route, _DEEPSEEK, "off")
    assert "text_delta" in kinds and kinds[-1] == "done"
    first, retried = _BODIES.pop("refuse")
    key, _ = _OFF_ON_THE_WIRE[route]
    assert key in first
    assert not any(k in retried for k in _THINKING_KEYS)
    # The rest of the turn (same client) sends today's request directly:
    # one refusal per turn, not one per step.
    await _step(client, provider_port, "refuse", route, _DEEPSEEK, "off")
    [later] = _BODIES.pop("refuse")
    assert not any(k in later for k in _THINKING_KEYS)


async def test_a_keyword_litellm_refuses_locally_falls_back_too(provider_port):
    # litellm 1.94 hands an anthropic-route bare OpenAI catalog id to the
    # OpenAI SDK, which raises TypeError on ``thinking`` before any request
    # leaves (wrapped as a retryable InternalServerError). The step must
    # still run, as it did before the setting was honoured.
    _BODIES.pop("ok", None)
    warnings: list[str] = []
    sink = logger.add(lambda m: warnings.append(str(m)), level="WARNING")
    try:
        kinds = await _step(_client("gpt-5.1", "anthropic"), provider_port, "ok",
                            "anthropic", "gpt-5.1", "off")
    finally:
        logger.remove(sink)
    assert "text_delta" in kinds and kinds[-1] == "done"
    [body] = _BODIES.pop("ok")
    assert not any(k in body for k in _THINKING_KEYS)
    # The fallback really ran: were litellm ever to drop the keyword silently
    # instead, the body above would look the same.
    assert any("refused thinking off" in w and "unexpected keyword" in w for w in warnings)


@pytest.mark.parametrize("route", ["anthropic", "openai"])
async def test_an_unrelated_rejection_still_surfaces_and_off_is_kept(provider_port, route):
    _BODIES.pop("reject", None)
    client = _client(_DEEPSEEK, route)
    with pytest.raises(Exception) as caught:
        await _step(client, provider_port, "reject", route, _DEEPSEEK, "off")
    assert DefaultErrorClassifier().classify(caught.value).error_type is ErrorType.INVALID_REQUEST
    first, retried = _BODIES.pop("reject")
    key, _ = _OFF_ON_THE_WIRE[route]
    assert key in first and key not in retried
    # Without the parameter it failed the same way, so the parameter was not
    # the cause: the next step asks for "off" again.
    with pytest.raises(Exception):
        await _step(client, provider_port, "reject", route, _DEEPSEEK, "off")
    assert key in _BODIES.pop("reject")[0]


@pytest.mark.parametrize("route", ["anthropic", "openai"])
async def test_the_fallbacks_own_error_is_what_the_loop_classifies(provider_port, route):
    # The re-send fails with a 403: the loop must see the credential failure,
    # not the refusal chained underneath it. The classifier walks the chain
    # and reads the INNERMOST status, which is all an anthropic-route 403
    # has (litellm wraps it as APIConnectionError with a synthetic 500).
    _BODIES.pop("denied", None)
    with pytest.raises(Exception) as caught:
        await _step(_client(_DEEPSEEK, route), provider_port, "denied", route, _DEEPSEEK, "off")
    assert (DefaultErrorClassifier().classify(caught.value).error_type
            is ErrorType.AUTHENTICATION_FAILED)
    assert len(_BODIES.pop("denied")) == 2


@pytest.mark.parametrize("route", ["anthropic", "openai"])
@pytest.mark.parametrize(("mode", "repaired_as"), [
    ("overflow", ErrorType.CONTEXT_OVERFLOW),
    ("prefill", ErrorType.PREFILL_REJECTED),
    ("image", ErrorType.IMAGE_INPUT_REJECTED),
])
async def test_a_rejection_the_loop_repairs_is_not_resent(provider_port, route, mode, repaired_as):
    _BODIES.pop(mode, None)
    with pytest.raises(Exception) as caught:
        await _step(_client(_DEEPSEEK, route), provider_port, mode, route, _DEEPSEEK, "off")
    assert DefaultErrorClassifier().classify(caught.value).error_type is repaired_as
    assert len(_BODIES.pop(mode)) == 1


@pytest.mark.parametrize("route", ["anthropic", "openai"])
async def test_nothing_is_resent_once_output_has_streamed(provider_port, route):
    # The refusal arrives AFTER a delta: the provider produced (and billed)
    # output, the consumer has seen it, so a replay would duplicate it.
    # litellm 1.94 wraps every in-stream error as MidStreamFallbackError
    # (SERVER_ERROR), so the INVALID_REQUEST shape of the same case is pinned
    # by the transport-level test below.
    _BODIES.pop("midstream", None)
    kinds: list[str] = []
    params = ModelParams(model=_DEEPSEEK, provider=route, api_key="sk-test",
                         base_url=_base_url(provider_port, "midstream", route), thinking="off")
    request = ModelRequest(messages=[{"role": "user", "content": "hi"}], tools=[], params=params)
    with pytest.raises(Exception) as caught:
        async for ev in _client(_DEEPSEEK, route).stream_step(request):
            kinds.append(ev.kind)
    assert kinds == ["text_delta"]
    assert DefaultErrorClassifier().classify(caught.value).error_type is ErrorType.SERVER_ERROR
    assert len(_BODIES.pop("midstream")) == 1


async def test_on_never_retries_a_rejection(provider_port):
    # No disable parameter was sent, so there is nothing to fall back from.
    _BODIES.pop("reject", None)
    with pytest.raises(Exception):
        await _step(_client(_DEEPSEEK, "anthropic"), provider_port, "reject",
                    "anthropic", _DEEPSEEK, "on")
    assert len(_BODIES.pop("reject")) == 1


# ---- the cloud path: orchestrator body -> executor -> runner subprocess ----

def _slot_config(route: str, base_url: str, thinking: str) -> dict:
    if route == "anthropic":
        return {"claude": ClaudeConfig(api_key="k", base_url=base_url, model=_DEEPSEEK,
                                       auth_type="api_key", thinking=thinking),
                "openai": OpenAIConfig()}
    return {"claude": ClaudeConfig(), "openai": OpenAIConfig(),
            "codex": CodexConfig(api_key="k", base_url=base_url, model=_DEEPSEEK,
                                 auth_type="api_key", thinking=thinking)}


@pytest.mark.parametrize("route", ["anthropic", "openai"])
@pytest.mark.parametrize("thinking", ["off", ""])
async def test_the_slot_setting_crosses_the_executor_wire(
    provider_port, tmp_path, monkeypatch, route, thinking
):
    monkeypatch.delenv("NEXUS_POWER_INPROCESS", raising=False)  # the runner subprocess
    monkeypatch.setenv("NEXUS_POWER_POOL_SIZE", "0")  # no warm runners left behind
    monkeypatch.setattr(nexus_agent._WarmRunnerPool, "_shared", nexus_agent._WarmRunnerPool())
    mode = "ok"
    _BODIES.pop(mode, None)

    async def orchestrator() -> str:
        # What the resolver leaves in the turn's ContextVars, serialized the
        # way the remote driver POSTs it.
        set_user_config(**_slot_config(route, _base_url(provider_port, mode, route), thinking))
        return json.dumps(build_agent_loop_request(
            framework="nexus_power", working_path=str(tmp_path),
            messages=[{"role": "user", "content": "hi"}], mcp_servers={},
            extra_env=None, agent_id="agent_thinking_test",
        ))

    async def executor(raw: str) -> list[dict]:
        body = json.loads(raw)
        apply_provider_configs(body["provider_configs"])  # as executor_service does
        agent = nexus_agent.NexusAgent(working_path=body["working_path"])
        return [e async for e in agent.agent_loop(
            messages=body["messages"], mcp_servers=body["mcp_servers"],
            agent_id=body["agent_id"],
        )]

    raw = await asyncio.create_task(orchestrator(), context=contextvars.Context())
    events = await asyncio.wait_for(
        asyncio.create_task(executor(raw), context=contextvars.Context()), timeout=120)
    assert events
    bodies = _BODIES.pop(mode)
    assert bodies, "the runner never reached the provider"
    key, value = _OFF_ON_THE_WIRE[route]
    for body in bodies:
        if thinking == "off":
            assert body[key] == value
        else:
            assert not any(k in body for k in _THINKING_KEYS)


async def test_an_unknown_slot_value_runs_as_auto(monkeypatch, tmp_path):
    # Never a failed turn: the wire contract only takes the neutral values.
    from narranexus_plugins.frameworks_nexus_power.core.contracts.options import TurnOptions

    set_user_config(claude=ClaudeConfig(api_key="k", base_url="http://gw.local", model=_DEEPSEEK,
                                        thinking="enabled"), openai=OpenAIConfig())
    payload = nexus_agent.NexusAgent(working_path=str(tmp_path))._build_request_payload(
        messages=[{"role": "user", "content": "hi"}], mcp_servers={}, extra_env=None,
        kwargs={"agent_id": "a1"},
    )
    assert payload["options"]["thinking"] == ""
    assert TurnOptions(**payload["options"]).thinking == ""


# ---- measured refusals: the profile, not a 400 per turn --------------------

@pytest.mark.parametrize(("model", "route", "sent"), [
    ("x-ai/grok-4.7", "anthropic", False), ("x-ai/grok-4.7", "openai", False),
    ("x-ai/grok-4.5", "anthropic", False), ("x-ai/grok-4.5", "openai", False),
    ("anthropic/claude-opus-5-5", "openai", False),
    ("anthropic/claude-opus-5-5", "anthropic", True),  # measured to accept there
    ("x-ai/grok-4.3", "openai", True),  # same family, measured to accept
])
async def test_a_measured_refusal_is_never_sent(provider_port, model, route, sent):
    _BODIES.pop("refuse", None)
    kinds = await _step(_client(model, route), provider_port, "refuse", route, model, "off")
    assert kinds[-1] == "done"
    bodies = _BODIES.pop("refuse")
    if sent:
        assert any(k in bodies[0] for k in _THINKING_KEYS)
    else:
        # One request, without the parameter: no doomed 400 first.
        [body] = bodies
        assert not any(k in body for k in _THINKING_KEYS)


# ---- the refusal decision, at the transport seam ---------------------------
# Real litellm exception classes raised by a scripted transport: these shapes
# (an INVALID_REQUEST after output, a TypeError chained under a rate limit)
# cannot be produced through litellm from a socket.

_KEYWORD = TypeError("AsyncCompletions.create() got an unexpected keyword argument 'thinking'")


class _ScriptedTransport:
    """LitellmClient-shaped: each call plays the next script entry — a list
    of chunks, optionally ending in an exception — and records its extras."""

    def __init__(self, *script):
        self.script, self.calls = list(script), []

    async def stream_chat(self, **kwargs):
        self.calls.append(kwargs["extra"])
        for item in self.script.pop(0):
            if isinstance(item, BaseException):
                raise item
            yield item


def _chained(exc: BaseException, cause: BaseException) -> BaseException:
    exc.__cause__ = cause
    return exc


_OK_CHUNK = {"choices": [{"delta": {"content": "ok"}, "finish_reason": None}]}
_DONE_CHUNK = {"choices": [{"delta": {}, "finish_reason": "stop"}]}


async def _scripted_step(transport: _ScriptedTransport) -> list[str]:
    client = LiteLLMModelClient(resolve_profile(_DEEPSEEK, "anthropic"), transport)
    params = ModelParams(model=_DEEPSEEK, provider="anthropic", base_url="http://gw.local",
                         thinking="off")
    request = ModelRequest(messages=[{"role": "user", "content": "hi"}], tools=[], params=params)
    kinds: list[str] = []
    async for ev in client.stream_step(request):
        kinds.append(ev.kind)
    return kinds


async def test_an_invalid_request_after_output_is_not_resent():
    refusal = litellm.BadRequestError(message="thinking.type: Input should be 'enabled'",
                                      model=_DEEPSEEK, llm_provider="anthropic")
    transport = _ScriptedTransport([_OK_CHUNK, refusal], [_OK_CHUNK, _DONE_CHUNK])
    with pytest.raises(litellm.BadRequestError):
        await _scripted_step(transport)
    assert len(transport.calls) == 1


@pytest.mark.parametrize("error", [
    _chained(litellm.RateLimitError(message="slow down", llm_provider="anthropic",
                                    model=_DEEPSEEK), _KEYWORD),
    _chained(litellm.ContextWindowExceededError(message="prompt is too long",
                                                model=_DEEPSEEK, llm_provider="anthropic"),
             _KEYWORD),
], ids=["rate-limit", "context-overflow"])
async def test_a_typeerror_under_another_category_is_not_resent(error):
    # The loop owns these (backoff, compaction); a TypeError beneath them
    # must not buy an immediate re-send.
    transport = _ScriptedTransport([error], [_OK_CHUNK, _DONE_CHUNK])
    with pytest.raises(type(error)):
        await _scripted_step(transport)
    assert len(transport.calls) == 1


async def test_a_typeerror_from_handling_a_response_is_not_resent():
    # Not a refused keyword: e.g. parsing a chunk of a response the provider
    # already accepted (and billed).
    error = _chained(litellm.InternalServerError(message="boom", llm_provider="anthropic",
                                                 model=_DEEPSEEK),
                     TypeError("'NoneType' object is not subscriptable"))
    transport = _ScriptedTransport([error], [_OK_CHUNK, _DONE_CHUNK])
    with pytest.raises(litellm.InternalServerError):
        await _scripted_step(transport)
    assert len(transport.calls) == 1


async def test_a_refused_keyword_is_resent_without_the_parameter():
    # Control for the three above: the same transport seam, the signature
    # that IS a refused keyword.
    error = _chained(litellm.InternalServerError(message=str(_KEYWORD), llm_provider="anthropic",
                                                 model=_DEEPSEEK), _KEYWORD)
    transport = _ScriptedTransport([error], [_OK_CHUNK, _DONE_CHUNK])
    kinds = await _scripted_step(transport)
    assert kinds[-1] == "done"
    first, retried = transport.calls
    assert "thinking" in first and not any(k in retried for k in _THINKING_KEYS)


async def test_the_refusal_is_judged_by_the_injected_classifier():
    # assembly hands the client the loop's own classifier; a client that
    # built its own would judge refusals by different rules than the loop.
    from narranexus_plugins.frameworks_nexus_power.core.contracts.errors import LoopError

    class _EverythingIsInvalid:
        def classify(self, exc):
            return LoopError(ErrorType.INVALID_REQUEST, str(exc), retryable=False)

    busy = litellm.RateLimitError(message="slow down", llm_provider="anthropic", model=_DEEPSEEK)
    transport = _ScriptedTransport([busy], [_OK_CHUNK, _DONE_CHUNK])
    client = LiteLLMModelClient(resolve_profile(_DEEPSEEK, "anthropic"), transport,
                                errors=_EverythingIsInvalid())
    params = ModelParams(model=_DEEPSEEK, provider="anthropic", base_url="http://gw.local",
                         thinking="off")
    request = ModelRequest(messages=[{"role": "user", "content": "hi"}], tools=[], params=params)
    kinds = [ev.kind async for ev in client.stream_step(request)]
    assert kinds[-1] == "done" and len(transport.calls) == 2


async def test_assembly_shares_the_loops_classifier_with_the_model_client(monkeypatch, tmp_path):
    from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.modeling import (
        model_client as model_client_module,
    )
    from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.session import (
        error_classifier as classifier_module,
    )
    from narranexus_plugins.frameworks_nexus_power.core.contracts.events import Usage
    from narranexus_plugins.frameworks_nexus_power.core.contracts.model import ModelEvent

    built: list[object] = []

    class _Counted(DefaultErrorClassifier):
        def __init__(self):
            built.append(self)

    seen: dict[str, object] = {}

    class _FakeModel:
        def __init__(self, profile, client, **kwargs):
            self.profile, seen["errors"] = profile, kwargs.get("errors")

        async def stream_step(self, request):
            yield ModelEvent(kind="text_delta", payload={"text": "ok"})
            yield ModelEvent(kind="done", payload={"stop_reason": "end_turn",
                                                   "usage": Usage(input_tokens=1, output_tokens=1)})

    monkeypatch.setattr(classifier_module, "DefaultErrorClassifier", _Counted)
    monkeypatch.setattr(model_client_module, "LiteLLMModelClient", _FakeModel)
    monkeypatch.setenv("NEXUS_POWER_INPROCESS", "1")
    set_user_config(claude=ClaudeConfig(api_key="k", base_url="http://gw.local", model=_DEEPSEEK,
                                        thinking="off"), openai=OpenAIConfig())
    agent = nexus_agent.NexusAgent(working_path=str(tmp_path))
    _ = [e async for e in agent.agent_loop(messages=[{"role": "user", "content": "hi"}],
                                           mcp_servers={}, agent_id="a1")]
    assert len(built) == 1 and seen["errors"] is built[0]


async def test_a_typeerror_naming_another_keyword_is_not_resent():
    # Same CPython wording, but not about the parameter we sent: a bug in
    # our code or litellm's, not a refusal of "off".
    other = TypeError("AsyncCompletions.create() got an unexpected keyword argument 'stream_options'")
    error = _chained(litellm.InternalServerError(message=str(other), llm_provider="anthropic",
                                                 model=_DEEPSEEK), other)
    transport = _ScriptedTransport([error], [_OK_CHUNK, _DONE_CHUNK])
    with pytest.raises(litellm.InternalServerError):
        await _scripted_step(transport)
    assert len(transport.calls) == 1


@pytest.mark.parametrize(("thinking", "logged"), [("off", 1), ("on", 0)])
async def test_a_measured_refusal_is_logged_once_per_turn(provider_port, thinking, logged):
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="INFO",
                      filter=lambda r: "thinking off not sent" in r["message"])
    try:
        client = _client("x-ai/grok-4.7", "openai")  # one client = one turn
        for _ in range(2):
            await _step(client, provider_port, "ok", "openai", "x-ai/grok-4.7", thinking)
    finally:
        logger.remove(sink)
    _BODIES.pop("ok", None)
    assert len(lines) == logged
    assert all("x-ai/grok-4.7" in line and "openai route" in line for line in lines)


# ---- re-send vs. locking the turn ------------------------------------------

def _capture(level: str):
    lines: list[str] = []
    return lines, logger.add(lambda m: lines.append(str(m)), level=level,
                             filter=lambda r: r["name"].endswith("model_client"))


@pytest.mark.parametrize("route", ["anthropic", "openai"])
async def test_an_accepted_resend_after_an_unworded_400_does_not_lock_the_turn(provider_port, route):
    # Re-sent once (the fallback still guards the step), but a rejection that
    # names neither the parameter nor reasoning is no proof the parameter was
    # the cause: no refusal warning, and the next step asks for "off" again.
    _BODIES.pop("flaky", None)
    lines, sink = _capture("WARNING")
    try:
        client = _client(_DEEPSEEK, route)
        kinds = await _step(client, provider_port, "flaky", route, _DEEPSEEK, "off")
        assert kinds[-1] == "done"
        first, retried = _BODIES.pop("flaky")
        key, _ = _OFF_ON_THE_WIRE[route]
        assert key in first and key not in retried
        await _step(client, provider_port, "flaky", route, _DEEPSEEK, "off")
        assert key in _BODIES.pop("flaky")[0]
    finally:
        logger.remove(sink)
    assert not any("refused thinking off" in line for line in lines)


@pytest.mark.parametrize("route", ["anthropic", "openai"])
@pytest.mark.parametrize("mode", ["mandatory", "noeffort"])
async def test_a_refusal_naming_reasoning_locks_the_turn(provider_port, route, mode):
    _BODIES.pop(mode, None)
    lines, sink = _capture("WARNING")
    try:
        client = _client(_DEEPSEEK, route)
        await _step(client, provider_port, mode, route, _DEEPSEEK, "off")
        assert len(_BODIES.pop(mode)) == 2
        await _step(client, provider_port, mode, route, _DEEPSEEK, "off")
        [later] = _BODIES.pop(mode)
    finally:
        logger.remove(sink)
    assert not any(k in later for k in _THINKING_KEYS)
    assert sum("refused thinking off" in line for line in lines) == 1


def test_the_measured_refusal_table_is_well_formed():
    # The table is keyed by the exact lower-cased platform id; a key that is
    # not lower-case, or a route outside the two wire protocols, can never
    # match and would silently leave the model on the per-turn fallback.
    from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.modeling.profiles import (
        _THINKING_OFF_REFUSED,
    )
    assert _THINKING_OFF_REFUSED
    for model_id, routes in _THINKING_OFF_REFUSED.items():
        assert model_id == model_id.lower()
        assert routes and routes <= {"anthropic", "openai"}
        for route in routes:
            assert route in resolve_profile(model_id, route).thinking_off_refused_on
        for route in {"anthropic", "openai"} - routes:
            assert route not in resolve_profile(model_id, route).thinking_off_refused_on


@pytest.mark.parametrize("route", ["anthropic", "openai"])
async def test_a_worded_rejection_that_also_fails_without_the_parameter_does_not_lock(
    provider_port, route
):
    # The text names the parameter, but the re-send without it fails the
    # same way: the parameter was not the cause, so the turn is not locked.
    _BODIES.pop("worded-reject", None)
    client = _client(_DEEPSEEK, route)
    with pytest.raises(Exception):
        await _step(client, provider_port, "worded-reject", route, _DEEPSEEK, "off")
    assert len(_BODIES.pop("worded-reject")) == 2
    with pytest.raises(Exception):
        await _step(client, provider_port, "worded-reject", route, _DEEPSEEK, "off")
    key, _ = _OFF_ON_THE_WIRE[route]
    assert key in _BODIES.pop("worded-reject")[0]


_ECHOED_IDS = ["x-ai/grok-4.20-0309-reasoning", "Qwen/Qwen3-Next-80B-A3B-Thinking"]


@pytest.mark.parametrize("route", ["anthropic", "openai"])
@pytest.mark.parametrize("model", _ECHOED_IDS)
@pytest.mark.parametrize("mode", ["echo", "echo-tail"])
async def test_an_echoed_model_id_is_no_evidence(provider_port, route, model, mode):
    # The error only echoes the id ("Received Model Group=<id>"), whole or
    # without its vendor segment; the id contains "reasoning" / "thinking",
    # which must not lock the turn.
    _BODIES.pop(mode, None)
    lines, sink = _capture("WARNING")
    try:
        client = _client(model, route)
        await _step(client, provider_port, mode, route, model, "off")
        assert len(_BODIES.pop(mode)) == 2
        await _step(client, provider_port, mode, route, model, "off")
        key, _ = _OFF_ON_THE_WIRE[route]
        assert key in _BODIES.pop(mode)[0]
    finally:
        logger.remove(sink)
    assert not any("refused thinking off" in line for line in lines)


@pytest.mark.parametrize("route", ["anthropic", "openai"])
@pytest.mark.parametrize("model", _ECHOED_IDS)
async def test_a_real_refusal_still_locks_when_the_id_is_echoed(provider_port, route, model):
    _BODIES.pop("echo-refusal", None)
    lines, sink = _capture("WARNING")
    try:
        client = _client(model, route)
        await _step(client, provider_port, "echo-refusal", route, model, "off")
        assert len(_BODIES.pop("echo-refusal")) == 2
        await _step(client, provider_port, "echo-refusal", route, model, "off")
        [later] = _BODIES.pop("echo-refusal")
    finally:
        logger.remove(sink)
    assert not any(k in later for k in _THINKING_KEYS)
    assert sum("refused thinking off" in line for line in lines) == 1
