"""
@file_name: test_error_classifier.py
@author: Bin Liang
@date: 2026-07-29
@description: Rule-table classification: overflow markers win, class
names beat messages, unknown is conservative, chains are traversed; the
StepRetry wait: equal jitter, Retry-After honoured up to a ceiling
(beyond it: no retry), cancellable.
"""

import email.utils

import pytest

from narranexus_plugins.frameworks_nexus_power.core.contracts.errors import (
    ErrorType,
    LoopError,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.session.error_classifier import (
    DefaultErrorClassifier,
    NoRetry,
    StepRetry,
)


class ContextWindowExceededError(Exception):
    pass


class RateLimitError(Exception):
    pass


class BadRequestError(Exception):
    """Named like litellm's, so the class-name table would claim it."""


# Verbatim from the NetMind free-tier gateway (dev, 2026-07-30).
PREFILL_400 = (
    "litellm.BadRequestError: AnthropicException - This model does not support "
    "assistant message prefill. The conversation must end with a user message."
)


@pytest.fixture()
def classifier():
    return DefaultErrorClassifier()


@pytest.mark.parametrize(
    "exc, expected, retryable",
    [
        (ContextWindowExceededError("too big"), ErrorType.CONTEXT_OVERFLOW, True),
        (RateLimitError("slow down"), ErrorType.RATE_LIMIT, True),
        (Exception("This model's maximum context length is 32768 tokens"),
         ErrorType.CONTEXT_OVERFLOW, True),
        (Exception("Incorrect API key provided"), ErrorType.AUTHENTICATION_FAILED, False),
        (Exception("Your credit balance is too low"), ErrorType.BILLING_ERROR, False),
        (Exception("mystery failure"), ErrorType.UNKNOWN, False),
        # The prefill marker must beat the BadRequestError class name —
        # the loop repairs this shape, it does not die on it.
        (BadRequestError(PREFILL_400), ErrorType.PREFILL_REJECTED, True),
    ],
)
def test_classification_table(classifier, exc, expected, retryable):
    err = classifier.classify(exc)
    assert err.error_type is expected
    assert err.retryable is retryable
    assert err.provider_raw is exc


def test_prefill_rejection_stays_invalid_request_for_legacy_consumers(classifier):
    """New vocabulary never leaks to the platform's old consumers."""
    err = classifier.classify(BadRequestError(PREFILL_400))
    assert err.legacy_error_type() == ErrorType.INVALID_REQUEST.value


@pytest.mark.parametrize("message", [
    # OpenAI chat completions on a text-only model.
    "litellm.BadRequestError: OpenAIException - Invalid content type. "
    "image_url is only supported by certain models.",
    # DeepSeek's strict deserializer.
    "litellm.BadRequestError: OpenAIException - Failed to deserialize the JSON body "
    "into the target type: messages[3]: unknown variant `image_url`, expected `text`",
    # vLLM serving a text-only checkpoint.
    "litellm.BadRequestError: OpenAIException - deepseek-ai/DeepSeek-V3 is not a multimodal model",
    "litellm.BadRequestError: AnthropicException - This model does not support image input",
    "litellm.BadRequestError: model does not support images",
])
def test_image_input_rejection_is_its_own_signal(classifier, message):
    err = classifier.classify(BadRequestError(message))
    assert err.error_type is ErrorType.IMAGE_INPUT_REJECTED
    assert err.retryable is False  # only the loop's one-shot repair retries it
    assert err.legacy_error_type() == ErrorType.INVALID_REQUEST.value


def test_unrelated_image_words_are_not_an_image_rejection(classifier):
    err = classifier.classify(BadRequestError("tool `image_resize` does not exist"))
    assert err.error_type is ErrorType.INVALID_REQUEST


def test_other_bad_requests_are_not_mistaken_for_prefill(classifier):
    err = classifier.classify(BadRequestError("model `nope` does not exist"))
    assert err.error_type is ErrorType.INVALID_REQUEST


def test_the_input_plus_output_wall_compacts_instead_of_dying(classifier):
    """Anthropic's joint limit shares no wording with the other overflow
    markers, so before this row it landed on the BadRequestError line
    and killed the turn outright. The output clamp should keep us off
    the wall; this is the net under it."""
    err = classifier.classify(BadRequestError(
        "input length and `max_tokens` exceed context limit: "
        "154321 + 128000 > 200000, decrease input length or `max_tokens`"
    ))
    assert err.error_type is ErrorType.CONTEXT_OVERFLOW
    assert err.retryable is True


class ServiceUnavailableError(Exception):
    """Named like litellm's."""


class MidStreamFallbackError(ServiceUnavailableError):
    """A subclass the rule table never names, as litellm's is."""


def test_a_subclass_inherits_its_parents_row(classifier):
    """Rows match the class hierarchy, not just the leaf name: litellm
    raises ``MidStreamFallbackError`` when a stream breaks after its
    first chunk, and it must retry like the ServiceUnavailableError it is.
    No status code and no marker words here, so the MRO alone decides."""
    err = classifier.classify(MidStreamFallbackError("stream broke"))
    assert err.error_type is ErrorType.SERVER_ERROR
    assert err.retryable is True


def test_exception_chain_is_traversed(classifier):
    try:
        try:
            raise RateLimitError("upstream 429")
        except RateLimitError as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as outer:
        err = classifier.classify(outer)
    assert err.error_type is ErrorType.RATE_LIMIT


def test_legacy_mapping_never_leaks_new_vocabulary(classifier):
    err = classifier.classify(ContextWindowExceededError("x"))
    assert err.legacy_error_type() == "invalid_request"
    err2 = classifier.classify(Exception("rate limit hit"))
    assert err2.legacy_error_type() == "rate_limit"


@pytest.mark.asyncio
async def test_retry_policies(classifier):
    overflow = classifier.classify(ContextWindowExceededError("x"))
    assert await NoRetry().should_retry(overflow, attempt=0) is False
    retry = StepRetry(max_attempts_per_step=2)
    assert await retry.should_retry(overflow, attempt=0) is True
    assert await retry.should_retry(overflow, attempt=2) is False


class _HeaderedError(Exception):
    """Carries response headers where litellm puts them on the exception
    it raises (``litellm_response_headers``)."""

    def __init__(self, headers):
        super().__init__("rate limited")
        self.litellm_response_headers = headers


class _Response:
    def __init__(self, headers):
        self.headers = headers


class _SdkError(Exception):
    """An SDK exception further down the chain: headers on ``response``."""

    def __init__(self, headers):
        super().__init__("Error code: 429")
        self.response = _Response(headers)


_NOW = 1_800_000_000.0


def _rate_limited(headers):
    return LoopError(ErrorType.RATE_LIMIT, "429", retryable=True,
                     provider_raw=_HeaderedError(headers))


def _policy(rng=lambda: 0.5):
    return StepRetry(max_attempts_per_step=5, base_delay_s=1.0, max_delay_s=15.0,
                     max_retry_after_s=60.0, rng=rng, now=lambda: _NOW)


def test_backoff_is_equal_jitter_under_a_capped_exponential_ceiling():
    """Three retries fired within milliseconds are worse than none, and so
    are retries from many turns firing in lockstep after one shared outage
    or rate limit: the wait is uniform in [ceiling/2, ceiling) — spread
    out, but never near zero."""
    assert [_policy().delay_for(n) for n in (1, 2, 3, 4)] == [0.75, 1.5, 3.0, 6.0]
    assert _policy().delay_for(10) == 11.25  # ceiling capped at 15
    assert _policy(rng=lambda: 0.0).delay_for(3) == 2.0  # the floor: half
    assert 3.99 < _policy(rng=lambda: 0.9999).delay_for(3) < 4.0
    assert _policy().delay_for(10_000) == 11.25  # a huge attempt never overflows


def test_retry_after_seconds_beats_the_backoff():
    error = _rate_limited({"retry-after": "7"})
    assert _policy().delay_for(1, error) == 7.0
    assert _policy(rng=lambda: 0.0).delay_for(3, error) == 7.0


def test_retry_after_ms_is_read_first():
    """The OpenAI and Anthropic SDKs prefer the millisecond header."""
    error = _rate_limited({"retry-after-ms": "1500", "retry-after": "7"})
    assert _policy().delay_for(1, error) == 1.5
    malformed = _rate_limited({"retry-after-ms": "soon", "retry-after": "7"})
    assert _policy().delay_for(1, malformed) == 7.0


def test_retry_after_http_date_is_read():
    when = email.utils.formatdate(_NOW + 30, usegmt=True)
    assert _policy().delay_for(1, _rate_limited({"Retry-After": when})) == 30.0


def test_retry_after_on_a_chained_sdk_response_is_read():
    try:
        try:
            raise _SdkError({"retry-after": "4"})
        except _SdkError as inner:
            raise RuntimeError("litellm.RateLimitError") from inner
    except RuntimeError as outer:
        error = LoopError(ErrorType.RATE_LIMIT, "429", retryable=True, provider_raw=outer)
    assert _policy().delay_for(1, error) == 4.0


def test_a_hint_at_the_ceiling_is_honoured():
    assert _policy().delay_for(1, _rate_limited({"retry-after": "60"})) == 60.0


@pytest.mark.parametrize("value", [
    "61",
    "86400",
    "1e12",
    email.utils.formatdate(_NOW + 7 * 86400, usegmt=True),
])
async def test_a_hint_beyond_the_ceiling_is_not_retried(value):
    """Retrying after our ceiling would only draw the same refusal (review
    probe: retry-after 120 -> slept 60 -> failed again), so the step fails now."""
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    policy = StepRetry(max_retry_after_s=60.0, now=lambda: _NOW, sleep=sleep)
    error = _rate_limited({"retry-after": value})
    assert policy.delay_for(1, error) is None
    assert await policy.should_retry(error, 1) is False
    assert slept == []


def _unavailable(headers):
    return LoopError(ErrorType.SERVER_ERROR, "503", retryable=True,
                     provider_raw=_HeaderedError(headers))


def test_a_server_errors_hint_beyond_the_ceiling_is_ignored():
    """Only a rate limiter's long hint is binding; a 5xx's (often a CDN or
    gateway default) falls back to the ordinary backoff."""
    assert _policy().delay_for(2, _unavailable({"retry-after": "120"})) == 1.5


def test_a_server_errors_hint_within_the_ceiling_is_honoured():
    assert _policy().delay_for(2, _unavailable({"retry-after": "5"})) == 5.0


@pytest.mark.parametrize("value", [
    "soon", "", "   ", "-5", "0", "nan", "inf",
    email.utils.formatdate(_NOW - 30, usegmt=True),  # already past
])
def test_a_malformed_or_spent_retry_after_falls_back_to_the_backoff(value):
    assert _policy().delay_for(2, _rate_limited({"retry-after": value})) == 1.5


def test_no_headers_at_all_falls_back_to_the_backoff():
    bare = LoopError(ErrorType.SERVER_ERROR, "boom", retryable=True)
    assert _policy().delay_for(2, bare) == 1.5


class _Flag:
    def __init__(self):
        self.set = False

    def requested(self):
        return self.set


async def test_a_cancel_cuts_the_retry_wait_short():
    """A Stop during a 30 s wait must land within one poll tick."""
    cancel, slept = _Flag(), []

    async def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 3:
            cancel.set = True

    policy = StepRetry(cancel=cancel, now=lambda: _NOW, sleep=sleep)
    assert await policy.should_retry(_rate_limited({"retry-after": "30"}), 1) is True
    assert sum(slept) == pytest.approx(0.3)


async def test_an_uncancelled_wait_sleeps_the_whole_delay():
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    policy = StepRetry(cancel=_Flag(), now=lambda: _NOW, sleep=sleep)
    assert await policy.should_retry(_rate_limited({"retry-after": "2"}), 1) is True
    assert sum(slept) == pytest.approx(2.0)


@pytest.mark.asyncio
async def test_step_retry_stops_at_the_attempt_bound_without_sleeping():
    policy = StepRetry(max_attempts_per_step=2, base_delay_s=0.0)
    retryable = LoopError(ErrorType.SERVER_ERROR, "boom", retryable=True)
    assert await policy.should_retry(retryable, 1) is True
    assert await policy.should_retry(retryable, 2) is False  # bound reached, no sleep

    fatal = LoopError(ErrorType.AUTHENTICATION_FAILED, "nope", retryable=False)
    assert await policy.should_retry(fatal, 1) is False
