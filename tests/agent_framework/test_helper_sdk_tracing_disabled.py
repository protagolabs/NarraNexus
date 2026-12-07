"""
@file_name: test_helper_sdk_tracing_disabled.py
@date: 2026-12-07
@description: The helper LLM's Agents SDK path never exports traces.

The OpenAI Agents SDK traces every ``Runner.run`` by default and, whenever the
process has a non-empty ``OPENAI_API_KEY``, uploads the spans (system prompt,
user input, model output, the serving provider's base_url) to OpenAI's trace
ingest endpoint -- whichever provider served the call, and also when the
provider call failed. ``OpenAIAgentsSDK.llm_function(output_type=...)`` is the
app's only caller of ``Runner.run``.

Every test here runs with a fake ``OPENAI_API_KEY`` set,
``OPENAI_AGENTS_DISABLE_TRACING`` removed, the SDK's global trace provider and
default exporter rebuilt from scratch (so nothing cached by an earlier test, a
conftest or an env var hides the behaviour), every real HTTP transport and
non-loopback socket connect blocked, and the default exporter's HTTP client
swapped for an in-memory recorder. Besides uploads, the tests watch the two
points a span passes before it can be uploaded: the provider's processor
fan-out (every real trace/span start and end) and the batch processor's queue.
Before asserting, the default batch processor's queue is drained directly,
because the provider-level ``flush_traces()`` returns early while tracing is
disabled. ``test_harness_sees_an_export_when_the_fix_is_bypassed`` proves the
recorder does catch the upload when the in-code switch is bypassed, so the
zero-export assertions are not vacuous.
"""
from __future__ import annotations

import ast
import json
import socket
import subprocess
import warnings
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import openai
import pytest
from pydantic import BaseModel

from narranexus.platform.agent_framework.adapters import openai_agents as mod
from narranexus.platform.agent_framework.adapters.openai_agents import OpenAIAgentsSDK

MARK_SYS = "SYSTEM-PROMPT-MARK-91bc"
MARK_IN = "USER-INPUT-MARK-7f3a"
MARK_OUT = "MODEL-ANSWER-MARK-c0de"
REPO_ROOT = Path(__file__).resolve().parents[2]
ADAPTER = REPO_ROOT / "src/narranexus/platform/agent_framework/adapters/openai_agents.py"


class _Out(BaseModel):
    answer: str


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


def _response_format_rejected() -> openai.BadRequestError:
    body = {"error": {"message": "This response_format type is unavailable now",
                      "type": "invalid_request_error"}}
    request = httpx.Request("POST", "https://provider.invalid/v1/chat/completions")
    response = httpx.Response(400, request=request, json=body)
    return openai.BadRequestError(
        "Error code: 400 - This response_format type is unavailable now",
        response=response, body=body,
    )


class _Sink:
    """What left (or tried to leave) the process during one test."""

    def __init__(self) -> None:
        self.exports: list[dict[str, Any]] = []
        self.blocked: list[str] = []
        # Every call into the provider's processor fan-out: a real trace or
        # span was started or ended (no-op traces/spans never get here).
        self.delivered: list[str] = []
        # Every trace/span put on a batch processor's queue (any instance,
        # registered or already removed): what its thread would upload.
        self.enqueued: list[str] = []

    def record_export(self, request: httpx.Request) -> httpx.Response:
        self.exports.append({"url": str(request.url),
                             "body": json.loads(request.content or b"{}")})
        return httpx.Response(200, json={})


