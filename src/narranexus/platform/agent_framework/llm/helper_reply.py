"""
@file_name: helper_reply.py
@author: NetMind.AI
@date: 2026-12-07
@description: The one lenient parsing policy for helper structured output
whose JSON is not enforced by the provider (the OpenAI-compatible ladder,
the Anthropic and CLI helpers, and the skills requirements extraction),
and the one rule for describing their failures without the reply (see the
"Describing a failure without the reply" section at the end).

Provider-neutral on purpose (binding rule #9): the OpenAI-compatible,
Anthropic and CLI helper backends all import it, so it does not live in
any one vendor's adapter.

The reply text is never edited -- a code fence or a "<think>" inside a JSON
string value is content and survives byte for byte. In four sentences:

1. The candidates are the complete top-level JSON values in the reply.
2. A value still open at the end of the reply, or a value broken off
   mid-document (a ")" or a wrong closer after a nested container), means
   the reply holds a damaged answer, so there are no candidates at all.
3. Going from the last candidate back, the first one that names a field of
   the output model is the answer: it is returned if valid and its
   validation error is raised if not.
4. No field-naming candidate: only an empty object "{}" that is the reply's
   only bracketed text is accepted (an empty answer); anything else is
   refused, because something the scan could not read may have been the
   answer, or the object answers a different schema.

Scanning. One linear pass. Outside a value, "<think>...</think>" blocks are
skipped whole and an unclosed "<think>" hides the rest of the text (the
reply ended while reasoning). An opener starts a top-level value only where
JSON can start: "{" followed (after whitespace) by '"' or "}", "[" followed
by a JSON value or "]"; any other "{" / "[" -- ":{ ok", "{ as required",
"{1}" in LaTeX, "{'a': 1}", "[the docs" -- is prose. An opener with nothing
but whitespace after it is an OPEN value (we judge a token cap landing
right after the answer's opener likelier than prose ending in a bare
bracket).
Inside a value, strings and escapes are tracked so brackets in strings do
not count. A ")" (never part of JSON outside a string) or a closer of the
wrong type ends the value: if no container had opened inside it, it was
prose like "the range [0, 1)" and scanning resumes after that character;
if one had, it was a document broken mid-way and the whole reply has no
candidates (resuming would let a value from inside or after the damage,
e.g. '{"entities": [...], "x": f(1), "y": {"entities": []}}', stand in for
the answer). Quotes are not tracked outside a value. The last
MAX_CANDIDATES values that parse are kept.

Why last first: models put prose, examples and draft copies BEFORE the
answer ("Example: {...} Answer: {...}", codex's streamed copy followed by
its completed copy), and the repair note asks for a reply that ends with
the object. Why skip field-less candidates: many helper output models
(PersonaOutput, for one) accept "{}", '{"note": "done"}' or any object
through defaults, so a trailing one would replace the answer with an
all-default result. Why the first
field-naming candidate decides even when invalid: falling back past it
would let an earlier example or a trailing default-valid object stand in
for a broken answer, and its validation error is exactly what the repair
round should show the model. Why rule 4: every way we found for a real
answer to be invisible to the scan (each pinned by a test: an unparseable
or skipped object such as
"{'persona': 'P'}", a draft inside a think block, more than MAX_CANDIDATES
values, a value swallowed by a damaged span) leaves brackets outside the
field-less candidate, and an object with only foreign keys
('{"people": [...]}', '[{"name": "A"}]' for an entity list) is a wrong-schema
answer; either would otherwise validate as an all-default result.

Known trade-offs (tested): a schema-keyed object after the answer, empty or
filled ('An example would be {"persona": "x"}'), wins -- the one silent-wrong
class for model output types, made measurable by a "[HelperReply]
multiple_field_candidates ... distinct_<m>" WARNING whenever field-naming
candidates with different values coexist (equal copies, as in codex
replies, are logged at DEBUG); prose that looks like the start of JSON
and is never closed ('"{" as asked', '[1] and [2', '["a", "b"...',
'Is {"a" your key?', a bare "{" ending the reply) fails
the reply, as does an unclosed "<think>" followed by the answer (it reads
the same as an unfinished draft) and an answer inside or after a value
broken by ")" or a wrong closer; an empty "{}" answer next to any other
bracketed text, and an answer using none of the schema's keys, are refused.
Rule 4 counts brackets on the raw text, including think blocks, markdown
links and bracketed prose ('{} [no entities found]' is refused): that is
deliberate, since any bracket might be where an unreadable answer was.
Non-model output types treat every candidate as field-naming, so the last
candidate decides.

Linear time: one character pass (each whitespace run after an opener is
looked at once more), json.loads over disjoint spans (attempted from the
end until MAX_CANDIDATES of them have parsed), and one validate_json per
call; no recursion (deep nesting is a plain stack, and json.loads'
RecursionError counts as "does not parse").
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from loguru import logger
from pydantic import AliasChoices, BaseModel, TypeAdapter, ValidationError

__all__ = [
    "MAX_CANDIDATES",
    "NO_FIELDS_REASON",
    "NO_JSON_REASON",
    "extract_json_candidates",
    "glued",
    "log_safe_error",
    "parse_helper_reply",
    "reply_len",
    "validation_detail",
]

MAX_CANDIDATES = 32
NO_JSON_REASON = "no JSON object found in the response"
NO_FIELDS_REASON = "no JSON object with the expected fields found in the response"

_CLOSER_FOR = {"{": "}", "[": "]"}
_JSON_VALUE_START = frozenset('"{[-0123456789')
_JSON_LITERALS = ("true", "false", "null")
_THINK_OPEN, _THINK_CLOSE = "<think>", "</think>"


def _opens_json(text: str, i: int) -> bool:
    """Whether the opener at ``text[i]`` starts a JSON value: what follows it
    (after whitespace) is '"' or "}" for "{", a JSON value or "]" for "[".
    True when nothing but whitespace follows -- a reply cut right after the
    opener is an open value, not prose."""
    j = i + 1
    n = len(text)
    while j < n and text[j] in " \t\r\n":
        j += 1
    if j == n:
        return True
    c = text[j]
    if text[i] == "{":
        return c in '"}'
    if c in _JSON_VALUE_START or c == "]":
        return True
    rest = text[j:j + 5]
    return any(lit.startswith(rest) or rest.startswith(lit) for lit in _JSON_LITERALS)


def _top_level_json_spans(text: str) -> Optional[list[tuple[int, int]]]:
    """Inclusive ``(start, end)`` of every balanced top-level JSON-looking
    span, in order; None when the reply holds a damaged value: one still open
    at the end of the text, or one broken by ")" or a wrong closer after a
    nested container opened inside it. See the module docstring."""
    spans: list[tuple[int, int]] = []
    stack: list[str] = []
    start = 0
    in_str = esc = nested = False
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if not stack:
            if c == "<" and text.startswith(_THINK_OPEN, i):
                close = text.find(_THINK_CLOSE, i + len(_THINK_OPEN))
                if close == -1:
                    break  # unfinished reasoning: nothing after it is an answer
                i = close + len(_THINK_CLOSE)
                continue
            if c in _CLOSER_FOR and _opens_json(text, i):
                stack.append(_CLOSER_FOR[c])
                start = i
                nested = False
        elif in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c in _CLOSER_FOR:
            stack.append(_CLOSER_FOR[c])
            nested = True
        elif c == ")" or (c in "}]" and c != stack[-1]):
            if nested:
                return None  # a document broken mid-way: no candidate is safe
            stack.clear()  # flat prose such as "[0, 1)"
        elif c in "}]":
            stack.pop()
            if not stack:
                spans.append((start, i))
        i += 1
    return None if stack else spans


def _extract_json_candidate_pairs(text: str) -> list[tuple[str, Any]]:
    """``(verbatim text, parsed value)`` of every candidate, in order. The
    one place a candidate is parsed, so a value nested past json's recursion
    limit is "cannot parse" exactly once and everywhere."""
    spans = _top_level_json_spans(text)
    if not spans:
        return []
    pairs: list[tuple[str, Any]] = []
    for start, end in reversed(spans):
        candidate = text[start:end + 1]
        try:
            value = json.loads(candidate)
        except (ValueError, RecursionError):
            continue
        pairs.append((candidate, value))
        if len(pairs) == MAX_CANDIDATES:
            break
    return pairs[::-1]


def extract_json_candidates(text: str) -> list[str]:
    """The complete top-level JSON values in a helper reply, verbatim, in
    order (the last ``MAX_CANDIDATES`` that parse); empty when there are none
    or the reply holds a damaged value. See the module docstring."""
    return [candidate for candidate, _ in _extract_json_candidate_pairs(text)]


def _schema_keys(output_type: Any) -> Optional[frozenset[str]]:
    """Field names and string aliases of a pydantic model; None otherwise."""
    if not (isinstance(output_type, type) and issubclass(output_type, BaseModel)):
        return None
    keys: set[str] = set()
    for name, field in output_type.model_fields.items():
        keys.add(name)
        for alias in (field.alias, field.validation_alias):
            if isinstance(alias, str):
                keys.add(alias)
            elif isinstance(alias, AliasChoices):
                keys.update(a for a in alias.choices if isinstance(a, str))
    return frozenset(keys)


def _as_model_object(candidate: str, value: Any) -> tuple[str, Any]:
    """``(json text, value)``; for a pydantic model a one-element
    ``[{...}]`` counts as its object (its text is sliced, never re-dumped)."""
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict):
        return candidate[1:-1].strip(), value[0]
    return candidate, value


def _canonical(value: Any) -> str:
    """A parsed JSON value as a canonical string (sorted keys), so equal
    values compare equal whatever their key order or spacing."""
    return json.dumps(value, sort_keys=True)


def _multiple_field_candidates_line(output_type: Any, count: int, distinct: int) -> str:
    """The observation line, without reply text; counts are glued (see
    ``glued``) so no HTTP-status matcher reads them as a status."""
    name = getattr(output_type, "__name__", output_type)
    return (
        f"[HelperReply] multiple_field_candidates output_type={name} "
        f"{glued('count', count)} {glued('distinct', distinct)}"
    )


def _log_multiple_field_candidates(output_type: Any, values: list[Any]) -> None:
    """Observe the one silent-wrong class (a field-naming object after the
    answer wins) without changing the choice. Distinct means distinct parsed
    VALUES, compared canonically: codex's reply is structurally two copies of
    the answer (streamed deltas + the completed text), possibly worded
    differently but equal as JSON -- that benign case is ``distinct_1`` and
    goes to DEBUG; only different field-naming objects (``distinct_2+``)
    are worth a WARNING."""
    try:
        distinct = len({_canonical(v) for v in values})
    except (ValueError, RecursionError, TypeError):
        # Log-only: never let the observation break a helper call.
        distinct = len(values)
    line = _multiple_field_candidates_line(output_type, len(values), distinct)
    if distinct > 1:
        logger.warning(line)
    else:
        logger.debug(line)


def parse_helper_reply(text: str, output_type: Any) -> Any:
    """Validate the answer in a helper reply against ``output_type``.

    Going from the last candidate of :func:`extract_json_candidates` back,
    the first one that names a field of the output model decides: it is
    returned if it validates, and its pydantic ``ValidationError`` is raised
    if not (that text is what the repair round shows the model). With no
    field-naming candidate, only an empty ``{}`` that is the reply's only
    bracketed text is accepted. Raises ``ValueError(NO_JSON_REASON)`` when
    there is no candidate (none, or a damaged value) and
    ``ValueError(NO_FIELDS_REASON)`` for any other field-less reply.

    Non-model output types treat every candidate as field-naming, so the
    last candidate decides (``dict[str, int]``: ``{"a": 1} {}`` gives
    ``{}``). When more than one candidate names a field of the model, one
    line with the marker ``[HelperReply] multiple_field_candidates`` is
    logged (output type, count and number of distinct values, no reply
    text): WARNING when the values differ, DEBUG when they are copies of one
    value; the choice is the same. See the module docstring.
    """
    pairs = _extract_json_candidate_pairs(text)
    if not pairs:
        raise ValueError(NO_JSON_REASON)
    adapter = TypeAdapter(output_type)
    keys = _schema_keys(output_type)
    if keys is None:
        return adapter.validate_json(pairs[-1][0])
    naming = [
        (json_text, value)
        for json_text, value in (_as_model_object(c, v) for c, v in pairs)
        if isinstance(value, dict) and keys.intersection(value)
    ]
    if naming:
        if len(naming) > 1:
            _log_multiple_field_candidates(output_type, [value for _, value in naming])
        return adapter.validate_json(naming[-1][0])
    only, value = pairs[-1]
    rest = text.replace(only, "", 1)
    if len(pairs) == 1 and value == {} and "{" not in rest and "[" not in rest:
        return adapter.validate_json(only)
    raise ValueError(NO_FIELDS_REASON)


# ── Describing a failure without the reply ──────────────────────────────
#
# Helper replies carry user content, and these descriptions end up in log
# lines, audit rows and raised errors -- and the failure classifiers in
# llm/failure.py (is_credential_error, is_auth_like_error,
# mentions_http_status, the circuit breaker) read raised errors. So: no
# model text, and no number a status matcher could read as an HTTP status
# ("401 validation errors", "chars=401" would). Every number goes through
# glued(). The Agents SDK's own exceptions need an extra rule (an
# allow-list of its messages) that lives with the SDK, in the OpenAI
# adapter; this module stays free of that dependency.

_MAX_LOGGED_VALIDATION_ERRORS = 5
_LOC_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,39}")


def glued(label: str, n: int) -> str:
    """``label_N``: a count or length that no HTTP-status matcher reads as a
    status (they require the number not to be glued to a word)."""
    return f"{label}_{n}"


def reply_len(text: str) -> str:
    """A log field for a reply's length (``reply_len_401``, not ``chars=401``)."""
    return glued("reply_len", len(text))


