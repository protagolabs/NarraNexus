"""
@file_name: test_helper_failure_logs_no_model_text.py
@date: 2026-12-06
@description: Helper structured-output failures are logged, audited and
raised WITHOUT the model's reply text (which carries user content), while
the repair round still feeds the full validation error back to the model.

Every test plants a marker in the model reply and asserts it reaches no log
line and no raised message, and that the type / pydantic location / error
code that replace it are there. Real helpers, fake transports.
"""
from __future__ import annotations

import collections
import collections.abc
import dataclasses
import json
import typing
from unittest.mock import AsyncMock, MagicMock

import pytest
from loguru import logger
from pydantic import BaseModel, TypeAdapter, ValidationError

from narranexus.platform.agent_framework.adapters import openai_agents as mod
from narranexus.platform.agent_framework.adapters.openai_agents import (
    OpenAIAgentsSDK,
    sdk_safe_error,
)
from narranexus.platform.agent_framework.llm.helper_reply import log_safe_error
from narranexus.platform.settings import settings

SECRET = "USER_SECRET_7f3a"


class _Count(BaseModel):
    n: int


@pytest.fixture
def log_lines():
    lines: list[str] = []
    sink_id = logger.add(lambda m: lines.append(str(m)), level="DEBUG", diagnose=False)
    yield lines
    logger.remove(sink_id)


def _no_secret(lines: list[str]) -> bool:
    return all(SECRET not in ln for ln in lines)


# ── log_safe_error ─────────────────────────────────────────────────────────

def test_validation_error_keeps_locations_and_codes_only():
    with pytest.raises(ValidationError) as ei:
        TypeAdapter(_Count).validate_json(json.dumps({"n": SECRET}))
    assert SECRET in str(ei.value)  # guard: pydantic's own text carries the input
    text = log_safe_error(ei.value)
    assert SECRET not in text
    assert text == "ValidationError: validation failed at n: intParsing"


def test_invalid_json_validation_error_has_a_root_location():
    with pytest.raises(ValidationError) as ei:
        TypeAdapter(_Count).validate_json('{"n": 1} ' + SECRET)
    text = log_safe_error(ei.value)
    assert SECRET not in text
    assert text == "ValidationError: validation failed at <root>: jsonInvalid"


def test_many_validation_errors_are_capped():
    class _Many(BaseModel):
        a: int
        b: int
        c: int
        d: int
        e: int
        f: int
        g: int

    with pytest.raises(ValidationError) as ei:
        TypeAdapter(_Many).validate_python({k: SECRET for k in "abcdefg"})
    text = log_safe_error(ei.value)
    assert SECRET not in text
    assert text.startswith("ValidationError: validation failed at a: intParsing;")
    assert text.endswith("e: intParsing (and more)")
    assert "7" not in text  # no bare error count


def test_sdk_model_behavior_error_drops_the_embedded_reply():
    from agents import AgentOutputSchema
    from agents.exceptions import ModelBehaviorError

    reply = json.dumps({"n": SECRET})
    with pytest.raises(ModelBehaviorError) as ei:
        AgentOutputSchema(_Count).validate_json(reply)
    assert SECRET in str(ei.value)  # guard: the SDK embeds the whole reply
    text = sdk_safe_error(ei.value)
    assert SECRET not in text
    assert text == "ModelBehaviorError: validation failed at n: intType"  # strict mode


_KEPT_SDK_MESSAGES = [
    "ChatCompletion response has no choices (possible provider error payload): "
    "{'message': 'This response_format type is unavailable'}",
    "Responses stream ended with terminal event `response.failed`. status=failed; error=overloaded.",
    "Model did not produce a final response!",
    "Model returned no final output for the structured output type.",
]


@pytest.mark.parametrize("message", _KEPT_SDK_MESSAGES)
def test_allow_listed_sdk_messages_are_kept_verbatim(message):
    from agents.exceptions import ModelBehaviorError

    assert sdk_safe_error(ModelBehaviorError(message)) == f"ModelBehaviorError: {message}"


@pytest.mark.parametrize(
    "message",
    [
        # Known SDK messages that append model output ...
        pytest.param(f"Expected a dict, got <class 'list'> for JSON: [\"{SECRET}\"]", id="expected-a-dict"),
        pytest.param(f'Could not find key response in JSON: {{"x": "{SECRET}"}}', id="could-not-find-key"),
        pytest.param(f'Invalid JSON input for tool lookup: {{"q": "{SECRET}"', id="invalid-tool-json"),
        pytest.param(f"Failed to serialize structured tool input for t: {SECRET}", id="tool-input-serialize"),
        # ... and anything not on the allow-list (a new or renamed message).
        pytest.param(f"Invalid JSON input for codex tool: {SECRET}", id="unknown-variant"),
        pytest.param(f"Something new the SDK says about {SECRET}", id="unknown-message"),
        # An SDK message shaped like our own redacted renderings is not ours:
        # only the mark _try_agents_sdk sets makes a rendering pass.
        pytest.param(f"validation failed at n: {SECRET}", id="looks-like-our-rendering"),
        pytest.param(f"(message omitted) {SECRET}", id="looks-like-our-omission"),
    ],
)
def test_other_sdk_messages_are_omitted(message):
    from agents.exceptions import ModelBehaviorError

    assert sdk_safe_error(ModelBehaviorError(message)) == "ModelBehaviorError: (message omitted)"


class _OpenDict(BaseModel):
    m: dict[str, int]


class _Closed(BaseModel):
    model_config = {"extra": "forbid"}
    a: int = 0


