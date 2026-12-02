"""
@file_name: shell.py
@author: Bin Liang
@date: 2026-07-29
@description: Command execution — ``bash`` (v1), with ``bash_background``
and ``process`` seats (P3, schema-honest: ungated groups never list
them, they are never registered-but-dead).

The subprocess runs with the workspace as cwd and its own process
group; timeout kills the whole group (orphan subprocesses are a known
incident class). Output is size-capped keeping its head and its tail,
with an explicit marker for what was elided.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import os
import signal

from narranexus_plugins.frameworks_nexus_power.core.contracts.tooling import (
    ToolAnnotations,
    ToolContext,
    ToolResult,
    ToolSpec,
)

_DEFAULT_TIMEOUT_S = 120
_MAX_TIMEOUT_S = 600

#: Host variables the agent's shell inherits. An ALLOWLIST, because the
#: obvious `{**os.environ}` hands the model every credential the host
#: process happens to hold — provider keys, DB password, master secret —
#: and one `env` reads them all (2026-07-29 review; iron rule #20 draws
#: the line at scoped credentials). These entries are what makes a shell
#: a working shell rather than what makes it privileged: without PATH
#: nothing resolves, without HOME git and every CLI misbehave, without
#: the locale set output mangles non-ASCII.
#:
#: The turn's OWN scoped values arrive separately via ``ctx.extra_env``
#: and are meant to be there. Anything an agent legitimately needs is
#: added here deliberately, one name at a time.
_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "TZ",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
)


def _shell_env(ctx: ToolContext) -> dict[str, str]:
    """The environment the agent's shell actually gets."""
    env = {k: os.environ[k] for k in _ENV_ALLOWLIST if k in os.environ}
    env.setdefault("PATH", os.defpath)
    env.update(ctx.extra_env)
    return env


#: Ceiling on the command output one call returns. It bounds the BYTES
#: THE COMMAND WROTE that are kept, the elision marker included in the
#: budget. The rendered text has at most this many characters, always;
#: for valid UTF-8 it is also at most this many bytes. Output that is not
#: valid UTF-8 renders at most one U+FFFD (3 bytes encoded) per
#: undecodable byte, so its encoded size can reach 3x the ceiling — as
#: on dev, which capped characters. So this is not a payload ceiling for
#: non-UTF-8 output.
#:
#: Intent: a token budget, about 15K tokens of ASCII output. Bytes rather
#: than characters because the capture can then be bounded before
#: decoding, and bytes track token cost more closely. CJK text takes
#: about 3 bytes a character, so CJK-heavy output keeps about a third as
#: many characters as under the old 60_000-character cap. The exit-code
#: line is appended after the output, and on failure ``as_text`` puts the
#: ERROR line in front of it.
_MAX_OUTPUT_BYTES = 60_000
_ELISION = (
    "\n[{elided} of {total} bytes elided from the middle; redirect the "
    "output to a file and read it in parts to see all of it]\n"
)
_READ_CHUNK_BYTES = 65_536
#: Largest count the marker is sized for when checking a limit (20 digits
#: covers any byte count a process can produce).
_MAX_COUNT = 10**20 - 1
#: After a timeout kill, how long to keep reading what is still in the
#: pipe. The group kill normally closes it at once; this only bounds the
#: wait when a process outside the group (it called setsid) holds it.
_DRAIN_AFTER_KILL_S = 0.5


def specs() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="bash",
            description=(
                "Run a shell command in the workspace (cwd is the workspace "
                "root). Returns combined stdout/stderr and the exit code. "
                f"Default timeout {_DEFAULT_TIMEOUT_S}s (max {_MAX_TIMEOUT_S}s); "
                "on timeout the whole process group is terminated."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout_s": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": _MAX_TIMEOUT_S,
                    },
                },
                "required": ["command"],
            },
            annotations=ToolAnnotations(destructive=True),
        ),
    ]


