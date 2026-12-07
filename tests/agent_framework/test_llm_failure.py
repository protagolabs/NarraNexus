"""
@file_name: test_llm_failure.py
@date: 2026-07-07
@description: Unit tests for the shared credential-error classifier and
secret redaction used by every background LLM failure path.
"""

import pytest

from narranexus.platform.agent_framework.llm.failure import (
    _http_status_pattern,
    is_auth_like_error,
    HttpStatus,
    is_credential_error,
    marker_hit,
    mentions_http_status,
    redact_secrets,
)
from narranexus.platform.agent_framework.loop.circuit_breaker import classify_agent_error
from narranexus.platform.schema import ErrorCategory
from narranexus_plugins.job_module.job_trigger import _is_auth_failure


@pytest.mark.parametrize(
    "error",
    [
        "Incorrect API key provided: sk-proj-abc123XYZfXQA",
        "Error code: 401 - unauthorized",
        "AuthenticationError: invalid_api_key",
        "the provider rejected the credential",
        "HTTP 403 Forbidden",
    ],
)
def test_credential_errors_are_classified(error):
    assert is_credential_error(error) is True


@pytest.mark.parametrize(
    "error",
    [
        "Connection reset by peer",
        "Read timed out after 30s",
        "500 Internal Server Error",
        "rate limit; please retry",
        # The word "provider" on its own is not a credential problem. Until
        # 2026-09-09 a bare "provider" substring marker swept every one of
        # these into the credential bucket — the owner was then told to check
        # an API key that was fine (upstream NetMindAI-Open/NarraNexus#106:
        # a worker crashing on a stale module path got "check your Provider
        # settings").
        "provider temporarily unavailable",
        "no provider configured for slot default",
        "No module named 'narranexus.agent_framework.provider_resolver'",
        "provider returned 500 Internal Server Error",
        # Digit markers must be whole numbers, not substrings of a count.
        "generated 403 tokens before the stream ended",
        "request id 14012 failed: connection reset",
    ],
)
def test_non_credential_errors_are_not_classified(error):
    assert is_credential_error(error) is False


@pytest.mark.parametrize(
    "error",
    [
        "Error code: 401 - {'error': 'bad'}",
        "HTTP 403 Forbidden",
        "403 Forbidden",
        "(401) unauthorized",
        "Invalid API token",
        "invalid_token",
        # Review C4: real provider strings where `_` or a letter abuts the
        # credential word. All were substring hits before 2026-09-09 and must
        # stay hits — background_llm_alerts writes its owner notice on this.
        "AuthenticationError",
        "openai.AuthenticationError",
        "litellm.AuthenticationError: request failed",
        "AuthenticationException: token rejected",
        "authentication_failed",
        "authentication_error",
        "api_key_invalid",
        "APIKeyError",
        "missing x_api_key header",
        "no_api_key configured for slot",
        "AuthenticationRequired",
        "the api_keys table has no row",
    ],
)
def test_status_codes_and_token_phrases_are_credential(error):
    assert is_credential_error(error) is True


class AuthenticationError(Exception):
    """A provider SDK's auth exception with an uninformative body."""


class PermissionDeniedError(Exception):
    pass


def test_exception_type_name_is_a_credential_signal():
    assert is_credential_error(AuthenticationError("request failed")) is True
    assert is_credential_error(PermissionDeniedError("nope")) is True
    assert is_credential_error(RuntimeError("request failed")) is False


@pytest.mark.parametrize("error", [
    "Error code: 503 - {'detail': 'API key channel binding is temporarily unavailable'}",
    "API key channel binding is temporarily unavailable",
    "HTTP 502: authentication service unavailable",
    "Authentication service timed out",
])
def test_provider_outage_is_not_a_credential_refusal(error):
    assert is_credential_error(error) is False
    assert is_auth_like_error(error) is False


def test_explicit_auth_status_and_exception_override_outage_wording():
    assert is_credential_error(AuthenticationError("authentication temporarily unavailable"))
    assert is_credential_error("HTTP 401: invalid API key; retry after a timeout")


