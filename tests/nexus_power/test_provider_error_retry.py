"""
@file_name: test_provider_error_retry.py
@author: Bin Liang
@date: 2026-12-02
@description: Classification and retry of REAL litellm exceptions.

A raw-socket fake provider answers each request according to a mode
named in its URL path: an HTTP error with a provider-shaped body, a TCP
reset before any response, a reset after a few streamed deltas, or (the
resume modes) a stream that breaks and then answers the continuation. The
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
from http import HTTPStatus

import pytest

from narranexus.platform.agent_framework.llm.failure import (
    OUT_OF_CREDIT_REASONS,
    SELF_SERVICEABLE_REASON_INSUFFICIENT_BALANCE,
    SELF_SERVICEABLE_REASON_INVALID_CREDENTIALS,
    classify_self_serviceable,
    is_out_of_credit_message,
)
from narranexus.platform.agent_framework.loop.circuit_breaker import classify_agent_error
from narranexus.platform.schema import ErrorCategory
# A deliberate cross-plugin private import: the platform-parity assertions
# below must exercise the job module's real no-quota pause decision.
from narranexus_plugins.job_module.job_trigger import _is_no_quota_failure
from narranexus.platform.agent_framework.llm.litellm_client import LitellmClient
from narranexus.platform.agent_runtime.execution_state import ExecutionState
from narranexus.platform.agent_runtime.response_processor import ResponseProcessor
from narranexus.platform.agent_runtime.response_processor import (
    _is_auth_failure as _response_auth_failure,
)
from narranexus_plugins.frameworks_nexus_power.core.assembly import LoopAssembly
from narranexus_plugins.frameworks_nexus_power.core.contracts.errors import ErrorType
from narranexus_plugins.frameworks_nexus_power.core.contracts.events import (
    TYPE_ERROR,
    TYPE_TEXT_DELTA,
    TYPE_TURN_DONE,
    Usage,
)
from narranexus_plugins.frameworks_nexus_power.core.contracts.model import (
    ModelEvent,
    ModelParams,
    ModelRequest,
    ProviderProfile,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.event_adapter import (
    LegacyEventAdapter,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.harness.expression import (
    ExpressionContract,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.loop import (
    CONTINUE_PREFILL,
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
    # A permanent 400 whose body carries the words the 401 / 403 AND-groups
    # pair with ("invalid", "permission denied"): only the status code may
    # tell it from a credential failure.
    "400-words": (400, {}, "invalid_request_error",
                  "permission denied for field `tools`: invalid parameter"),
    "401": (401, {}, "authentication_error", "invalid x-api-key"),
    "402": (402, {}, "account_error", "Upgrade your plan to continue"),
    "413": (413, {}, "request_too_large", "Request exceeds the maximum allowed number of bytes."),
    "403": (403, {}, "permission_error", "Not allowed"),
    "404": (404, {}, "not_found_error", "No such route"),
    "409": (409, {}, "conflict", "Try again"),
    "422": (422, {}, "invalid_request_error", "Field `messages` is malformed"),
    # Same neutral body as "402", but the status line carries the real reason
    # phrase, which httpx then copies into the error text.
    "402-reason": (402, {}, "account_error", "Upgrade your plan to continue"),
    "429-wait30": (429, {"retry-after": "30"}, "rate_limit_error", "Rate limit reached"),
    "429-wait120": (429, {"retry-after": "120"}, "rate_limit_error", "Rate limit reached"),
    "503-wait120": (503, {"retry-after": "120"}, "api_error", "Service unavailable"),
    "503-wait5": (503, {"retry-after": "5"}, "api_error", "Service unavailable"),
}

# A Gemini per-minute 429 (free and paid tiers) in Google's documented error
# shape: it opens with the same sentence OpenAI uses for an account out of
# credit, then names a retry delay (prose and a RetryInfo detail). The step
# classifier sets the ambiguous sentence aside when such a hint is present
# and retries it as the 429 it is; the platform still files the message as
# out of credit, exactly as on dev (the layers intentionally differ here).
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

_REAL_REASON_MODES = frozenset({"402-reason"})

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
    # Adversarial: an unambiguous marker with a retry hint appended. The hint
    # only ever lifts the ambiguous quota sentence, so this stays billing.
    "gateway-budget-hinted": (429, "budget_exceeded",
                              "Budget has been exceeded! Please retry in 5s.", True),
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


def _read_request(conn: socket.socket) -> tuple[str, bytes]:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(65536)
        if not chunk:
            return "", b""
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    length = next((int(line.split(b":", 1)[1]) for line in lines
                   if line.lower().startswith(b"content-length")), 0)
    while len(body) < length:
        body += conn.recv(65536)
    return lines[0].decode().split(" ")[1], body  # request path, body


def _reset(conn: socket.socket) -> None:
    # SO_LINGER {on, 0s}: close() sends RST instead of FIN.
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    conn.close()


def _answer(conn: socket.socket) -> None:
    """Serve one request. Any failure in here answers a 500 that names it,
    so a typo in a mode fails at once and readably instead of leaving the
    client to time out."""
    try:
        _serve_mode(conn)
    except Exception as exc:  # noqa: BLE001 - surfaced to the client below
        body = json.dumps({"error": {"message": f"fake provider failed: {exc!r}",
                                     "type": "fake_provider_failure"}}).encode()
        try:
            conn.sendall(b"HTTP/1.1 500 Fake Provider Failure\r\ncontent-type: "
                         b"application/json\r\ncontent-length: %d\r\nconnection: close"
                         b"\r\n\r\n%s" % (len(body), body))
        finally:
            conn.close()


def _serve_mode(conn: socket.socket) -> None:
    path, body = _read_request(conn)
    if not path:
        conn.close()
        return
    mode = path.strip("/").split("/")[0]
    anthropic = path.endswith("/messages")
    if mode in _RESUME_MODES:
        _serve_resume(conn, mode, anthropic, body)
        return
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
        if mode not in _HTTP_MODES:
            raise KeyError(f"unknown mode {mode!r}")
        status, headers, kind, message = _HTTP_MODES[mode]
        error = ({"type": "error", "error": {"type": kind, "message": message}} if anthropic
                 else {"error": {"message": message, "type": kind, "code": kind}})
    body = json.dumps(error).encode()
    # A neutral reason phrase by default, so no "Payment Required"-style
    # wording leaks into the error text unless a mode asks for the real one.
    reason = HTTPStatus(status).phrase if mode in _REAL_REASON_MODES else "Error"
    head = [f"HTTP/1.1 {status} {reason}", "content-type: application/json",
            f"content-length: {len(body)}", "connection: close",
            *(f"{k}: {v}" for k, v in headers.items())]
    conn.sendall(("\r\n".join(head) + "\r\n\r\n").encode() + body)
    conn.close()


# Broken-stream resume. The first request streams "Hello ", "wor" and then
# breaks: "resume-reset" with a TCP reset, "resume-stall" by going silent
# past the client's timeout. The continuation request (recognised by
# CONTINUE_PREFILL in its body) streams the rest and finishes properly —
# "ld." for a model that resumes, the whole reply again for
# "resume-restart" (a model that ignores the instruction). Every request
# body is recorded per mode. Past ``_RESUME_REQUEST_CAP`` requests a mode
# answers a named 500 instead, so a regression that keeps re-sending the
# first request fails fast instead of streaming forever.
_RESUME_MODES = frozenset({"resume-reset", "resume-stall", "resume-restart"})
_RESUME_BODIES: dict[str, list[dict]] = {mode: [] for mode in _RESUME_MODES}
_STALL_S = 3.0  # well past the 1 s client timeout the stall test uses
_RESUME_REQUEST_CAP = 4


def _openai_finish() -> list[bytes]:
    return [
        b'data: {"id":"x","object":"chat.completion.chunk","created":1,"model":"x",'
        b'"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
        b'"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}\n\n',
        b"data: [DONE]\n\n",
    ]


def _anthropic_finish() -> list[bytes]:
    return [
        b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n',
        b'event: message_delta\ndata: {"type":"message_delta","delta":'
        b'{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}\n\n',
        b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
    ]


def _serve_resume(conn: socket.socket, mode: str, anthropic: bool, body: bytes) -> None:
    request = json.loads(body)
    _RESUME_BODIES[mode].append(request)
    if len(_RESUME_BODIES[mode]) > _RESUME_REQUEST_CAP:
        raise RuntimeError(f"{mode}: more than {_RESUME_REQUEST_CAP} requests")
    resumed = CONTINUE_PREFILL in json.dumps(request, ensure_ascii=False)
    if resumed:
        texts = [b"Hello world."] if mode == "resume-restart" else [b"ld."]
    else:
        texts = [b"Hello ", b"wor"]
    frames = ([*_ANTHROPIC_PREFIX, *(_ANTHROPIC_DELTA % t for t in texts)] if anthropic
              else [_OPENAI_DELTA % t for t in texts])
    if resumed:
        frames += _anthropic_finish() if anthropic else _openai_finish()
    conn.sendall(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
                 b"transfer-encoding: chunked\r\n\r\n")
    for frame in frames:
        conn.sendall(b"%x\r\n%s\r\n" % (len(frame), frame))
    if resumed:
        conn.sendall(b"0\r\n\r\n")
        conn.close()
        return
    if mode == "resume-stall":
        time.sleep(_STALL_S)
        conn.close()
        return
    time.sleep(0.05)
    _reset(conn)


def _bind_loopback() -> socket.socket:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    return listener


@pytest.fixture(scope="module", autouse=True)
def _default_litellm_transport():
    """Pin litellm's DEFAULT (aiohttp) transport for this module: the error
    text — and so several platform verdicts — depends on it (see the 402
    tests), and the environment must not decide which one runs."""
    import litellm

    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("DISABLE_AIOHTTP_TRANSPORT", raising=False)
        patch.setattr(litellm, "disable_aiohttp_transport", False)
        litellm.in_memory_llm_clients_cache.flush_cache()
        yield
    litellm.in_memory_llm_clients_cache.flush_cache()


def _serve_fake_provider(listener: socket.socket) -> int:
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
    return listener.getsockname()[1]


@pytest.fixture(scope="module")
def provider_port():
    listener = _bind_loopback()
    yield _serve_fake_provider(listener)
    listener.close()


def _bind_status_digit_port(digits: str) -> socket.socket:
    """A loopback listener on a port that contains ``digits``, from a fixed
    candidate list (the first free one wins). Fails, never skips, when every
    candidate is taken."""
    candidates = [
        int(f"{prefix}{digits}{suffix}")
        for prefix in ("", "1", "2", "3", "4")
        for suffix in ("", *map(str, range(10)), *map(str, range(10, 100)))
    ]
    for port in candidates:
        if not 1024 < port < 65536:
            continue
        listener = socket.socket()
        try:
            listener.bind(("127.0.0.1", port))
        except OSError:
            listener.close()
            continue
        return listener
    pytest.fail(f"no free loopback port containing {digits!r}")


# The provider URL — port included — ends up in every rendered error text.
# Every platform rule that reads a status code out of that text matches it as
# a whole number (failure.py ``mentions_http_status`` / ``HttpStatus``), so the
# fake provider may listen on any port. These ports carry each status the
# platform's rules name; 50443 (a "504") flipped a BUSINESS row TRANSIENT
# before those rules stopped matching digit substrings.
@pytest.fixture(scope="module", params=["401", "402", "403", "504"])
def status_digit_port(request):
    listener = _bind_status_digit_port(request.param)
    yield _serve_fake_provider(listener)
    listener.close()


async def _provider_error(
    port: int, route: str, mode: str, *, timeout_s: float = 20.0
) -> BaseException:
    """Drive the production model client into ``mode``; return what it raised."""
    if mode in _RESUME_MODES:
        _RESUME_BODIES[mode].clear()  # the request cap counts this call only
    model = "claude-sonnet-4-5" if route == "anthropic" else "gpt-4o"
    base_url = f"http://127.0.0.1:{port}/{mode}" + ("/v1" if route == "openai" else "")
    params = ModelParams(model=model, provider=route, api_key="sk-test", base_url=base_url)
    client = LiteLLMModelClient(resolve_profile(model, route),
                                LitellmClient(default_timeout_s=timeout_s))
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
    # Gemini's per-minute limit: the retry hint lifts the ambiguous sentence.
    (_BOTH, "gemini-429", ErrorType.RATE_LIMIT, True),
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
    # The platform's verdict; the step classifier intentionally differs, see
    # test_gemini_per_minute_limit_layers_intentionally_differ.
    (GEMINI_RATE_LIMIT_MESSAGE, True),
]


@pytest.mark.parametrize("message, out_of_credit", _PARITY)
def test_both_layers_agree_on_out_of_credit(message, out_of_credit):
    """The step classifier and the platform's failure triage read ONE list:
    a wording is out of credit for both or for neither."""
    platform = classify_self_serviceable(None, message) in OUT_OF_CREDIT_REASONS
    assert platform is out_of_credit
    assert is_out_of_credit_message(message) is out_of_credit


# Every out-of-credit marker, written out: dropping one from failure.py's
# lists, or from the predicate's default path, turns this red.
_EVERY_OUT_OF_CREDIT_MARKER = (
    "insufficient balance", "insufficient_quota", "insufficient funds",
    "insufficient credit", "not enough balance", "balance not enough",
    "credit balance is too low", "exceeded your current quota", "payment required",
    "402 payment", "credit_balance_exhausted",
    "budget has been exceeded", "exceeded budget", "crossed spend within budget",
    "exceededbudget",
)


@pytest.mark.parametrize("marker", _EVERY_OUT_OF_CREDIT_MARKER)
def test_every_marker_counts_on_the_default_path(marker):
    assert is_out_of_credit_message(f"provider said: {marker.upper()}!") is True
    assert classify_self_serviceable(None, f"provider said: {marker}") in OUT_OF_CREDIT_REASONS


def test_the_marker_list_is_complete():
    from narranexus.platform.agent_framework.llm import failure

    listed = {*failure._INSUFFICIENT_BALANCE_MARKERS, *failure._FREE_TIER_BUDGET_MARKERS}
    assert listed == set(_EVERY_OUT_OF_CREDIT_MARKER)


@pytest.mark.parametrize("route", ROUTES)
async def test_gemini_per_minute_limit_layers_intentionally_differ(provider_port, route):
    """The one deliberate divergence: the platform files the message as out
    of credit (unchanged from dev), while the step classifier, seeing an
    explicit retry hint next to the ambiguous sentence, retries it."""
    error = DefaultErrorClassifier().classify(await _provider_error(provider_port, route, "gemini-429"))
    assert (error.error_type, error.retryable) == (ErrorType.RATE_LIMIT, True)
    assert classify_self_serviceable(None, error.message) in OUT_OF_CREDIT_REASONS


# Every row whose LOOP verdict differs from dev, plus the out-of-credit rows:
# (routes, mode, self-serviceable reason, breaker category, job paused).
# A non-None reason also means the breaker exempts the failure before
# counting it. Under litellm's default transport (pinned above) each row
# matches what dev's classifier gives for the same rendered error (checked
# against origin/dev's classifier; recorded in the PR) — the loop's verdict
# changed, the platform's did not. The one known difference is the
# non-default httpx transport's 402, tested separately.
_INSUFFICIENT = SELF_SERVICEABLE_REASON_INSUFFICIENT_BALANCE
_PLATFORM_VERDICTS = [
    (_BOTH, "402", _INSUFFICIENT, ErrorCategory.QUOTA, True),
    (_BOTH, "402-reason", _INSUFFICIENT, ErrorCategory.QUOTA, True),
    (_BOTH, "deepseek-402", _INSUFFICIENT, ErrorCategory.QUOTA, True),
    (_BOTH, "403", SELF_SERVICEABLE_REASON_INVALID_CREDENTIALS, ErrorCategory.AUTH, True),
    (_ANTHROPIC, "422", None, ErrorCategory.BUSINESS, False),
    (_BOTH, "409", None, ErrorCategory.BUSINESS, False),
    (_BOTH, "midstream-reset", None, ErrorCategory.TRANSIENT, False),
    (_BOTH, "gemini-429", _INSUFFICIENT, ErrorCategory.QUOTA, True),
    (_BOTH, "429-quota", _INSUFFICIENT, ErrorCategory.QUOTA, True),
    (_BOTH, "openai-quota-prose", _INSUFFICIENT, ErrorCategory.QUOTA, True),
]
_VERDICT_CASES = [
    pytest.param(route, mode, reason, category, paused, id=f"{route}-{mode}")
    for routes, mode, reason, category, paused in _PLATFORM_VERDICTS
    for route in routes
]


@pytest.mark.parametrize("route, mode, reason, category, paused", _VERDICT_CASES)
async def test_platform_callers_read_the_turn_failure_the_same_way(
    provider_port, route, mode, reason, category, paused,
):
    """What the platform does with the error a turn reports (legacy type +
    message, exactly as the event adapter forwards them): user guidance,
    breaker category, background-job pause. The breaker exempts every
    self-serviceable failure before counting it (circuit_breaker.py's
    ``_BREAKER_EXEMPTIONS``)."""
    error = DefaultErrorClassifier().classify(await _provider_error(provider_port, route, mode))
    legacy, message = error.legacy_error_type(), error.message
    assert classify_self_serviceable(legacy, message) == reason
    assert classify_agent_error(legacy, message) is category
    assert _is_no_quota_failure(
        {"success": False, "error_type": legacy, "error": message}
    ) is paused


# (mode, breaker category): permanent client errors — "400-words" carries
# the words of both the 401 and the 403 AND-groups — and one dead credential.
_DIGIT_PORT_VERDICTS = [
    ("400", ErrorCategory.BUSINESS),
    ("400-words", ErrorCategory.BUSINESS),
    ("409", ErrorCategory.BUSINESS),
    ("401", ErrorCategory.AUTH),
]


@pytest.mark.parametrize("mode, category", _DIGIT_PORT_VERDICTS)
@pytest.mark.parametrize("route", ROUTES)
async def test_a_status_digit_inside_the_provider_port_flips_no_platform_verdict(
    status_digit_port, db_client, route, mode, category,
):
    """The PR #459 incident, end to end: a fake provider listening on a port
    that contains a status number (50443 in the original run) answers with a
    non-transient error. The rendered text carries the port; the platform
    must still file the failure by what the provider said, not by the digits
    inside the port (the "504" used to read as a gateway timeout, a "401" next
    to "invalid" as a dead login)."""
    from narranexus.platform.agent_framework.loop.circuit_breaker import record_failure
    from narranexus.platform.repository.agent_circuit_breaker_repository import (
        AgentCircuitBreakerRepository,
    )

    error = DefaultErrorClassifier().classify(
        await _provider_error(status_digit_port, route, mode)
    )
    legacy, message = error.legacy_error_type(), error.message
    assert f":{status_digit_port}/" in message, message
    assert classify_agent_error(legacy, message) is category
    if category is ErrorCategory.BUSINESS:
        assert not _response_auth_failure(legacy, message)
        assert classify_self_serviceable(legacy, message) is None

    agent_id = f"ag_digit_port_{route}_{mode}"
    await record_failure(agent_id, legacy, message, db=db_client)
    row = await AgentCircuitBreakerRepository(db_client).get(agent_id)
    assert row.failure_category == category.value


@pytest.mark.parametrize("route", ROUTES)
async def test_the_default_transport_names_every_402_payment_required(provider_port, route):
    """Why a 402 with a neutral body and a neutral status line was already
    out of credit on dev under litellm's default transport: the aiohttp
    transport builds the httpx.Response without the server's reason phrase
    (litellm aiohttp_transport.py), so httpx falls back to the canonical
    "Payment Required" (httpx Response.reason_phrase) and writes it into
    the chained error's text."""
    error = DefaultErrorClassifier().classify(await _provider_error(provider_port, route, "402"))
    assert "402 Payment Required" in error.message


