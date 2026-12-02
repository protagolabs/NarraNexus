"""
@file_name: test_failed_tool_output.py
@author: Bin Liang
@date: 2026-12-02
@description: A failed tool call still shows its output to the model.

Runs the real loop with a scripted model over the real dispatcher and the
real builtin ``bash`` tool, and reads what the NEXT model request carries
in its tool message: a non-zero exit, a timeout and a killed command all
keep the command's output next to the error line; a long output, failed
or successful, keeps its beginning and its end within the same ceiling
(on the bytes the command wrote; the text is bounded in characters, and
output that is not valid UTF-8 can encode past the ceiling), with an exact
elided count and bounded memory however much the command prints. A pipe
error while draining after a timeout kill keeps the timeout and output. Guards pin what must not move: ``as_text()`` of a success
is byte-identical to the old format (as is a bash output under the
ceiling — over it, the format is deliberately head + marker + tail), a
failure without content is still the bare error line, and an MCP
``isError`` result (text already in the error) is shown once.
"""

import re
import shutil
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult, TextContent

from narranexus.contracts.agent_events import ITEM_TYPE_TOOL_CALL_OUTPUT
from narranexus_plugins.frameworks_nexus_power.core.assembly import LoopAssembly
from narranexus_plugins.frameworks_nexus_power.core.contracts.events import (
    TYPE_TOOL_RESULT,
    Usage,
)
from narranexus_plugins.frameworks_nexus_power.core.contracts.model import (
    ModelEvent,
    ModelParams,
    ProviderProfile,
)
from narranexus_plugins.frameworks_nexus_power.core.contracts.tooling import (
    ToolContext,
    ToolResult,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.event_adapter import (
    LegacyEventAdapter,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.harness.expression import (
    ExpressionContract,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.loop import (
    NexusPowerLoop,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.modeling.compaction import (
    ToolResultPruner,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.modeling.projector import (
    PassthroughProjector,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.session.error_classifier import (
    DefaultErrorClassifier,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.session.event_log import (
    NullEventLogWriter,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.session.turn_ledger import (
    TurnLedger,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.tooling.builtin import (
    BuiltinToolset,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.tooling.builtin import (
    shell as shell_module,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.tooling.builtin.shell import (
    _MAX_OUTPUT_BYTES,
    _OutputCapture,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.tooling.dispatcher import (
    ToolDispatcher,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.tooling.mcp_channel import (
    McpToolChannel,
)
from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.tooling.policy import (
    DisallowedToolsLayer,
    PolicyEngine,
    ShellConfinementLayer,
    WorkspaceConfinementLayer,
)


class _ScriptedModel:
    """Calls one tool, then ends the turn; records every request."""

    def __init__(self, tool_name: str, args: dict) -> None:
        self.profile = ProviderProfile(name="fake", context_window=1_000_000)
        self.requests = []
        self._steps = [
            [
                ModelEvent(kind="tool_use", content_index=0, payload={
                    "call_id": "c1", "tool_name": tool_name, "args": args}),
                ModelEvent(kind="done", payload={
                    "stop_reason": "tool_use", "usage": Usage(input_tokens=1, output_tokens=1)}),
            ],
            [
                ModelEvent(kind="text_delta", payload={"text": "ok"}),
                ModelEvent(kind="done", payload={
                    "stop_reason": "end_turn", "usage": Usage(input_tokens=1, output_tokens=1)}),
            ],
        ]

    def estimate_cost_usd(self, usage, model):
        return 0.0

    async def stream_step(self, request):
        self.requests.append(request)
        for event in self._steps.pop(0):
            yield event


class _NeverCancelled:
    def requested(self):
        return False


async def _turn(tools, tool_name: str, args: dict):
    """Run one turn; return (tool message the model saw next, UI item)."""
    model = _ScriptedModel(tool_name, args)
    assembly = LoopAssembly(
        model=model,
        tools=tools,
        projector=PassthroughProjector([{"role": "user", "content": "hi"}]),
        log=NullEventLogWriter(),
        cancel=_NeverCancelled(),
        expression=ExpressionContract(frozenset()),
        errors=DefaultErrorClassifier(),
        compaction=ToolResultPruner(),
        params=ModelParams(model="fake-model"),
    )
    events = [e async for e in NexusPowerLoop(assembly, TurnLedger("t1")).run_turn()]
    [tool_message] = [m for m in model.requests[1].messages if m["role"] == "tool"]
    [result_event] = [e for e in events if e.type == TYPE_TOOL_RESULT]
    [ui] = LegacyEventAdapter().translate(result_event)
    assert ui["item"]["type"] == ITEM_TYPE_TOOL_CALL_OUTPUT
    return tool_message["content"], ui["item"]


def _shell_dispatcher(workspace) -> ToolDispatcher:
    ctx = ToolContext(agent_id="a1", workspace=str(workspace))
    return ToolDispatcher(
        (BuiltinToolset(ctx, enabled_groups=frozenset({"shell"})),),
        policy=PolicyEngine(
            (DisallowedToolsLayer(), WorkspaceConfinementLayer(), ShellConfinementLayer())
        ),
        ctx=ctx,
    )


async def _bash(workspace, command: str, **extra):
    return await _turn(_shell_dispatcher(workspace), "bash", {"command": command, **extra})


# ---- a failed bash call keeps its output -------------------------------


@pytest.mark.asyncio
async def test_nonzero_exit_shows_the_output_and_the_exit_code(tmp_path):
    seen, ui = await _bash(
        tmp_path,
        "echo 'src/a.c:3: error: expected ;'; echo 'FAILED test_x' >&2; exit 1",
    )
    assert seen == (
        "ERROR: exit code 1\n"
        "src/a.c:3: error: expected ;\nFAILED test_x\n"
        "\n[exit code: 1]"
    )
    # The UI row shows what the model saw, still marked failed.
    assert ui["output"] == seen and ui["status"] == "failed"


@pytest.mark.asyncio
async def test_killed_command_shows_what_it_printed_before_dying(tmp_path):
    seen, _ = await _bash(tmp_path, "echo 'before kill'; kill -9 $$")
    assert seen.startswith("ERROR: exit code -9\n")
    assert "before kill" in seen


@pytest.mark.asyncio
async def test_timeout_keeps_the_output_produced_before_the_kill(tmp_path):
    # 2s, not 1: the echo must land before the deadline even on a loaded
    # runner (bash start-up is milliseconds; the margin is for scheduling).
    seen, ui = await _bash(
        tmp_path, "echo 'started, partial log line'; exec sleep 30", timeout_s=2
    )
    assert seen == (
        "ERROR: command timed out after 2s (process group terminated)\n"
        "started, partial log line\n"
    )
    assert ui["status"] == "failed"


@pytest.mark.skipif(shutil.which("setsid") is None, reason="needs setsid (util-linux)")
@pytest.mark.asyncio
async def test_timeout_drain_is_bounded_when_a_detached_process_holds_the_pipe(tmp_path):
    """A ``setsid`` child escapes the group kill and keeps stdout open;
    the post-kill drain must give up instead of waiting for it."""
    started = time.monotonic()
    seen, _ = await _bash(
        tmp_path, "setsid sleep 5 & echo 'before the hang'; exec sleep 30", timeout_s=2
    )
    assert time.monotonic() - started < 4.5
    assert seen == (
        "ERROR: command timed out after 2s (process group terminated)\n"
        "before the hang\n"
    )


@pytest.mark.asyncio
async def test_a_pipe_error_during_the_drain_keeps_the_timeout_and_the_output(tmp_path, monkeypatch):
    """The post-kill drain is best effort: an OSError there must not turn
    the result into a bare channel failure that loses both."""
    real_read_into = shell_module._read_into
    calls = []

    async def drain_fails(process, capture):
        calls.append(None)
        if len(calls) == 1:  # the main read: real
            return await real_read_into(process, capture)
        raise OSError("pipe reset")  # the drain after the kill

    monkeypatch.setattr(shell_module, "_read_into", drain_fails)
    seen, _ = await _bash(tmp_path, "echo 'before the reset'; exec sleep 30", timeout_s=2)
    assert len(calls) == 2
    assert seen == (
        "ERROR: command timed out after 2s (process group terminated)\n"
        "before the reset\n"
    )


@pytest.mark.asyncio
async def test_timeout_with_no_output_is_the_bare_error_line(tmp_path):
    seen, _ = await _bash(tmp_path, "sleep 5", timeout_s=1)
    assert seen == "ERROR: command timed out after 1s (process group terminated)"


# ---- long output keeps its head and its tail ---------------------------


@pytest.mark.asyncio
async def test_long_output_keeps_the_last_lines_within_the_ceiling(tmp_path):
    seen, _ = await _bash(
        tmp_path,
        "echo 'FIRST LINE'; seq -f 'noise line %g' 0 19999; echo 'FINAL ERROR: boom'; exit 2",
    )

    head, sep, output = seen.partition("\n")
    assert head == "ERROR: exit code 2" and sep
    output, exit_line = output.rsplit("\n", 1)
    assert exit_line == "[exit code: 2]"
    assert len(output) <= _MAX_OUTPUT_BYTES

    [notice] = list(re.finditer(r"\n\[(\d+) of (\d+) bytes elided[^\]]*\]\n", output))
    kept_head, kept_tail = output[: notice.start()], output[notice.end():]
    elided, total = int(notice.group(1)), int(notice.group(2))
    produced = len("FIRST LINE\n") + sum(
        len(f"noise line {i}\n") for i in range(20000)) + len("FINAL ERROR: boom\n")
    assert total == produced
    assert len(kept_head) + elided + len(kept_tail) == produced
    assert kept_head.startswith("FIRST LINE\nnoise line 0\n")
    assert kept_tail.endswith("noise line 19999\nFINAL ERROR: boom\n")


@pytest.mark.asyncio
async def test_successful_long_output_keeps_head_and_tail_too(tmp_path):
    """The cap does not look at the exit code: a passing build's summary
    is at its end just like a failing one's error."""
    seen, ui = await _bash(
        tmp_path, "echo 'FIRST LINE'; seq -f 'noise line %g' 0 19999; echo 'ALL PASSED'",
    )
    output, exit_line = seen.rsplit("\n", 1)
    assert exit_line == "[exit code: 0]" and ui["status"] == "completed"
    assert len(output.encode()) <= _MAX_OUTPUT_BYTES
    assert output.startswith("FIRST LINE\nnoise line 0\n")
    assert output.endswith("noise line 19999\nALL PASSED\n")
    assert re.search(r"\n\[\d+ of \d+ bytes elided from the middle; ", output)


@pytest.mark.asyncio
async def test_output_far_beyond_the_ceiling_keeps_an_exact_count(tmp_path):
    total = 5_000_000
    seen, _ = await _bash(tmp_path, f"yes x | head -c {total}")
    output = seen.rsplit("\n", 1)[0]
    assert len(output.encode()) <= _MAX_OUTPUT_BYTES
    [notice] = list(re.finditer(r"\n\[(\d+) of (\d+) bytes elided[^\]]*\]\n", output))
    kept = len(output[: notice.start()].encode()) + len(output[notice.end():].encode())
    assert int(notice.group(2)) == total
    assert kept + int(notice.group(1)) == total


def test_capture_memory_is_bounded_by_the_ceiling():
    capture = _OutputCapture(limit=1_000)
    for i in range(10_000):
        capture.feed(bytes([65 + i % 26]) * 977)
        assert capture.held_bytes <= 2_000
    assert capture.total == 10_000 * 977
    text = capture.render()
    assert len(text.encode()) <= 1_000
    assert text.startswith("A" * 400) and text.endswith(chr(65 + 9_999 % 26) * 400)


def test_a_limit_the_marker_alone_fills_is_rejected():
    with pytest.raises(ValueError):
        _OutputCapture(limit=100)
    _OutputCapture(limit=400)  # the smallest limit the seam tests use


def test_a_character_split_across_reads_is_not_mangled():
    data = ("é" * 300 + "ü€😀" * 50).encode()
    capture = _OutputCapture(limit=10_000)
    for i in range(0, len(data), 7):  # odd chunk size: splits characters
        capture.feed(data[i:i + 7])
    assert capture.render() == data.decode()


def test_the_head_tail_seams_drop_cut_characters_whole():
    data = ("é" * 2_000 + "😀" * 2_000).encode()
    for limit in range(400, 420):  # every seam alignment
        capture = _OutputCapture(limit=limit)
        for i in range(0, len(data), 5):
            capture.feed(data[i:i + 5])
        text = capture.render()
        assert "\ufffd" not in text
        assert len(text.encode()) <= limit
        [notice] = list(re.finditer(r"\n\[(\d+) of (\d+) bytes elided[^\]]*\]\n", text))
        kept = len(text[: notice.start()].encode()) + len(text[notice.end():].encode())
        assert kept + int(notice.group(1)) == len(data) == int(notice.group(2))
        assert text[: notice.start()].strip("é") == "" and text[notice.end():].strip("😀") == ""


# ---- output that is not valid UTF-8 -------------------------------------
#
# The ceiling bounds kept BYTES of what the command wrote; the rendered
# text is bounded in CHARACTERS. Undecodable bytes become U+FFFD (3 bytes
# encoded), so for such output the encoded text can exceed the ceiling.

_NOTICE = re.compile(r"\n\[(\d+) of (\d+) bytes elided[^\]]*\]\n")


def _render(data: bytes, limit: int, step: int = 7) -> str:
    capture = _OutputCapture(limit=limit)
    for i in range(0, len(data), step):
        capture.feed(data[i:i + step])
    return capture.render()


def _split(text: str) -> tuple[str, int, int, str]:
    [notice] = list(_NOTICE.finditer(text))
    return text[: notice.start()], int(notice.group(1)), int(notice.group(2)), text[notice.end():]


def _raw_prefix_len(data: bytes, head: str) -> int:
    """How many leading bytes of ``data`` decode to exactly ``head``."""
    [k] = [k for k in range(len(head), min(len(data), 4 * len(head)) + 1)
           if data[:k].decode("utf-8", errors="replace") == head]
    return k


def _raw_suffix_len(data: bytes, tail: str) -> int:
    """How many trailing bytes of ``data`` decode to exactly ``tail``."""
    [m] = [m for m in range(len(tail), min(len(data), 4 * len(tail)) + 1)
           if data[len(data) - m:].decode("utf-8", errors="replace") == tail]
    return m


def test_invalid_bytes_under_the_limit_are_char_bounded_not_byte_bounded():
    limit = 1_000
    text = _render(bytes([0x80]) * limit, limit)  # exactly at the limit: no cut
    assert text == "\ufffd" * limit
    assert len(text) == limit
    assert len(text.encode()) == 3 * limit  # locked: not a payload ceiling


def test_invalid_bytes_over_the_limit_keep_exact_raw_byte_accounting():
    limit = 1_000
    data = bytes([0x80]) * 50_000
    text = _render(data, limit)
    head, elided, total, tail = _split(text)
    assert len(text) <= limit
    assert set(head) == {"\ufffd"} and set(tail) == {"\ufffd"}
    # A lone continuation byte decodes to exactly one U+FFFD, so the kept
    # raw bytes can be counted from the text.
    assert len(head) + elided + len(tail) == total == len(data)
    kept_chars = len(head) + len(tail)
    assert len(text.encode()) == 3 * kept_chars + (len(text) - kept_chars)
    assert len(text.encode()) > limit


def test_gbk_output_on_both_paths():
    gbk = ("编译失败：第 3 行缺少分号。" * 400).encode("gbk")
    limit = 1_000
    for data in (gbk[:limit], gbk[:limit - 1], gbk):
        text = _render(data, limit)
        assert len(text) <= limit
        assert len(text.encode()) <= 3 * limit
        if len(data) <= limit:
            assert text == data.decode("utf-8", errors="replace")
            continue
        head, elided, total, tail = _split(text)
        assert total == len(data)
        assert _raw_prefix_len(data, head) + elided + _raw_suffix_len(data, tail) == total


def test_literal_replacement_characters_in_valid_output_are_kept():
    """U+FFFD that the command itself printed (valid UTF-8, EF BF BD) is
    content, not seam residue: it survives on both sides of the cut."""
    text = "ok \ufffd é 😀\n" * 3_000
    data = text.encode()
    for limit in range(400, 420):
        out = _render(data, limit, step=5)
        head, elided, total, tail = _split(out)
        assert len(out.encode()) <= limit
        assert text.startswith(head) and text.endswith(tail)
        assert "\ufffd" in head and "\ufffd" in tail
        assert len(head.encode()) + elided + len(tail.encode()) == total == len(data)


@pytest.mark.asyncio
async def test_output_at_the_ceiling_is_untouched(tmp_path):
    body = "x" * (_MAX_OUTPUT_BYTES - 1)  # + the newline echo adds = the ceiling
    (tmp_path / "exact.txt").write_text(body + "\n")
    seen, _ = await _bash(tmp_path, "cat exact.txt")
    assert seen == f"{body}\n\n[exit code: 0]"


# ---- guards: what must not change --------------------------------------


@pytest.mark.asyncio
async def test_successful_result_is_byte_identical_to_the_old_format(tmp_path):
    seen, ui = await _bash(tmp_path, "echo hi")
    assert seen == "hi\n\n[exit code: 0]"
    assert ui["output"] == seen and ui["status"] == "completed"


def test_success_as_text_is_unchanged_for_every_content_shape():
    """The pre-change formula, applied literally: str passes through,
    anything else is compact JSON (``None`` included)."""
    assert ToolResult(call_id="c", ok=True, content="plain").as_text() == "plain"
    assert ToolResult(call_id="c", ok=True, content="").as_text() == ""
    assert ToolResult(call_id="c", ok=True, content={"a": "é", "n": 1}).as_text() == '{"a": "é", "n": 1}'
    assert ToolResult(call_id="c", ok=True, content=None).as_text() == "null"
    # A stray error string on a SUCCESS never leaks into the text.
    assert ToolResult(call_id="c", ok=True, content="x", error="ignored").as_text() == "x"


def test_failure_without_content_is_the_bare_error_line():
    assert ToolResult(call_id="c", ok=False, error="denied: no").as_text() == "ERROR: denied: no"
    assert ToolResult(call_id="c", ok=False).as_text() == "ERROR: tool failed"
    assert ToolResult(call_id="c", ok=False, error="e", content="").as_text() == "ERROR: e"


def test_failure_with_structured_content_renders_it_as_json():
    result = ToolResult(call_id="c", ok=False, error="rejected", content={"field": "x"})
    assert result.as_text() == 'ERROR: rejected\n{"field": "x"}'


@pytest.mark.asyncio
async def test_mcp_is_error_text_is_shown_exactly_once(tmp_path):
    channel = McpToolChannel({})
    channel._sessions["ext"] = SimpleNamespace(call_tool=AsyncMock(return_value=CallToolResult(
        isError=True, content=[TextContent(type="text", text="quota exceeded: retry after 60s")],
    )))
    channel._register_tools("ext", [SimpleNamespace(
        name="fetch", description="", inputSchema={"type": "object"}, annotations=None,
    )])
    ctx = ToolContext(agent_id="a1", workspace=str(tmp_path))
    dispatcher = ToolDispatcher((channel,), policy=PolicyEngine((DisallowedToolsLayer(),)), ctx=ctx)
    seen, ui = await _turn(dispatcher, "mcp__ext__fetch", {})
    assert seen == "ERROR: quota exceeded: retry after 60s"
    assert ui["status"] == "failed"