def test_accepts_exception_instances():
    assert is_credential_error(RuntimeError("Incorrect API key provided: sk-...")) is True
    assert is_credential_error(RuntimeError("connection refused")) is False


def test_none_and_empty_are_not_credential():
    assert is_credential_error("") is False
    assert is_credential_error(None) is False


def test_redact_masks_openai_style_key():
    out = redact_secrets("Incorrect API key provided: sk-proj-abc123XYZfQA9")
    assert "sk-proj-abc123XYZfQA9" not in out
    assert "sk-***" in out


def test_redact_masks_bearer_and_keyvalue():
    out = redact_secrets("call failed api_key=supersecretvalue Bearer abcdef123456")
    assert "supersecretvalue" not in out
    assert "abcdef123456" not in out


def test_redact_truncates_long_bodies():
    out = redact_secrets("x" * 5000, max_len=500)
    assert len(out) <= 500 + len("... [truncated]")
    assert out.endswith("... [truncated]")


def test_forbidden_is_auth_like_but_not_a_credential_error():
    """#389 I3: "forbidden" classifies a failed turn as AUTH (loose predicate)
    but must not drive control flow — the Claude CLI resume path skips its
    cold retry on `is_credential_error`, and a sandbox policy refusal is not
    a dead credential."""
    assert is_auth_like_error("write to /etc is forbidden by policy") is True
    assert is_credential_error("write to /etc is forbidden by policy") is False
    # A real 403 still classifies strictly, via the status code.
    assert is_credential_error("HTTP 403 Forbidden") is True


@pytest.mark.parametrize("error", ["HTTP403 from upstream", "x403y", "id_401_abc", "req401"])
def test_status_codes_glued_to_identifiers_are_not_credential(error):
    assert is_credential_error(error) is False
    assert is_auth_like_error(error) is False


class AuthenticationError(Exception):
    """Named like the provider SDKs' auth exception (matched by class name)."""


def test_an_auth_timeout_is_an_outage_not_a_rejected_key():
    """An auth service that timed out has not rejected the key — a retry can
    help, so the strict predicate must say False. A real rejection is still
    caught first, by its status code or by the SDK's auth exception class,
    whatever else its text says."""
    assert is_credential_error("Authentication request timed out") is False
    assert is_credential_error("401 Unauthorized: authentication request timed out") is True
    assert is_credential_error(AuthenticationError("upstream timed out")) is True


# Status codes as the provider SDKs and gateways actually render them: the
# openai / anthropic SDK ("Error code: 429 - {...}", or "Error code: 429" with
# an empty body), httpx raise_for_status ("Server error '503 Service
# Unavailable' for url ..." plus its ".../HTTP/Status/503" link), aiohttp's
# ClientResponseError ("429, message='Too Many Requests', url=..."), the
# Claude CLI's inline "API Error: 503 {...}", a JSON body's "code": 429, and
# the free-text shapes already pinned elsewhere in this suite.
@pytest.mark.parametrize(
    "text, code",
    [
        ("Error code: 429", 429),
        ("Error code: 503 - {'error': {'message': 'upstream error'}}", 503),
        ("Server error '502 Bad Gateway' for url 'https://api.example.com/v1'", 502),
        ("For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/504", 504),
        ("429, message='Too Many Requests', url='https://api.example.com/v1/chat'", 429),
        ('API Error: 503 {"error":{"message":"upstream connect error"}}', 503),
        ('{"error": {"code": 429, "message": "slow down"}}', 429),
        ('{"error": {"code": "503"}}', 503),
        ("status_code=504", 504),
        ("HTTP 502", 502),
        ("(503)", 503),
        ("Anthropic returned 502 after 3 retries", 502),
        ("upstream 429", 429),
        ("the provider answered HTTP 503.", 503),
        ("HTTP/1.1 504 Gateway Time-out", 504),
        # The short codes the platform's channel / decision-model clients
        # build from a response status (f"http_{status}").
        ("http_502: <html></html>", 502),
        ("DecisionModelError: http_429", 429),
        ("status_503", 503),
        ("gave up after three 503s", 503),
        # A status followed by the word "token" is still a status.
        ("401 token invalid", 401),
        # CJK neighbours are boundaries (re.ASCII): "status code 429",
        # "returned 503", "429 please retry later".
        ("\u72b6\u6001\u7801429", 429),
        ("\u8fd4\u56de503", 503),
        ("429\u8bf7\u7a0d\u540e\u518d\u8bd5", 429),
    ],
)
def test_a_rendered_status_code_is_mentioned(text, code):
    assert mentions_http_status(text, code) is True