@pytest.fixture
def sink(monkeypatch):
    """Fake key, no env switch, fresh SDK tracing state, no real egress."""
    import agents.tracing.processors as sdk_processors
    import agents.tracing.setup as sdk_setup

    sink = _Sink()

    # Real transports and sockets: any attempt is recorded and refused.
    def _blocked_sync(self, request):
        sink.blocked.append(str(request.url))
        raise httpx.ConnectError("blocked by test")

    async def _blocked_async(self, request):
        sink.blocked.append(str(request.url))
        raise httpx.ConnectError("blocked by test")

    original_connect = socket.socket.connect

    def _guard_connect(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if host not in ("127.0.0.1", "::1", "localhost") and not str(host).startswith("/"):
            sink.blocked.append(f"socket:{host}")
            raise OSError("blocked by test")
        return original_connect(self, address)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _blocked_sync)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _blocked_async)
    monkeypatch.setattr(socket.socket, "connect", _guard_connect)

    # The condition under which the SDK exports, with the env switch absent
    # (tests/conftest.py may set it suite-wide; this test must not rely on it).
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    monkeypatch.delenv("OPENAI_AGENTS_DISABLE_TRACING", raising=False)

    # Fresh SDK globals: the provider (with its cached env flag and manual
    # flag) and the default exporter/processor are rebuilt lazily on first use,
    # exactly as in a newly started process.
    #
    # These are SDK-private names (openai-agents 0.19.1): GLOBAL_TRACE_PROVIDER,
    # _global_exporter, _global_processor and the exporter's _client. If an SDK
    # upgrade renames them, this must not turn into a silent pass. Checked by
    # pointing a copy of this file at renamed attributes: a missing module
    # global makes monkeypatch.setattr raise, so every test that uses this
    # fixture ERRORs at setup; a renamed _client leaves the assignment below on a
    # dead attribute, the real client then hits the blocked transport, and the
    # control test (test_harness_sees_an_export_when_the_fix_is_bypassed) FAILS
    # while the zero-export tests still pass.
    monkeypatch.setattr(sdk_setup, "GLOBAL_TRACE_PROVIDER", None)
    monkeypatch.setattr(sdk_processors, "_global_exporter", None)
    monkeypatch.setattr(sdk_processors, "_global_processor", None)
    exporter = sdk_processors.default_exporter()
    recorder = httpx.Client(transport=httpx.MockTransport(sink.record_export))
    exporter._client = recorder

    # Observe the fan-out and the queue (class-level, so every instance counts).
    from agents.tracing.provider import SynchronousMultiTracingProcessor

    def _watch(cls, method, log):
        original = getattr(cls, method)

        def _recorded(self, item):
            log.append(f"{method}:{type(item).__name__}")
            return original(self, item)

        monkeypatch.setattr(cls, method, _recorded)

    for method in ("on_trace_start", "on_trace_end", "on_span_start", "on_span_end"):
        _watch(SynchronousMultiTracingProcessor, method, sink.delivered)
    for method in ("on_trace_start", "on_span_end"):  # the two that enqueue
        _watch(sdk_processors.BatchTraceProcessor, method, sink.enqueued)

    monkeypatch.setattr(mod, "_response_format_capability", {})
    monkeypatch.setattr(mod, "_structured_output_blocklist", set())
    monkeypatch.setattr(mod, "_audit_framework_downgrade", AsyncMock())

    yield sink

    processor = sdk_processors._global_processor
    if processor is not None:
        processor.shutdown()  # drains once more, so the recorder must still be open
    recorder.close()


def _flush() -> None:
    """Drain the default batch processor's own queue. ``flush_traces()`` goes
    through the provider, which returns early while tracing is disabled (the
    state under test) and only reaches processors still registered; the
    processor's ``force_flush()`` exports its queue regardless."""
    import agents.tracing.processors as sdk_processors
    from agents.tracing import flush_traces

    flush_traces()
    processor = sdk_processors._global_processor
    assert processor is not None  # built lazily by the provider during the call
    processor.force_flush()


def _stub_provider(monkeypatch, *, reject_first: bool) -> MagicMock:
    calls = {"n": 0}

    async def _create(**kwargs):
        calls["n"] += 1
        if reject_first and calls["n"] == 1:
            raise _response_format_rejected()
        return _completion(json.dumps({"answer": MARK_OUT}))

    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=_create)
    monkeypatch.setattr(mod, "build_helper_openai_client", lambda cfg: client)
    return client


async def _call() -> Any:
    return await OpenAIAgentsSDK().llm_function(
        instructions=MARK_SYS, user_input=MARK_IN, output_type=_Out, model="m",
    )


