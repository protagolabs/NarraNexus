"""
@file_name: error_classifier.py
@author: Bin Liang
@date: 2026-07-29
@description: Default ErrorClassifier and RetryPolicy implementations
(contract A5).

Classification is DATA (marker tables plus one HTTP-status table), never
an if-chain or a per-provider branch: extending coverage means adding
rows. litellm exceptions are matched by the class names in each chained
exception's MRO, so a litellm subclass (``MidStreamFallbackError`` is a
``ServiceUnavailableError``) inherits its parent's row, and this module
never imports litellm (the lazy-import discipline lives in
llm/litellm_client).

``CONTEXT_OVERFLOW`` is deliberately its own class: the loop treats it
as a compaction signal (compact + retry the step), not a failure.
"""

from __future__ import annotations

import asyncio
import email.utils
import math
import random
import time
from collections.abc import Awaitable, Callable
from datetime import timezone

from narranexus.platform.agent_framework.llm.failure import (
    AMBIGUOUS_OUT_OF_CREDIT_MARKERS,
    is_out_of_credit_message,
)
from narranexus_plugins.frameworks_nexus_power.core.contracts.errors import (
    ErrorType,
    LoopError,
)
from narranexus_plugins.frameworks_nexus_power.core.contracts.protocols import (
    CancellationSignal,
)

# Provider context-overflow message markers (industry-collected set; the
# reactive-compaction trigger). Checked before generic message rules.
_OVERFLOW_MESSAGE_MARKERS: tuple[str, ...] = (
    "context window",
    "context length",
    "context_length_exceeded",
    "maximum context",
    "request too large",
    "request_too_large",
    "prompt is too long",
    "input is too long",
    "too many tokens",
    "exceeds the maximum number of tokens",
    # Anthropic's input+output wall, whose wording shares no marker with
    # the rows above: "input length and `max_tokens` exceed context
    # limit: 154321 + 128000 > 200000". The output clamp is what should
    # keep us off it; these are here so a miss compacts and retries
    # instead of dying as an unretryable INVALID_REQUEST.
    "context limit",
    "exceed context",
)

# Assistant-prefill rejection. Real Anthropic accepts a conversation
# that ends with an assistant turn; some backends behind a load-balancing
# gateway do not, and answer 400. Matched BEFORE the class-name table
# because the wrapper is a plain BadRequestError, which would otherwise
# claim it as a dead-end INVALID_REQUEST.
_PREFILL_MESSAGE_MARKERS: tuple[str, ...] = (
    "does not support assistant message prefill",
    "must end with a user message",
)

# A text-only model refusing an image part. Wording is provider-specific
# (OpenAI, DeepSeek's strict deserializer, vLLM, Anthropic-protocol
# gateways), so each marker names images/vision/multimodal explicitly —
# a generic 400 must never be mistaken for it. Checked before the
# class-name table for the same reason as prefill: the wrapper is a plain
# BadRequestError. Not retryable on its own (it is deterministic); the
# loop's one-shot image withholding is the only repair.
_IMAGE_REJECTION_MESSAGE_MARKERS: tuple[str, ...] = (
    "image_url is only supported",
    "unknown variant `image_url`",
    "is not a multimodal model",
    "does not support image",
    "image input is not supported",
    "does not support vision",
    "vision is not supported",
)


# Out-of-credit wordings are NOT listed here: ``is_out_of_credit_message``
# (llm/failure.py) is the platform's one list, the same one that files the
# failure as out-of-credit for the breaker, job pause and user guidance.
# It is consulted BEFORE the class-name rules: providers and gateways
# answer an empty wallet or a spent budget with HTTP 429, which litellm
# maps to RateLimitError — a retryable class — although waiting cannot
# refill a balance.
#
# One local exception: the ambiguous sentence ``AMBIGUOUS_OUT_OF_CREDIT_MARKERS``
# names is set aside when the error also carries an explicit "retry later"
# hint from the tokens below (Google's documented 429: "Please retry in
# 21.4s." plus a google.rpc.RetryInfo detail with ``retryDelay``). Such an
# error then falls through to its class / status row — a 429 is retried as a
# rate limit. Only the RETRY decision changes: the platform still reads the
# original message against the unchanged marker sets, and every unambiguous
# marker (insufficient_quota, budget, low balance) stays billing whatever
# hint rides along.
_TRANSIENT_RETRY_HINTS: tuple[str, ...] = (
    "please retry in",
    "retryinfo",
    "retrydelay",
)