async def test_a_402_on_the_httpx_transport_is_out_of_credit_by_intent(provider_port, monkeypatch):
    """With ``litellm.disable_aiohttp_transport`` httpx keeps the server's
    own reason phrase, so a 402 with a neutral body carries no balance
    wording at all. dev filed it not self-serviceable / BUSINESS / job
    rescheduled; now the ``billing_error`` type files it as out of credit
    (job paused as no-quota, top-up guidance) — intended, a 402 is a
    billing problem. Tested on the OpenAI route only: when the transport
    is switched in the middle of a process, the Anthropic route keeps a
    client built earlier on another event loop, so this test cannot change
    its transport. With the httpx transport set from process start the
    Anthropic route keeps the server's phrase too."""
    import litellm

    monkeypatch.setattr(litellm, "disable_aiohttp_transport", True)
    litellm.in_memory_llm_clients_cache.flush_cache()
    try:
        exc = await _provider_error(provider_port, "openai", "402")
    finally:
        litellm.in_memory_llm_clients_cache.flush_cache()
    error = DefaultErrorClassifier().classify(exc)
    assert "402 Error" in error.message and "Payment Required" not in error.message
    legacy, message = error.legacy_error_type(), error.message
    assert legacy == "billing_error"
    assert classify_self_serviceable(legacy, message) == _INSUFFICIENT
    assert classify_agent_error(legacy, message) is ErrorCategory.QUOTA
    assert _is_no_quota_failure({"success": False, "error_type": legacy, "error": message})