# The same digits inside a longer number or identifier are not a status: a
# port, a byte size, a token count, a unix timestamp, a dated model id, a
# request / tool-call id, a decimal, a thousands-grouped count. Each of these
# matched as a bare substring before 2026-12-03.
@pytest.mark.parametrize(
    "text",
    [
        "Client error '409 Conflict' for url 'http://127.0.0.1:50443/v1/chat/completions'",
        "payload of 15030 bytes rejected",
        "tool output truncated after 1504 tokens",
        "run started at 1764504123",
        "model 'claude-3-5-sonnet-20240429' does not support tools",
        "unknown tool call id call_5029ab",
        "request req-a4290f failed validation",
        "temperature 1.429 is out of range",
        "latency 503.4ms over budget",
        "prompt is 12,503 characters long",
        "HTTP429 from upstream",
        "agent_d8795abf5021",
        "CVE-2021-33503",
        "503sec",
        "",
    ],
)
def test_digits_inside_a_longer_number_or_identifier_are_not_a_status(text):
    assert mentions_http_status(text, 429, 502, 503, 504) is False


def test_only_the_requested_codes_are_mentioned():
    assert mentions_http_status("Error code: 500", 429, 502, 503, 504) is False
    assert mentions_http_status("Error code: 401 - unauthorized", 401) is True
    assert mentions_http_status(None, 429) is False


def test_status_groups_need_a_whole_status_code():
    """An ``HttpStatus`` part of an AND-group matches the code as a status,
    never as digits inside a port; string parts stay substrings."""
    group = (HttpStatus(401), "invalid")
    assert marker_hit(group, "error code: 401 - invalid api key") is True
    assert marker_hit(group, "http_401: invalid session") is True
    assert marker_hit(group, "url 'http://127.0.0.1:50401/v1' invalid parameter") is False
    assert marker_hit(group, "error code: 401 - unauthorized") is False
    assert marker_hit(("model", "does not exist"), "the model x does not exist") is True
    assert marker_hit("plain", "a plain marker") is True


# ── 2026-12-03 follow-up: comma-grouped counts and hyphen-joined ids ──────
#
# Both status matchers (the strict 401/403 pattern behind
# ``is_credential_error`` / ``is_auth_like_error`` and ``mentions_http_status``)
# must still read every rendering a real producer emits. Sources: the openai /
# anthropic SDK ``APIStatusError`` ("Error code: 401 - {...}"), litellm's
# wrappers, httpx ``raise_for_status``, aiohttp ``ClientResponseError``, the
# Claude CLI's inline "API Error:", google-genai ("401 UNAUTHENTICATED."),
# JSON bodies, and the platform's own "HTTP {status} from the provider".
_REAL_STATUS_RENDERINGS = [
    "Error code: {c} - {{'error': {{'message': 'rejected', 'code': 'x'}}}}",
    "Error code: {c}",
    "litellm.APIError: APIError: OpenAIException - Error code: {c} - {{}}",
    "litellm.APIError: status_code: {c}, message: rejected",
    "status_code={c}",
    "Client error '{c} Reason' for url 'https://api.example.com:8443/v1/chat'",
    "{c}, message='Reason', url='https://api.example.com/v1/chat/completions'",
    'API Error: {c} {{"type":"error","error":{{"type":"x"}}}}',
    "{c} UNAUTHENTICATED. {{'error': {{'code': {c}, 'status': 'UNAUTHENTICATED'}}}}",
    '{{"error": {{"code":{c},"message":"rejected"}}}}',
    '{{"status": {c}, "error": "rejected"}}',
    "HTTP {c} from the provider",
    "HTTP {c}",
    "(HTTP {c})",
    "({c})",
    "[{c}]",
    "{c}: rejected",
    "{c}/rejected",
    "upstream answered {c} - retrying",
    "statuses 429, {c}",
]


