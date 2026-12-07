"""
@file_name: test_json_extraction.py
@date: 2026-12-06
@description: The lenient helper reply parsing policy
(``extract_json_candidates`` / ``parse_helper_reply``) shared by the
chat-completion ladder, the Anthropic helper, the CLI helper and the skills
requirements extraction.

The policy: scan the reply once for TOP-LEVEL JSON values (string/escape
aware; an opener counts only where JSON can start; ``<think>`` blocks outside
values are skipped; the text itself is never edited). Every complete value is
a candidate; the answer is the last candidate that validates and shares a key
with the output model, else the last that validates. A top-level value still
open at the end of the text -- a reply cut off by the token cap -- yields no
candidate at all, never a smaller object found inside it or an earlier value.

The tables record every shape this parser has been tested against (the old
``first balanced object`` tests, the Agents SDK fence tests of #465, and the
pre-push review's shapes) with its outcome; the documented limitations are
asserted as such so a change in them is visible. The caller tests drive the
real helpers with fake transports and count model calls.
"""
from __future__ import annotations

import functools
import json
import re
import time
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from narranexus.platform.agent_framework.adapters import openai_agents as mod
from narranexus.platform.agent_framework.llm import helper_reply
from narranexus.platform.agent_framework.llm.helper_reply import (
    NO_FIELDS_REASON,
    NO_JSON_REASON,
    extract_json_candidates,
    parse_helper_reply,
)
from narranexus.platform.memory._memory_impl.consolidate import _ConsolidationPlan
from narranexus_plugins.social_network_module._entity_updater import (
    BatchExtractionOutput,
    PersonaOutput,
    SummaryOutput,
)


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def _batch(n: int) -> dict:
    return {"entities": [
        {"name": f"Person {i}", "entity_type": "user", "summary": f"note {i}",
         "keywords": ["k"], "aliases": [], "familiarity": "known_of",
         "confidence": 0.9}
        for i in range(n)
    ]}


class _A(BaseModel):
    a: Any = None


class _K(BaseModel):
    k: Any = None


class _S(BaseModel):
    s: Any = None


class _Pair(BaseModel):
    entities: list = []
    summary: str = ""


class _Aliased(BaseModel):
    full_name: str = Field(default="", alias="fullName")