def test_a_bare_billing_type_is_insufficient_balance_by_intent():
    """The same intent without a transport: the ``billing_error`` type alone
    files a 402 as out of credit — a 402 is a billing problem, so pausing the
    job and pointing at the balance is the intended outcome."""
    assert classify_self_serviceable("billing_error", "Upgrade your plan") == _INSUFFICIENT
    assert _is_no_quota_failure(
        {"success": False, "error_type": "billing_error", "error": "Upgrade your plan"}
    )


@pytest.mark.parametrize("route", ROUTES)
async def test_an_unknown_fake_provider_mode_fails_fast_and_readably(provider_port, route):
    exc = await _provider_error(provider_port, route, "no-such-mode")
    assert "fake provider failed" in str(exc) and "no-such-mode" in str(exc)


@pytest.mark.parametrize("route", ROUTES)
async def test_the_fixtures_exercise_the_shapes_they_claim(provider_port, route):
    """Guards the table above against a litellm upgrade quietly changing
    which exception a row produces (and so what the row proves)."""
    midstream = await _provider_error(provider_port, route, "midstream-reset")
    assert type(midstream).__name__ == "MidStreamFallbackError"
    # The stall really is a read timeout (litellm wraps it the same way).
    stall = await _provider_error(provider_port, route, "resume-stall", timeout_s=1.0)
    assert type(stall).__name__ == "MidStreamFallbackError"
    assert "ReadTimeout" in {type(link).__name__ for link in (stall.__cause__, stall.__context__)}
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