@pytest.mark.parametrize(
    ("output_type", "payload", "expected"),
    [
        pytest.param(_OpenDict, {"m": {f"{SECRET} key!": "x"}}, "m.<key>: intParsing", id="open-dict-key"),
        pytest.param(_OpenDict, {"m": {"ok_key": "x"}}, "m.ok_key: intParsing", id="identifier-key-kept"),
        pytest.param(_OpenDict, {"m": {"k" * 41: "x"}}, "m.<key>: intParsing", id="long-key"),
        pytest.param(_Closed, {"my secret": 1}, "<key>: extraForbidden", id="extra-forbidden-key"),
        pytest.param(_Closed, {"user_ssn_123": 1}, "<key>: extraForbidden", id="extra-forbidden-identifier-key"),
        pytest.param(list[int], ["x"], "<root>.0: intParsing", id="leading-index"),
    ],
)
def test_locations_mask_model_chosen_keys(output_type, payload, expected):
    with pytest.raises(ValidationError) as ei:
        TypeAdapter(output_type).validate_python(payload)
    assert log_safe_error(ei.value) == f"ValidationError: validation failed at {expected}"


def test_other_errors_keep_their_message():
    assert log_safe_error(RuntimeError("Error code: 429 - rate limited")) == (
        "RuntimeError: Error code: 429 - rate limited"
    )


# ── OpenAI-compatible helper: SDK first pass + ladder ──────────────────────

def _completion(content: str):
    from openai.types.chat import ChatCompletion, ChatCompletionMessage
    from openai.types.chat.chat_completion import Choice
    from openai.types.completion_usage import CompletionUsage

    return ChatCompletion(
        id="c1", created=0, model="m", object="chat.completion",
        choices=[Choice(
            index=0, finish_reason="stop",
            message=ChatCompletionMessage(role="assistant", content=content),
        )],
        usage=CompletionUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )


@pytest.fixture
def _fresh_caches(monkeypatch):
    """Fresh capability caches. Trace export is off for the whole suite
    (OPENAI_AGENTS_DISABLE_TRACING in tests/conftest.py)."""
    monkeypatch.setattr(mod, "_response_format_capability", {})
    monkeypatch.setattr(mod, "_structured_output_blocklist", set())


async def _run_openai(monkeypatch, *replies: str):
    client = MagicMock()
    client.chat.completions.create = AsyncMock(
        side_effect=[_completion(r) for r in replies]
    )
    monkeypatch.setattr(mod, "build_helper_openai_client", lambda cfg: client)
    return await OpenAIAgentsSDK().llm_function(
        instructions="inst", user_input="in", output_type=_Count, model="m",
    )


@pytest.mark.usefixtures("_fresh_caches")
async def test_openai_schema_failure_logs_and_raises_without_reply_text(monkeypatch, log_lines):
    reply = json.dumps({"n": SECRET})
    with pytest.raises(ValueError) as ei:
        await _run_openai(monkeypatch, reply, reply)
    assert SECRET not in str(ei.value)
    assert "n: intParsing" in str(ei.value)
    # The pydantic error (whose text carries the reply) is not on the chain.
    assert ei.value.__cause__ is None and ei.value.__context__ is None
    assert _no_secret(log_lines)
    # The [TIMED] wrappers log the exceptions WITH their tracebacks.
    timed = [ln for ln in log_lines if "[TIMED] llm.helper.api_agents_sdk failed" in ln]
    assert timed and "Traceback" in timed[0]
    sdk_line = next(ln for ln in log_lines if "Agents SDK attempt failed" in ln)
    assert "ModelBehaviorError: validation failed at n: intType" in sdk_line
    assert "ValueError: ModelBehaviorError" not in sdk_line  # no doubled type
    assert any("schema validation failed via" in ln and "n: intParsing" in ln for ln in log_lines)


@pytest.mark.usefixtures("_fresh_caches")
async def test_openai_no_json_logs_and_raises_without_reply_text(monkeypatch, log_lines):
    reply = "Sorry, " + SECRET + " is all I have"
    with pytest.raises(ValueError, match="Could not extract JSON") as ei:
        await _run_openai(monkeypatch, reply, reply)
    assert SECRET not in str(ei.value)
    # The parser's reason (no model text) survives the redaction; the length
    # is only in the log, rendered so no status matcher reads it.
    assert "no JSON object found in the response" in str(ei.value)
    assert str(len(reply)) not in str(ei.value)
    assert any(
        "could not extract JSON" in ln and "no JSON object found in the response" in ln
        and f"reply_len_{len(reply)}" in ln
        for ln in log_lines
    )
    assert _no_secret(log_lines)


# ── Claude helpers: repair round keeps the full reason for the model ───────

class _Val(BaseModel):
    value: int


def _anthropic(monkeypatch, replies: list[str]):
    from narranexus.platform.agent_framework.api_config import (
        AnthropicHelperConfig, ClaudeConfig, OpenAIConfig, set_user_config,
    )
    from narranexus_plugins.llm_clients.anthropic_helper import AnthropicHelperSDK

    class _Blk:
        type = "text"

        def __init__(self, text):
            self.text = text

    class _Msg:
        def __init__(self, text):
            self.content = [_Blk(text)]
            self.usage = MagicMock(input_tokens=0, output_tokens=0)

    class _Stream:
        def __init__(self, msg):
            self._msg = msg

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get_final_message(self):
            return self._msg

    calls: list[dict] = []
    pending = list(replies)

    class _Messages:
        def stream(self, **kwargs):
            calls.append(kwargs)
            return _Stream(_Msg(pending.pop(0)))

    client = MagicMock()
    client.messages = _Messages()
    set_user_config(
        ClaudeConfig(), OpenAIConfig(),
        anthropic_helper=AnthropicHelperConfig(api_key="k", model="claude-haiku-4-5"),
    )
    monkeypatch.setattr(AnthropicHelperSDK, "_build_client", staticmethod(lambda: client))
    return AnthropicHelperSDK(), calls