def _assert_tracing_off(sink: _Sink) -> None:
    from agents.tracing import get_trace_provider
    from agents.tracing.traces import NoOpTrace

    _flush()
    assert sink.delivered == []  # no real trace or span was ever started
    assert sink.enqueued == []
    assert sink.exports == []
    assert sink.blocked == []
    # Globally disabled: a trace started outside any RunConfig is a no-op.
    assert isinstance(get_trace_provider().create_trace("probe"), NoOpTrace)


@pytest.mark.parametrize("env_switch", [None, "false", "1"])
async def test_success_exports_nothing(monkeypatch, sink, env_switch):
    """The in-code switch holds whatever OPENAI_AGENTS_DISABLE_TRACING says,
    and an operator who sets it to 1 still gets tracing off."""
    if env_switch is not None:
        monkeypatch.setenv("OPENAI_AGENTS_DISABLE_TRACING", env_switch)
    client = _stub_provider(monkeypatch, reject_first=False)

    result = await _call()

    assert result.final_output.answer == MARK_OUT
    assert client.chat.completions.create.await_count == 1  # served by the SDK pass
    _assert_tracing_off(sink)


async def test_provider_rejection_exports_nothing(monkeypatch, sink):
    """A failed SDK attempt (provider 400) is the case that exported the
    prompt and the provider URL with an error span; it must not either."""
    client = _stub_provider(monkeypatch, reject_first=True)

    result = await _call()

    assert client.chat.completions.create.await_count == 2  # SDK 400, then the ladder
    assert mod._structured_output_blocklist  # the 400 really came from the SDK pass
    assert result is not None
    _assert_tracing_off(sink)


async def test_no_trace_processor_remains_registered(monkeypatch, sink):
    """The default OpenAI exporter is removed, not only muted: even with the
    global flag turned back on, a trace and span reach no processor."""
    from agents import custom_span, set_tracing_disabled, trace

    _stub_provider(monkeypatch, reject_first=False)
    await _call()

    set_tracing_disabled(False)
    with trace("re-enabled"):
        with custom_span("probe", data={"marker": MARK_IN}):
            pass
    _flush()
    assert sink.delivered  # the trace and span were real ...
    assert sink.enqueued == []  # ... but no processor received them
    assert sink.exports == []


async def test_each_run_undoes_a_reenable_in_between(monkeypatch, sink):
    """Something that re-enables tracing between two helper calls (a library,
    a test teardown, a plugin) does not survive the next call."""
    from agents import add_trace_processor, set_tracing_disabled
    from agents.tracing.processors import default_processor

    _stub_provider(monkeypatch, reject_first=False)
    await _call()

    add_trace_processor(default_processor())
    set_tracing_disabled(False)
    await _call()

    _assert_tracing_off(sink)


async def test_runner_gets_a_run_config_with_tracing_off(monkeypatch, sink):
    """Per-run belt and braces: the run itself is told not to trace, so a
    trace is not created even if the global state were changed concurrently."""
    from agents import Runner

    seen: list[Any] = []
    real_run = Runner.run

    async def _spy(agent, user_input, **kwargs):
        seen.append(kwargs.get("run_config"))
        return await real_run(agent, user_input, **kwargs)

    monkeypatch.setattr(Runner, "run", _spy)
    _stub_provider(monkeypatch, reject_first=False)
    await _call()

    assert len(seen) == 1
    run_config = seen[0]
    assert run_config is not None
    assert run_config.tracing_disabled is True
    assert run_config.trace_include_sensitive_data is False