_GOOD = _dumps({"summary": "the answer"})
_FENCE_INSIDE = _dumps({"summary": "Run ```py\nprint(1)\n``` then ```json {} ``` ok"})
_FULL_30 = _dumps(_batch(30))
_CUT_30 = _FULL_30[: len(_FULL_30) // 2]
_PAIR = '{"entities": [{"name": "a"}], "summary": "x"}'
_PERSONA = '{"persona": "Senior backend engineer, prefers concise answers."}'


def _expect(output_type: Any, answer: str) -> Any:
    return output_type.model_validate_json(answer)


# ── accepted shapes: (reply, output type, the answer it must parse to) ─────

_ACCEPTED = [
    pytest.param('{"a": 1}', _A, '{"a": 1}', id="single"),
    pytest.param('{"a": {"b": 1}}', _A, '{"a": {"b": 1}}', id="nested"),
    pytest.param('{oops} {"k": 2}', _K, '{"k": 2}', id="balanced-invalid-then-valid"),
    # Repeated copies (codex stream: streamed copy + completed copy): the last.
    pytest.param('{"s":"x"}{"s":"y"}', _S, '{"s":"y"}', id="doubled-reworded"),
    pytest.param('```json\n{"k": 1}{"k": 2}\n```', _K, '{"k": 2}', id="fenced-doubled"),
    pytest.param(_PAIR + _PAIR.replace('"x"', '"x2"'), _Pair, _PAIR.replace('"x"', '"x2"'), id="codex-double"),
    pytest.param('{"summary": "first"}{"summary": "second"}', SummaryOutput, '{"summary": "second"}', id="two-concatenated-objects"),
    # Braces and brackets inside strings do not count.
    pytest.param('{"a": 0}{"a": "}{"}', _A, '{"a": "}{"}', id="braces-in-strings"),
    pytest.param('{"a": "x\\"}{y"}', _A, '{"a": "x\\"}{y"}', id="escaped-quote-in-string"),
    # Fences: skipped as prose, never deleted.
    pytest.param(_GOOD + "\n```", SummaryOutput, _GOOD, id="trailing-fence"),
    pytest.param(_GOOD + "```", SummaryOutput, _GOOD, id="trailing-fence-same-line"),
    pytest.param("```json\n" + _GOOD + "\n```", SummaryOutput, _GOOD, id="fenced-json"),
    pytest.param("  ```JSON  \n" + _GOOD + "\n```  \n", SummaryOutput, _GOOD, id="fenced-upper-whitespace"),
    pytest.param("```json\r\n" + _GOOD + "\r\n```\r\n", SummaryOutput, _GOOD, id="fenced-crlf"),
    pytest.param("```json\n" + _GOOD, SummaryOutput, _GOOD, id="leading-fence-only"),
    pytest.param('```json {"summary": "the answer"}```', SummaryOutput, _GOOD, id="single-line-fence"),
    pytest.param("```json\n```json\n" + _GOOD + "\n```\n```", SummaryOutput, _GOOD, id="doubled-fences"),
    pytest.param(_FENCE_INSIDE, SummaryOutput, _FENCE_INSIDE, id="fences-inside-a-string"),
    pytest.param("```json\n" + _FENCE_INSIDE + "\n```", SummaryOutput, _FENCE_INSIDE, id="fenced-fences-inside-a-string"),
    # Prose around the answer; an example before it loses.
    pytest.param("Here is the JSON:\n" + _GOOD, SummaryOutput, _GOOD, id="prose-then-object"),
    pytest.param("Sure:\n```json\n" + _GOOD + "\n```", SummaryOutput, _GOOD, id="prose-then-fence"),
    pytest.param("```json\n" + _GOOD + "\n```\nHope this helps", SummaryOutput, _GOOD, id="fence-then-prose"),
    pytest.param('Example: {"summary": "example"}\nAnswer: ' + _GOOD, SummaryOutput, _GOOD, id="example-then-answer"),
    pytest.param('Format: {"entities": [{"name": "Person", "entity_type": "user"}]}\nResult: {"entities": []}',
                 BatchExtractionOutput, '{"entities": []}', id="example-then-empty-answer"),
    pytest.param("Sure [1]:\n" + _GOOD, SummaryOutput, _GOOD, id="prose-array-then-answer"),
    pytest.param(_GOOD + "\nValues are in [0, 1].", SummaryOutput, _GOOD, id="answer-then-prose-array"),
    pytest.param("[Output]\n" + _GOOD, SummaryOutput, _GOOD, id="bracketed-label"),
    pytest.param("note {a] then " + _GOOD, SummaryOutput, _GOOD, id="mismatched-prose-then-answer"),
    pytest.param("} ] text " + _PAIR, _Pair, _PAIR, id="stray-closers-before"),
    pytest.param('"{not json}" ' + _PAIR, _Pair, _PAIR, id="quoted-brace-then-answer"),
    # Objects after the answer that most output models would accept through
    # defaults do not replace it (they share no key with the model).
    pytest.param(_PERSONA + "\n\nNote: if no information were available I would have returned `{}`.",
                 PersonaOutput, _PERSONA, id="answer-then-note-with-empty-object"),
    pytest.param(_PERSONA + "\n{}", PersonaOutput, _PERSONA, id="answer-then-empty-object"),
    pytest.param(_PAIR + '\n{"note": "done"}', _Pair, _PAIR, id="answer-then-status-object"),
    pytest.param(_PAIR + '\n{"tool": "final_answer", "status": "ok"}', _Pair, _PAIR, id="answer-then-tool-echo"),
    pytest.param(_PAIR + '\nShould I also add {"x": 1}?', _Pair, _PAIR, id="answer-then-question-object"),
    pytest.param(_PAIR + "\n\nNote: use {name} as placeholder.", _Pair, _PAIR, id="answer-then-placeholder"),
    pytest.param('{"fullName": "Ada"}\n{"other": 1}', _Aliased, '{"fullName": "Ada"}', id="alias-counts-as-a-key"),
    pytest.param("{}", PersonaOutput, "{}", id="lone-empty-object"),
    # Brackets in prose that cannot start JSON are prose.
    pytest.param("I'll output the object starting with { as required:\n" + _GOOD, SummaryOutput, _GOOD, id="lead-brace-in-prose"),
    pytest.param("1) parse [input\n" + _GOOD, SummaryOutput, _GOOD, id="lead-bracket-in-prose"),
    pytest.param("See [the docs first.\n" + _GOOD, SummaryOutput, _GOOD, id="lead-markdown-link"),
    pytest.param("Hmm :{ ok here:\n" + _GOOD, SummaryOutput, _GOOD, id="lead-smiley"),
    pytest.param("Output must start with '{' and end with '}':\n" + _GOOD, SummaryOutput, _GOOD, id="lead-quoted-braces"),
    pytest.param(_GOOD + "\nThe object starts with '{'.", SummaryOutput, _GOOD, id="trail-quoted-brace"),
    pytest.param(_GOOD + "\n```python\nd = {'a': 1\n```", SummaryOutput, _GOOD, id="trail-python-dict"),
    pytest.param(_GOOD + "\nwhere $f(x) = \\frac{1}{2$", SummaryOutput, _GOOD, id="trail-latex"),
    pytest.param(_GOOD + "\nNote: use {curly", SummaryOutput, _GOOD, id="trail-unclosed-prose-brace"),
    # ")" is never JSON outside a string: an interval in prose is prose.
    pytest.param("Score is in [0, 1) as asked:\n" + _GOOD, SummaryOutput, _GOOD, id="lead-interval"),
    pytest.param(_GOOD + "\nThe score uses the range [0, 1).", SummaryOutput, _GOOD, id="trail-interval"),
    pytest.param("```json\n" + _GOOD + "\n```\nRange [0, 100) applies.", SummaryOutput, _GOOD, id="fenced-then-interval"),
    pytest.param(_GOOD + '\n{"x" 1}' * 40, SummaryOutput, _GOOD, id="answer-then-40-unparseable-spans"),
    pytest.param(_GOOD + "\nSee [docs for details.", SummaryOutput, _GOOD, id="trail-markdown-link"),
    # Quotes in prose are not tracked outside a value.
    pytest.param('Here\'s the "result": ' + _PAIR, _Pair, _PAIR, id="lead-quoted-word"),
    pytest.param('He said " then:\n' + _PAIR, _Pair, _PAIR, id="lead-odd-quote"),
    pytest.param('He said "{ then:\n' + _PAIR, _Pair, _PAIR, id="lead-odd-quote-brace"),
    # Reasoning blocks outside values are skipped; inside a string they are content.
    pytest.param("<think>hmm</think>\n" + _GOOD, SummaryOutput, _GOOD, id="think-then-object"),
    pytest.param('<think>draft {"summary": "draft"}</think>\n```json\n' + _GOOD + "\n```", SummaryOutput, _GOOD, id="think-with-draft-then-fenced"),
    pytest.param(" <think>a</think><think>b</think>" + _GOOD, SummaryOutput, _GOOD, id="two-think-blocks"),
    pytest.param("Sure.<think>{bad</think>" + _PAIR, _Pair, _PAIR, id="mid-think-with-brace"),
    pytest.param('Sure.<think>{"x": 1</think>' + _PAIR, _Pair, _PAIR, id="mid-think-with-open-value"),
    pytest.param(_PAIR + "<think>oops", _Pair, _PAIR, id="answer-then-unclosed-think"),
    pytest.param('{"summary": "a <think>b</think> c"}', SummaryOutput, '{"summary": "a <think>b</think> c"}', id="think-inside-a-string"),
    pytest.param('reasoning {"x": 1}\n</think>\n' + _GOOD, SummaryOutput, _GOOD, id="closing-think-only"),
    # Arrays: a complete one-object array yields its object.
    pytest.param("[" + _GOOD + "]", SummaryOutput, _GOOD, id="one-element-array"),
    pytest.param("```json\n[" + _GOOD + "]\n```", SummaryOutput, _GOOD, id="fenced-one-element-array"),
    pytest.param(_FULL_30, BatchExtractionOutput, _FULL_30, id="complete-30-entities"),
]


@pytest.mark.parametrize(("reply", "output_type", "answer"), _ACCEPTED)
def test_accepted_shapes(reply, output_type, answer):
    assert parse_helper_reply(reply, output_type) == _expect(output_type, answer)


def test_string_content_is_returned_verbatim():
    reply = "```json\n" + _FENCE_INSIDE + "\n```"
    assert extract_json_candidates(reply) == [_FENCE_INSIDE]
    assert extract_json_candidates('{"summary": "a <think>b</think> c"}') == ['{"summary": "a <think>b</think> c"}']


# ── rejected shapes: no candidate, the caller retries / repairs ────────────

_REJECTED = [
    pytest.param(_CUT_30, id="truncated-30-entities"),
    pytest.param("```json\n" + _CUT_30, id="fenced-truncated-30-entities"),
    pytest.param('Example: {"entities": []}\nAnswer: ' + _CUT_30, id="example-then-truncated"),
    pytest.param("Here is the JSON:\n" + _CUT_30, id="prose-then-truncated"),
    pytest.param('{"entities": [{"name": "a"}, {"na', id="truncated-small"),
    pytest.param('{"entities": "cut in a str', id="truncated-inside-a-string"),
    pytest.param('{"entities": [{"name": "a"}], "c": [', id="truncated-after-a-complete-inner-object"),
    pytest.param('<think>draft {"entities": []} still thinking', id="unclosed-think-with-draft"),
    # An opener with nothing after it is an open value, not prose.
    pytest.param('Example: {"entities": []}\nAnswer: {', id="example-then-cut-after-brace"),
    pytest.param('Example: {"entities": []}\nAnswer:\n```json\n{\n', id="example-then-fenced-cut-after-brace"),
    pytest.param('Example: {"entities": []}\nAnswer: [', id="example-then-cut-after-bracket"),
    pytest.param('{"a": 1]', id="mismatched-brackets"),
    pytest.param("no json here", id="prose-only"),
    pytest.param("", id="empty"),
    pytest.param("   \n ", id="whitespace"),
    pytest.param("```", id="only-fence"),
    pytest.param("```json\n```", id="only-fences"),
    pytest.param("```json\n" + "[" * 20000 + "]" * 20000 + "\n```", id="nested-past-json-recursion-limit"),
]


@pytest.mark.parametrize("reply", _REJECTED)
def test_rejected_shapes(reply):
    with pytest.raises(ValueError) as exc:
        parse_helper_reply(reply, BatchExtractionOutput)
    assert not isinstance(exc.value, ValidationError)
    assert str(exc.value) == NO_JSON_REASON


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(json.dumps(_FULL_30), id="json-in-string"),
        pytest.param("{'entities': []}", id="single-quoted-dict"),
    ],
)
def test_not_json_shapes_fail(reply):
    """Not JSON: fails (an inner "[]" may surface as a validation error)."""
    with pytest.raises(ValueError):
        parse_helper_reply(reply, BatchExtractionOutput)