async def test_anthropic_repair_keeps_full_reason_logs_do_not(monkeypatch, log_lines):
    sdk, calls = _anthropic(monkeypatch, [json.dumps({"value": SECRET}), '{"value": 1}'])
    result = await sdk.llm_function(instructions="i", user_input="go", output_type=_Val)
    assert result.final_output.value == 1
    repair_note = calls[1]["messages"][-1]["content"]
    assert SECRET in repair_note  # the model still sees pydantic's full text
    assert _no_secret(log_lines)
    assert any("attempt 1/" in ln and "value: intParsing" in ln for ln in log_lines)


async def test_anthropic_exhausted_raises_without_reply_text(monkeypatch, log_lines):
    monkeypatch.setattr(settings, "helper_json_repair_attempts", 2)
    sdk, _ = _anthropic(monkeypatch, [json.dumps({"value": SECRET})] * 2)
    with pytest.raises(ValueError) as ei:
        await sdk.llm_function(instructions="i", user_input="go", output_type=_Val)
    assert SECRET not in str(ei.value)
    assert "value: intParsing" in str(ei.value)
    assert _no_secret(log_lines)


async def test_cli_repair_keeps_full_reason_logs_and_error_do_not(monkeypatch, log_lines):
    from narranexus.platform.agent_framework.api_config import (
        ClaudeConfig, CliHelperConfig, OpenAIConfig, set_user_config,
    )
    from narranexus_plugins.llm_clients.cli_helper import CliHelperSDK, HelperUsage

    set_user_config(
        ClaudeConfig(), OpenAIConfig(),
        cli_helper=CliHelperConfig(framework="claude_code", model="haiku"),
    )
    monkeypatch.setattr(settings, "helper_json_repair_attempts", 2)
    prompts: list[str] = []

    async def fake_run_oneshot(system_prompt, user_input, model_name):
        prompts.append(user_input)
        return (json.dumps({"value": SECRET}), HelperUsage())

    sdk = CliHelperSDK()
    monkeypatch.setattr(sdk, "_run_oneshot", fake_run_oneshot)
    with pytest.raises(ValueError) as ei:
        await sdk.llm_function(instructions="i", user_input="go", output_type=_Val)
    # The repair prompt is byte-identical to before: the bad reply inline and
    # pydantic's full text (with the reply's value) in the repair note.
    from narranexus.platform.agent_framework.adapters.openai_agents import json_repair_note

    bad = json.dumps({"value": SECRET})
    with pytest.raises(ValidationError) as full:
        TypeAdapter(_Val).validate_json(bad)
    assert prompts[1] == (
        "go\n\nYour previous response was:\n" + bad
        + json_repair_note(f"schema validation failed: {full.value}")
    )
    assert SECRET not in str(ei.value)
    assert "value: intParsing" in str(ei.value)
    assert _no_secret(log_lines)


# ── skills requirements extraction ─────────────────────────────────────────

async def test_skills_requirements_non_json_reply_is_not_logged(tmp_path, monkeypatch, log_lines):
    from narranexus_plugins.skill_module import routes
    from narranexus_plugins.skill_module.skill_module import SkillModule

    class _Cfg:
        api_key = "k"

    monkeypatch.setattr("narranexus.platform.agent_framework.api_config.openai_config", _Cfg())
    monkeypatch.setattr(settings, "base_working_path", str(tmp_path))
    sm = SkillModule(agent_id="agent_a", user_id="u1")
    own = sm.skills_dir / "s"
    own.mkdir(parents=True)
    (own / "SKILL.md").write_text("mine", encoding="utf-8")
    msg = MagicMock()
    msg.content = "I could not find anything, " + SECRET
    resp = MagicMock()
    resp.choices = [MagicMock(message=msg)]
    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=resp)
    monkeypatch.setattr(mod, "build_helper_openai_client", lambda cfg: client)
    await routes._extract_requirements_via_llm(sm, "s", str(own))
    assert any("found no answer (no JSON object found in the response): reply_len_" in ln for ln in log_lines)
    assert _no_secret(log_lines)


# ── raised messages never read as an HTTP status / auth failure ────────────

_STATUSES = (401, 403, 429, 502, 503, 504)


def _classified_as_status(text: str) -> list[str]:
    from narranexus.platform.agent_framework.llm.failure import (
        is_credential_error,
        mentions_http_status,
    )
    from narranexus.platform.agent_framework.loop.circuit_breaker import classify_agent_error
    from narranexus.platform.schema import ErrorCategory

    hits = []
    if is_credential_error(text):
        hits.append("credential")
    if mentions_http_status(text, *_STATUSES):
        hits.append("status")
    if classify_agent_error("ValueError", text) in (ErrorCategory.AUTH, ErrorCategory.TRANSIENT):
        hits.append("circuit-breaker")
    return hits


class _Ints(BaseModel):
    xs: list[int]


@pytest.mark.usefixtures("_fresh_caches")
@pytest.mark.parametrize("n", _STATUSES)
async def test_ladder_errors_with_status_sized_numbers_are_not_statuses(monkeypatch, n):
    class _Everything(set):
        def __contains__(self, item):
            return True

    monkeypatch.setattr(mod, "_structured_output_blocklist", _Everything())
    # A non-JSON reply of n characters.
    with pytest.raises(ValueError) as no_json:
        client_reply = "x" * n
        client = MagicMock()
        client.chat.completions.create = AsyncMock(side_effect=[_completion(client_reply)])
        monkeypatch.setattr(mod, "build_helper_openai_client", lambda cfg: client)
        await OpenAIAgentsSDK().llm_function(instructions="i", user_input="in", output_type=_Count, model="m")
    assert _classified_as_status(str(no_json.value)) == []
    # A reply with n validation errors (n wrong list items).
    with pytest.raises(ValueError) as invalid:
        client = MagicMock()
        client.chat.completions.create = AsyncMock(
            side_effect=[_completion(json.dumps({"xs": ["a"] * n}))]
        )
        monkeypatch.setattr(mod, "build_helper_openai_client", lambda cfg: client)
        await OpenAIAgentsSDK().llm_function(instructions="i", user_input="in", output_type=_Ints, model="m")
    assert _classified_as_status(str(invalid.value)) == []