# (class name, error_type, retryable) — matched EXACTLY against the MRO
# class names of each exception in the chain (a variant spelled without the
# ``Error`` suffix, e.g. google.api_core's ``PermissionDenied``, needs its own
# row), outermost exception first;
# within one exception the first matching row wins, so a subclass row
# (ContextWindowExceededError) must precede its parent's (BadRequestError).
_CLASS_NAME_RULES: tuple[tuple[str, ErrorType, bool], ...] = (
    ("ContextWindowExceededError", ErrorType.CONTEXT_OVERFLOW, True),
    ("AuthenticationError", ErrorType.AUTHENTICATION_FAILED, False),
    ("PermissionDeniedError", ErrorType.AUTHENTICATION_FAILED, False),
    ("BudgetExceededError", ErrorType.BILLING_ERROR, False),
    ("RateLimitError", ErrorType.RATE_LIMIT, True),
    ("ServiceUnavailableError", ErrorType.SERVER_ERROR, True),
    ("InternalServerError", ErrorType.SERVER_ERROR, True),
    # litellm Timeout / openai APITimeoutError / httpx TimeoutException /
    # builtin TimeoutError (aiohttp and asyncio timeouts derive from it).
    ("Timeout", ErrorType.SERVER_ERROR, True),
    ("APITimeoutError", ErrorType.SERVER_ERROR, True),
    ("TimeoutException", ErrorType.SERVER_ERROR, True),
    ("TimeoutError", ErrorType.SERVER_ERROR, True),
    ("BadRequestError", ErrorType.INVALID_REQUEST, False),
    ("UnsupportedParamsError", ErrorType.INVALID_REQUEST, False),
    ("NotFoundError", ErrorType.INVALID_REQUEST, False),
)

# Inclusive HTTP status ranges → (error_type, retryable). Consulted when
# no class row matched, using the INNERMOST status in the chain — the one
# closest to the wire. That is how an Anthropic-route 402 is read: litellm
# maps a status it has no class for to APIConnectionError with a
# synthetic status_code of 500, while the chained AnthropicError and
# httpx response still carry the real 402.
_STATUS_RULES: tuple[tuple[int, int, ErrorType, bool], ...] = (
    (400, 400, ErrorType.INVALID_REQUEST, False),
    (401, 401, ErrorType.AUTHENTICATION_FAILED, False),
    (402, 402, ErrorType.BILLING_ERROR, False),
    (403, 403, ErrorType.AUTHENTICATION_FAILED, False),
    (404, 404, ErrorType.INVALID_REQUEST, False),
    (408, 408, ErrorType.SERVER_ERROR, True),
    (409, 409, ErrorType.SERVER_ERROR, True),
    (413, 413, ErrorType.CONTEXT_OVERFLOW, True),
    (422, 422, ErrorType.INVALID_REQUEST, False),
    (429, 429, ErrorType.RATE_LIMIT, True),
    (500, 599, ErrorType.SERVER_ERROR, True),  # 529 "overloaded" included
)

# A dropped connection with no HTTP answer at all, at each layer it can
# surface as (litellm/openai wrapper, httpx, builtin socket). Matched
# AFTER the status table so a real wire status beats litellm's
# APIConnectionError fallback (the 402 case above).
_TRANSPORT_CLASS_NAME_RULES: tuple[tuple[str, ErrorType, bool], ...] = (
    ("APIConnectionError", ErrorType.SERVER_ERROR, True),
    ("TransportError", ErrorType.SERVER_ERROR, True),
    ("ConnectionError", ErrorType.SERVER_ERROR, True),
)


# Generic message rules, last resort after every structured signal. The
# bare "quota" row stays here, behind the class rules, because a per-minute
# 429 often says "quota" too ("Resource has been exhausted (e.g. check
# quota)").
_MESSAGE_RULES: tuple[tuple[str, ErrorType, bool], ...] = (
    ("invalid api key", ErrorType.AUTHENTICATION_FAILED, False),
    ("incorrect api key", ErrorType.AUTHENTICATION_FAILED, False),
    ("unauthorized", ErrorType.AUTHENTICATION_FAILED, False),
    ("quota", ErrorType.BILLING_ERROR, False),
    ("rate limit", ErrorType.RATE_LIMIT, True),
    ("overloaded", ErrorType.SERVER_ERROR, True),
    ("timed out", ErrorType.SERVER_ERROR, True),
)