def _safe_code(code: str) -> str:
    """A pydantic error code written so no failure classifier reads it as an
    auth/credential word: ``extra_forbidden`` -> ``extraForbidden``,
    ``invalid_key`` -> ``invalidKey`` (the classifiers match "forbidden" and
    "invalid key" as words; a letter glued in front breaks the word). Still
    one greppable token per code."""
    head, *rest = code.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


def _safe_loc(loc: tuple, code: str) -> str:
    """A pydantic error location without model-chosen text: integer indices
    and identifier-shaped field names (<= 40 chars) are kept, any other key
    (an open-dict key the model chose) becomes ``<key>``, and so does the
    last segment of an ``extra_forbidden`` error (it is the key the model
    added). Joined with dots, and a leading index gets a ``<root>`` prefix,
    so no index stands alone. Known residual: an identifier-shaped key the
    model chose inside an open dict is kept; a test fails if any helper
    output model gains an open dict."""
    parts = [
        str(p) if isinstance(p, int) or _LOC_KEY.fullmatch(str(p)) else "<key>"
        for p in loc
    ]
    if code == "extra_forbidden" and parts:
        parts[-1] = "<key>"
    if not parts or isinstance(loc[0], int):
        parts.insert(0, "<root>")
    return ".".join(parts)


def _validation_error_on_chain(exc: BaseException) -> Optional[ValidationError]:
    """The first pydantic ValidationError on ``exc``'s chain (itself, then
    ``__cause__`` / ``__context__``, any depth, cycles skipped), or None."""
    seen: set[int] = set()
    todo: list[Optional[BaseException]] = [exc]
    while todo:
        current = todo.pop(0)
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ValidationError):
            return current
        todo += [current.__cause__, current.__context__]
    return None