def test_truncated_reply_used_to_validate_as_an_empty_batch_guard():
    """Control: the smaller object the old extractor returned for a cut-off
    batch (its first complete entity) really validates as an EMPTY batch, so
    accepting it was silent data loss, not a validation error."""
    start = _CUT_30.index("{", 1)
    first_entity = _CUT_30[start:_CUT_30.index("}", start) + 1]
    assert json.loads(first_entity)["name"] == "Person 0"
    assert BatchExtractionOutput.model_validate_json(first_entity).entities == []


def test_trailing_objects_would_validate_as_all_defaults_guard():
    """Control: the trailing objects the key check skips really validate
    against the output models (through defaults)."""
    for extra in ("{}", '{"note": "done"}', '{"tool": "final_answer", "status": "ok"}'):
        assert PersonaOutput.model_validate_json(extra) == PersonaOutput()
        assert _Pair.model_validate_json(extra) == _Pair()


# An invalid answer is never replaced by an earlier example or a trailing
# default-valid object: the first field-naming candidate from the end decides.
_INVALID_ANSWER = [
    pytest.param(BatchExtractionOutput, '{"entities": "oops-not-a-list"}\n{}', id="invalid-answer-then-empty-object"),
    pytest.param(PersonaOutput, '{"persona": ["x"]}\n{}', id="wrong-type-persona-then-empty-object"),
    pytest.param(BatchExtractionOutput, '{"entities": [{"name": 5, "bogus": []}]}\n{"note": "done"}', id="invalid-entities-then-status-object"),
    pytest.param(BatchExtractionOutput, 'Example: {"entities": []}\nAnswer: {"entities": "oops"}', id="valid-example-then-invalid-answer"),
]


@pytest.mark.parametrize(("output_type", "reply"), _INVALID_ANSWER)
def test_an_invalid_answer_raises_its_own_error(output_type, reply):
    with pytest.raises(ValidationError) as exc:
        parse_helper_reply(reply, output_type)
    for err in exc.value.errors():
        assert err["loc"][0] in output_type.model_fields


def test_none_validates_raises_the_last_candidates_error():
    class _N(BaseModel):
        n: int

    # Both name the field: the last decides.
    with pytest.raises(ValidationError) as exc:
        parse_helper_reply('{"n": "first"} {"n": "last"}', _N)
    assert "last" in str(exc.value) and "first" not in str(exc.value)
    # A lone empty object that does not validate: its own error.
    with pytest.raises(ValidationError):
        parse_helper_reply("{}", _N)


def test_non_model_output_types_let_the_last_candidate_decide():
    assert parse_helper_reply('{"a": 1} then {"b": 2}', dict[str, int]) == {"b": 2}
    assert parse_helper_reply("[1, 2] and [3]", list[int]) == [3]
    assert parse_helper_reply('{"a": 1}\n{}', dict[str, int]) == {}  # documented
    with pytest.raises(ValidationError):
        parse_helper_reply('{"b": 2} {"a": "x"}', Optional[dict[str, int]])


def test_one_element_array_is_unwrapped_only_for_model_types():
    reply = '[{"persona": "x"}]'
    assert parse_helper_reply(reply, PersonaOutput) == PersonaOutput(persona="x")
    assert parse_helper_reply(reply, list[PersonaOutput]) == [PersonaOutput(persona="x")]


# ── documented limitations (asserted so a change is visible) ───────────────

@pytest.mark.parametrize(
    ("reply", "winner"),
    [
        pytest.param(_PERSONA + '\n\nFor an unknown persona the schema allows {"persona": ""}.', "", id="empty-example-after"),
        pytest.param("Result:\n```json\n" + _PERSONA + "\n```\nAn example with no data would be:\n```json\n"
                     '{"persona": "x"}\n```', "x", id="filled-example-after"),
    ],
)
def test_known_hole_a_schema_keyed_object_after_the_answer_wins(reply, winner):
    assert parse_helper_reply(reply, PersonaOutput) == PersonaOutput(persona=winner)


