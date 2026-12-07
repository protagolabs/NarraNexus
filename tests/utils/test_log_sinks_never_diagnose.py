"""
@file_name: test_log_sinks_never_diagnose.py
@author: NetMind.AI
@date: 2026-12-07
@description: Every loguru sink the application adds must pass
``diagnose=False``.

With loguru's default ``diagnose=True``, ``logger.exception`` prints the
value of every local variable in every frame of the traceback. Helper
frames hold the model's reply (``raw_content``) and the user's input, so
one such sink would undo the redaction of helper failure logs (the
``[TIMED]`` wrapper logs exceptions with tracebacks).

Two ways a sink gets in, two checks:

- explicit ``logger.add(...)`` calls under src/, backend/, plugins/ and
  packages/ (tests excluded) must pass a literal ``diagnose=False``;
- loguru's own import-time stderr handler has ``diagnose=True``, so every
  module with a ``__main__`` block that imports loguru must replace it,
  by calling ``setup_logging`` or ``setup_stderr_logging``, or inline as
  ``logger.remove()`` plus ``logger.add(..., diagnose=False)`` (the web
  search runner, which must not import the platform's logging package).
  Developer demo blocks are listed by name with the reason. Not seen: a
  ``__main__`` module that imports no loguru itself but reaches it
  through what it imports or hands over to -- the ``xyz_agent_context``
  path shims (they hand over to mains this check covers), the
  ``narranexus`` CLI (its subcommands import platform modules that use
  loguru) and the browser installer (``browser/__main__`` hands over to
  ``_browser_impl/install.py``). The last two are run by hand in the
  user's own terminal; their output does not reach platform logs.

The executor and web search runner entrypoints are also run for real in
a subprocess, and an exception logged after their logging setup must not
show a frame local.
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _logger_add_calls() -> list[tuple[str, ast.Call]]:
    calls = []
    for base in ("src", "backend", "plugins", "packages"):
        for path in (ROOT / base).rglob("*.py"):
            if "tests" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "add"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "logger"
                ):
                    calls.append((f"{path.relative_to(ROOT)}:{node.lineno}", node))
    return calls


def _passes_diagnose_false(call: ast.Call) -> bool:
    return any(
        kw.arg == "diagnose" and isinstance(kw.value, ast.Constant) and kw.value.value is False
        for kw in call.keywords
    )


def test_the_scan_finds_the_known_sinks():
    places = [where for where, _ in _logger_add_calls()]
    assert any(p.startswith("src/narranexus/platform/utils/logging/_setup.py") for p in places)
    assert any(p.startswith("src/narranexus/platform/agent_runtime/executor_service.py") for p in places)


def test_every_application_log_sink_passes_diagnose_false():
    offenders = [where for where, call in _logger_add_calls() if not _passes_diagnose_false(call)]
    assert offenders == []


def test_the_check_rejects_a_sink_without_diagnose_false():
    """Control for the check above."""
    bad = ast.parse('logger.add("x.log", enqueue=True)').body[0].value
    good = ast.parse('logger.add("x.log", diagnose=False)').body[0].value
    assert not _passes_diagnose_false(bad)
    assert _passes_diagnose_false(good)


# -- loguru's import-time handler in process entrypoints ---------------------

_LOGGING_SETUP_CALLS = {"setup_logging", "setup_stderr_logging"}
_WEB_SEARCH_RUNNER = (
    "plugins/builtin.common_tools/src/narranexus_plugins/common_tools_module/"
    "_common_tools_impl/web_search_runner.py"
)

# Modules whose __main__ block is a developer demo, not a process anything
# launches; they keep loguru's default handler.
_DEVELOPER_DEMO_MAIN_BLOCKS = {
    "src/narranexus/platform/agent_runtime/agent_runtime.py": "runs a sample turn by hand",
    "src/narranexus/platform/utils/mcp_executor.py": "calls one MCP tool by hand",
    "plugins/builtin.awareness/src/narranexus_plugins/awareness_module/awareness_module.py": "creates tables by hand",
    "plugins/builtin.chat/src/narranexus_plugins/chat_module/chat_trigger.py": "parses a port and exits",
}


def _has_main_block(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and isinstance(node.test.left, ast.Name)
        and node.test.left.id == "__name__"
        for node in tree.body
    )


def _imports_loguru(tree: ast.Module) -> bool:
    return any(
        (isinstance(node, ast.ImportFrom) and node.module == "loguru")
        or (isinstance(node, ast.Import) and any(a.name == "loguru" for a in node.names))
        for node in ast.walk(tree)
    )


def _replaces_the_default_handler(tree: ast.Module) -> bool:
    removes = adds_without_locals = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name in _LOGGING_SETUP_CALLS:
                return True
            on_logger = isinstance(func, ast.Attribute) and getattr(func.value, "id", None) == "logger"
            removes |= on_logger and name == "remove"
            adds_without_locals |= on_logger and name == "add" and _passes_diagnose_false(node)
    return removes and adds_without_locals


def _loguru_entrypoints() -> dict[str, ast.Module]:
    found = {}
    for base in ("src", "backend", "plugins", "packages"):
        for path in (ROOT / base).rglob("*.py"):
            if "tests" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            if _has_main_block(tree) and _imports_loguru(tree):
                found[str(path.relative_to(ROOT))] = tree
    return found


def test_the_entrypoint_scan_finds_the_known_processes():
    found = set(_loguru_entrypoints())
    assert {
        "backend/main.py",
        "src/narranexus/platform/agent_runtime/executor_service.py",
        "src/narranexus/platform/services/model_sync_runner.py",
        "src/narranexus/platform/utils/db/sqlite_proxy_server.py",
        "plugins/builtin.frameworks.nexus_power/src/narranexus_plugins/frameworks_nexus_power/core/runner.py",
        _WEB_SEARCH_RUNNER,
    } <= found
    assert set(_DEVELOPER_DEMO_MAIN_BLOCKS) <= found


def test_every_process_entrypoint_replaces_loguru_default_handler():
    offenders = [
        where
        for where, tree in _loguru_entrypoints().items()
        if where not in _DEVELOPER_DEMO_MAIN_BLOCKS and not _replaces_the_default_handler(tree)
    ]
    assert offenders == []


def test_the_entrypoint_check_rejects_a_main_that_keeps_the_default_handler():
    """Control for the check above."""
    bad = ast.parse(textwrap.dedent("""
        from loguru import logger
        def main():
            logger.info("up")
        if __name__ == "__main__":
            main()
    """))
    good = ast.parse(textwrap.dedent("""
        from loguru import logger
        def main():
            from narranexus.platform.utils.logging import setup_stderr_logging
            setup_stderr_logging()
        if __name__ == "__main__":
            main()
    """))
    inline = ast.parse(textwrap.dedent("""
        def main():
            from loguru import logger
            logger.remove()
            logger.add(sys.stderr, diagnose=False)
        if __name__ == "__main__":
            main()
    """))
    remove_only = ast.parse(textwrap.dedent("""
        def main():
            from loguru import logger
            logger.remove()
            logger.add(sys.stderr)
        if __name__ == "__main__":
            main()
    """))
    assert _has_main_block(bad) and _imports_loguru(bad)
    assert not _replaces_the_default_handler(bad)
    assert _replaces_the_default_handler(good)
    assert _replaces_the_default_handler(inline)
    assert not _replaces_the_default_handler(remove_only)


# -- behaviour: no frame local reaches a sink --------------------------------

_LOG_AN_EXCEPTION = """
from loguru import logger