@pytest.mark.parametrize("n", _STATUSES)
async def test_claude_helper_errors_with_status_sized_numbers_are_not_statuses(monkeypatch, n):
    from narranexus.platform.agent_framework.api_config import (
        ClaudeConfig, CliHelperConfig, OpenAIConfig, set_user_config,
    )
    from narranexus_plugins.llm_clients.cli_helper import CliHelperSDK, HelperUsage

    monkeypatch.setattr(settings, "helper_json_repair_attempts", 1)
    for reply, output_type in (("x" * n, _Count), (json.dumps({"xs": ["a"] * n}), _Ints)):
        sdk, _ = _anthropic(monkeypatch, [reply])
        with pytest.raises(ValueError) as anthropic_err:
            await sdk.llm_function(instructions="i", user_input="go", output_type=output_type)
        assert _classified_as_status(str(anthropic_err.value)) == []

        set_user_config(
            ClaudeConfig(), OpenAIConfig(),
            cli_helper=CliHelperConfig(framework="claude_code", model="haiku"),
        )

        async def fake_run_oneshot(system_prompt, user_input, model_name, _r=reply):
            return (_r, HelperUsage())

        cli = CliHelperSDK()
        monkeypatch.setattr(cli, "_run_oneshot", fake_run_oneshot)
        with pytest.raises(ValueError) as cli_err:
            await cli.llm_function(instructions="i", user_input="go", output_type=output_type)
        assert _classified_as_status(str(cli_err.value)) == []


def test_the_status_check_itself_catches_a_bare_number():
    """Control for the two tests above."""
    assert _classified_as_status("Could not extract JSON (chars=401)") != []
    assert _classified_as_status("ValidationError: 503 validation error(s)") != []


# ── no-JSON paths of the Claude helpers ────────────────────────────────────

async def test_anthropic_no_json_logs_and_raises_without_reply_text(monkeypatch, log_lines):
    monkeypatch.setattr(settings, "helper_json_repair_attempts", 1)
    sdk, _ = _anthropic(monkeypatch, ["Sorry, " + SECRET])
    with pytest.raises(ValueError) as ei:
        await sdk.llm_function(instructions="i", user_input="go", output_type=_Val)
    assert "no JSON object found in the response" in str(ei.value)
    assert SECRET not in str(ei.value)
    assert _no_secret(log_lines)


async def test_cli_no_json_logs_and_raises_without_reply_text(monkeypatch, log_lines):
    from narranexus.platform.agent_framework.api_config import (
        ClaudeConfig, CliHelperConfig, OpenAIConfig, set_user_config,
    )
    from narranexus_plugins.llm_clients.cli_helper import CliHelperSDK, HelperUsage

    set_user_config(
        ClaudeConfig(), OpenAIConfig(),
        cli_helper=CliHelperConfig(framework="claude_code", model="haiku"),
    )
    monkeypatch.setattr(settings, "helper_json_repair_attempts", 2)
    prompts: list[str] = []

    async def fake_run_oneshot(system_prompt, user_input, model_name):
        prompts.append(user_input)
        return ("Sorry, " + SECRET, HelperUsage())

    sdk = CliHelperSDK()
    monkeypatch.setattr(sdk, "_run_oneshot", fake_run_oneshot)
    with pytest.raises(ValueError) as ei:
        await sdk.llm_function(instructions="i", user_input="go", output_type=_Val)
    assert "no JSON object found in the response" in str(ei.value)
    assert SECRET not in str(ei.value)
    assert _no_secret(log_lines)
    assert SECRET in prompts[1]  # the repair prompt still shows the model its reply


# ── SDK first-pass failures: blocklisting and call counts unchanged ────────

def _no_choices_completion(error: dict):
    from openai.types.chat import ChatCompletion

    return ChatCompletion.model_construct(
        id="c1", created=0, model="m", object="chat.completion", choices=[], error=error,
    )


@pytest.mark.usefixtures("_fresh_caches")
async def test_provider_payload_saying_response_format_unsupported_still_blocklists(monkeypatch, log_lines):
    """The SDK raises ModelBehaviorError("ChatCompletion response has no
    choices (possible provider error payload): ..."); its text is provider
    text and is kept, so llm_function blocklists the model as before: call 1
    = failed SDK pass + ladder (2 model calls), call 2 = ladder only (1)."""
    payload = {"message": "This response_format type is unavailable now", "code": 400}
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=[
        _no_choices_completion(payload), _completion('{"n": 1}'), _completion('{"n": 2}'),
    ])
    monkeypatch.setattr(mod, "build_helper_openai_client", lambda cfg: client)
    first = await OpenAIAgentsSDK().llm_function(instructions="i", user_input="in", output_type=_Count, model="m")
    assert first.final_output == _Count(n=1)
    assert client.chat.completions.create.await_count == 2
    assert len(mod._structured_output_blocklist) == 1
    second = await OpenAIAgentsSDK().llm_function(instructions="i", user_input="in", output_type=_Count, model="m")
    assert second.final_output == _Count(n=2)
    assert client.chat.completions.create.await_count == 3
    assert any("blocklisted" in ln and "response_format type is unavailable" in ln for ln in log_lines)


