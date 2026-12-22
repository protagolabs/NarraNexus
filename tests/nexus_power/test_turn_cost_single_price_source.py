"""
@file_name: test_turn_cost_single_price_source.py
@author: Bin Liang
@date: 2026-12-02
@description: A NexusPower turn's cost record is priced by the platform's
own price table, the same path every other framework's turn takes.

The runner process pins litellm's bundled price map (no network fetch from
the executor), while the platform process prices off the maintained remote
map. When the loop priced its own turn, the platform preferred that figure
over its own, so the ledger used the bundled map for NexusPower and the
remote map for everything else: DeepSeek-V4-Pro at $0.435/$0.87 per 1M
instead of $1.32/$3.96. These tests run the real loop, the real legacy event
adapter, the real ResponseProcessor / ExecutionState and the real
``record_cost`` against a real SQLite schema; only the model provider and
the two price tables are stand-ins.
"""

import dataclasses
import json
from types import SimpleNamespace

import pytest

from narranexus.contracts.agent_events import DATA_TYPE_DONE
from narranexus.platform.agent_framework.loop.output_transfer import (
    _convert_result_to_stream_event,
)
from narranexus.platform.agent_runtime.execution_state import ExecutionState
from narranexus.platform.agent_runtime.response_processor import ResponseProcessor
from narranexus.platform.utils import model_pricing
from narranexus.platform.utils.cost_tracker import record_cost
from narranexus_plugins.frameworks_nexus_power.core.assembly import LoopAssembly
from narranexus_plugins.frameworks_nexus_power.core.contracts.events import (
    TYPE_TURN_DONE,
    Usage,
)
from narranexus_plugins.frameworks_nexus_power.core.contracts.model import (
    ModelEvent,
    ModelParams,
    ProviderProfile,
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

DEEPSEEK = "deepseek-ai/DeepSeek-V4-Pro"
NEW_MODEL = "anthropic/claude-new-model"
RETIRED = "claude-retired-model"
UNKNOWN = "nobody/knows-this-model"

# The platform process's table (litellm's remote map, which matches the
# gateway's models.json for DeepSeek-V4-Pro).
_PLATFORM_TABLE = {
    "deepseek-v4-pro": {
        "input_cost_per_token": 1.32e-06,
        "output_cost_per_token": 3.96e-06,
        "cache_read_input_token_cost": 4.4e-08,
        "cache_creation_input_token_cost": 0.0,
    },
    "claude-new-model": {
        "input_cost_per_token": 5e-06,
        "output_cost_per_token": 2.5e-05,
        "cache_read_input_token_cost": 5e-07,
        "cache_creation_input_token_cost": 6.25e-06,
    },
}

# The runner process's table (litellm's bundled map in the pinned version):
# DeepSeek-V4-Pro at a stale rate, the new model absent, and a model the
# remote map has since dropped.
_RUNNER_TABLE = {
    "deepseek-v4-pro": (4.35e-07, 8.7e-07),
    "claude-retired-model": (1.5e-05, 7.5e-05),
}

USAGE = Usage(
    input_tokens=1_000,
    output_tokens=200,
    cache_read_tokens=50_000,
    cache_creation_tokens=0,
)


class RunnerPricedModel:
    """Scripted provider that still offers a runner-side price.

    ``estimate_cost_usd`` stands in for the runner process pricing off its
    own (bundled) table. The platform must not take that figure.
    """

    def __init__(self):
        self.profile = ProviderProfile(name="fake", context_window=100_000)

    def estimate_cost_usd(self, usage, model):
        rates = _RUNNER_TABLE.get(model.split("/")[-1].lower())
        if rates is None:
            return None
        return usage.input_tokens * rates[0] + usage.output_tokens * rates[1]

    async def stream_step(self, request):
        yield ModelEvent(kind="text_delta", payload={"text": "done"})
        yield ModelEvent(kind="done", payload={"stop_reason": "end_turn", "usage": USAGE})


class NoTools:
    def visible_tools(self):
        return []

    def model_tools(self):
        return []

    def spec_for(self, name):
        return None

    async def execute(self, call):  # pragma: no cover - no tools offered
        raise AssertionError("no tool should run")


class NeverCancelled:
    def requested(self):
        return False


@pytest.fixture
def platform_table(monkeypatch):
    model_pricing.reset_cache_for_tests()
    monkeypatch.setattr(
        model_pricing, "_load_litellm_table", lambda: dict(_PLATFORM_TABLE)
    )
    yield
    model_pricing.reset_cache_for_tests()


@pytest.fixture
async def db(tmp_path):
    from narranexus.platform.utils.db.db_backend_sqlite import SQLiteBackend
    from narranexus.platform.utils.db.schema_registry import auto_migrate

    backend = SQLiteBackend(str(tmp_path / "cost.db"))
    await backend.initialize()
    await auto_migrate(backend)
    yield backend
    await backend.close()


async def _loop_events(model_id):
    """Run one real loop turn; return its typed events."""
    assembly = LoopAssembly(
        model=RunnerPricedModel(),
        tools=NoTools(),
        projector=PassthroughProjector([{"role": "user", "content": "hi"}]),
        log=NullEventLogWriter(),
        cancel=NeverCancelled(),
        expression=ExpressionContract(frozenset()),
        errors=DefaultErrorClassifier(),
        compaction=ToolResultPruner(),
        params=ModelParams(model=model_id),
    )
    loop = NexusPowerLoop(dataclasses.replace(assembly), TurnLedger("t1"))
    return [e async for e in loop.run_turn()]


async def _nexus_power_done(model_id):
    """The turn's legacy event stream: the exact lines the runner writes and
    the executor relays to the platform."""
    adapter = LegacyEventAdapter()
    return [d for e in await _loop_events(model_id) for d in adapter.translate(e)]


async def _relay_cloud(legacy_events):
    """The cloud hops, minus sockets: runner stdout line -> the adapter's line
    parser in the executor -> the executor's HTTP frame -> the platform's
    remote driver frame reader."""
    from narranexus.platform.agent_framework.loop.remote_driver import (
        RemoteAgentLoopDriver,
    )
    from narranexus_plugins.frameworks_nexus_power.adapter.nexus_agent import NexusAgent
    from narranexus_plugins.frameworks_nexus_power.core._nexus_power_impl.session.event_log import (
        ndjson_line,
    )

    driver = RemoteAgentLoopDriver(
        framework="nexus_power", working_path="/tmp", executor_url="http://exec:8020"
    )
    relayed = []
    for legacy in legacy_events:
        runner_line = json.loads(ndjson_line({"event": legacy}))
        event = NexusAgent._line_to_event(runner_line)
        frame = json.dumps({"event": event}, default=str).encode()
        relayed.append(await driver._handle_frame(frame, None))
    return relayed


async def _record(db, legacy_events, agent_id):
    """ResponseProcessor -> ExecutionState -> the step-4 record_cost call."""
    rp = ResponseProcessor()
    state = ExecutionState()
    for event in legacy_events:
        for processed in rp.process(event, state):
            state = rp.apply_state_update(state, processed)
    state = state.finalize()
    await record_cost(
        db=SimpleNamespace(insert=db.insert),
        agent_id=agent_id,
        event_id="evt_cost",
        call_type="agent_loop",
        model=state.model or "unknown",
        input_tokens=state.input_tokens,
        output_tokens=state.output_tokens,
        sdk_cost_usd=state.total_cost_usd or None,
        cache_read_tokens=state.cache_read_tokens,
        cache_creation_tokens=state.cache_creation_tokens,
        num_turns=state.num_turns,
    )
    rows = await db.get("cost_records", {"agent_id": agent_id})
    assert len(rows) == 1
    return rows[0]


def _platform_cost(entry, usage):
    p = _PLATFORM_TABLE[entry]
    return (
        usage.input_tokens * p["input_cost_per_token"]
        + usage.output_tokens * p["output_cost_per_token"]
        + usage.cache_read_tokens * p["cache_read_input_token_cost"]
        + usage.cache_creation_tokens * p["cache_creation_input_token_cost"]
    )


@pytest.mark.asyncio
async def test_turn_done_carries_no_runner_side_price(platform_table):
    """turn_done (also written to the per-turn NDJSON log) holds usage and
    model, and no figure from the runner's price table."""
    done = (await _loop_events(DEEPSEEK))[-1]
    assert done.type == TYPE_TURN_DONE
    assert "cost_usd" not in done.payload
    assert done.payload["model"] == DEEPSEEK
    assert done.usage == USAGE


@pytest.mark.asyncio
async def test_done_event_leaving_the_runner_carries_no_price(platform_table):
    """What crosses the executor hop: usage and model, never a figure from
    the runner's own price table."""
    legacy = await _nexus_power_done(DEEPSEEK)
    done = legacy[-1]["data"]
    assert done["type"] == DATA_TYPE_DONE
    assert "total_cost_usd" not in done
    assert done["model"] == DEEPSEEK
    assert done["usage"]["input_tokens"] == USAGE.input_tokens
    assert done["usage"]["cache_read_input_tokens"] == USAGE.cache_read_tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("topology", ["in_process", "cloud"])
async def test_turn_is_priced_by_the_platform_table_where_the_tables_disagree(
    platform_table, db, topology
):
    legacy = await _nexus_power_done(DEEPSEEK)
    if topology == "cloud":
        legacy = await _relay_cloud(legacy)
    row = await _record(db, legacy, f"agent_ds_{topology}")
    expected = _platform_cost("deepseek-v4-pro", USAGE)
    assert row["total_cost_usd"] == pytest.approx(expected)
    # Not the runner's bundled-map figure.
    assert row["total_cost_usd"] != pytest.approx(
        RunnerPricedModel().estimate_cost_usd(USAGE, DEEPSEEK)
    )
    # Buckets are recorded once each, disjoint, exactly as the loop reported.
    assert row["input_tokens"] == USAGE.input_tokens
    assert row["output_tokens"] == USAGE.output_tokens
    assert row["cache_read_input_tokens"] == USAGE.cache_read_tokens
    assert row["cache_creation_input_tokens"] == USAGE.cache_creation_tokens


@pytest.mark.asyncio
async def test_model_missing_from_the_runner_table_gets_the_platform_price(
    platform_table, db
):
    row = await _record(db, await _nexus_power_done(NEW_MODEL), "agent_new")
    assert row["total_cost_usd"] == pytest.approx(
        _platform_cost("claude-new-model", USAGE)
    )
    assert row["total_cost_usd"] > 0


@pytest.mark.asyncio
async def test_model_only_the_runner_table_knows_is_unpriced_not_runner_priced(
    platform_table, db
):
    """One price source, including its gaps: a model the platform table does
    not price is recorded with its tokens and $0 (the platform warns once per
    model), exactly as a codex or helper call on that model is."""
    row = await _record(db, await _nexus_power_done(RETIRED), "agent_retired")
    assert row["total_cost_usd"] == 0
    assert row["input_tokens"] == USAGE.input_tokens
    assert row["cache_read_input_tokens"] == USAGE.cache_read_tokens


@pytest.mark.asyncio
async def test_model_neither_table_knows_records_tokens_at_zero(platform_table, db):
    row = await _record(db, await _nexus_power_done(UNKNOWN), "agent_unknown")
    assert row["total_cost_usd"] == 0
    assert row["output_tokens"] == USAGE.output_tokens


# -------------------------------------------------------------------------
# Controls: the other frameworks' cost recording is unchanged.
# -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_control_claude_code_sdk_cost_is_still_preferred(platform_table, db):
    """The Claude CLI reports its own cost; the tracker keeps preferring it
    even for a model the platform table can price."""
    event = _convert_result_to_stream_event(
        SimpleNamespace(
            usage={"input_tokens": 1_000, "output_tokens": 200},
            total_cost_usd=0.042,
            num_turns=1,
            session_id="s1",
            stop_reason="end_turn",
        )
    )
    row = await _record(db, [event], "agent_claude")
    assert row["total_cost_usd"] == pytest.approx(0.042)


@pytest.mark.asyncio
async def test_control_framework_without_a_cost_is_priced_from_usage(
    platform_table, db
):
    """A codex-shaped done (usage, model, no cost) is priced by the table."""
    event = {
        "type": "raw_response_event",
        "data": {
            "type": DATA_TYPE_DONE,
            "usage": {"input_tokens": 1_000, "output_tokens": 200},
            "model": NEW_MODEL,
        },
    }
    row = await _record(db, [event], "agent_codex")
    assert row["total_cost_usd"] == pytest.approx(
        1_000 * 5e-06 + 200 * 2.5e-05
    )


# -------------------------------------------------------------------------
# The platform's gap-filling layers: the gateway price snapshot and
# litellm's bundled map, both priced on the platform side.
# -------------------------------------------------------------------------

GATEWAY_DEFAULT = "deepseek-ai/DeepSeek-V4.1-Flash"

# The platform process's view of litellm's bundled map: it still carries the
# retired id the remote map has dropped.
_PLATFORM_BUNDLED = {
    "claude-retired-model": {
        "input_cost_per_token": 1.5e-05,
        "output_cost_per_token": 7.5e-05,
        "cache_read_input_token_cost": 1.5e-06,
        "cache_creation_input_token_cost": 1.875e-05,
    },
}


@pytest.fixture
def platform_tables(platform_table, monkeypatch):
    monkeypatch.setattr(
        model_pricing, "_load_bundled_table", lambda: dict(_PLATFORM_BUNDLED)
    )
    yield


@pytest.mark.asyncio
@pytest.mark.parametrize("topology", ["in_process", "cloud"])
async def test_retired_model_is_priced_from_the_platform_bundled_map(
    platform_tables, db, topology
):
    """A model only litellm's bundled map still prices is priced by the
    platform (its own bundled map, cache reads included), not booked at $0
    and not taken from the runner's figure."""
    legacy = await _nexus_power_done(RETIRED)
    if topology == "cloud":
        legacy = await _relay_cloud(legacy)
    row = await _record(db, legacy, f"agent_retired_{topology}")
    expected = 1_000 * 1.5e-05 + 200 * 7.5e-05 + 50_000 * 1.5e-06
    assert row["total_cost_usd"] == pytest.approx(expected)
    assert row["total_cost_usd"] > 0
    assert row["total_cost_usd"] != pytest.approx(
        RunnerPricedModel().estimate_cost_usd(USAGE, RETIRED)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("topology", ["in_process", "cloud"])
async def test_gateway_default_model_is_priced_from_the_gateway_snapshot(
    platform_tables, db, topology
):
    """DeepSeek-V4.1-Flash is unknown to litellm; the gateway's own rate
    ($0.30 / $1.20 / cache read $0.006 per 1M) prices the turn."""
    legacy = await _nexus_power_done(GATEWAY_DEFAULT)
    if topology == "cloud":
        legacy = await _relay_cloud(legacy)
    row = await _record(db, legacy, f"agent_gw_{topology}")
    expected = 1_000 * 0.3e-06 + 200 * 1.2e-06 + 50_000 * 0.006e-06
    assert row["total_cost_usd"] == pytest.approx(expected)
    assert row["model"] == GATEWAY_DEFAULT