class _Flag:
    def __init__(self, set_=False):
        self.set = set_

    def requested(self):
        return self.set


async def _run_turn(model, slept, *, cancel=None, cancel_after_ticks=None, ledger=None):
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
    ledger = ledger or TurnLedger("t")
    return [e async for e in NexusPowerLoop(assembly, ledger).run_turn()]


def _text(text):
    return ModelEvent(kind="text_delta", payload={"text": text})


def _done():
    return ModelEvent(kind="done", payload={
        "stop_reason": "end_turn", "usage": Usage(input_tokens=5, output_tokens=2)})


@pytest.mark.parametrize("route", ROUTES)
async def test_a_mid_stream_service_error_is_retried(provider_port, route):
    """The real MidStreamFallbackError after "Hello ": the retry resumes
    the text it had emitted instead of replaying it, so the consumer's
    delta sequence holds every character once."""
    broken = await _provider_error(provider_port, route, "midstream-reset")
    model = _ScriptedModel([[_text("Hello "), broken], [_text("world"), _done()]])
    sleeps: list[float] = []
    ledger = TurnLedger("t")

    events = await _run_turn(model, sleeps, ledger=ledger)

    assert len(model.requests) == 2
    assert sum(sleeps) == pytest.approx(0.5)  # equal jitter floor of a 1 s ceiling
    assert not [e for e in events if e.type == TYPE_ERROR]
    assert [e.type for e in events].count(TYPE_TURN_DONE) == 1
    assert [e.payload["text"] for e in events if e.type == TYPE_TEXT_DELTA] == ["Hello ", "world"]
    assert model.requests[1].messages[-2:] == [
        {"role": "assistant", "content": "Hello "},
        {"role": "user", "content": CONTINUE_PREFILL},
    ]
    replies = [m for m in ledger.provider_messages() if m.get("role") == "assistant"]
    assert [m.get("content") for m in replies] == ["Hello world"]


