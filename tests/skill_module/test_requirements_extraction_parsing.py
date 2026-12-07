"""
@file_name: test_requirements_extraction_parsing.py
@author: Bin Liang
@date: 2026-12-06
@description: _extract_requirements_via_llm parses the helper reply with the
shared lenient policy (``parse_helper_reply``): the answer after an example
object wins, fences are skipped, a trailing object without the env/bins keys
does not replace the answer, and a reply cut off by the 256-token cap updates
nothing.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from narranexus.platform.settings import settings
from narranexus_plugins.skill_module import routes
from narranexus_plugins.skill_module.skill_module import SkillModule

_ANSWER = '{"env": ["REAL_KEY"], "bins": ["realbin"]}'


@pytest.fixture
def run(tmp_path, monkeypatch):
    class _Cfg:
        api_key = "k"

    monkeypatch.setattr("narranexus.platform.agent_framework.api_config.openai_config", _Cfg())
    monkeypatch.setattr(settings, "base_working_path", str(tmp_path))
    sm = SkillModule(agent_id="agent_a", user_id="u1")
    own = sm.skills_dir / "s"
    own.mkdir(parents=True)
    (own / "SKILL.md").write_text("mine", encoding="utf-8")
    updates: list[tuple] = []
    monkeypatch.setattr(
        SkillModule, "update_requirements",
        lambda self, name, env, bins: updates.append((name, env, bins)),
    )

    async def _run(reply: str) -> list[tuple]:
        msg = MagicMock()
        msg.content = reply
        resp = MagicMock()
        resp.choices = [MagicMock(message=msg)]
        client = MagicMock()
        client.chat.completions.create = AsyncMock(return_value=resp)
        monkeypatch.setattr(
            "narranexus.platform.agent_framework.adapters.openai_agents.build_helper_openai_client",
            lambda cfg: client,
        )
        await routes._extract_requirements_via_llm(sm, "s", str(own))
        return updates

    return _run


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(_ANSWER, id="plain"),
        pytest.param("```json\n" + _ANSWER + "\n```", id="fenced"),
        pytest.param('Format: {"env": ["VAR_NAME_1"], "bins": ["binary1"]}\nAnswer: ' + _ANSWER, id="example-then-answer"),
        pytest.param(_ANSWER + '\n{"note": "done"}', id="answer-then-status-object"),
    ],
)
async def test_answer_is_extracted(run, reply):
    assert await run(reply) == [("s", ["REAL_KEY"], ["realbin"])]


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param('{"env": ["REAL_KEY", "OTHER', id="truncated"),
        pytest.param('Format: {"env": ["VAR_NAME_1"], "bins": []}\nAnswer: {"env": ["REAL_', id="example-then-truncated"),
        pytest.param('[["REAL_KEY"]]', id="array"),
        pytest.param('{"env": "REAL_KEY"}', id="env-not-a-list"),
        pytest.param("no json", id="prose"),
    ],
)
async def test_nothing_is_updated(run, reply):
    assert await run(reply) == []


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        pytest.param("no json", "no JSON object found in the response", id="no-json"),
        pytest.param('{"note": "done"}', "no JSON object with the expected fields found in the response", id="no-expected-fields"),
    ],
)
async def test_the_warning_names_the_reason(run, reply, reason):
    from loguru import logger

    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="WARNING")
    try:
        assert await run(reply) == []
    finally:
        logger.remove(sink)
    assert any(f"found no answer ({reason})" in ln for ln in lines)