@pytest.mark.usefixtures("_fresh_caches")
async def test_blocklist_audit_row_carries_no_reply_text(monkeypatch):
    """The blocklisting audit row carries the provider's error text (SDK
    message kept verbatim) and nothing from the model's reply."""
    rows: list[tuple[str, dict]] = []

    async def fake_audit(kind, data):
        rows.append((kind, data))

    monkeypatch.setattr(mod, "_audit_framework_downgrade", fake_audit)
    payload = {"message": "response_format unsupported"}
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=[
        _no_choices_completion(payload), _completion(json.dumps({"n": SECRET})),
    ])
    monkeypatch.setattr(mod, "build_helper_openai_client", lambda cfg: client)
    with pytest.raises(ValueError):
        await OpenAIAgentsSDK().llm_function(instructions="i", user_input="in", output_type=_Count, model="m")
    assert all(SECRET not in json.dumps(d) for _, d in rows)
    kinds = [k for k, _ in rows]
    assert "agents_sdk_blocklisted" in kinds
    error = next(d for k, d in rows if k == "agents_sdk_blocklisted")["error"]
    assert error.startswith("ModelBehaviorError: ChatCompletion response has no choices")


@pytest.mark.usefixtures("_fresh_caches")
async def test_sdk_reply_error_is_redacted_but_the_call_count_is_unchanged(monkeypatch, log_lines):
    """A strict-invalid first pass: 2 model calls (SDK + ladder) as before,
    the SDK's model-text error is redacted, no blocklisting."""
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=[
        _completion(json.dumps({"n": SECRET})), _completion('{"n": 5}'),
    ])
    monkeypatch.setattr(mod, "build_helper_openai_client", lambda cfg: client)
    out = await OpenAIAgentsSDK().llm_function(instructions="i", user_input="in", output_type=_Count, model="m")
    assert out.final_output == _Count(n=5)
    assert client.chat.completions.create.await_count == 2
    assert len(mod._structured_output_blocklist) == 0
    assert _no_secret(log_lines)


# ── no pydantic error code reads as an auth / credential / status error ────

def _all_error_codes() -> tuple[str, ...]:
    import typing

    from pydantic_core import core_schema

    return typing.get_args(core_schema.ErrorType)


_CTX: dict = {k: "x" for k in (
    "error", "attribute", "class_name", "dataclass_name", "expected", "pattern", "expected_tags",
    "discriminator", "tag", "union_tag", "unit", "expected_plural", "field_type", "type_name",
    "reason", "path", "method_name", "encoding", "encoding_error", "class", "expected_schemes",
)}
_CTX.update({k: 1 for k in (
    "gt", "ge", "lt", "le", "multiple_of", "min_length", "max_length", "actual_length",
    "max_digits", "decimal_places", "whole_digits", "version", "expected_version", "tz_expected", "tz_actual",
)})


@pytest.mark.parametrize("code", _all_error_codes())
def test_no_error_code_reads_as_an_auth_or_status_error(code):
    from pydantic_core import ValidationError as CoreValidationError

    from narranexus.platform.agent_framework.llm.failure import is_auth_like_error

    err = CoreValidationError.from_exception_data(
        "M", [{"type": code, "loc": ("persona",), "input": SECRET, "ctx": _CTX}]
    )
    text = log_safe_error(err)
    assert SECRET not in text
    assert _classified_as_status(text) == []
    assert not is_auth_like_error(text)


def test_the_auth_check_itself_catches_raw_codes():
    """Control: written as pydantic spells them, two codes would trip the
    classifiers -- the rendering is what keeps them out."""
    from narranexus.platform.agent_framework.llm.failure import (
        is_auth_like_error,
        is_credential_error,
    )

    assert is_auth_like_error("validation failed at <key>: extra_forbidden")
    assert is_credential_error("validation failed at k: invalid_key")


# ── a reply that mentions "response_format" no longer blocklists ───────────

@pytest.mark.usefixtures("_fresh_caches")
async def test_reply_text_mentioning_response_format_does_not_blocklist(monkeypatch):
    """Before this change the SDK error embedded the reply, so a reply whose
    own text said "response_format" made _is_response_format_unsupported_error
    True and blocklisted the model's SDK structured output for good. With
    the redacted message it does not: 2 calls (SDK + ladder), no blocklist."""
    reply = json.dumps({"n": "the user asked about response_format"})
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=[_completion(reply), _completion('{"n": 7}')])
    monkeypatch.setattr(mod, "build_helper_openai_client", lambda cfg: client)
    out = await OpenAIAgentsSDK().llm_function(instructions="i", user_input="in", output_type=_Count, model="m")
    assert out.final_output == _Count(n=7)
    assert client.chat.completions.create.await_count == 2
    assert len(mod._structured_output_blocklist) == 0


# ── the original exception is not on the raised error's chain at all ───────

def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    todo = [exc]
    while todo:
        e = todo.pop()
        if e is None or any(e is s for s in seen):
            continue
        seen.append(e)
        todo += [e.__cause__, e.__context__]
    return seen


def _clean_chain(exc: BaseException) -> bool:
    return exc.__cause__ is None and exc.__context__ is None and all(SECRET not in str(e) for e in _chain(exc))


@pytest.mark.usefixtures("_fresh_caches")
async def test_sdk_pass_raises_with_no_original_on_the_chain():
    from agents.exceptions import ModelBehaviorError

    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=[_completion(json.dumps({"n": SECRET}))])
    with pytest.raises(ModelBehaviorError) as ei:
        await OpenAIAgentsSDK()._try_agents_sdk(client, "m", "i", "in", _Count, None)
    assert str(ei.value) == "validation failed at n: intType"
    assert _clean_chain(ei.value)