# ── a damaged document has no candidates (fail closed) ─────────────────────

_DAMAGED = [
    pytest.param(PersonaOutput, 'See [1, then: {"persona": "P"} (done)\n{}', id="answer-swallowed-by-paren-span-then-empty"),
    pytest.param(PersonaOutput, 'See [1, then: {"persona": "P"} (done)\n{"note": "done"}', id="answer-swallowed-then-status"),
    pytest.param(BatchExtractionOutput, 'Entities from msgs [3, 4 and 5:\n{"entities": [{"name": "Alice"}]}\n'
                 '(2 more were skipped)\n{"status": "ok"}', id="answer-swallowed-by-open-list"),
    pytest.param(PersonaOutput, 'Is {"a" your key? {"persona": "P"} (ok)\n{}', id="answer-swallowed-by-open-key"),
    pytest.param(_ConsolidationPlan, '[\n[\n({"deletes": [3, 4]})\n[\n```json\n{}\n```', id="answer-swallowed-by-nested-openers"),
    pytest.param(BatchExtractionOutput, '{"entities": [{"name": "A"}], "x": f(1), "y": {"entities": []}}', id="value-after-paren-inside-document"),
    pytest.param(BatchExtractionOutput, '{"entities": [{"name": "A"}], "x": 1]} {"entities": []}', id="value-after-wrong-closer"),
    pytest.param(BatchExtractionOutput, '{"entities": [{"name": "A"} (main), {"entities": []}]}', id="paren-inside-a-list"),
    pytest.param(BatchExtractionOutput, '{"a": [1} oops\n{"entities": []}', id="wrong-closer-after-nested-then-answer"),
]


@pytest.mark.parametrize(("output_type", "reply"), _DAMAGED)
def test_a_damaged_document_has_no_candidates(output_type, reply):
    assert extract_json_candidates(reply) == []
    with pytest.raises(ValueError) as exc:
        parse_helper_reply(reply, output_type)
    assert str(exc.value) == NO_JSON_REASON


def test_flat_prose_rejected_by_a_paren_stays_ignorable():
    assert parse_helper_reply("Range [0, 1) applies.\n" + _PERSONA, PersonaOutput) == PersonaOutput.model_validate_json(_PERSONA)


# ── an answer the scan cannot see never resolves to "{}" (rule 4) ──────────

_HIDDEN_ANSWER = [
    pytest.param("{'persona': 'P'}\n{}", id="python-dict-answer-skipped"),
    pytest.param("{persona: \"P\"}\n{}", id="bare-key-answer-skipped"),
    pytest.param('{"persona": \'P\'}\n{}', id="unparseable-answer"),
    pytest.param('{"persona": "P",}\n{}', id="trailing-comma-answer"),
    pytest.param('<think>{"persona": "P"}</think>\n{}', id="answer-inside-think"),
    pytest.param(_PERSONA + "".join(f'\n{{"note": {i}}}' for i in range(40)), id="answer-outside-the-window"),
    pytest.param('{"note": "done"}', id="lone-foreign-object"),
    pytest.param('{"people": [{"name": "A"}]}', id="wrong-schema-answer"),
    pytest.param('[{"k": 1}]', id="one-element-array-of-foreign-object"),
    pytest.param("{}\n{}", id="two-empty-objects"),
    pytest.param("{}\nRange [0, 1).", id="empty-answer-next-to-bracketed-prose"),
    # Brackets are counted on the raw text, including think blocks and links.
    pytest.param("{} [no entities found]", id="empty-answer-next-to-a-bracketed-note"),
    pytest.param("<think>[draft]</think>\n{}", id="empty-answer-after-a-think-block-with-brackets"),
    pytest.param("See [the docs](https://example.com).\n{}", id="empty-answer-after-a-markdown-link"),
]


@pytest.mark.parametrize("reply", _HIDDEN_ANSWER)
def test_a_field_less_reply_is_refused_unless_it_is_a_lone_empty_object(reply):
    with pytest.raises(ValueError) as exc:
        parse_helper_reply(reply, PersonaOutput)
    assert str(exc.value) == NO_FIELDS_REASON


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param("{}", id="bare"),
        pytest.param("```json\n{}\n```", id="fenced"),
        pytest.param("No information about this person: {}", id="with-prose"),
        pytest.param("<think>nothing known</think>\n{ }", id="after-a-think-block-without-brackets"),
    ],
)
def test_a_lone_empty_object_is_an_empty_answer(reply):
    assert parse_helper_reply(reply, PersonaOutput) == PersonaOutput()


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param('The reply starts with "{" as asked:\n' + _GOOD, id="quoted-brace-that-looks-like-json"),
        pytest.param(_GOOD + '\nAlso possible: ["a", "b"...', id="trail-unclosed-string-list"),
        pytest.param(_GOOD + "\nsee [1] and [2", id="trail-unclosed-footnote"),
        pytest.param(_GOOD + '\nIs {"a" your key?', id="trail-unclosed-key"),
        pytest.param(_GOOD + "\nHope this helps :{", id="trail-smiley-at-end"),
        pytest.param(_GOOD + "\nIf you need more, send {", id="trail-bare-brace-at-end"),
        pytest.param("<think>reason " + _GOOD, id="unclosed-think-before-the-answer"),
        pytest.param("See [1, then:\n" + _GOOD + "\n(done)", id="answer-inside-a-span-rejected-by-paren"),
        pytest.param('{"a": [1} oops\n' + _GOOD, id="answer-after-a-damaged-document"),
        pytest.param("[\n" + _GOOD, id="bare-bracket-line-before-the-answer"),
        pytest.param('{"summary": "x", "meta": {"a": 1}, "n": 3)}', id="malformed-answer-inner-values-not-promoted"),
    ],
)
def test_known_failures(reply):
    with pytest.raises(ValueError):
        parse_helper_reply(reply, SummaryOutput)


def test_only_the_last_candidates_are_considered():
    """Bounds the validation work per reply (each candidate may be validated)."""
    reply = "".join(f'{{"i": {i}}}' for i in range(100))
    candidates = extract_json_candidates(reply)
    assert len(candidates) == helper_reply.MAX_CANDIDATES
    assert candidates[-1] == '{"i": 99}' and candidates[0] == f'{{"i": {100 - helper_reply.MAX_CANDIDATES}}}'