async def _resume_turn(port: int, route: str, mode: str, *, timeout_s: float = 20.0):
    """One loop turn over the production model client against a resume
    mode: real litellm exceptions, production StepRetry, virtual sleeps."""
    _RESUME_BODIES[mode].clear()
    model = "claude-sonnet-4-5" if route == "anthropic" else "gpt-4o"
    base_url = f"http://127.0.0.1:{port}/{mode}" + ("/v1" if route == "openai" else "")
    params = ModelParams(model=model, provider=route, api_key="sk-test", base_url=base_url)
    client = LiteLLMModelClient(resolve_profile(model, route),
                                LitellmClient(default_timeout_s=timeout_s))

    async def sleep(seconds):
        pass

    assembly = LoopAssembly(
        model=client, tools=_NoTools(),
        projector=PassthroughProjector([{"role": "user", "content": "hi"}], lambda: "tail"),
        log=NullEventLogWriter(), cancel=_Flag(), expression=ExpressionContract(frozenset()),
        errors=DefaultErrorClassifier(), compaction=ToolResultPruner(), params=params,
    )
    assembly = dataclasses.replace(assembly, retry=StepRetry(rng=lambda: 0.0, sleep=sleep))
    ledger = TurnLedger("t")
    events = [e async for e in NexusPowerLoop(assembly, ledger).run_turn()]
    return events, ledger, _RESUME_BODIES[mode]