async def test_harness_sees_an_export_when_the_fix_is_bypassed(monkeypatch, sink):
    """Control: with the in-code switch bypassed, the same call DOES start
    real spans, queue them and export the prompt, the input and the
    provider's answer to the recorder, so the assertions above are meaningful."""
    from agents import RunConfig

    monkeypatch.setattr(mod, "_disable_agents_sdk_tracing", lambda: None)
    monkeypatch.setattr(mod, "_untraced_run_config", lambda: RunConfig())
    _stub_provider(monkeypatch, reject_first=False)

    await _call()
    _flush()

    assert sink.delivered
    assert sink.enqueued
    assert sink.blocked == []
    assert len(sink.exports) >= 1
    assert all(e["url"].endswith("/v1/traces/ingest") for e in sink.exports)
    body = json.dumps([e["body"] for e in sink.exports])
    assert MARK_SYS in body and MARK_IN in body and MARK_OUT in body


_DYNAMIC_IMPORTERS = {"import_module", "__import__"}


def _is_agents_module(name: str) -> bool:
    return name == "agents" or name.startswith("agents.")


def _imports_agents(tree: ast.AST) -> bool:
    """Static ``import agents`` / ``from agents... import``, plus
    ``importlib.import_module("agents...")`` / ``__import__("agents...")`` with
    a string-literal name. It cannot see a module name built at runtime."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(_is_agents_module(a.name) for a in node.names):
                return True
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if _is_agents_module(node.module):
                return True
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            first = node.args[0]
            if (name in _DYNAMIC_IMPORTERS and isinstance(first, ast.Constant)
                    and isinstance(first.value, str) and _is_agents_module(first.value)):
                return True
    return False


def test_import_scan_sees_static_and_literal_dynamic_imports():
    hits = [
        "import agents", "import agents.tracing as t", "from agents import Runner",
        "from agents.tracing import trace", "import importlib\nimportlib.import_module('agents')",
        "from importlib import import_module\nimport_module('agents.run')",
        "__import__('agents')",
    ]
    misses = [
        "from .agents import x", "import agents_extra", "import_module('agents_extra')",
        "from backend.routes.agents import y", "import_module(name)",
    ]
    assert all(_imports_agents(ast.parse(src)) for src in hits)
    assert not any(_imports_agents(ast.parse(src)) for src in misses)


def _python_sources() -> list[Path]:
    """Git-tracked ``*.py`` files outside any ``tests`` directory.

    Tracked files only, so git-ignored local trees (virtualenvs under any
    name, a cloned SDK source, ``.worktrees``, notebooks) never count. Same
    approach and same fallback as ``tests/backend/test_plugins_extra_lockstep.py``:
    outside a git checkout (an sdist / packaged test run) the scan is skipped.
    A new file counts once it is ``git add``-ed (always true in CI)."""
    try:
        listed = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files", "-z", "--", "*.py"],
            capture_output=True, text=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout; cannot enumerate tracked files")
    return [
        REPO_ROOT / rel
        for rel in sorted(listed.split("\0"))
        if rel and "tests" not in Path(rel).parts
    ]


def test_the_adapter_is_the_only_app_module_importing_the_sdk():
    """Tracing is switched off in the adapter because it is the only place
    that imports ``agents``. A second importer could call ``Runner.run`` (or
    register a processor) without going through ``_disable_agents_sdk_tracing``.

    Scope: every git-tracked ``*.py`` outside a ``tests`` directory (src/,
    backend/, packages/, plugins/, scripts/, templates/, examples/,
    distributions/, the root conftest.py ...). Spikes such as
    ``scripts/spikes/smoke_gpt54_models.py`` import the adapter, not
    ``agents``, so they go through the switch.

    Not seen: module names built at runtime, and third-party plugins installed
    at runtime. Such a module could run the SDK before the first helper call
    disables tracing and would export its own runs' content (not the
    helper's). The next helper run stops new traces and spans from being
    created or reaching a processor it registered, but spans already queued in
    that processor are still exported by the processor's own thread."""
    importers = []
    for path in _python_sources():
        rel = path.relative_to(REPO_ROOT).as_posix()
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        except (SyntaxError, UnicodeDecodeError) as exc:
            pytest.fail(f"{rel}: cannot parse for the import scan ({type(exc).__name__}: {exc})")
        if _imports_agents(tree):
            importers.append(rel)
    assert importers == [ADAPTER.relative_to(REPO_ROOT).as_posix()]