class DefaultErrorClassifier:
    """Rule-table classifier over the exception chain.

    Stage order is the semantics — first hit wins:
    1. message signals the loop repairs (overflow, prefill, image);
    2. out-of-credit wording (the platform's shared list);
    3. class-name rules over each chained exception's MRO;
    4. the HTTP status table (innermost status in the chain);
    5. transport class names (no HTTP answer at all);
    6. generic message rules; otherwise UNKNOWN, not retryable.
    """

    def classify(self, exc: BaseException) -> LoopError:
        if isinstance(exc, LoopError):
            return exc
        chain = _chain(exc)
        message = " ".join(str(e) for e in chain).strip()
        lowered = message.lower()

        for marker in _OVERFLOW_MESSAGE_MARKERS:
            if marker in lowered:
                return _wrap(exc, ErrorType.CONTEXT_OVERFLOW, message, retryable=True)
        for marker in _PREFILL_MESSAGE_MARKERS:
            if marker in lowered:
                # Retryable, because the shape is usually innocent. Probed
                # on the dev gateway 2026-07-31: the exact conversation
                # that drew this 400 in a live turn — ending in a tool
                # result, not an assistant message — replayed clean three
                # times out of three. The upstream load-balances and only
                # SOME backends refuse, so the rejection says far more
                # about which backend answered than about what we sent.
                # It belongs with the flaky-transport errors; the loop's
                # continuation repair still handles the genuine case
                # where the conversation really does end mid-assistant.
                return _wrap(
                    exc, ErrorType.PREFILL_REJECTED, message, retryable=True
                )
        for marker in _IMAGE_REJECTION_MESSAGE_MARKERS:
            if marker in lowered:
                return _wrap(
                    exc, ErrorType.IMAGE_INPUT_REJECTED, message, retryable=False
                )
        hinted = any(hint in lowered for hint in _TRANSIENT_RETRY_HINTS)
        ignore = AMBIGUOUS_OUT_OF_CREDIT_MARKERS if hinted else ()
        if is_out_of_credit_message(lowered, ignore=ignore):
            return _wrap(exc, ErrorType.BILLING_ERROR, message, retryable=False)
        rule = _class_rule(chain, _CLASS_NAME_RULES)
        if rule is not None:
            return _wrap(exc, rule[0], message, retryable=rule[1])
        status = _wire_status(chain)
        if status is not None:
            for low, high, error_type, retryable in _STATUS_RULES:
                if low <= status <= high:
                    return _wrap(exc, error_type, message, retryable=retryable)
        rule = _class_rule(chain, _TRANSPORT_CLASS_NAME_RULES)
        if rule is not None:
            return _wrap(exc, rule[0], message, retryable=rule[1])
        for marker, error_type, retryable in _MESSAGE_RULES:
            if marker in lowered:
                return _wrap(exc, error_type, message, retryable=retryable)
        return _wrap(exc, ErrorType.UNKNOWN, message, retryable=False)


def _chain(exc: BaseException | None) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen:
        chain.append(current)
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return chain


def _class_rule(
    chain: list[BaseException], rules: tuple[tuple[str, ErrorType, bool], ...]
) -> tuple[ErrorType, bool] | None:
    for exc in chain:
        names = {cls.__name__ for cls in type(exc).__mro__}
        for name, error_type, retryable in rules:
            if name in names:
                return error_type, retryable
    return None


def _wire_status(chain: list[BaseException]) -> int | None:
    """The innermost HTTP status in the chain (see ``_STATUS_RULES``).

    Caveat: the walk follows ``__context__`` too (litellm re-raises without
    ``from``), so an unrelated exception being handled when an unclassed
    error was raised could lend it an older status.
    """
    status = None
    for exc in chain:
        for code in (_safe_attr(exc, "status_code"),
                     _safe_attr(_safe_attr(exc, "response"), "status_code")):
            if isinstance(code, int) and not isinstance(code, bool) and 100 <= code <= 599:
                status = code
                break
    return status


def _safe_attr(obj: object, name: str) -> object:
    # Some HTTP exception properties raise instead of returning None when
    # the field was never set (httpx's ``request``), so never let a probe
    # turn classification itself into a crash.
    if obj is None:
        return None
    try:
        return getattr(obj, name, None)
    except Exception:  # noqa: BLE001
        return None


def retry_after_s(
    exc: BaseException | None, *, now: Callable[[], float] = time.time
) -> float | None:
    """Seconds a provider asked us to wait, or None.

    litellm copies the provider's response headers onto the exception it
    raises as ``litellm_response_headers`` (exception_mapping_utils in
    litellm 1.94); the SDK exceptions further down the chain keep them on
    ``response.headers``. ``retry-after-ms`` is read first, as the OpenAI
    and Anthropic SDKs do, then ``Retry-After`` in both its delay-seconds
    and HTTP-date forms. A missing, malformed, non-positive or
    already-past value is None, so the caller falls back to its backoff.

    Caveat: the walk follows ``__context__`` too (litellm re-raises without
    ``from``), so an unrelated exception being handled when the error was
    raised could lend it an older Retry-After.
    """
    for link in _chain(exc):
        for headers in (_safe_attr(link, "litellm_response_headers"),
                        _safe_attr(_safe_attr(link, "response"), "headers")):
            millis = _parse_seconds(_header(headers, "retry-after-ms"))
            if millis is not None:
                return millis / 1000
            seconds = _parse_retry_after(_header(headers, "retry-after"), now)
            if seconds is not None:
                return seconds
    return None


