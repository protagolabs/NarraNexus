"""
@file_name: test_agents_sdk_compat.py
@author:
@date: 2026-07-30
@description: Guard against openai-agents / openai SDK version skew.

openai 2.x made ``InputTokensDetails.cache_write_tokens`` a REQUIRED
field; openai-agents builds that object all over its model layer
(``Usage()`` defaults, chat-completions usage mapping, stream handler).
When the two packages drift apart, every Agents SDK call dies with a
ValidationError before the response reaches the caller — on dev this
made 100% of helper structured-output calls pay a failed SDK attempt
and drop to the fallback path (2026-07-30, gpt-5.4-mini).

These tests construct the exact objects the SDK builds at runtime, so
a resolver picking incompatible versions fails CI instead of prod.
"""

from agents.usage import Usage


def test_usage_default_construction_matches_installed_openai_sdk():
    usage = Usage()
    assert usage.input_tokens_details.cached_tokens == 0


def test_usage_accepts_provider_payload_without_cache_write_tokens():
    # The wire shape gateways like NetMind actually send: chat-completions
    # PromptTokensDetails carries cached_tokens ONLY, never
    # cache_write_tokens. This is the exact payload that blew up under
    # the 0.5.0/2.50.0 skew.
    from openai.types.completion_usage import PromptTokensDetails

    usage = Usage(
        requests=1,
        input_tokens=10,
        output_tokens=2,
        total_tokens=12,
        input_tokens_details=PromptTokensDetails(cached_tokens=0),
        output_tokens_details=None,
    )
    assert usage.input_tokens_details.cache_write_tokens == 0


def _leading_literal_texts(source: str, filename: str = "<source>") -> set[str]:
    """Every string literal in ``source``, and for an f-string the text
    before its first placeholder. The pieces of an f-string after the first
    follow a placeholder: text there does not start the message."""
    import ast

    nodes = list(ast.walk(ast.parse(source, filename=filename)))
    inside_fstrings = {
        id(piece) for node in nodes if isinstance(node, ast.JoinedStr) for piece in node.values[1:]
    }
    texts: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.JoinedStr) and node.values:
            node = node.values[0]
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in inside_fstrings:
            texts.add(node.value)
    return texts


def test_leading_literal_texts_ignores_text_after_a_placeholder():
    """Control for the drift check below."""
    texts = _leading_literal_texts('a = "Plain start"\nb = f"Lead {x} tail text"\nc = f"{x}After"\n')
    assert "Plain start" in texts
    assert "Lead " in texts
    assert not any(t.startswith(("tail", " tail", "After")) for t in texts)


def test_allow_listed_model_behavior_messages_still_exist_in_the_installed_sdk():
    """The OpenAI adapter keeps only an allow-list of ModelBehaviorError
    messages verbatim (``_SDK_MESSAGES_KEPT``); every other one is written as
    "(message omitted)". llm_function's response_format blocklist reads the
    first of them. If an SDK upgrade rewords one, it silently drops out of
    the allow-list and the blocklist never fires again (every call pays a
    failed SDK attempt). The adapter matches with ``startswith``, so each
    allow-listed prefix must still START a string literal (the leading text
    of an f-string counts) in an installed SDK source file that builds a
    ModelBehaviorError."""
    from pathlib import Path

    import agents

    from narranexus.platform.agent_framework.adapters import openai_agents

    leading_texts: set[str] = set()
    raising_files = 0
    for path in Path(agents.__file__).parent.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "ModelBehaviorError(" not in text:
            continue
        raising_files += 1
        leading_texts |= _leading_literal_texts(text, str(path))
    assert raising_files, "the installed SDK no longer raises ModelBehaviorError at all"
    missing = [
        prefix for prefix in openai_agents._SDK_MESSAGES_KEPT
        if not any(text.startswith(prefix) for text in leading_texts)
    ]
    assert missing == [], f"reworded, moved off the start, or removed in the installed SDK: {missing}"


def test_the_allow_list_holds_only_sdk_text():
    """Our own redacted renderings are kept by a separate constant, so the
    check above only ever compares SDK wording against the SDK."""
    from narranexus.platform.agent_framework.adapters import openai_agents

    assert not set(openai_agents._SDK_MESSAGES_KEPT) & set(openai_agents._OWN_REDACTED_PREFIXES)
    assert all(
        not prefix.startswith(("validation failed", "(message omitted)"))
        for prefix in openai_agents._SDK_MESSAGES_KEPT
    )


def test_agents_tracing_is_disabled_for_the_test_suite():
    """tests/conftest.py turns the SDK's trace export off through its public
    environment switch; a new trace is then a no-op."""
    from agents.tracing import trace

    assert type(trace("suite-check")).__name__ == "NoOpTrace"