async def bash(call_id: str, args: dict, ctx: ToolContext) -> ToolResult:
    command = str(args.get("command", "")).strip()
    if not command:
        return ToolResult(call_id=call_id, ok=False, error="empty command")
    timeout = min(int(args.get("timeout_s") or _DEFAULT_TIMEOUT_S), _MAX_TIMEOUT_S)
    env = _shell_env(ctx)

    process = await asyncio.create_subprocess_shell(
        command,
        cwd=ctx.workspace,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,  # own process group → clean group kill
    )
    capture = _OutputCapture()
    try:
        await asyncio.wait_for(_collect(process, capture), timeout=timeout)
    except asyncio.TimeoutError:
        _kill_group(process.pid)
        # What the command printed before the kill is often why it hung.
        # Best effort: a drain that times out or hits a pipe error must not
        # cost the timeout reason and the output already captured.
        with contextlib.suppress(asyncio.TimeoutError, OSError):
            await asyncio.wait_for(_read_into(process, capture), _DRAIN_AFTER_KILL_S)
        await process.wait()
        return ToolResult(
            call_id=call_id,
            ok=False,
            content=capture.render(),
            error=f"command timed out after {timeout}s (process group terminated)",
        )

    text = capture.render()
    body = f"{text}\n[exit code: {process.returncode}]" if text else f"[exit code: {process.returncode}]"
    return ToolResult(call_id=call_id, ok=process.returncode == 0, content=body,
                      error=None if process.returncode == 0 else f"exit code {process.returncode}")


async def _read_into(process: asyncio.subprocess.Process, capture: "_OutputCapture") -> None:
    stream = process.stdout
    if stream is not None:
        while chunk := await stream.read(_READ_CHUNK_BYTES):
            capture.feed(chunk)


async def _collect(process: asyncio.subprocess.Process, capture: "_OutputCapture") -> None:
    """Read the merged output until EOF, then reap. Bytes land in
    ``capture`` as they arrive, so a timeout that cancels this still
    leaves everything read so far."""
    await _read_into(process, capture)
    await process.wait()


class _OutputCapture:
    """The output's head and a rolling tail — never the whole stream.

    Memory does not grow with the output: between reads it holds at most
    twice the ceiling, however much a command prints, and the byte count
    stays exact. Bytes are decoded only once, at render time, so a
    character split across reads stays whole; a character cut by the
    head/tail seam is dropped whole and counted as elided, never turned
    into U+FFFD.

    Both ends matter: the head says what ran, the tail is where a failing
    build or test run prints its error.
    """

    def __init__(self, limit: int = _MAX_OUTPUT_BYTES) -> None:
        if limit <= len(_ELISION.format(elided=_MAX_COUNT, total=_MAX_COUNT)):
            # A limit the marker alone can fill would render past it.
            raise ValueError(f"output limit {limit} leaves no room for the elision marker")
        self._limit = limit
        self._head = bytearray()
        self._tail = bytearray()
        self.total = 0

    @property
    def held_bytes(self) -> int:
        """Bytes currently kept in memory (head plus rolling tail)."""
        return len(self._head) + len(self._tail)

    def feed(self, chunk: bytes) -> None:
        self.total += len(chunk)
        room = self._limit - len(self._head)
        if room > 0:
            self._head += chunk[:room]
            chunk = chunk[room:]
        if chunk:
            self._tail += chunk
            del self._tail[: -self._limit]

    def render(self) -> str:
        """The output text: at most ``limit`` characters, always (each
        decoded character consumes at least one kept byte, and the marker
        is ASCII and inside the budget). For valid UTF-8 that is also at
        most ``limit`` bytes; output that is not valid UTF-8 shows at most
        one U+FFFD per undecodable byte, so its encoded size can reach 3x
        ``limit``."""
        if self.total <= self._limit:
            return bytes(self._head).decode("utf-8", errors="replace")
        # Sized with ``elided=total``: the real count has no more digits.
        budget = self._limit - len(_ELISION.format(elided=self.total, total=self.total))
        # Not ``final``: the decoder holds back a sequence the cut left
        # unfinished, and those held bytes count as elided.
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        head_text = decoder.decode(bytes(self._head[: budget // 2]))
        head_kept = budget // 2 - len(decoder.getstate()[0])
        tail = _complete_suffix((bytes(self._head) + bytes(self._tail))[-(budget - budget // 2):])
        notice = _ELISION.format(elided=self.total - head_kept - len(tail), total=self.total)
        return head_text + notice + tail.decode("utf-8", errors="replace")


def _complete_suffix(data: bytes) -> bytes:
    """``data`` without the continuation bytes its cut start begins with
    (in output that is not UTF-8, up to three stray bytes there go the
    same way, counted as elided)."""
    start = 0
    while start < min(3, len(data)) and 0x80 <= data[start] < 0xC0:
        start += 1
    return data[start:]


def _kill_group(pid: int) -> None:
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


HANDLERS = {"bash": bash}