@pytest.mark.parametrize("template", _REAL_STATUS_RENDERINGS)
@pytest.mark.parametrize("code", [401, 403])
def test_real_auth_status_renderings_stay_credential_errors(template, code):
    text = template.format(c=code)
    assert is_credential_error(text) is True
    assert is_auth_like_error(text) is True
    assert mentions_http_status(text, code) is True


@pytest.mark.parametrize("template", _REAL_STATUS_RENDERINGS)
@pytest.mark.parametrize("code", [429, 502, 503, 504])
def test_real_transient_status_renderings_stay_mentioned(template, code):
    assert mentions_http_status(template.format(c=code), code) is True


# Counts, ids, phone numbers and cache keys carry the same digits joined to a
# neighbour by a comma or a hyphen. Neither matcher may read them as a status:
# the strict one decides owner credential notices and the breaker's AUTH step
# (three in a row pause the agent), the shared one decides TRANSIENT.
_NOT_A_STATUS = [
    "prompt is 12,{c} characters long",
    "1,{c}",
    "wrote 2,{c},000 bytes",
    "request req-{c}-9f failed validation",
    "trace-{c}",
    "order-{c}-refund not found",
    "callback +1-{c}-555-0100 is not reachable",
    "cache key agent-{c}",
    "HTTP-{c}",
    "status-{c}",
    "{c}-x",
]


@pytest.mark.parametrize("template", _NOT_A_STATUS)
@pytest.mark.parametrize("code", [401, 403])
def test_a_comma_grouped_count_or_hyphenated_id_is_not_an_auth_status(template, code):
    text = template.format(c=code)
    assert is_credential_error(text) is False
    assert is_auth_like_error(text) is False
    assert mentions_http_status(text, code) is False


@pytest.mark.parametrize("template", _NOT_A_STATUS)
@pytest.mark.parametrize("code", [429, 502, 503, 504])
def test_a_comma_grouped_count_or_hyphenated_id_is_not_a_transient_status(template, code):
    assert mentions_http_status(template.format(c=code), code) is False


@pytest.mark.parametrize("text, code", [
    # A spaced or dangling hyphen is punctuation, not a join.
    ("429 - Too Many Requests", 429),
    ("upstream answered 503-", 503),
    ("-- 502 --", 502),
    # The hyphen only joins ASCII words: a CJK word on its far side stays a
    # boundary for the shared matcher ("error-429", "429-please retry").
    ("\u9519\u8bef-429", 429),
    ("429-\u8bf7\u7a0d\u540e", 429),
])
def test_a_status_next_to_a_spaced_or_dangling_hyphen_still_counts(text, code):
    assert mentions_http_status(text, code) is True


# A CJK word across the hyphen is not an ASCII id: both matchers keep the
# status, so the breaker (strict, via ``is_auth_like_error``) and the job
# module (shared) both file it as an auth failure. ("request failed-401",
# "401-unauthorized", "error code-403".)
@pytest.mark.parametrize("text", [
    "\u8bf7\u6c42\u5931\u8d25-401",
    "401-\u672a\u6388\u6743",
    "\u9519\u8bef\u7801-403",
])
def test_a_cjk_word_across_a_hyphen_keeps_the_auth_status_everywhere(text):
    code = 403 if "403" in text else 401
    assert is_credential_error(text) is True
    assert mentions_http_status(text, code) is True
    assert classify_agent_error("RuntimeError", text) == ErrorCategory.AUTH
    if code == 401:
        assert _is_auth_failure({"success": False, "error_type": "RuntimeError", "error": text})


def test_the_pattern_cache_is_bounded():
    maxsize = _http_status_pattern.cache_info().maxsize
    assert maxsize is not None and maxsize <= 16