@pytest.mark.usefixtures("_fresh_caches")
@pytest.mark.parametrize("depth", [1, 2], ids=["cause", "cause-of-cause"])
async def test_sdk_error_equal_to_our_rendering_is_not_reraised_with_its_chain(monkeypatch, depth):
    """An SDK error whose message happens to equal our rendering of a
    validation error on its chain must not be re-raised untouched: the
    chain would carry the pydantic error, which renders the reply."""
    import agents
    from agents.exceptions import ModelBehaviorError

    from narranexus.platform.agent_framework.llm.helper_reply import validation_detail

    with pytest.raises(ValidationError) as ve:
        TypeAdapter(_Count).validate_python({"n": SECRET})
    rendering = validation_detail(ve.value)
    assert rendering is not None and SECRET in str(ve.value)

    async def fake_run(agent, user_input, **kwargs):  # run_config: the tracing-off config
        cause: BaseException = ve.value
        if depth == 2:
            try:
                raise RuntimeError("wrapper") from ve.value
            except RuntimeError as wrapper:
                cause = wrapper
        raise ModelBehaviorError(rendering) from cause

    monkeypatch.setattr(agents.Runner, "run", fake_run)
    with pytest.raises(ModelBehaviorError) as ei:
        await OpenAIAgentsSDK()._try_agents_sdk(MagicMock(), "m", "i", "in", _Count, None)
    assert str(ei.value) == rendering
    assert _clean_chain(ei.value)


@pytest.mark.usefixtures("_fresh_caches")
@pytest.mark.parametrize("kept", mod._SDK_MESSAGES_KEPT)
@pytest.mark.parametrize("link", ["cause", "cause-of-cause", "context"])
async def test_allow_listed_sdk_error_with_a_validation_error_on_its_chain_is_not_reraised(monkeypatch, kept, link):
    """An allow-listed SDK message is re-raised untouched only when no
    validation error is anywhere on its chain: re-raising keeps the chain,
    and the pydantic error there renders the reply. With one on the chain
    the raised error is the redacted one, with nothing chained."""
    import agents
    from agents.exceptions import ModelBehaviorError

    with pytest.raises(ValidationError) as ve:
        TypeAdapter(_Count).validate_python({"n": SECRET})
    assert SECRET in str(ve.value)
    raised: list[BaseException] = []

    async def fake_run(agent, user_input, **kwargs):  # run_config: the tracing-off config
        if link == "context":
            try:
                raise ve.value
            except ValidationError:
                error = ModelBehaviorError(kept)
                raised.append(error)
                raise error
        cause: BaseException = ve.value
        if link == "cause-of-cause":
            try:
                raise RuntimeError("wrapper") from ve.value
            except RuntimeError as wrapper:
                cause = wrapper
        error = ModelBehaviorError(kept)
        raised.append(error)
        raise error from cause

    monkeypatch.setattr(agents.Runner, "run", fake_run)
    with pytest.raises(ModelBehaviorError) as ei:
        await OpenAIAgentsSDK()._try_agents_sdk(MagicMock(), "m", "i", "in", _Count, None)
    assert ei.value is not raised[0]
    assert str(ei.value) == "validation failed at n: intParsing"
    assert _clean_chain(ei.value)


@pytest.mark.usefixtures("_fresh_caches")
@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(json.dumps({"n": SECRET}), id="schema-failure"),
        pytest.param("Sorry, " + SECRET, id="no-json"),
    ],
)
async def test_ladder_raises_with_no_original_on_the_chain(monkeypatch, reply):
    class _Everything(set):
        def __contains__(self, item):
            return True

    monkeypatch.setattr(mod, "_structured_output_blocklist", _Everything())
    with pytest.raises(ValueError) as ei:
        await _run_openai(monkeypatch, reply)
    assert _clean_chain(ei.value)


async def test_claude_helpers_raise_with_no_original_on_the_chain(monkeypatch):
    from narranexus.platform.agent_framework.api_config import (
        ClaudeConfig, CliHelperConfig, OpenAIConfig, set_user_config,
    )
    from narranexus_plugins.llm_clients.cli_helper import CliHelperSDK, HelperUsage

    monkeypatch.setattr(settings, "helper_json_repair_attempts", 1)
    for reply in (json.dumps({"value": SECRET}), "Sorry, " + SECRET):
        sdk, _ = _anthropic(monkeypatch, [reply])
        with pytest.raises(ValueError) as anthropic_err:
            await sdk.llm_function(instructions="i", user_input="go", output_type=_Val)
        assert _clean_chain(anthropic_err.value)

        set_user_config(
            ClaudeConfig(), OpenAIConfig(),
            cli_helper=CliHelperConfig(framework="claude_code", model="haiku"),
        )

        async def fake_run_oneshot(system_prompt, user_input, model_name, _r=reply):
            return (_r, HelperUsage())

        cli = CliHelperSDK()
        monkeypatch.setattr(cli, "_run_oneshot", fake_run_oneshot)
        with pytest.raises(ValueError) as cli_err:
            await cli.llm_function(instructions="i", user_input="go", output_type=_Val)
        assert _clean_chain(cli_err.value)


def test_known_residual_identifier_keys_of_open_dicts_are_kept():
    """Documented residual: an identifier-shaped key the model chose inside
    an open dict stays in the location -- so a key named "response_format"
    would still reach the blocklist predicate, as before this change. No
    production helper output model has an open dict."""
    from agents.exceptions import ModelBehaviorError

    with pytest.raises(ValidationError) as ei:
        TypeAdapter(_OpenDict).validate_python({"m": {"response_format": "x"}})
    detail = log_safe_error(ei.value)
    assert detail == "ValidationError: validation failed at m.response_format: intParsing"
    assert mod._is_response_format_unsupported_error(ModelBehaviorError(detail.split(": ", 1)[1]))


# ── guardrail: no helper output model may gain an open dict ────────────────

class _Inner(BaseModel):
    model_config = {"extra": "allow"}
    a: int = 0


@dataclasses.dataclass
class _PlainCounts:
    name: str
    counts: dict[str, int]


class _TypedShape(typing.TypedDict):
    title: str
    extra: collections.abc.MutableMapping[str, str]