def _leak():
    local_value = "LOCAL" + "-SENTINEL"
    # diagnose annotates the names on the failing line with their values.
    raise RuntimeError("boom-marker" + local_value[:0])

try:
    _leak()
except RuntimeError:
    logger.exception("caught")
logger.remove()
"""


def _run(script: str, tmp_path: Path, **env: str) -> str:
    # A file, not ``-c``: loguru only shows source lines (and the values
    # diagnose annotates them with) when it can read the source.
    path = tmp_path / "entry.py"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(path)],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=tmp_path,
        env={**os.environ, **env},
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stderr


def test_loguru_default_handler_shows_frame_locals(tmp_path):
    """Control: without the setup the sentinel does reach stderr."""
    stderr = _run(_LOG_AN_EXCEPTION, tmp_path)
    assert "boom-marker" in stderr
    assert "LOCAL-SENTINEL" in stderr


def test_the_executor_entrypoint_logs_no_frame_locals(tmp_path):
    log_dir = tmp_path / "logs"
    script = textwrap.dedent("""
        import uvicorn
        uvicorn.run = lambda *args, **kwargs: None
        from narranexus.platform.agent_runtime import executor_service
        executor_service.main()
    """) + _LOG_AN_EXCEPTION
    stderr = _run(
        script, tmp_path,
        NX_EXECUTOR_LOG_DIR=str(log_dir),
        BASE_WORKING_PATH=str(tmp_path / "workspaces"),
    )
    files = list(log_dir.glob("executor_*.log"))
    assert len(files) == 1
    for text in (stderr, files[0].read_text(encoding="utf-8")):
        assert "boom-marker" in text
        assert "LOCAL-SENTINEL" not in text


@pytest.mark.parametrize("first", ["setup_stderr_logging", "setup_logging"])
def test_setup_stderr_logging_never_drops_setup_logging_sinks(tmp_path, first):
    """After setup_logging, setup_stderr_logging is a no-op: the file sink
    stays. Run in both orders."""
    log_dir = tmp_path / "logs"
    calls = (
        "setup_stderr_logging()\nsetup_logging('svc', log_dir=log_dir)\n"
        if first == "setup_stderr_logging"
        else "setup_logging('svc', log_dir=log_dir)\nsetup_stderr_logging()\n"
    )
    script = (
        "from pathlib import Path\n"
        "from narranexus.platform.utils.logging import setup_logging, setup_stderr_logging\n"
        f"log_dir = Path({str(log_dir)!r})\n" + calls + _LOG_AN_EXCEPTION
    )
    stderr = _run(script, tmp_path)
    files = list((log_dir / "svc").glob("svc_*.log"))
    assert len(files) == 1
    for text in (stderr, files[0].read_text(encoding="utf-8")):
        assert "boom-marker" in text
        assert "LOCAL-SENTINEL" not in text


def test_the_web_search_runner_logs_no_frame_locals(tmp_path):
    """The runner's stderr reaches the parent (and its error text) only on
    failure; stdout stays the JSON channel. Run its real setup, then log."""
    script = textwrap.dedent("""
        from narranexus_plugins.common_tools_module._common_tools_impl import web_search_runner
        web_search_runner._log_without_frame_locals()
    """) + _LOG_AN_EXCEPTION
    stderr = _run(script, tmp_path)
    assert "boom-marker" in stderr
    assert "LOCAL-SENTINEL" not in stderr


def test_the_web_search_runner_sets_up_logging_before_reading_stdin(tmp_path):
    """Bad input exits 1 with nothing on stdout, and the setup has already
    run (main calls it first): a log line after it carries no frame local."""
    path = tmp_path / "entry.py"
    path.write_text(textwrap.dedent("""
        import asyncio, io, sys
        from narranexus_plugins.common_tools_module._common_tools_impl import web_search_runner
        sys.stdin = io.StringIO("not json")
        code = asyncio.run(web_search_runner._main())
        assert code == web_search_runner.EXIT_BAD_INPUT, code
    """) + _LOG_AN_EXCEPTION, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(path)], capture_output=True, text=True, timeout=120, cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout == ""
    assert "boom-marker" in result.stderr
    assert "LOCAL-SENTINEL" not in result.stderr


@pytest.mark.parametrize(
    ("env", "stderr_none", "expect_output"),
    [
        pytest.param({}, False, True, id="default"),
        pytest.param({"LOGURU_AUTOINIT": "0"}, False, False, id="autoinit-off"),
        pytest.param({}, True, False, id="no-stderr"),
    ],
)
def test_setup_stderr_logging_follows_loguru_autoinit_condition(tmp_path, env, stderr_none, expect_output):
    """The default handler is always removed; the replacement is added only
    when loguru itself would have added one (stderr usable, autoinit on)."""
    script = (
        "import sys\n"
        "from loguru import logger\n"
        "from narranexus.platform.utils.logging import setup_stderr_logging\n"
        + ("sys.stderr = None\n" if stderr_none else "")
        + "setup_stderr_logging()\n"
        "sys.stderr = sys.__stderr__\n"
        "logger.warning('after-setup-marker')\n"
    )
    path = tmp_path / "entry.py"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(path)], capture_output=True, text=True, timeout=120, cwd=tmp_path,
        env={**os.environ, **env},
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert ("after-setup-marker" in result.stderr) is expect_output