def validation_detail(exc: BaseException) -> Optional[str]:
    """``validation failed at <loc>: <code>; ...`` (first five errors, then
    ``(and more)``; never a count) for the first ValidationError on
    ``exc``'s chain, or None when there is none."""
    validation = _validation_error_on_chain(exc)
    if validation is None:
        return None
    errors = validation.errors(include_url=False, include_input=False, include_context=False)
    shown = "; ".join(
        f"{_safe_loc(err['loc'], err['type'])}: {_safe_code(err['type'])}"
        for err in errors[:_MAX_LOGGED_VALIDATION_ERRORS]
    )
    more = " (and more)" if len(errors) > _MAX_LOGGED_VALIDATION_ERRORS else ""
    return f"validation failed at {shown}{more}"


def log_safe_error(exc: BaseException) -> str:
    """``Type: detail`` for a helper failure, for logs, audit rows and raised
    messages: a ValidationError anywhere on the chain is described by
    ``validation_detail``; any other exception keeps its message.

    With a ValidationError on the chain the outer message is dropped, not
    kept beside the description: an exception raised over a validation
    error typically quotes it (``f"parse failed: {e}"``, the Agents SDK's
    "Invalid JSON when parsing <reply>"), and that text carries the reply.
    Only the type name of the outer exception is kept.

    For failures raised by ``parse_helper_reply`` and the helpers' own code.
    The Agents SDK's ``ModelBehaviorError`` messages can carry the reply
    without a validation cause; the OpenAI adapter's ``sdk_safe_error``
    adds the allow-list for those. Only for what we WRITE: the repair round
    keeps feeding the full validation text back to the model.
    """
    detail = validation_detail(exc)
    return f"{type(exc).__name__}: {detail if detail is not None else exc}"