# ── linear time, no recursion ──────────────────────────────────────────────

class _Required(BaseModel):
    decision: str


# Each generator builds an adversarial reply of about n characters; the
# second value is the n the linearity check starts from. Most cases parse
# 50k characters in a few milliseconds; the two think-tag cases are cleared
# by a single str.find pass, so their n is scaled up until the small run
# also clears the timing floor and the ratio, not just the ceiling, decides.
_ADVERSARIAL = [
    pytest.param(lambda n: "{" * n, 50_000, id="openers"),
    pytest.param(lambda n: '{"' * (n // 2), 50_000, id="json-openers"),
    pytest.param(lambda n: "[{" * (n // 2), 50_000, id="mixed-openers"),
    pytest.param(lambda n: '{"a": "' + "{" * n, 50_000, id="openers-inside-an-open-string"),
    pytest.param(lambda n: '{"]' * (n // 3), 50_000, id="mismatched-pairs"),
    pytest.param(lambda n: "}" * n, 50_000, id="closers"),
    pytest.param(lambda n: '"{' * (n // 2), 50_000, id="quotes-and-openers"),
    pytest.param(lambda n: "[" * (n // 2) + "]" * (n // 2), 50_000, id="deep-nesting"),
    pytest.param(lambda n: "{}" * (n // 2), 50_000, id="many-small-values"),
    pytest.param(lambda n: '{"x": 1}' * (n // 8), 50_000, id="many-invalid-candidates"),
    pytest.param(lambda n: "<think>" * (n // 7), 10_000_000, id="unclosed-thinks"),
    pytest.param(lambda n: "<think></think>" * (n // 15), 400_000, id="many-thinks"),
    pytest.param(lambda n: "[" + " " * n, 50_000, id="opener-then-whitespace"),
    pytest.param(lambda n: "[1 " * (n // 3) + ")", 50_000, id="nested-openers-then-paren"),
    pytest.param(lambda n: "[1 )" * (n // 4), 50_000, id="many-paren-spans"),
]


def _parse_seconds(reply: str) -> float:
    """Best of five runs of parse_helper_reply on ``reply``; anything but the
    documented ValueError / ValidationError (RecursionError included) fails.
    The minimum discards runs a competing process stretched."""
    best = float("inf")
    for _ in range(5):
        t0 = time.perf_counter()
        try:
            parse_helper_reply(reply, _Required)
        except ValueError:
            pass
        best = min(best, time.perf_counter() - t0)
    return best


def _assert_linear(make, n: int) -> None:
    """Time n and 4n characters: a linear scan takes ~4x as long, a quadratic
    one ~16x. The bound of 8x sits a factor of two from both, so neither a
    noisy runner nor a mildly superlinear constant flips the verdict. A 2 ms
    floor on the small run keeps timer noise from deciding the ratio on a
    machine fast enough to finish it sooner; the 5 s ceiling catches anything
    pathological outright."""
    small, large = _parse_seconds(make(n)), _parse_seconds(make(4 * n))
    assert large < 5.0, (small, large)
    assert large < 8 * max(small, 0.002), (small, large)


@pytest.mark.parametrize(("make", "n"), _ADVERSARIAL)
def test_adversarial_input_is_linear_and_never_raises(make, n):
    """The old per-opener rescan was quadratic and synchronous on the event
    loop: about 15 s for 20k openers, measured once on a dev machine."""
    _assert_linear(make, n)


def test_the_linearity_check_catches_a_quadratic_parser(monkeypatch):
    """Control: the same check, run against a deliberately quadratic scan
    (one extra full pass per opener), fails."""
    original = helper_reply._opens_json

    def quadratic(text, i):
        text.count("\x00")  # an O(n) pass for every opener
        return original(text, i)

    monkeypatch.setattr(helper_reply, "_opens_json", quadratic)
    with pytest.raises(AssertionError):
        _assert_linear(lambda n: "{ " * (n // 2), 10_000)


# ── callers: real helpers, fake transports, model calls counted ────────────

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


async def _run_openai(monkeypatch, output_type, *replies: str):
    from narranexus.platform.agent_framework.adapters.openai_agents import OpenAIAgentsSDK

    client = MagicMock()
    client.chat.completions.create = AsyncMock(
        side_effect=[_completion(r) for r in replies]
    )
    monkeypatch.setattr(mod, "build_helper_openai_client", lambda cfg: client)
    result = await OpenAIAgentsSDK().llm_function(
        instructions="inst", user_input="in", output_type=output_type, model="m",
    )
    return result.final_output, client.chat.completions.create.await_count


@pytest.mark.usefixtures("_fresh_caches")
async def test_openai_ladder_truncated_reply_raises_instead_of_an_empty_batch(monkeypatch):
    """SDK first pass and ladder retry both get the cut-off reply: the call
    fails (caller sees an error) instead of returning 0 entities."""
    with pytest.raises(ValueError, match="Could not extract JSON"):
        await _run_openai(monkeypatch, BatchExtractionOutput, _CUT_30, _CUT_30)


class _Everything(set):
    def __contains__(self, item):
        return True


@pytest.mark.usefixtures("_fresh_caches")
@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        pytest.param("no json at all", NO_JSON_REASON, id="no-json"),
        pytest.param('{"note": "done"}', NO_FIELDS_REASON, id="no-expected-fields"),
    ],
)
async def test_openai_ladder_error_names_the_reason(monkeypatch, reply, reason):
    """Ladder only: the raised error carries the parser's reason, so "no JSON"
    and "JSON without the expected fields" can be told apart."""
    monkeypatch.setattr(mod, "_structured_output_blocklist", _Everything())
    with pytest.raises(ValueError, match="Could not extract JSON") as exc:
        await _run_openai(monkeypatch, PersonaOutput, reply)
    assert reason in str(exc.value)


@pytest.mark.usefixtures("_fresh_caches")
async def test_openai_ladder_example_then_answer_takes_the_answer(monkeypatch):
    first = 'Example: {"summary": "example"}\nAnswer: ' + _GOOD
    parsed, calls = await _run_openai(monkeypatch, SummaryOutput, first, first)
    assert calls == 2
    assert parsed.summary == "the answer"


@pytest.mark.usefixtures("_fresh_caches")
async def test_openai_ladder_keeps_fences_inside_a_summary(monkeypatch):
    reply = "Sure:\n```json\n" + _FENCE_INSIDE + "\n```"
    parsed, calls = await _run_openai(monkeypatch, SummaryOutput, reply, reply)
    assert calls == 2
    assert parsed.summary == json.loads(_FENCE_INSIDE)["summary"]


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


async def test_anthropic_truncated_reply_is_repaired_not_accepted_empty(monkeypatch):
    sdk, calls = _anthropic(monkeypatch, [_CUT_30, _FULL_30])
    result = await sdk.llm_function(
        instructions="extract", user_input="go", output_type=BatchExtractionOutput,
    )
    assert len(calls) == 2
    assert len(result.final_output.entities) == 30


async def test_anthropic_fences_inside_a_summary_survive(monkeypatch):
    sdk, calls = _anthropic(monkeypatch, ["```json\n" + _FENCE_INSIDE + "\n```"])
    result = await sdk.llm_function(
        instructions="summarize", user_input="go", output_type=SummaryOutput,
    )
    assert len(calls) == 1
    assert result.final_output.summary == json.loads(_FENCE_INSIDE)["summary"]


async def test_cli_truncated_reply_is_repaired_not_accepted_empty(monkeypatch):
    from narranexus.platform.agent_framework.api_config import (
        ClaudeConfig, CliHelperConfig, OpenAIConfig, set_user_config,
    )
    from narranexus_plugins.llm_clients.cli_helper import CliHelperSDK, HelperUsage

    set_user_config(
        ClaudeConfig(), OpenAIConfig(),
        cli_helper=CliHelperConfig(framework="claude_code", model="haiku"),
    )
    replies = iter([(_CUT_30, HelperUsage()), (_FULL_30, HelperUsage())])
    calls = {"n": 0}

    async def fake_run_oneshot(system_prompt, user_input, model_name):
        calls["n"] += 1
        return next(replies)

    sdk = CliHelperSDK()
    monkeypatch.setattr(sdk, "_run_oneshot", fake_run_oneshot)
    result = await sdk.llm_function(
        instructions="extract", user_input="go", output_type=BatchExtractionOutput,
    )
    assert calls["n"] == 2
    assert len(result.final_output.entities) == 30


# ── trailing objects after the answer, through the callers ─────────────────

_TRAILERS = [
    pytest.param("\n{}", id="empty-object"),
    pytest.param('\n{"note": "done"}', id="status-object"),
]


@pytest.mark.usefixtures("_fresh_caches")
@pytest.mark.parametrize("trailer", _TRAILERS)
async def test_openai_ladder_keeps_the_answer_before_a_trailing_object(monkeypatch, trailer):
    """Ladder only (every provider blocklisted for the SDK path): one call."""
    monkeypatch.setattr(mod, "_structured_output_blocklist", _Everything())
    parsed, calls = await _run_openai(monkeypatch, PersonaOutput, _PERSONA + trailer)
    assert calls == 1
    assert parsed == PersonaOutput.model_validate_json(_PERSONA)


@pytest.mark.parametrize("trailer", _TRAILERS)
async def test_anthropic_keeps_the_answer_before_a_trailing_object(monkeypatch, trailer):
    sdk, calls = _anthropic(monkeypatch, [_PERSONA + trailer])
    result = await sdk.llm_function(
        instructions="persona", user_input="go", output_type=PersonaOutput,
    )
    assert len(calls) == 1
    assert result.final_output == PersonaOutput.model_validate_json(_PERSONA)


@pytest.mark.parametrize("trailer", _TRAILERS)
async def test_cli_keeps_the_answer_before_a_trailing_object(monkeypatch, trailer):
    from narranexus.platform.agent_framework.api_config import (
        ClaudeConfig, CliHelperConfig, OpenAIConfig, set_user_config,
    )
    from narranexus_plugins.llm_clients.cli_helper import CliHelperSDK, HelperUsage

    set_user_config(
        ClaudeConfig(), OpenAIConfig(),
        cli_helper=CliHelperConfig(framework="claude_code", model="haiku"),
    )
    calls = {"n": 0}

    async def fake_run_oneshot(system_prompt, user_input, model_name):
        calls["n"] += 1
        return (_PERSONA + trailer, HelperUsage())

    sdk = CliHelperSDK()
    monkeypatch.setattr(sdk, "_run_oneshot", fake_run_oneshot)
    result = await sdk.llm_function(
        instructions="persona", user_input="go", output_type=PersonaOutput,
    )
    assert calls["n"] == 1
    assert result.final_output == PersonaOutput.model_validate_json(_PERSONA)


async def test_anthropic_repair_note_carries_the_last_candidates_validation_error(monkeypatch):
    class _N(BaseModel):
        n: int

    sdk, calls = _anthropic(monkeypatch, ['{"n": "nope"}', '{"n": 4}'])
    result = await sdk.llm_function(instructions="i", user_input="go", output_type=_N)
    assert result.final_output == _N(n=4)
    note = calls[1]["messages"][-1]["content"]
    assert "schema validation failed" in note and "int_parsing" in note


async def test_anthropic_invalid_answer_before_a_trailing_object_is_repaired(monkeypatch):
    """The trailing "{}" would validate as an empty batch; the broken answer
    decides instead, its error goes to the repair round, and the repaired
    reply is used (2 model calls)."""
    sdk, calls = _anthropic(monkeypatch, ['{"entities": "oops-not-a-list"}\n{}', _FULL_30])
    result = await sdk.llm_function(
        instructions="extract", user_input="go", output_type=BatchExtractionOutput,
    )
    assert len(calls) == 2
    assert len(result.final_output.entities) == 30
    note = calls[1]["messages"][-1]["content"]
    assert "entities" in note and "list_type" in note


# ── a value at json's recursion limit is "cannot parse", never RecursionError ─

@functools.cache
def _depths_around_the_recursion_limit() -> range:
    """The nesting depths around the deepest one json.loads accepts here.
    Found by bisection: CPython's limit is a C-recursion budget that differs
    between versions (and, before 3.12, with the current Python stack). A
    constant within one process, so it is computed once."""

    def parses(depth: int) -> bool:
        try:
            json.loads('{"persona": ' + "[" * depth + "]" * depth + "}")
            return True
        except RecursionError:
            return False

    lo, hi = 1, 200_000
    while lo < hi:
        mid = (lo + hi + 1) // 2
        lo, hi = (mid, hi) if parses(mid) else (lo, mid - 1)
    return range(lo - 3, lo + 4)


def test_nesting_at_the_recursion_boundary_never_raises_recursion_error():
    """The candidate is parsed once, guarded; at and just past the deepest
    depth json accepts, the reply is "cannot parse" or "does not validate",
    never a RecursionError."""
    depths = _depths_around_the_recursion_limit()
    assert any(
        not extract_json_candidates('{"persona": ' + "[" * d + "]" * d + "}") for d in depths
    )  # the window really reaches past the limit
    for depth in depths:
        reply = '{"persona": ' + "[" * depth + "]" * depth + "}"
        try:
            parse_helper_reply(reply, PersonaOutput)
        except ValueError:
            pass  # cannot parse / does not validate: both fine


async def test_a_caller_repairs_a_reply_nested_at_the_recursion_boundary(monkeypatch):
    for depth in _depths_around_the_recursion_limit():
        deep = '{"persona": ' + "[" * depth + "]" * depth + "}"
        sdk, calls = _anthropic(monkeypatch, [deep, _PERSONA])
        result = await sdk.llm_function(instructions="i", user_input="go", output_type=PersonaOutput)
        assert len(calls) == 2
        assert result.final_output == PersonaOutput.model_validate_json(_PERSONA)


# ── more than one field-naming candidate is observed, not changed ──────────

@pytest.fixture
def helper_log():
    """Every line at DEBUG and above, as (level name, text)."""
    from loguru import logger

    lines: list[tuple[str, str]] = []
    sink = logger.add(lambda m: lines.append((m.record["level"].name, str(m))), level="DEBUG")
    yield lines
    logger.remove(sink)


def _marker_lines(lines: list[tuple[str, str]], level: str) -> list[str]:
    return [text for lvl, text in lines if lvl == level and "[HelperReply] multiple_field_candidates" in text]


def test_different_field_candidates_warn_and_the_last_still_wins(helper_log):
    reply = 'Example: {"persona": "EXAMPLE_TEXT"}\nAnswer: ' + _PERSONA
    assert parse_helper_reply(reply, PersonaOutput) == PersonaOutput.model_validate_json(_PERSONA)
    (line,) = _marker_lines(helper_log, "WARNING")
    assert line.rstrip().endswith("output_type=PersonaOutput count_2 distinct_2")
    assert "EXAMPLE_TEXT" not in line and "Senior" not in line
    assert _marker_lines(helper_log, "DEBUG") == []


@pytest.mark.parametrize(
    "reply",
    [
        # codex: the streamed copy and the completed copy of one answer.
        pytest.param(_PERSONA + _PERSONA, id="identical-copies"),
        pytest.param(_PERSONA + "\n" + json.dumps(json.loads(_PERSONA), indent=4), id="same-value-other-spacing"),
        pytest.param('{"persona": "P", "extra": {"a": [1, {"b": 2}], "c": null}}'
                     '{"extra": {"c": null, "a": [1, {"b": 2}]}, "persona": "P"}', id="same-nested-value-other-key-order"),
    ],
)
def test_copies_of_one_value_are_debug_only(helper_log, reply):
    parse_helper_reply(reply, PersonaOutput)
    assert _marker_lines(helper_log, "WARNING") == []
    (line,) = _marker_lines(helper_log, "DEBUG")
    assert line.rstrip().endswith("count_2 distinct_1")


def test_nested_values_that_differ_count_as_distinct(helper_log):
    reply = ('{"persona": "P", "extra": {"a": [1, 2]}}'
             '{"persona": "P", "extra": {"a": [2, 1]}}')
    parse_helper_reply(reply, PersonaOutput)
    (line,) = _marker_lines(helper_log, "WARNING")
    assert line.rstrip().endswith("count_2 distinct_2")


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(_PERSONA, id="one-candidate"),
        pytest.param(_PERSONA + "\n{}", id="one-field-naming-plus-field-less"),
        pytest.param("{}", id="lone-empty-object"),
    ],
)
def test_one_field_candidate_is_not_logged(helper_log, reply):
    parse_helper_reply(reply, PersonaOutput)
    assert _marker_lines(helper_log, "WARNING") == []
    assert _marker_lines(helper_log, "DEBUG") == []


def test_the_window_caps_the_logged_count(helper_log):
    parse_helper_reply("\n".join([_PERSONA] * 401), PersonaOutput)
    (line,) = _marker_lines(helper_log, "DEBUG")
    assert line.rstrip().endswith(f"count_{helper_reply.MAX_CANDIDATES} distinct_1")


@pytest.mark.parametrize("n", [401, 403, 429, 502, 503, 504])
def test_the_logged_counts_are_never_read_as_an_http_status(n):
    """The window caps both counts at MAX_CANDIDATES, but the rendering is
    safe even for a status-sized number."""
    from narranexus.platform.agent_framework.llm.failure import (
        is_credential_error,
        mentions_http_status,
    )

    line = helper_reply._multiple_field_candidates_line(PersonaOutput, n, n)
    assert line.endswith(f"count_{n} distinct_{n}")
    assert not is_credential_error(line)
    assert not mentions_http_status(line, 401, 403, 429, 502, 503, 504)


def test_one_element_array_is_sliced_not_re_dumped(monkeypatch):
    """The unwrapped object is validated from the reply's own text (spacing
    and key order as written), never from a json round trip."""
    from pydantic import TypeAdapter

    seen: list = []
    real = TypeAdapter.validate_json

    def spy(self, data, *args, **kwargs):
        seen.append(data)
        return real(self, data, *args, **kwargs)

    monkeypatch.setattr(TypeAdapter, "validate_json", spy)
    inner = '{ "persona" :   "x",  "persona" : "y" }'
    assert parse_helper_reply("[ " + inner + " ]", PersonaOutput) == PersonaOutput(persona="y")
    assert seen == [inner]


# ── every shape this parser handles worse than the dev extractor ───────────
#
# A one-off comparison of 194 shapes (these tables plus every pre-push review
# probe) against the dev extractor + validate_json gave 50 better, 117
# unchanged and these 27 worse. Each is a documented trade-off (see the module
# docstring). The expected outcome here is this parser's: the value it returns,
# or the exact reason of the ValueError it raises (never a ValidationError),
# so a row that starts returning something else, or failing for another
# reason, turns red.

_DOCUMENTED_REGRESSIONS = [
    pytest.param(PersonaOutput, '{"persona": "Senior backend engineer, prefers concise answers."}\n\nFor an unknown persona the schema allows {"persona": ""}.', {'persona': ''}, id='persona-empty-example-after'),
    pytest.param(BatchExtractionOutput, '{"entities": [{"name": "Alice", "entity_type": "user", "description": "PM"}]}\n\n(Entities with no new info were omitted; an empty result would be {"entities": []}.)', {'entities': []}, id='batch-empty-example-after'),
    pytest.param(_Pair, '{"entities": [{"name": "a"}], "summary": "x"}\nIf you need more, send {', NO_JSON_REASON, id='trail-send'),
    pytest.param(_Pair, '{"entities": [{"name": "a"}], "summary": "x"}\nHope this helps :{', NO_JSON_REASON, id='trail-smiley'),
    pytest.param(_Pair, '{"a": [1} oops\n{"entities": [{"name": "a"}], "summary": "x"}', NO_JSON_REASON, id='mismatched-then-answer'),
    pytest.param(SummaryOutput, 'The reply starts with "{" as asked:\n{"summary": "ok"}', NO_JSON_REASON, id='lead-quoted-as-asked'),
    pytest.param(_Pair, '<think>reason {"entities": [{"name": "a"}], "summary": "x"}', NO_JSON_REASON, id='think-unclosed-then-answer'),
    pytest.param(PersonaOutput, '{"persona": "x"}\nUse {"key" in templates', NO_JSON_REASON, id='answer-unclosed-prose'),
    pytest.param(PersonaOutput, '{"persona": "x"}\nsee ["the docs', NO_JSON_REASON, id='answer-prose'),
    pytest.param(PersonaOutput, '{"persona": "x"}\nsee [1] and [2', NO_JSON_REASON, id='answer-1-and-2'),
    pytest.param(PersonaOutput, '{"persona": "x"}\nIs {"a" your key?', NO_JSON_REASON, id='answer-is-a-your-key'),
    pytest.param(dict[str, int], '{"a": 1}\n{}', {}, id='dict-output'),
    pytest.param(PersonaOutput, '{"persona": "x"}\nAlso possible: ["a", "b"...', NO_JSON_REASON, id='trailing-a-b-unclosed'),
    pytest.param(SummaryOutput, 'See [1, then:\n{\n  "summary": "the answer"\n}\n(done)', NO_JSON_REASON, id='open-before-answer-then'),
    pytest.param(PersonaOutput, 'See [1, then: {"persona": "P"} (done)\n{}', NO_JSON_REASON, id='r3-swallowed-then'),
    pytest.param(PersonaOutput, 'See [1, then: {"persona": "P"} (done)\n{"note": "done"}', NO_JSON_REASON, id='r3-swallowed-then-note'),
    pytest.param(BatchExtractionOutput, 'Entities from msgs [3, 4 and 5:\n{"entities": [{"name": "Alice"}]}\n(2 more were skipped)\n{"status": "ok"}', NO_JSON_REASON, id='r3-open-list-swallows-answer'),
    pytest.param(BatchExtractionOutput, '{"entities": [{"name": "Alice"}]} ) {"entities": []}', {'entities': []}, id='r3-answer-schema-keyed-empty'),
    pytest.param(PersonaOutput, 'Is {"a" your key? {"persona": "P"} (ok)\n{}', NO_JSON_REASON, id='r3-open-key-swallows-answer-then'),
    pytest.param(PersonaOutput, 'Result:\n```json\n{"persona": "P"}\n```\nAn example with no data would be:\n```json\n{"persona": "x"}\n```', {'persona': 'x'}, id='r3-filled-example-after-answer'),
    pytest.param(PersonaOutput, '{"persona": "P"}' + "".join(f'\n{{"note": {i}}}' for i in range(40)), NO_FIELDS_REASON, id='answer-outside-window'),
    pytest.param(PersonaOutput, '{}\n{}', NO_FIELDS_REASON, id='two-empty-objects'),
    pytest.param(PersonaOutput, '{}\nRange [0, 1).', NO_FIELDS_REASON, id='empty-answer-bracketed-prose'),
    pytest.param(PersonaOutput, '[\n{"persona": "P"}', NO_JSON_REASON, id='bare-line-before-answer'),
    pytest.param(PersonaOutput, '{} [no entities found]', NO_FIELDS_REASON, id='no-entities-found'),
    pytest.param(PersonaOutput, '<think>[draft]</think>\n{}', NO_FIELDS_REASON, id='think-with-brackets'),
    pytest.param(PersonaOutput, 'See [the docs](https://example.com).\n{}', NO_FIELDS_REASON, id='markdown-link'),
]


_REASONS = (NO_JSON_REASON, NO_FIELDS_REASON)


@pytest.mark.parametrize(("output_type", "reply", "result"), _DOCUMENTED_REGRESSIONS)
def test_documented_regressions_against_the_dev_extractor(output_type, reply, result):
    if isinstance(result, str) and result in _REASONS:
        with pytest.raises(ValueError, match=re.escape(result)) as exc:
            parse_helper_reply(reply, output_type)
        assert not isinstance(exc.value, ValidationError)
        assert str(exc.value) == result
    else:
        assert parse_helper_reply(reply, output_type) == TypeAdapter(output_type).validate_python(result)


def test_the_documented_regressions_split_five_sixteen_six():
    """27 rows: 5 return a value (4 silent wrong answers + 1 non-model type),
    16 fail with NO_JSON_REASON, 6 with NO_FIELDS_REASON."""
    results = [p.values[2] for p in _DOCUMENTED_REGRESSIONS]
    assert len(results) == 27
    assert sum(r == NO_JSON_REASON for r in results) == 16
    assert sum(r == NO_FIELDS_REASON for r in results) == 6
    assert sum(not (isinstance(r, str) and r in _REASONS) for r in results) == 5



def test_the_distinct_count_never_breaks_a_helper_call(monkeypatch, helper_log):
    """The canonicalisation is log-only: if it fails, the line counts
    candidates instead and the answer is still returned."""
    def broken(value):
        raise ValueError("cannot canonicalise")

    # Patch only this module's helper, never the stdlib json module itself.
    monkeypatch.setattr(helper_reply, "_canonical", broken)
    assert parse_helper_reply(_PERSONA + _PERSONA, PersonaOutput) == PersonaOutput.model_validate_json(_PERSONA)
    (line,) = _marker_lines(helper_log, "WARNING")
    assert line.rstrip().endswith("count_2 distinct_2")