def _wire_text(content) -> str:
    if isinstance(content, str):
        return content
    return "".join(block.get("text", "") for block in content if isinstance(block, dict))


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("mode", ["resume-reset", "resume-stall"])
async def test_a_broken_stream_is_resumed_on_the_real_wire(provider_port, route, mode):
    """Disconnect (TCP reset) and stall (read timeout) after "Hello wor":
    two requests, every character once, one stored message, and the
    continuation request carries the fragment as assistant text followed by
    the continuation user turn, the per-step tail still last. On the
    breakpoint-caching Anthropic wire the fragment carries the cache
    breakpoint."""
    events, ledger, bodies = await _resume_turn(
        provider_port, route, mode, timeout_s=1.0 if mode == "resume-stall" else 20.0)

    assert len(bodies) == 2
    assert [e.payload["text"] for e in events if e.type == TYPE_TEXT_DELTA] == [
        "Hello ", "wor", "ld."]
    assert not [e for e in events if e.type == TYPE_ERROR]
    assert events[-1].payload["end_reason"] == "NO_MORE_ACTIONS"
    assert [m.get("content") for m in ledger.provider_messages()] == ["Hello world."]

    wire = bodies[1]["messages"]
    if route == "anthropic":
        fragment, after = wire[-2], wire[-1]
        assert fragment["role"] == "assistant" and _wire_text(fragment["content"]) == "Hello wor"
        # litellm merges the continuation turn and the tagged tail into one
        # user message; the continuation comes first, the tail stays last.
        assert fragment["content"][-1]["cache_control"] == {"type": "ephemeral"}
        assert after["role"] == "user"
        merged = _wire_text(after["content"])
        assert merged.startswith(CONTINUE_PREFILL) and merged.rstrip().endswith("</system-reminder>")
    else:
        assert wire[-3] == {"role": "assistant", "content": "Hello wor"}
        assert wire[-2] == {"role": "user", "content": CONTINUE_PREFILL}
        assert wire[-1] == {"role": "system", "content": "tail"}


