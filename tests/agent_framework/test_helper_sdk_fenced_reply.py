"""
@file_name: test_helper_sdk_fenced_reply.py
@date: 2026-12-03
@description: The Agents SDK first pass of ``OpenAIAgentsSDK.llm_function``
tolerates a markdown code fence around an otherwise complete, strict-valid
reply -- and nothing else.

Dev logs 2026-11-26..12-03: 9 first-pass validation failures on the helper
Agents SDK path; 5 were a complete object followed by a trailing ``` fence
(``json_invalid: trailing characters``). Each paid a second full helper call
on the chat-completion ladder, which parsed it. The SDK first pass validated
the raw text with no fence handling at all.

Every test drives the REAL Agents SDK runner and output-schema hook end to end
through ``llm_function`` with a fake chat-completions client, and counts model
calls: 1 = first pass accepted, 2 = first pass failed and the existing single
retry ran. Everything that is not "one complete JSON document inside at most
one leading and one trailing fence" must still fail the first pass exactly as
before -- in particular a truncated reply must NOT be rescued by digging a
smaller object out of it.
"""
from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from loguru import logger
from pydantic import BaseModel

from narranexus.platform.agent_framework.adapters import openai_agents as mod
from narranexus.platform.agent_framework.adapters.openai_agents import OpenAIAgentsSDK
from narranexus.platform.narrative._narrative_impl.updater import NarrativeUpdateOutput
from narranexus_plugins.social_network_module._entity_updater import (
    BatchExtractionOutput,
    SummaryOutput,
)


class _Count(BaseModel):
    n: int


_NARRATIVE = {
    "name": "Trip planning",
    "current_summary": "Topic: trip\nKey facts:\n- hotel booked\nStatus: open",
    "topic_keywords": ["trip", "hotel"],
    "actors": [{"name": "Dana", "actor_type": "user"}],
    "dynamic_summary_entry": "User asked; Agent answered.",
}
_FENCE_INSIDE = {"summary": "Run ```py\nprint(1)\n``` then ```json {} ``` ok"}


def _batch(n: int) -> dict:
    return {"entities": [
        {"name": f"Person {i}", "entity_type": "user", "summary": f"note {i}",
         "keywords": ["k"], "aliases": [], "familiarity": "known_of",
         "confidence": 0.9}
        for i in range(n)
    ]}


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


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


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    """Fresh capability caches, no trace export."""
    from agents.tracing import get_trace_provider

    monkeypatch.setattr(mod, "_response_format_capability", {})
    monkeypatch.setattr(mod, "_structured_output_blocklist", set())
    provider = get_trace_provider()
    previous = getattr(provider, "_manual_disabled", None)
    provider.set_disabled(True)
    yield
    if hasattr(provider, "_manual_disabled"):
        provider._manual_disabled = previous
        provider._refresh_disabled_flag()


@pytest.fixture
def log_lines():
    lines: list[str] = []
    sink_id = logger.add(lambda m: lines.append(str(m)), level="INFO", diagnose=False)
    yield lines
    logger.remove(sink_id)


async def _run(monkeypatch, output_type, *replies: str):
    client = MagicMock()
    client.chat.completions.create = AsyncMock(
        side_effect=[_completion(r) for r in replies]
    )
    monkeypatch.setattr(mod, "build_helper_openai_client", lambda cfg: client)
    result = await OpenAIAgentsSDK().llm_function(
        instructions="inst", user_input="in", output_type=output_type, model="m",
    )
    return result.final_output, client.chat.completions.create.await_count


def _fence_logs(lines: list[str]) -> list[str]:
    return [ln for ln in lines if "fence_stripped" in ln]


# ── accepted on the first pass ─────────────────────────────────────────────

@pytest.mark.parametrize(
    "wrap",
    [
        pytest.param(lambda s: s + "\n```", id="trailing-fence"),  # the captured shape
        pytest.param(lambda s: s + "```", id="trailing-fence-same-line"),
        pytest.param(lambda s: "```json\n" + s + "\n```", id="fenced-json"),
        pytest.param(lambda s: "  ```JSON  \n" + s + "\n```  \n", id="fenced-upper-whitespace"),
        pytest.param(lambda s: "```\n" + s + "\n```", id="fenced-bare"),
        pytest.param(lambda s: "```json\r\n" + s + "\r\n```\r\n", id="fenced-crlf"),
        pytest.param(lambda s: "```json\n" + s, id="leading-fence-only"),
    ],
)
async def test_fenced_complete_reply_is_accepted_in_one_call(monkeypatch, wrap):
    clean = _dumps(_NARRATIVE)
    parsed, calls = await _run(monkeypatch, NarrativeUpdateOutput, wrap(clean))
    assert calls == 1
    assert parsed == NarrativeUpdateOutput.model_validate_json(clean, strict=True)