class _Outer(BaseModel):
    tags: typing.Optional[dict[str, str]] = None
    items: list[_Inner] = []
    mutable: typing.Optional[collections.abc.MutableMapping[str, int]] = None
    default: typing.Optional[typing.DefaultDict[str, int]] = None
    ordered: typing.Optional[collections.OrderedDict[str, int]] = None
    plain: typing.Optional[_PlainCounts] = None
    typed: typing.Optional[_TypedShape] = None


@dataclasses.dataclass
class _ClosedPair:
    left: str
    right: list[int]


class _ClosedTyped(typing.TypedDict):
    title: str


class _Closed(BaseModel):
    pair: typing.Optional[_ClosedPair] = None
    typed: typing.Optional[_ClosedTyped] = None
    names: list[str] = []
    score: typing.Union[int, float] = 0


def _output_type_refs(tree) -> list[tuple[int, object]]:
    """The expressions a helper output type is passed as: ``output_type=``
    keyword values, the third positional argument of ``llm_function(...)``
    (``instructions, user_input, output_type``) and the second argument of
    ``parse_helper_reply(...)``.
    A call is looked through (``output_type=wrap(Model)``); a name that is a
    parameter of an enclosing function is a forwarded value and is skipped.
    Anything else is returned, to be resolved by the caller."""
    import ast

    refs: list[tuple[int, object]] = []

    def visit(node, params: frozenset) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            a = node.args
            names = [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs]
            names += [x.arg for x in (a.vararg, a.kwarg) if x is not None]
            params = params | frozenset(names)
        if isinstance(node, ast.Call):
            func = node.func
            func_name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            values = [kw.value for kw in node.keywords if kw.arg == "output_type"]
            if func_name == "llm_function" and len(node.args) >= 3:
                values.append(node.args[2])
            if func_name == "parse_helper_reply" and len(node.args) >= 2:
                values.append(node.args[1])
            for value in values:
                take(value, params)
        for child in ast.iter_child_nodes(node):
            visit(child, params)

    def take(value, params: frozenset) -> None:
        if isinstance(value, ast.Call):
            for arg in value.args:
                take(arg, params)
        elif isinstance(value, ast.Name) and value.id in params:
            return
        else:
            refs.append((value.lineno, value))

    visit(tree, frozenset())
    return refs