def _header(headers: object, name: str) -> str | None:
    get = _safe_attr(headers, "get")
    if not callable(get):
        return None
    try:
        value = get(name) or get(name.title())
    except Exception:  # noqa: BLE001
        return None
    return value if isinstance(value, str) else None


def _positive(number: float) -> float | None:
    return number if math.isfinite(number) and number > 0 else None


def _parse_seconds(value: str | None) -> float | None:
    try:
        return _positive(float((value or "").strip()))
    except ValueError:
        return None


def _parse_retry_after(value: str | None, now: Callable[[], float]) -> float | None:
    if not value or not value.strip():
        return None
    try:
        return _positive(float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value.strip())
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:  # HTTP-date is GMT by definition
        when = when.replace(tzinfo=timezone.utc)
    return _positive(when.timestamp() - now())


def _wrap(
    exc: BaseException, error_type: ErrorType, message: str, *, retryable: bool
) -> LoopError:
    return LoopError(
        error_type,
        message or type(exc).__name__,
        retryable=retryable,
        provider_raw=exc,
    )


class NoRetry:
    """Never retry: a failing step ends the turn. Not the production seat —
    ``LoopAssembly`` binds ``StepRetry`` when no retry policy is given."""

    async def should_retry(self, error: LoopError, attempt: int) -> bool:
        return False


# How often a retry wait looks at the cancellation signal (same cadence as
# the steering wait in harness/steering.py).
_CANCEL_POLL_S = 0.1

# Error types whose over-ceiling wait hint is binding: a rate limiter that
# says "not for 120 s" refuses anything sooner. A 5xx's Retry-After (often a
# CDN or gateway default) is advisory; past the ceiling it is ignored and
# the ordinary backoff applies.
_BINDING_HINT_TYPES: frozenset[ErrorType] = frozenset({ErrorType.RATE_LIMIT})


class StepRetry:
    """The production seat: retry the current step for retryable errors.
    NOTE: this bounds RETRIES OF A FAILING CALL, not turn length — entirely
    different from the forbidden turn ceilings (iron rule #14).

    Retries WAIT before firing. A provider's ``retry-after-ms`` /
    ``Retry-After`` sets the wait when it is at most ``max_retry_after_s``.
    A longer hint on a rate limit means the provider will refuse anything
    sent sooner, so the step is not retried at all and fails now as a rate
    limit — no hint can park a turn for hours, and no request is spent on a
    retry that was told in advance to fail. A longer hint on any other
    retryable error is ignored in favour of the backoff (see
    ``_BINDING_HINT_TYPES``). Without a usable hint the wait is equal
    jitter: uniform between half and all of an exponential ceiling capped
    at ``max_delay_s`` — never near zero, and concurrent turns hit by the
    same outage do not retry in lockstep.

    The wait watches ``cancel`` and returns as soon as it is requested;
    the loop then ends the turn before re-streaming (loop.py checks
    cancellation at the top of its retry loop). ``rng``, ``now`` and
    ``sleep`` are injectable so the schedule is testable without sleeping
    through it.
    """

    def __init__(
        self,
        max_attempts_per_step: int = 3,
        *,
        base_delay_s: float = 1.0,
        max_delay_s: float = 15.0,
        max_retry_after_s: float = 60.0,
        cancel: CancellationSignal | None = None,
        rng: Callable[[], float] = random.random,
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        self._max_attempts = max_attempts_per_step
        self._base_delay_s = base_delay_s
        self._max_delay_s = max_delay_s
        self._max_retry_after_s = max_retry_after_s
        self._cancel = cancel
        self._rng = rng
        self._now = now
        self._sleep = sleep

    def delay_for(self, attempt: int, error: LoopError | None = None) -> float | None:
        """Seconds to wait before retrying after failed attempt N (1-based),
        or None when a rate limiter asked for longer than we will wait."""
        if error is not None:
            hinted = retry_after_s(error.provider_raw, now=self._now)
            if hinted is not None and hinted <= self._max_retry_after_s:
                return hinted
            if hinted is not None and error.error_type in _BINDING_HINT_TYPES:
                return None
        exponent = min(max(0, attempt - 1), 32)  # 2**32 s is past any cap
        ceiling = min(self._base_delay_s * (2 ** exponent), self._max_delay_s)
        return ceiling * (0.5 + 0.5 * self._rng())

    async def should_retry(self, error: LoopError, attempt: int) -> bool:
        if not (error.retryable and attempt < self._max_attempts):
            return False
        delay = self.delay_for(attempt, error)
        if delay is None:
            return False
        remaining = delay
        while remaining > 0 and not self._cancelled():
            tick = min(_CANCEL_POLL_S, remaining)
            await self._sleep(tick)
            remaining -= tick
        return True

    def _cancelled(self) -> bool:
        return self._cancel is not None and self._cancel.requested()
