"""
@file_name: test_provider_error_retry.py
@author: Bin Liang
@date: 2026-12-02
@description: Classification and retry of REAL litellm exceptions.

A raw-socket fake provider answers each request according to a mode
named in its URL path: an HTTP error with a provider-shaped body, a TCP
reset before any response, or a reset after a few streamed deltas. The
production model client (``LiteLLMModelClient`` over ``LitellmClient``,
litellm ``num_retries=0``) runs against it on both wire routes, so every
exception below is what litellm itself raised — subclassing, wrapping
and header copying included. No classifier is mocked.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import socket
import struct
import threading
import time

import pytest

from narranexus.platform.agent_framework.llm.failure import (
    OUT_OF_CREDIT_REASONS,
    SELF_SERVICEABLE_REASON_INSUFFICIENT_BALANCE,
    classify_self_serviceable,
    is_out_of_credit_message,
)
from narranexus.platform.agent_framework.loop.circuit_breaker import classify_agent_error
from narranexus.platform.schema import ErrorCategory
from narranexus_plugins.job_module.job_trigger import _is_no_quota_failure
from narranexus.platform.agent_framework.llm.litellm_client import LitellmClient
from narranexus_plugins.frameworks_nexus_power.core.assembly import LoopAssembly
from narranexus_plugins.frameworks_nexus_power.core.contracts.errors import ErrorType
from narranexus_plugins.frameworks_nexus_power.core.contracts.events import (
    TYPE_ERROR,
    TYPE_TURN_DONE,
    Usage,
)
from narranexus_plugins.frameworks_nexus_power.core.contracts.model import (
    ModelEvent,
    ModelParams,
    ModelRequest,
    ProviderProfile,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.harness.expression import (
    ExpressionContract,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.loop import (
    NexusPowerLoop,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.modeling.compaction import (
    ToolResultPruner,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.modeling.model_client import (
    LiteLLMModelClient,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.modeling.profiles import (
    resolve_profile,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.modeling.projector import (
    PassthroughProjector,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.session.error_classifier import (
    DefaultErrorClassifier,
    StepRetry,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.session.event_log import (
    NullEventLogWriter,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.session.turn_ledger import (
    TurnLedger,
)

ROUTES = ("openai", "anthropic")

# mode -> (status, extra headers, provider error type, message). Bodies whose
# row tests the STATUS table carry a neutral message on purpose: no message
# marker may be what classifies them.
_HTTP_MODES: dict[str, tuple[int, dict[str, str], str, str]] = {
    "429": (429, {"retry-after": "7"}, "rate_limit_error", "Rate limit reached, slow down"),
    "429-quota": (429, {}, "insufficient_quota",
                  "You exceeded your current quota, please check your plan and billing details."),
    "529": (529, {}, "api_error", "The upstream is busy"),
    "500": (500, {}, "api_error", "Internal server error"),
    "503": (503, {}, "api_error", "Service unavailable"),
    "408": (408, {}, "timeout", "Request timeout"),
    "400": (400, {}, "invalid_request_error", "messages.0.content: field required"),
    "401": (401, {}, "authentication_error", "invalid x-api-key"),
    "402": (402, {}, "account_error", "Upgrade your plan to continue"),
    "413": (413, {}, "request_too_large", "Request exceeds the maximum allowed number of bytes."),
    "403": (403, {}, "permission_error", "Not allowed"),
    "404": (404, {}, "not_found_error", "No such route"),
    "409": (409, {}, "conflict", "Try again"),
    "422": (422, {}, "invalid_request_error", "Field `messages` is malformed"),
    "429-wait30": (429, {"retry-after": "30"}, "rate_limit_error", "Rate limit reached"),
    "429-wait120": (429, {"retry-after": "120"}, "rate_limit_error", "Rate limit reached"),
    "503-wait120": (503, {"retry-after": "120"}, "api_error", "Service unavailable"),
    "503-wait5": (503, {"retry-after": "5"}, "api_error", "Service unavailable"),
}

# A Gemini per-minute 429 (free and paid tiers) in Google's documented error
# shape: it opens with the same sentence OpenAI uses for an account out of
# credit, then names a retry delay (prose and a RetryInfo detail). The row
# documents TODAY's verdict, unchanged from dev: the shared out-of-credit
# list files it out of credit on both layers, so it is not retried. Telling
# the two apart changes job and breaker outcomes and is parked for an owner
# decision.
GEMINI_RATE_LIMIT_MESSAGE = (
    "You exceeded your current quota, please check your plan and billing details. "
    "For more information on this error, head to: "
    "https://ai.google.dev/gemini-api/docs/rate-limits. To monitor your current usage, "
    "head to: https://ai.dev/usage?tab=rate-limit. \n* Quota exceeded for metric: "
    "generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 10, "
    "model: gemini-2.0-flash\nPlease retry in 21.4s."
)
_RAW_MODES: dict[str, tuple[int, dict[str, str], dict]] = {
    "gemini-429": (429, {}, {"error": {
        "code": 429,
        "message": GEMINI_RATE_LIMIT_MESSAGE,
        "status": "RESOURCE_EXHAUSTED",
        "details": [
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{
                "quotaMetric": "generativelanguage.googleapis.com/"
                               "generate_content_free_tier_requests",
                "quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "21s"},
        ],
    }}),
}

# Real provider wordings around the out-of-credit / rate-limit line.
# mode -> (status, provider error type, message, is out of credit)
_WORDINGS: dict[str, tuple[int, str, str, bool]] = {
    # Transient: must stay retryable rate limits.
    "gemini-exhausted": (429, "RESOURCE_EXHAUSTED",
                         "Resource has been exhausted (e.g. check quota).", False),
    "gemini-metric": (429, "RESOURCE_EXHAUSTED",
                      "Quota exceeded for metric: generativelanguage.googleapis.com/"
                      "generate_content_free_tier_requests, limit: 10, model: gemini-2.0-flash. "
                      "Please retry in 21.5s.", False),
    "openai-tpm": (429, "tokens",
                   "Rate limit reached for gpt-4o in organization org-abc on tokens per min "
                   "(TPM): Limit 30000, Used 29871, Requested 1200. Please try again in 2.142s.",
                   False),
    "gateway-parallel": (429, "rate_limit_error",
                         "Max parallel request limit reached. Hit limit for api_key: 88dc28d0. "
                         "max_parallel_requests: 1, current_parallel_requests: 1", False),
    "openrouter-free": (429, "rate_limit",
                        "Rate limit exceeded: free-models-per-day. Add 10 credits to unlock "
                        "1000 free model requests per day", False),
    # Out of credit: waiting cannot help.
    "gateway-exceeded-budget": (429, "budget_exceeded",
                                "ExceededBudget: User=user_123 over budget. Spend=10.52, "
                                "Budget=10.0", True),
    "gateway-budget": (429, "budget_exceeded",
                       "Budget has been exceeded! Current cost: 10.52, Max budget: 10.0", True),
    "deepseek-402": (402, "unknown_error", "Insufficient Balance", True),
    "anthropic-credit": (400, "invalid_request_error",
                         "Your credit balance is too low to access the Anthropic API. Please go "
                         "to Plans & Billing to upgrade or purchase credits.", True),
    "netmind-balance": (400, "invalid_request_error", "balance not enough", True),
    # Deliberate: the bare OpenAI prose, without the insufficient_quota code,
    # is out of credit on BOTH layers (llm/failure.py has always filed it so).
    "openai-quota-prose": (429, "requests",
                           "You exceeded your current quota, please check your plan and "
                           "billing details.", True),
}
_HTTP_MODES.update({
    mode: (status, {}, kind, message)
    for mode, (status, kind, message, _) in _WORDINGS.items()
})

_OPENAI_DELTA = (
    b'data: {"id":"x","object":"chat.completion.chunk","created":1,"model":"x",'
    b'"choices":[{"index":0,"delta":{"content":"%s"},"finish_reason":null}]}\n\n'
)
_ANTHROPIC_PREFIX = (
    b'event: message_start\ndata: {"type":"message_start","message":{"id":"m","type":"message",'
    b'"role":"assistant","model":"x","content":[],"stop_reason":null,'
    b'"usage":{"input_tokens":5,"output_tokens":0}}}\n\n',
    b'event: content_block_start\ndata: {"type":"content_block_start","index":0,'
    b'"content_block":{"type":"text","text":""}}\n\n',
)
_ANTHROPIC_DELTA = (
    b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,'
    b'"delta":{"type":"text_delta","text":"%s"}}\n\n'
)


def _read_request(conn: socket.socket) -> str:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(65536)
        if not chunk:
            return ""
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    length = next((int(line.split(b":", 1)[1]) for line in lines
                   if line.lower().startswith(b"content-length")), 0)
    while len(body) < length:
        body += conn.recv(65536)
    return lines[0].decode().split(" ")[1]  # request path


def _reset(conn: socket.socket) -> None:
    # SO_LINGER {on, 0s}: close() sends RST instead of FIN.
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    conn.close()


def _answer(conn: socket.socket) -> None:
    path = _read_request(conn)
    if not path:
        conn.close()
        return
    mode = path.strip("/").split("/")[0]
    anthropic = path.endswith("/messages")
    if mode == "reset":
        _reset(conn)
        return
    if mode == "midstream-reset":
        conn.sendall(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
                     b"transfer-encoding: chunked\r\n\r\n")
        frames = (
            [*_ANTHROPIC_PREFIX, *(_ANTHROPIC_DELTA % t for t in (b"Hello ", b"wor"))]
            if anthropic else [_OPENAI_DELTA % t for t in (b"Hello ", b"wor")]
        )
        for frame in frames:
            conn.sendall(b"%x\r\n%s\r\n" % (len(frame), frame))
        time.sleep(0.05)
        _reset(conn)
        return
    if mode in _RAW_MODES:
        status, headers, error = _RAW_MODES[mode]
    else:
        status, headers, kind, message = _HTTP_MODES[mode]
        error = ({"type": "error", "error": {"type": kind, "message": message}} if anthropic
                 else {"error": {"message": message, "type": kind, "code": kind}})
    body = json.dumps(error).encode()
    head = [f"HTTP/1.1 {status} Error", "content-type: application/json",
            f"content-length: {len(body)}", "connection: close",
            *(f"{k}: {v}" for k, v in headers.items())]
    conn.sendall(("\r\n".join(head) + "\r\n\r\n").encode() + body)
    conn.close()


@pytest.fixture(scope="module")
def provider_port():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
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


async def _provider_error(port: int, route: str, mode: str) -> BaseException:
    """Drive the production model client into ``mode``; return what it raised."""
    model = "claude-sonnet-4-5" if route == "anthropic" else "gpt-4o"
    base_url = f"http://127.0.0.1:{port}/{mode}" + ("/v1" if route == "openai" else "")
    params = ModelParams(model=model, provider=route, api_key="sk-test", base_url=base_url)
    client = LiteLLMModelClient(resolve_profile(model, route), LitellmClient(default_timeout_s=20))
    request = ModelRequest(messages=[{"role": "user", "content": "hi"}], tools=[], params=params)
    try:
        async for _ in client.stream_step(request):
            pass
    except Exception as exc:  # noqa: BLE001 - the exception IS the fixture
        return exc
    raise AssertionError(f"{route}/{mode}: the provider call did not fail")


# (routes, mode, error type, retryable)
_BOTH, _ANTHROPIC = ROUTES, ("anthropic",)
_TABLE = [
    (_BOTH, "429", ErrorType.RATE_LIMIT, True),
    # Waiting cannot refill a wallet: the quota body beats the 429 class.
    (_BOTH, "429-quota", ErrorType.BILLING_ERROR, False),
    (_BOTH, "529", ErrorType.SERVER_ERROR, True),
    (_BOTH, "500", ErrorType.SERVER_ERROR, True),
    (_BOTH, "503", ErrorType.SERVER_ERROR, True),
    (_BOTH, "408", ErrorType.SERVER_ERROR, True),
    (_BOTH, "409", ErrorType.SERVER_ERROR, True),
    (_BOTH, "400", ErrorType.INVALID_REQUEST, False),
    (_BOTH, "401", ErrorType.AUTHENTICATION_FAILED, False),
    (_BOTH, "402", ErrorType.BILLING_ERROR, False),
    (_BOTH, "404", ErrorType.INVALID_REQUEST, False),
    (_BOTH, "413", ErrorType.CONTEXT_OVERFLOW, True),
    # Anthropic route: litellm raises APIConnectionError(status_code=500)
    # for 402/403/409/422; only the chained wire status says what happened.
    (_BOTH, "403", ErrorType.AUTHENTICATION_FAILED, False),
    # OpenAI-route 422 is not a row: litellm 1.94 hands back a None stream
    # instead of raising, so no provider exception exists to classify.
    (_ANTHROPIC, "422", ErrorType.INVALID_REQUEST, False),
    (_BOTH, "reset", ErrorType.SERVER_ERROR, True),
    # litellm's MidStreamFallbackError — a ServiceUnavailableError subclass.
    (_BOTH, "midstream-reset", ErrorType.SERVER_ERROR, True),
    # Today's verdict for Gemini's per-minute limit (see GEMINI_RATE_LIMIT_MESSAGE).
    (_BOTH, "gemini-429", ErrorType.BILLING_ERROR, False),
    *(
        (_BOTH, mode, ErrorType.BILLING_ERROR, False) if out_of_credit
        else (_BOTH, mode, ErrorType.RATE_LIMIT, True)
        for mode, (_, _, _, out_of_credit) in _WORDINGS.items()
    ),
]
_CASES = [
    pytest.param(route, mode, expected, retryable, id=f"{route}-{mode}")
    for routes, mode, expected, retryable in _TABLE
    for route in routes
]


@pytest.mark.parametrize("route, mode, expected, retryable", _CASES)
async def test_real_provider_errors_classify(provider_port, route, mode, expected, retryable):
    exc = await _provider_error(provider_port, route, mode)
    error = DefaultErrorClassifier().classify(exc)
    assert (error.error_type, error.retryable) == (expected, retryable), (
        f"{route}/{mode}: {type(exc).__name__}: {exc}"
    )
    assert error.provider_raw is exc


_PARITY = [
    *((message, out_of_credit) for _, _, message, out_of_credit in _WORDINGS.values()),
    (GEMINI_RATE_LIMIT_MESSAGE, True),  # today's shared verdict, see above
]


@pytest.mark.parametrize("message, out_of_credit", _PARITY)
def test_both_layers_agree_on_out_of_credit(message, out_of_credit):
    """The step classifier and the platform's failure triage read ONE list:
    a wording is out of credit for both or for neither."""
    platform = classify_self_serviceable(None, message) in OUT_OF_CREDIT_REASONS
    assert platform is out_of_credit
    assert is_out_of_credit_message(message) is out_of_credit


# (mode, self-serviceable reason, breaker category, job paused as no-quota)
_PLATFORM_VERDICTS = [
    ("gemini-429", SELF_SERVICEABLE_REASON_INSUFFICIENT_BALANCE, ErrorCategory.QUOTA, True),
    ("429-quota", SELF_SERVICEABLE_REASON_INSUFFICIENT_BALANCE, ErrorCategory.QUOTA, True),
    ("openai-quota-prose", SELF_SERVICEABLE_REASON_INSUFFICIENT_BALANCE,
     ErrorCategory.QUOTA, True),
]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("mode, reason, category, paused", _PLATFORM_VERDICTS)
async def test_platform_callers_read_the_turn_failure_the_same_way(
    provider_port, route, mode, reason, category, paused,
):
    """What the platform does with the error a turn reports (legacy type +
    message, exactly as the event adapter forwards them): user guidance,
    breaker category, background-job pause. An OpenAI account out of credit is
    out of credit everywhere; so, today, is a Gemini per-minute limit (the
    breaker itself exempts self-serviceable failures before counting, see
    circuit_breaker.py's ``_BREAKER_EXEMPTIONS``)."""
    error = DefaultErrorClassifier().classify(await _provider_error(provider_port, route, mode))
    legacy, message = error.legacy_error_type(), error.message
    assert classify_self_serviceable(legacy, message) == reason
    assert classify_agent_error(legacy, message) is category
    assert _is_no_quota_failure(
        {"success": False, "error_type": legacy, "error": message}
    ) is paused


@pytest.mark.parametrize("route", ROUTES)
async def test_the_fixtures_exercise_the_shapes_they_claim(provider_port, route):
    """Guards the table above against a litellm upgrade quietly changing
    which exception a row produces (and so what the row proves)."""
    midstream = await _provider_error(provider_port, route, "midstream-reset")
    assert type(midstream).__name__ == "MidStreamFallbackError"
    forbidden = await _provider_error(provider_port, route, "403")
    expected = "APIConnectionError" if route == "anthropic" else "APIError"
    assert type(forbidden).__name__ == expected


@pytest.mark.parametrize("route", ROUTES)
async def test_a_real_retry_after_header_sets_the_wait(provider_port, route):
    exc = await _provider_error(provider_port, route, "429")
    error = DefaultErrorClassifier().classify(exc)
    policy = StepRetry(rng=lambda: 0.0)
    assert policy.delay_for(1, error) == 7.0
    assert policy.delay_for(2, error) == 7.0


@pytest.mark.parametrize("route", ROUTES)
async def test_the_production_seat_watches_the_turns_cancel(provider_port, route):
    """``LoopAssembly`` wires its own cancel signal into the default
    StepRetry: with Stop already pressed, a 30 s Retry-After returns at
    once instead of sleeping."""
    exc = await _provider_error(provider_port, route, "429-wait30")
    assembly = LoopAssembly(
        model=_ScriptedModel([]), tools=_NoTools(),
        projector=PassthroughProjector([]), log=NullEventLogWriter(),
        cancel=_Flag(set_=True), expression=ExpressionContract(frozenset()),
        errors=DefaultErrorClassifier(), compaction=ToolResultPruner(),
        params=ModelParams(model="fake-model"),
    )
    error = assembly.errors.classify(exc)
    assert await asyncio.wait_for(assembly.retry.should_retry(error, 1), timeout=2.0) is True


# ---------------------------------------------------------------------------
# Loop level: the production retry decision over the real exceptions.
# ---------------------------------------------------------------------------


class _ScriptedModel:
    def __init__(self, steps):
        self._steps = list(steps)
        self.profile = ProviderProfile(name="fake", context_window=100_000)
        self.requests = []

    def estimate_cost_usd(self, usage, model):
        return 0.0

    async def stream_step(self, request):
        self.requests.append(request)
        for event in self._steps.pop(0):
            if isinstance(event, BaseException):
                raise event
            yield event


class _NoTools:
    def visible_tools(self):
        return []

    def model_tools(self):
        return []

    def spec_for(self, name):
        return None

    async def execute(self, call):  # pragma: no cover - no tool is offered
        raise AssertionError("no tool call expected")


class _NeverCancelled:
    def requested(self):
        return False


class _Flag:
    def __init__(self, set_=False):
        self.set = set_

    def requested(self):
        return self.set


async def _run_turn(model, slept, *, cancel=None, cancel_after_ticks=None):
    """One real loop turn with the production StepRetry; virtual sleeps."""
    cancel = cancel or _Flag()

    async def sleep(seconds):
        slept.append(seconds)
        if cancel_after_ticks is not None and len(slept) >= cancel_after_ticks:
            cancel.set = True

    assembly = LoopAssembly(
        model=model,
        tools=_NoTools(),
        projector=PassthroughProjector([{"role": "user", "content": "hi"}]),
        log=NullEventLogWriter(),
        cancel=cancel,
        expression=ExpressionContract(frozenset()),
        errors=DefaultErrorClassifier(),
        compaction=ToolResultPruner(),
        params=ModelParams(model="fake-model"),
    )
    policy = StepRetry(cancel=cancel, rng=lambda: 0.0, sleep=sleep)
    assembly = dataclasses.replace(assembly, retry=policy)
    return [e async for e in NexusPowerLoop(assembly, TurnLedger("t")).run_turn()]


def _text(text):
    return ModelEvent(kind="text_delta", payload={"text": text})


def _done():
    return ModelEvent(kind="done", payload={
        "stop_reason": "end_turn", "usage": Usage(input_tokens=5, output_tokens=2)})


@pytest.mark.parametrize("route", ROUTES)
async def test_a_mid_stream_service_error_is_retried(provider_port, route):
    broken = await _provider_error(provider_port, route, "midstream-reset")
    model = _ScriptedModel([[_text("Hello "), broken], [_text("Hello world"), _done()]])
    sleeps: list[float] = []

    events = await _run_turn(model, sleeps)

    assert len(model.requests) == 2
    assert sum(sleeps) == pytest.approx(0.5)  # equal jitter floor of a 1 s ceiling
    assert not [e for e in events if e.type == TYPE_ERROR]
    assert [e.type for e in events].count(TYPE_TURN_DONE) == 1


@pytest.mark.parametrize("route", ROUTES)
async def test_a_quota_error_is_not_retried(provider_port, route):
    empty_wallet = await _provider_error(provider_port, route, "429-quota")
    model = _ScriptedModel([[empty_wallet], [_text("never reached"), _done()]])
    sleeps: list[float] = []

    events = await _run_turn(model, sleeps)

    assert len(model.requests) == 1
    assert sleeps == []
    errors = [e for e in events if e.type == TYPE_ERROR]
    assert [e.payload["error_type"] for e in errors] == [ErrorType.BILLING_ERROR.value]


@pytest.mark.parametrize("route", ROUTES)
async def test_a_cancel_during_a_retry_wait_ends_the_turn_without_another_request(
    provider_port, route,
):
    limited = await _provider_error(provider_port, route, "429-wait30")
    model = _ScriptedModel([[limited], [_text("never reached"), _done()]])
    slept: list[float] = []

    events = await _run_turn(model, slept, cancel_after_ticks=2)

    assert len(model.requests) == 1
    assert sum(slept) == pytest.approx(0.2)  # two poll ticks of a 30 s wait
    assert not [e for e in events if e.type == TYPE_ERROR]
    done = [e for e in events if e.type == TYPE_TURN_DONE]
    assert [d.payload["end_reason"] for d in done] == ["INTERRUPTED"]


@pytest.mark.parametrize("route", ROUTES)
async def test_a_retry_after_beyond_the_ceiling_fails_the_step_now(provider_port, route):
    limited = await _provider_error(provider_port, route, "429-wait120")
    model = _ScriptedModel([[limited], [_text("never reached"), _done()]])
    slept: list[float] = []

    events = await _run_turn(model, slept)

    assert len(model.requests) == 1
    assert slept == []
    errors = [e for e in events if e.type == TYPE_ERROR]
    assert [e.payload["error_type"] for e in errors] == [ErrorType.RATE_LIMIT.value]


@pytest.mark.parametrize("route", ROUTES)
async def test_a_retry_after_within_the_ceiling_is_waited_out(provider_port, route):
    limited = await _provider_error(provider_port, route, "429-wait30")
    model = _ScriptedModel([[limited], [_text("Hello"), _done()]])
    slept: list[float] = []

    events = await _run_turn(model, slept)

    assert len(model.requests) == 2
    assert sum(slept) == pytest.approx(30.0)
    assert not [e for e in events if e.type == TYPE_ERROR]


@pytest.mark.parametrize("route", ROUTES)
async def test_a_server_errors_long_retry_after_falls_back_to_the_backoff(provider_port, route):
    """A 5xx's Retry-After is advisory: past the ceiling it is ignored, not
    turned into a refusal to retry."""
    unavailable = await _provider_error(provider_port, route, "503-wait120")
    model = _ScriptedModel([[unavailable], [_text("Hello"), _done()]])
    slept: list[float] = []

    events = await _run_turn(model, slept)

    assert len(model.requests) == 2
    assert sum(slept) == pytest.approx(0.5)  # backoff floor, not 120 s or 60 s
    assert not [e for e in events if e.type == TYPE_ERROR]


@pytest.mark.parametrize("route", ROUTES)
async def test_a_server_errors_short_retry_after_is_waited_out(provider_port, route):
    unavailable = await _provider_error(provider_port, route, "503-wait5")
    model = _ScriptedModel([[unavailable], [_text("Hello"), _done()]])
    slept: list[float] = []

    events = await _run_turn(model, slept)

    assert len(model.requests) == 2
    assert sum(slept) == pytest.approx(5.0)
    assert not [e for e in events if e.type == TYPE_ERROR]