@pytest.mark.parametrize("route", ROUTES)
async def test_a_model_that_restarts_shows_what_a_replay_showed(provider_port, route):
    """Worst case on the real wire: the continuation writes the whole reply
    again. The consumer receives exactly what today's replay delivered
    ("Hello wor" then "Hello world."); the repeat is also in this turn's
    stored message."""
    events, ledger, bodies = await _resume_turn(provider_port, route, "resume-restart")

    assert len(bodies) == 2
    assert [e.payload["text"] for e in events if e.type == TYPE_TEXT_DELTA] == [
        "Hello ", "wor", "Hello world."]
    assert [m.get("content") for m in ledger.provider_messages()] == ["Hello worHello world."]


@pytest.mark.parametrize("route", ROUTES)
async def test_the_platforms_final_output_holds_the_resumed_reply_once(provider_port, route):
    """The monologue stream (what the platform persists as final_output,
    the event_log thinking steps and the patrol post) after a resumed
    break: each character once."""
    events, _, _ = await _resume_turn(provider_port, route, "resume-reset")

    processor, state = ResponseProcessor(), ExecutionState()
    for event in events:
        for legacy in LegacyEventAdapter().translate(event):
            for result in processor.process(legacy, state):
                state = processor.apply_state_update(state, result)
    for result in processor.flush_pending(state):
        state = processor.apply_state_update(state, result)
    assert state.final_output == "Hello world."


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


@pytest.mark.parametrize("route", ROUTES)
async def test_a_gemini_per_minute_limit_is_retried(provider_port, route):
    """Retried as the rate limit it is, as on dev. The fixture carries no
    Retry-After header and the body's retryDelay is not parsed, so the wait
    is the jittered backoff, which will usually land inside the same
    per-minute window."""
    limited = await _provider_error(provider_port, route, "gemini-429")
    model = _ScriptedModel([[limited], [_text("Hello"), _done()]])
    slept: list[float] = []

    events = await _run_turn(model, slept)

    assert len(model.requests) == 2
    assert sum(slept) == pytest.approx(0.5)
    assert not [e for e in events if e.type == TYPE_ERROR]