def test_unfenced_trailing_fence_used_to_cost_two_calls_guard():
    """Control for the test above: the captured raw shape really is invalid to
    the plain strict validator the SDK uses."""
    raw = _dumps(_batch(2)) + "\n```"
    with pytest.raises(ValueError, match="trailing characters"):
        BatchExtractionOutput.model_validate_json(raw, strict=True)


async def test_valid_plain_reply_is_unchanged_and_not_logged(monkeypatch, log_lines):
    clean = _dumps(_NARRATIVE)
    parsed, calls = await _run(monkeypatch, NarrativeUpdateOutput, clean)
    assert calls == 1
    assert parsed.model_dump_json() == NarrativeUpdateOutput.model_validate_json(
        clean, strict=True,
    ).model_dump_json()
    assert _fence_logs(log_lines) == []


async def test_inner_fences_in_a_string_value_survive_byte_for_byte(monkeypatch):
    clean = _dumps(_FENCE_INSIDE)
    plain, calls_plain = await _run(monkeypatch, SummaryOutput, clean)
    fenced, calls_fenced = await _run(monkeypatch, SummaryOutput, "```json\n" + clean + "\n```")
    assert calls_plain == calls_fenced == 1
    assert plain.summary == fenced.summary == _FENCE_INSIDE["summary"]


@pytest.mark.parametrize(
    ("wrap", "fences"),
    [
        pytest.param(lambda s: s + "\n```", "trailing", id="trailing"),
        pytest.param(lambda s: "```json\n" + s, "leading", id="leading"),
        pytest.param(lambda s: "```json\n" + s + "\n```", "both", id="both"),
    ],
)
async def test_every_fence_recovery_logs_one_line_without_model_text(
    monkeypatch, log_lines, wrap, fences,
):
    """No per-process dedupe: N recoveries give N countable INFO lines, each
    naming the output type and which fences were removed, none carrying any
    of the model's reply text."""
    clean = _dumps(_NARRATIVE)
    for _ in range(3):
        await _run(monkeypatch, NarrativeUpdateOutput, wrap(clean))
    lines = _fence_logs(log_lines)
    assert len(lines) == 3
    expected = (
        f"[StructuredOutput] fence_stripped "
        f"output_type=NarrativeUpdateOutput fences={fences}"
    )
    assert all(ln.rstrip().endswith(expected) for ln in lines)
    assert all(
        "Trip planning" not in ln and "hotel" not in ln and "Dana" not in ln
        for ln in lines
    )


# ── strictness is the SDK's own, fenced or not ─────────────────────────────

@pytest.mark.parametrize(
    "first",
    [
        pytest.param('{"n": "3"}', id="plain"),
        pytest.param('```json\n{"n": "3"}\n```', id="fenced"),
    ],
)
async def test_strict_mode_kept_on_the_first_pass(monkeypatch, log_lines, first):
    """A string where an int is required fails the strict first pass with and
    without a fence; only the (lax) retry accepts it. A failed second
    validation is not a recovery and is not logged as one."""
    parsed, calls = await _run(monkeypatch, _Count, first, '{"n": 3}')
    assert calls == 2
    assert parsed == _Count(n=3)
    assert _fence_logs(log_lines) == []


# ── everything else still fails the first pass and retries once ────────────