def _resolve_ref(namespace, node, where: str = "<source>"):
    """A ``Name`` or dotted ``Attribute`` looked up from ``namespace``;
    anything else (a literal, a subscript) resolves to the node itself, so
    the caller's type check fails on it. A name the namespace does not hold
    (a model defined inside a function body) fails with what to do about
    it, never skipped: the open-dict check must see every output type."""
    import ast

    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.insert(0, node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return node
    dotted = ".".join([node.id, *parts])
    obj = namespace
    for part in [node.id, *parts]:
        try:
            obj = getattr(obj, part)
        except AttributeError:
            raise AssertionError(
                f"{where}: cannot resolve the helper output type {dotted!r} as a module "
                "attribute; define it at module level so the open-dict guardrail can import it"
            ) from None
    return obj


def _helper_output_types() -> dict[str, object]:
    """Every value passed as a helper output type in src/ and plugins/,
    found from the source and resolved by importing the module that names
    it, keyed ``path:line``."""
    import ast
    import importlib
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    found: dict[str, object] = {}
    for base in (root / "src", root / "plugins"):
        for path in base.rglob("*.py"):
            if "tests" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            if "output_type" not in text and "parse_helper_reply" not in text:
                continue
            refs = _output_type_refs(ast.parse(text, filename=str(path)))
            if not refs:
                continue
            parts = path.relative_to(root).with_suffix("").parts
            loaded = importlib.import_module(".".join(parts[parts.index("src") + 1:]))
            for line, node in refs:
                where = f"{path.relative_to(root)}:{line}"
                found[where] = _resolve_ref(loaded, node, where)
    return found


def _helper_output_models() -> list[type]:
    return list({id(t): t for t in _helper_output_types().values()}.values())


def _open_dict_paths(annotation, path: str, seen: set) -> list[str]:
    """Where a model can hold keys the model chose: any Mapping (dict,
    defaultdict, OrderedDict, MutableMapping ...), or a pydantic model with
    extra="allow"; walking pydantic models, RootModels, dataclasses,
    TypedDicts and the arguments of generic and union types."""
    import collections.abc
    import dataclasses
    import typing

    from pydantic import RootModel

    if isinstance(annotation, type):
        if annotation in seen:
            return []
        if issubclass(annotation, BaseModel):
            seen.add(annotation)
            found = [f"{path} (extra=allow)"] if annotation.model_config.get("extra") == "allow" else []
            if issubclass(annotation, RootModel):
                return found + _open_dict_paths(annotation.model_fields["root"].annotation, path, seen)
            for name, field in annotation.model_fields.items():
                found += _open_dict_paths(field.annotation, f"{path}.{name}", seen)
            return found
        if dataclasses.is_dataclass(annotation) or typing.is_typeddict(annotation):
            seen.add(annotation)
            found = []
            for name, hint in typing.get_type_hints(annotation).items():
                found += _open_dict_paths(hint, f"{path}.{name}", seen)
            return found
    origin = typing.get_origin(annotation)
    container = origin if origin is not None else annotation
    if isinstance(container, type) and issubclass(container, collections.abc.Mapping):
        return [path]
    found = []
    for arg in typing.get_args(annotation):
        found += _open_dict_paths(arg, path, seen)
    return found


def test_every_helper_output_type_found_in_the_source_is_a_pydantic_model():
    """Fails loudly rather than skipping what the scan cannot resolve."""
    not_models = {
        where: repr(obj)
        for where, obj in _helper_output_types().items()
        if not (isinstance(obj, type) and issubclass(obj, BaseModel))
    }
    assert not_models == {}


def test_the_source_scan_finds_every_known_helper_output_model():
    names = {m.__name__ for m in _helper_output_models()}
    assert {"PersonaOutput", "BatchExtractionOutput", "InstanceDecisionOutput", "_Requirements"} <= names
    assert len(names) >= 16


def test_no_helper_output_model_has_an_open_dict():
    """_safe_loc keeps identifier-shaped keys, which is only safe while no
    helper output model has an open dict (a Mapping field or extra="allow"):
    there the keys are the model's own text. If this fails, read the
    residual note in _safe_loc and decide how those keys are rendered
    before adding the field."""
    offenders = {
        m.__name__: paths
        for m in _helper_output_models()
        if (paths := _open_dict_paths(m, m.__name__, set()))
    }
    assert offenders == {}


def test_the_source_scan_resolves_dotted_names_and_skips_forwarded_parameters():
    """Control for the scan: ``mod.Model`` resolves through the module,
    a call is looked through, ``llm_function``'s third positional argument
    is taken, a forwarded parameter is skipped, and a value that is not a
    model is returned for the type check to reject."""
    import ast
    from types import SimpleNamespace

    tree = ast.parse(
        "f(output_type=mod.Model)\n"
        "f(output_type=wrap(Plain))\n"
        "f(output_type=None)\n"
        "sdk.llm_function(instructions, user_input, Positional)\n"
        "def g(output_type):\n"
        "    parse_helper_reply(text, output_type)\n"
        "    f(output_type=output_type)\n"
        "    sdk.llm_function(instructions, user_input, output_type)\n"
    )
    namespace = SimpleNamespace(mod=SimpleNamespace(Model=_Inner), Plain=_Outer, Positional=_Closed)
    resolved = [_resolve_ref(namespace, node) for _, node in _output_type_refs(tree)]
    assert resolved[:2] == [_Inner, _Outer]
    assert isinstance(resolved[2], ast.Constant)
    assert resolved[3:] == [_Closed]
    with pytest.raises(AssertionError, match=r"x\.py:3: .*'mod\.Model'.*define it at module level"):
        _resolve_ref(SimpleNamespace(mod=SimpleNamespace()), ast.parse("mod.Model").body[0].value, "x.py:3")
    # A model defined inside a function body is not a module attribute.
    local_model = ast.parse(
        "async def extract(sdk):\n"
        "    class _Out(BaseModel):\n"
        "        name: str\n"
        "    return await sdk.llm_function(instructions='i', user_input='u', output_type=_Out)\n"
    )
    ((line, node),) = _output_type_refs(local_model)
    with pytest.raises(AssertionError, match=r"x\.py:4: .*'_Out'.*define it at module level"):
        _resolve_ref(SimpleNamespace(), node, f"x.py:{line}")


def test_the_open_dict_check_catches_every_mapping_and_extra_allow():
    """Control for the guardrail above."""
    assert _open_dict_paths(_Outer, "_Outer", set()) == [
        "_Outer.tags",
        "_Outer.items (extra=allow)",
        "_Outer.mutable",
        "_Outer.default",
        "_Outer.ordered",
        "_Outer.plain.counts",
        "_Outer.typed.extra",
    ]


def test_the_open_dict_check_passes_closed_shapes():
    assert _open_dict_paths(_Closed, "_Closed", set()) == []


# ── a validation error anywhere on the chain is described, never echoed ────

def _validation_error() -> ValidationError:
    try:
        TypeAdapter(_Count).validate_json(json.dumps({"n": SECRET}))
    except ValidationError as exc:
        return exc
    raise AssertionError("expected a ValidationError")


def test_validation_error_two_causes_deep_is_described():
    try:
        try:
            raise ValueError(f"wrapped: {SECRET}") from _validation_error()
        except ValueError as mid:
            raise RuntimeError(f"outer: {SECRET}") from mid
    except RuntimeError as outer:
        text = log_safe_error(outer)
    assert text == "RuntimeError: validation failed at n: intParsing"


def test_validation_error_on_the_implicit_context_is_described():
    try:
        try:
            raise _validation_error()
        except ValidationError:
            raise RuntimeError(f"while handling: {SECRET}")
    except RuntimeError as outer:
        text = log_safe_error(outer)
    assert text == "RuntimeError: validation failed at n: intParsing"


def test_an_outer_message_quoting_the_validation_error_is_dropped():
    """The outer message is dropped, not kept beside the description: an
    exception raised over a validation error typically quotes it, and the
    quote carries the reply."""
    validation = _validation_error()
    try:
        raise RuntimeError(f"parse failed: {validation}") from validation
    except RuntimeError as outer:
        quoted, text = str(outer), log_safe_error(outer)
    assert SECRET in quoted
    assert text == "RuntimeError: validation failed at n: intParsing"


def test_a_chain_without_validation_errors_keeps_the_message():
    try:
        try:
            raise KeyError("k")
        except KeyError:
            raise RuntimeError("Error code: 503 - upstream down")
    except RuntimeError as outer:
        assert log_safe_error(outer) == "RuntimeError: Error code: 503 - upstream down"


@pytest.mark.usefixtures("_fresh_caches")
async def test_own_redacted_errors_keep_their_message_when_described_again():
    """_try_agents_sdk re-raises its redacted text as a ModelBehaviorError,
    and llm_function describes that error again: the description must keep
    the redacted text, not blank it (an unmarked SDK message with this text
    is omitted, see test_other_sdk_messages_are_omitted)."""
    from agents.exceptions import ModelBehaviorError

    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=[_completion(json.dumps({"n": SECRET}))])
    with pytest.raises(ModelBehaviorError) as ei:
        await OpenAIAgentsSDK()._try_agents_sdk(client, "m", "i", "in", _Count, None)
    assert str(ei.value) == "validation failed at n: intType"
    assert sdk_safe_error(ei.value) == "ModelBehaviorError: validation failed at n: intType"