async def test_truncated_reply_is_not_rescued_by_a_smaller_object(monkeypatch):
    """Reviewer's probe: a 30-entity reply cut off mid-way must not validate
    as an empty batch through its first complete entity object."""
    full = _dumps(_batch(30))
    truncated = full[: len(full) // 2]
    parsed, calls = await _run(monkeypatch, BatchExtractionOutput, truncated, full)
    assert calls == 2
    assert len(parsed.entities) == 30


async def test_fenced_truncated_reply_is_not_rescued(monkeypatch):
    full = _dumps(_batch(30))
    truncated = "```json\n" + full[: len(full) // 2]
    parsed, calls = await _run(monkeypatch, BatchExtractionOutput, truncated, full)
    assert calls == 2
    assert len(parsed.entities) == 30


_GOOD_SUMMARY = _dumps({"summary": "the answer"})


@pytest.mark.parametrize(
    "first",
    [
        pytest.param('Example: {"summary": "example"}\nAnswer: ' + _GOOD_SUMMARY, id="example-then-answer"),
        pytest.param('{"summary": "first"}{"summary": "second"}', id="two-concatenated-objects"),
        pytest.param("Here is the JSON:\n" + _GOOD_SUMMARY, id="prose-then-object"),
        pytest.param("<think>hmm</think>\n" + _GOOD_SUMMARY, id="think-then-object"),
        pytest.param("[" + _GOOD_SUMMARY + "]", id="one-element-array"),
        pytest.param(json.dumps(_GOOD_SUMMARY), id="json-in-string"),
        pytest.param("```json\n[" + _GOOD_SUMMARY + "]\n```", id="fenced-one-element-array"),
        pytest.param("```json\n" + _GOOD_SUMMARY + "\n```\nHope this helps", id="fence-then-prose"),
        pytest.param("Sure:\n```json\n" + _GOOD_SUMMARY + "\n```", id="prose-then-fence"),
        pytest.param("```json\n" + _GOOD_SUMMARY + "\n```\n```", id="two-trailing-fences"),
        pytest.param("```json\n```json\n" + _GOOD_SUMMARY + "\n```", id="two-leading-fences"),
        pytest.param("", id="empty"),
        pytest.param("   \n ", id="whitespace"),
        pytest.param("```", id="only-fence"),
        pytest.param("```json\n```", id="only-fences"),
        # A leading fence is removed only on its own line (documented scope).
        pytest.param("```json " + _GOOD_SUMMARY + "\n```", id="leading-fence-same-line"),
        pytest.param('```json {"summary": "the answer"}```', id="single-line-fence"),
    ],
)
async def test_non_fence_shapes_still_fail_the_first_pass(monkeypatch, log_lines, first):
    parsed, calls = await _run(monkeypatch, SummaryOutput, first, _GOOD_SUMMARY)
    assert calls == 2
    assert parsed == SummaryOutput(summary="the answer")
    assert _fence_logs(log_lines) == []


# ── failure is the SDK's own, unchanged ────────────────────────────────────

@pytest.mark.parametrize(
    "reply",
    [
        pytest.param('```json\n{"n": "3"}\n```', id="fenced-but-invalid"),
        pytest.param('{"n": 3', id="truncated"),
        pytest.param("prose only", id="prose"),
    ],
)
def test_failure_raises_the_sdk_original_exception(log_lines, reply):
    """Same type and message as the plain SDK schema, and the original
    pydantic error stays the cause (nothing about the fence attempt leaks)."""
    from agents import AgentOutputSchema
    from agents.exceptions import ModelBehaviorError

    with pytest.raises(ModelBehaviorError) as plain:
        AgentOutputSchema(_Count).validate_json(reply)
    with pytest.raises(ModelBehaviorError) as hooked:
        mod._fence_tolerant_output_schema_cls()(_Count).validate_json(reply)
    assert type(hooked.value) is type(plain.value)
    assert str(hooked.value) == str(plain.value)
    assert type(hooked.value.__cause__) is type(plain.value.__cause__)
    assert _fence_logs(log_lines) == []


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param("```json\n" + '{"n": 3', id="fenced-truncated"),
        pytest.param("```json\n" + '{"n": 3}\n```\nmore', id="fence-then-prose"),
        pytest.param("```json\n" + 'Example: {"n": 1}\n```', id="fenced-prose"),
    ],
)
def test_no_second_validation_when_the_remainder_is_not_one_document(monkeypatch, reply):
    """The SDK validator (and its span error tracing) runs exactly once, as on
    dev, unless the fence-stripped remainder is one complete JSON document."""
    from agents import AgentOutputSchema
    from agents.exceptions import ModelBehaviorError

    calls: list[str] = []
    real = AgentOutputSchema.validate_json

    def spy(self, json_str):
        calls.append(json_str)
        return real(self, json_str)

    monkeypatch.setattr(AgentOutputSchema, "validate_json", spy)
    with pytest.raises(ModelBehaviorError):
        mod._fence_tolerant_output_schema_cls()(_Count).validate_json(reply)
    assert calls == [reply]


async def test_deeply_nested_fenced_document_fails_with_the_original_exception(monkeypatch):
    """A fenced reply nested past the json recursion limit must not leak
    RecursionError out of the hook: the SDK's original exception is raised
    and the existing single retry runs."""
    from agents.exceptions import ModelBehaviorError

    deep = "```json\n" + "[" * 20000 + "]" * 20000 + "\n```"
    with pytest.raises(ModelBehaviorError):
        mod._fence_tolerant_output_schema_cls()(SummaryOutput).validate_json(deep)
    parsed, calls = await _run(monkeypatch, SummaryOutput, deep, _GOOD_SUMMARY)
    assert calls == 2
    assert parsed == SummaryOutput(summary="the answer")
