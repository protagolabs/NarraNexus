"""Pricing resolution + cache-aware cost math.

Guards the 2026-07-30 finding: the two-entry hand-written MODEL_PRICING priced
NOTHING that was actually running (every llm_function / llm_stream / embedding
row booked at $0 across 2254 calls), and mispriced the one model it did list.
"""

import pytest

from narranexus.platform.utils import model_pricing
from narranexus.platform.utils.cost_tracker import calculate_cost
from narranexus.platform.utils.model_pricing import price_for


@pytest.fixture(autouse=True)
def _fresh_pricing_cache():
    model_pricing.reset_cache_for_tests()
    yield
    model_pricing.reset_cache_for_tests()


# =========================================================================
# Resolution
# =========================================================================

def test_prices_a_model_the_old_table_never_knew():
    """claude-haiku-4-5 is what the helper actually runs — and was $0."""
    price = price_for("claude-haiku-4-5")
    assert price is not None
    assert price.input_per_token > 0
    assert price.output_per_token > 0
    assert price.source == "litellm"


def test_cli_family_alias_resolves_to_the_concrete_model():
    """The ledger's 207 bare-"haiku" rows must not stay unpriced.

    "haiku" is what _DEFAULT_CLAUDE_HELPER_MODEL puts on the wire, and users
    may type it into slot config themselves (iron rule #15), so it reaches
    cost accounting as ordinary input.
    """
    alias = price_for("haiku")
    concrete = price_for("claude-haiku-4-5")

    assert alias is not None, "bare family alias must still resolve to a price"
    assert alias.source == "litellm(alias)"
    assert alias.resolved_id == "claude-haiku-4-5"
    assert alias.input_per_token == concrete.input_per_token


def test_unknown_model_returns_none_rather_than_a_guess():
    """An aggregator id we have no rate card for stays unknown.

    None means "we do not know", and the caller still records the tokens. A
    fabricated price would look authoritative and be silently wrong — worse
    than a visible zero.
    """
    assert price_for("some-aggregator/never-heard-of-it-v9") is None


def test_unknown_model_warns_once_not_once_per_call():
    """2254 calls must not produce 2254 identical warnings.

    Repeated identical warnings are how people learn to filter a log; the
    silent logger.debug this replaced is how the $0 rows went unnoticed for
    months. One loud line per model is the balance.
    """
    from loguru import logger

    lines: list[str] = []
    sink_id = logger.add(lambda m: lines.append(str(m)), level="WARNING")
    try:
        for _ in range(5):
            price_for("some-aggregator/never-heard-of-it-v9")
    finally:
        logger.remove(sink_id)

    hits = [ln for ln in lines if "no price known" in ln]
    assert len(hits) == 1, hits
    assert "some-aggregator/never-heard-of-it-v9" in hits[0]


def test_empty_model_id_is_not_a_lookup():
    assert price_for("") is None


# =========================================================================
# Cost math — the cache buckets are the point
# =========================================================================

def test_cache_read_is_far_cheaper_than_full_rate_input():
    """The bug this whole change exists to make visible.

    Same token count, once as full-rate input and once as a cache read. If
    they price the same, the three Anthropic buckets have been collapsed
    somewhere and a cache-warm turn reads ~10x too expensive.
    """
    full = calculate_cost("claude-haiku-4-5", 100_000, 0)
    cached = calculate_cost("claude-haiku-4-5", 0, 0, cache_read_tokens=100_000)

    assert cached["total_cost"] < full["total_cost"] / 5
    assert cached["cache_cost"] > 0


def test_cache_write_costs_more_than_plain_input():
    plain = calculate_cost("claude-haiku-4-5", 10_000, 0)
    written = calculate_cost("claude-haiku-4-5", 0, 0, cache_creation_tokens=10_000)

    assert written["total_cost"] > plain["total_cost"]


def test_total_is_the_sum_of_its_parts():
    c = calculate_cost(
        "claude-haiku-4-5", 1_000, 500,
        cache_read_tokens=20_000, cache_creation_tokens=3_000,
    )
    assert c["total_cost"] == pytest.approx(
        c["input_cost"] + c["output_cost"] + c["cache_cost"]
    )


def test_unknown_model_costs_zero_but_still_returns_every_key():
    c = calculate_cost("some-aggregator/never-heard-of-it-v9", 5_000, 100,
                       cache_read_tokens=99)
    assert c["total_cost"] == 0.0
    assert set(c) == {"input_cost", "output_cost", "cache_cost", "total_cost"}


def test_unpriced_cache_falls_back_to_input_rate_not_to_free(monkeypatch):
    """A model with no published cache tier is not a model with free caching.

    Booking it at 0 would make "we turned caching on" look like it cut cost to
    nothing — the exact false win this change is meant to prevent.
    """
    from narranexus.platform.utils.model_pricing import ModelPrice

    monkeypatch.setattr(
        "narranexus.platform.utils.model_pricing.price_for",
        lambda _m: ModelPrice(
            input_per_token=1e-6, output_per_token=2e-6,
            cache_write_per_token=None, cache_read_per_token=None,
            resolved_id="x", source="test",
        ),
    )
    c = calculate_cost("x", 0, 0, cache_read_tokens=1_000, cache_creation_tokens=1_000)
    assert c["cache_cost"] == pytest.approx(2_000 * 1e-6)


# =========================================================================
# Regression: don't let a hand-maintained table come back
# =========================================================================

def test_gemini_flash_prices_at_the_real_rate_not_the_stale_hardcoded_one():
    """The removed table said $0.15/$0.60; the real rate is higher.

    A hand-written entry that nobody revisits is how the old table ended up
    half-price. If this ever matches the old numbers again, someone has
    reintroduced a local guess.
    """
    price = price_for("gemini-2.5-flash")
    assert price is not None
    assert price.input_per_token > 0.15 / 1_000_000


def test_litellm_failure_degrades_to_unknown_instead_of_raising(monkeypatch):
    """Pricing is observability; it may never become flow control."""
    import builtins

    real_import = builtins.__import__

    def _boom(name, *a, **kw):
        if name == "litellm":
            raise RuntimeError("upstream table unavailable")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", _boom)
    model_pricing.reset_cache_for_tests()

    assert price_for("claude-haiku-4-5") is None
    assert calculate_cost("claude-haiku-4-5", 10, 10)["total_cost"] == 0.0


# ── one resolver, and it tolerates how litellm actually spells things ────────
# Both halves come from the 2026-08-03 review. nexus_power carried a second
# implementation whose RULES matched this module line for line but whose id
# handling did not, so one model id could be priced on one ledger and booked at
# $0 on the other. Since 2026-12-02 nexus_power prices nothing itself (the
# platform prices its usage, tests/nexus_power/test_turn_cost_single_price_source),
# so this module is the only resolver left.
#
# The RULE tests run against a fake table on purpose. Asserting against the real
# litellm map made them report "upstream changed" as "the resolver is broken":
# a renamed key, or upstream simply ADDING bge-m3, would turn a test red with
# nothing wrong in this file. The rules are ours and are pinned here; that the
# real table is wired up at all is one separate smoke test below.

_FAKE_TABLE = {
    # Same id, different case — the shape that cost 1416 calls their price.
    "vendor/Model-X": {"input_cost_per_token": 3e-07, "output_cost_per_token": 6e-07},
    # Exists bare AND behind a route, so "exact wins" is observable.
    "model-y": {"input_cost_per_token": 1e-06, "output_cost_per_token": 2e-06},
    "route/model-y": {"input_cost_per_token": 9e-09, "output_cost_per_token": 9e-09},
    # Only bare, so a route-qualified id must strip to find it.
    "model-z": {"input_cost_per_token": 5e-07, "output_cost_per_token": 5e-07},
}


@pytest.fixture
def fake_table(monkeypatch):
    """Install _FAKE_TABLE as the resolved upstream map."""
    model_pricing.reset_cache_for_tests()
    monkeypatch.setattr(
        model_pricing, "_load_litellm_table", lambda: dict(_FAKE_TABLE)
    )
    yield
    model_pricing.reset_cache_for_tests()


def test_case_differing_key_still_resolves(fake_table):
    """litellm spells ids inconsistently; a case miss is a lost price.

    Live shape: ``minimax/minimax-m2.5`` arrives, the table keys it
    ``minimax/MiniMax-M2.5``. Case-sensitive-only lookup booked 1416 calls at $0
    with the rate published all along — that is a miss, not caution.
    """
    price = price_for("vendor/model-x")
    assert price is not None
    assert price.resolved_id == "vendor/Model-X"
    assert price.input_per_token == 3e-07


def test_exact_hit_wins_over_a_stripped_one(fake_table):
    """The id as given is always the better answer.

    Both ``route/model-y`` and ``model-y`` exist at different rates, so a
    resolver that stripped first would quietly answer with the wrong row.
    """
    price = price_for("route/model-y")
    assert price is not None
    assert price.resolved_id == "route/model-y"
    assert price.input_per_token == 9e-09


def test_route_prefix_is_stripped_when_only_the_bare_id_is_known(fake_table):
    """A route qualifier must not hide an id the table does know."""
    price = price_for("some-route/model-z")
    assert price is not None
    assert price.resolved_id == "model-z"
    assert price.source == "litellm(route)"


def test_a_model_outside_the_table_stays_unknown(fake_table):
    """Unknown is a real answer; the caller still records the tokens."""
    assert price_for("nobody/knows-this") is None


def test_the_real_upstream_table_is_actually_wired_up():
    """Smoke test — the only one that touches the live litellm map.

    Deliberately asserts a capability, not a specific rate: "the seam returns a
    usable table and a well-known id resolves through it". Anything stricter
    turns an upstream release into a red build here.
    """
    model_pricing.reset_cache_for_tests()
    price = price_for("gpt-5")
    assert price is not None
    assert price.input_per_token > 0
    assert price.output_per_token > 0


def test_pricing_does_not_import_litellm_directly():
    """Iron rule #9: LitellmClient is the repo's single litellm import point.

    A static check, because the failure is invisible at runtime — a bare
    ``import litellm`` works fine and only shows up the day someone swaps the
    client out and finds a second file to edit. The 2026-07-29 review already
    closed this hole once (nexus_power); this module re-opened it.
    """
    import re
    from pathlib import Path

    # The STATEMENT, not the words: this module's docstring and the comment at
    # the seam both discuss `import litellm` on purpose, and a substring match
    # flags the prose that exists to prevent the bug.
    stmt = re.compile(r"^\s*(import\s+litellm|from\s+litellm[\s.])")
    src = Path(model_pricing.__file__).read_text(encoding="utf-8")
    hits = [ln.strip() for ln in src.splitlines() if stmt.match(ln)]
    assert hits == [], f"bare litellm import outside the seam: {hits}"


@pytest.mark.parametrize("model_id", ["typesafe/jev-1.13", "typesafe/jev-1.14"])
def test_the_decision_models_are_priced_at_the_published_rate(model_id):
    """A borrowed owner key books this model's spend; unpriced, it books $0."""
    price = price_for(model_id)
    assert price is not None and price.source == "override"
    assert price.input_per_token == pytest.approx(0.042e-6)
    assert price.output_per_token == 0.0


# ── gap-filling layers: gateway snapshot, then litellm's bundled map ─────────
# 41 of the ~90 models the free-tier gateway serves — the platform default
# models DeepSeek-V4.1-Flash and Qwen3.5-Omni-Flash among them — are unknown to
# litellm's remote map, so their cost_records rows were $0. And since the
# platform prices NexusPower turns itself, ids that only litellm's BUNDLED map
# still carries (retired ids) were $0 whenever the remote map was loaded.
#
# Order under test: override -> remote map (every spelling) -> gateway snapshot
# -> bundled map -> None. A layer below the remote map only ever fills a gap:
# nothing the remote map prices may change.

_SNAPSHOT_ONLY_GATEWAY_IDS = [
    # The 41 gateway ids neither litellm map knew on 2026-12-03 (dev probe).
    "Qwen/Qwen2.5-7B-Instruct",
    "Qwen/Qwen3-Next-80B-A3B-Instruct",
    "Qwen/Qwen3-Next-80B-A3B-Thinking",
    "Qwen/Qwen3-VL-235B-A22B-Instruct",
    "Qwen/Qwen3.5-Omni-Flash",
    "Qwen/Qwen3.5-Omni-Plus",
    "Qwen/Qwen3.6-35B-A3B",
    "Qwen/Qwen3.6-Flash",
    "Qwen/Qwen3.6-Plus",
    "Qwen/Qwen3.7-Flash",
    "Qwen/Qwen3.7-Max",
    "Qwen/Qwen3.7-Plus",
    "Qwen/Qwen3.8-Flash",
    "Qwen/Qwen3.8-Max",
    "Qwen/Qwen3.8-Omni-Flash",
    "XiaomiMiMo/MiMo-V2.5",
    "XiaomiMiMo/MiMo-V2.5-Pro",
    "deepseek-ai/DeepSeek-V3-0324",
    "deepseek-ai/DeepSeek-V3.1",
    "deepseek-ai/DeepSeek-V3.1-Terminus",
    "deepseek-ai/DeepSeek-V3.2",
    "deepseek-ai/DeepSeek-V3.2-Exp",
    "deepseek-ai/DeepSeek-V4.1-Flash",
    "minimax/minimax-m2.7",
    "moonshotai/Kimi-K2.5",
    "moonshotai/Kimi-K2.6",
    "moonshotai/Kimi-K3",
    "netmind/smart-model-claude-based",
    "netmind/smart-model-gpt-based",
    "tencent/hy3",
    "x-ai/grok-4.20-0309-non-reasoning",
    "x-ai/grok-4.20-0309-reasoning",
    "x-ai/grok-4.3",
    "x-ai/grok-4.5",
    "x-ai/grok-4.7",
    "zai-org/GLM-5",
    "zai-org/GLM-5.1",
    "zai-org/GLM-5.2",
    "zai-org/GLM-5.3",
    "zai-org/GLM-5.3-Flash",
    "zai-org/GLM-5.3-FlashX",
]

# Frozen sample of litellm REMOTE-map entries for gateway models, as the remote
# map carried them on 2026-12-03. The first four are the ids whose bundled
# price differs from the remote one; the next three are the ids whose gateway
# price differs from litellm's. The remote figure must win over both.
_FROZEN_REMOTE = {
    "deepseek-v4-pro": (1.32e-06, 3.96e-06, 0.0, 4.4e-08),
    "deepseek-v4-flash": (3e-07, 1.2e-06, 0.0, 6e-09),
    "gpt-5.6-luna": (2e-07, 1.2e-06, 2.5e-07, 2e-08),
    "gpt-5.6-terra": (2e-06, 1.2e-05, 2.5e-06, 2e-07),
    "gpt-5.6-sol": (5e-06, 3e-05, 6.25e-06, 5e-07),
    "tencent/hy4-preview": (4.17e-07, 1.2505e-06, None, 2.1e-08),
    "deepseek-v4-flash-vision-exp": (3e-07, 1.2e-06, 0.0, 6e-09),
    "claude-opus-4-8": (5e-06, 2.5e-05, 6.25e-06, 5e-07),
}

# gateway id as the ledger sees it -> the remote key it resolves to today.
_FROZEN_GATEWAY_RESOLUTION = {
    "deepseek-ai/DeepSeek-V4-Pro": "deepseek-v4-pro",
    "deepseek-ai/DeepSeek-V4-Flash": "deepseek-v4-flash",
    "openai/gpt-5.6-luna": "gpt-5.6-luna",
    "openai/gpt-5.6-terra": "gpt-5.6-terra",
    "openai/gpt-5.6-sol": "gpt-5.6-sol",
    "tencent/hy4-preview": "tencent/hy4-preview",
    "deepseek-ai/DeepSeek-V4-Flash-Vision-Exp": "deepseek-v4-flash-vision-exp",
    "anthropic/claude-opus-4-8": "claude-opus-4-8",
}


def _litellm_entry(rates):
    in_c, out_c, write_c, read_c = rates
    entry = {"input_cost_per_token": in_c, "output_cost_per_token": out_c}
    if write_c is not None:
        entry["cache_creation_input_token_cost"] = write_c
    if read_c is not None:
        entry["cache_read_input_token_cost"] = read_c
    return entry


# litellm's bundled map in the locked version: stale or retired rows. Keys
# include an EXACT spelling of a gateway id, so a bundled layer consulted
# before the remote map's route-stripped hit would visibly win.
_FAKE_BUNDLED = {
    "deepseek-ai/DeepSeek-V4-Pro": _litellm_entry((4.35e-07, 8.7e-07, 0.0, 3.625e-09)),
    "deepseek-v4-pro": _litellm_entry((4.35e-07, 8.7e-07, 0.0, 3.625e-09)),
    "openai/gpt-5.6-sol": _litellm_entry((9e-06, 9e-05, None, None)),
    "claude-sonnet-4-20250514": _litellm_entry((3e-06, 1.5e-05, 3.75e-06, 3e-07)),
    # A snapshot id the bundled map also prices, at a different rate: the
    # gateway snapshot sits above the bundled map.
    "deepseek-ai/DeepSeek-V4.1-Flash": _litellm_entry((7e-06, 7e-06, None, None)),
}


@pytest.fixture
def layered(monkeypatch):
    """Frozen remote map + fake bundled map; the gateway snapshot is the real one."""
    model_pricing.reset_cache_for_tests()
    remote = {k: _litellm_entry(v) for k, v in _FROZEN_REMOTE.items()}
    monkeypatch.setattr(model_pricing, "_load_litellm_table", lambda: dict(remote))
    monkeypatch.setattr(model_pricing, "_load_bundled_table", lambda: dict(_FAKE_BUNDLED))
    yield
    model_pricing.reset_cache_for_tests()


@pytest.mark.parametrize("model_id", _SNAPSHOT_ONLY_GATEWAY_IDS)
def test_gateway_model_unknown_to_litellm_is_priced_from_the_snapshot(layered, model_id):
    price = price_for(model_id)
    assert price is not None, f"{model_id} still books $0"
    assert price.source == "gateway_snapshot"
    assert price.resolved_id == model_id
    assert price.input_per_token > 0 and price.output_per_token > 0


@pytest.mark.parametrize(
    ("model_id", "input_per_1m", "output_per_1m", "cache_read_per_1m"),
    [
        # The two platform default models.
        ("deepseek-ai/DeepSeek-V4.1-Flash", 0.3, 1.2, 0.006),
        ("Qwen/Qwen3.5-Omni-Flash", 0.4, 3.0, None),
        ("zai-org/GLM-5.3", 1.4, 4.4, 0.26),
        ("moonshotai/Kimi-K3", 3.0, 15.0, 0.3),
        ("x-ai/grok-4.7", 1.6, 4.8, 0.4),
        ("netmind/smart-model-claude-based", 3.5, 17.5, 0.35),
        ("deepseek-ai/DeepSeek-V3.2", 0.27, 0.4, None),
    ],
)
def test_snapshot_prices_are_the_gateway_rates(
    layered, model_id, input_per_1m, output_per_1m, cache_read_per_1m
):
    price = price_for(model_id)
    assert price is not None
    assert price.input_per_token == pytest.approx(input_per_1m / 1e6)
    assert price.output_per_token == pytest.approx(output_per_1m / 1e6)
    if cache_read_per_1m is None:
        assert price.cache_read_per_token is None
    else:
        assert price.cache_read_per_token == pytest.approx(cache_read_per_1m / 1e6)
    # The gateway price list carries no cache-write rate; none is invented.
    assert price.cache_write_per_token is None


@pytest.mark.parametrize(
    "model_id",
    [
        "openai/deepseek-ai/DeepSeek-V4.1-Flash",
        "litellm_proxy/deepseek-ai/DeepSeek-V4.1-Flash",
        "deepseek-ai/deepseek-v4.1-flash",
        "DEEPSEEK-AI/DEEPSEEK-V4.1-FLASH",
    ],
)
def test_snapshot_lookup_uses_the_same_id_normalisation(layered, model_id):
    """Route-qualified and case-differing spellings reach the snapshot row."""
    price = price_for(model_id)
    assert price is not None
    assert price.resolved_id == "deepseek-ai/DeepSeek-V4.1-Flash"
    assert price.source.startswith("gateway_snapshot")
    assert price.input_per_token == pytest.approx(0.3e-6)


@pytest.mark.parametrize(("model_id", "remote_key"), _FROZEN_GATEWAY_RESOLUTION.items())
def test_remote_priced_models_are_unchanged_by_the_lower_layers(layered, model_id, remote_key):
    """Every id the remote map prices keeps exactly that price — including the
    ids where the gateway snapshot or the bundled map says something else."""
    price = price_for(model_id)
    assert price is not None
    assert price.source.startswith("litellm") and "bundled" not in price.source
    assert price.resolved_id == remote_key
    assert (
        price.input_per_token,
        price.output_per_token,
        price.cache_write_per_token,
        price.cache_read_per_token,
    ) == _FROZEN_REMOTE[remote_key]


def test_bundled_only_retired_id_is_priced_from_the_bundled_map(layered):
    price = price_for("claude-sonnet-4-20250514")
    assert price is not None
    assert price.source == "litellm_bundled"
    assert price.input_per_token == 3e-06
    assert price.output_per_token == 1.5e-05
    assert price.cache_write_per_token == 3.75e-06
    assert price.cache_read_per_token == 3e-07


def test_bundled_map_is_not_consulted_when_the_remote_map_prices_the_id(monkeypatch):
    model_pricing.reset_cache_for_tests()
    remote = {k: _litellm_entry(v) for k, v in _FROZEN_REMOTE.items()}
    monkeypatch.setattr(model_pricing, "_load_litellm_table", lambda: dict(remote))
    consulted: list[bool] = []

    def _bundled():
        consulted.append(True)
        return dict(_FAKE_BUNDLED)

    monkeypatch.setattr(model_pricing, "_load_bundled_table", _bundled)
    for model_id in _FROZEN_GATEWAY_RESOLUTION:
        price_for(model_id)
    price_for("deepseek-ai/DeepSeek-V4.1-Flash")  # snapshot hit
    assert consulted == []
    model_pricing.reset_cache_for_tests()


def test_snapshot_wins_over_the_bundled_map(layered):
    price = price_for("deepseek-ai/DeepSeek-V4.1-Flash")
    assert price is not None and price.source == "gateway_snapshot"
    assert price.input_per_token == pytest.approx(0.3e-6)


def test_snapshot_still_prices_when_litellm_is_unavailable(monkeypatch):
    """The snapshot does not depend on litellm: a broken litellm import leaves
    litellm-priced ids unknown, but gateway ids keep their price."""
    import builtins

    real_import = builtins.__import__

    def _boom(name, *a, **kw):
        if name == "litellm" or name.startswith("litellm."):
            raise RuntimeError("upstream table unavailable")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", _boom)
    model_pricing.reset_cache_for_tests()

    price = price_for("deepseek-ai/DeepSeek-V4.1-Flash")
    assert price is not None and price.source == "gateway_snapshot"
    assert price_for("claude-sonnet-4-20250514") is None


def _pricing_warnings(fn):
    from loguru import logger

    lines: list[str] = []
    sink_id = logger.add(lambda m: lines.append(str(m)), level="WARNING")
    try:
        fn()
    finally:
        logger.remove(sink_id)
    return lines


def test_unknown_model_through_every_layer_warns_once(layered):
    def _calls():
        for _ in range(3):
            assert price_for("nobody/knows-this-model") is None

    hits = [ln for ln in _pricing_warnings(_calls) if "no price known" in ln]
    assert len(hits) == 1, hits
    assert "nobody/knows-this-model" in hits[0]
    assert "sync_gateway_prices" in hits[0]


def test_models_priced_by_a_lower_layer_do_not_warn(layered):
    def _calls():
        price_for("deepseek-ai/DeepSeek-V4.1-Flash")
        price_for("claude-sonnet-4-20250514")
        price_for("deepseek-ai/DeepSeek-V4-Pro")

    assert [ln for ln in _pricing_warnings(_calls) if "no price known" in ln] == []


@pytest.mark.parametrize("bad", [[("x", 1)], "not a table", None, 42])
def test_bundled_map_of_an_unexpected_shape_warns_once_and_degrades(monkeypatch, bad):
    """The seam passes litellm's raw packaged file through; a litellm upgrade
    that reshapes it disables the bundled layer loudly, not silently."""
    from narranexus.platform.agent_framework.llm.litellm_client import LitellmClient

    model_pricing.reset_cache_for_tests()
    monkeypatch.setattr(model_pricing, "_load_litellm_table", lambda: {})
    monkeypatch.setattr(LitellmClient, "bundled_model_cost_map", classmethod(lambda cls: bad))

    def _calls():
        assert model_pricing._load_bundled_table() is None
        assert model_pricing._load_bundled_table() is None
        assert price_for("claude-sonnet-4-20250514") is None

    hits = [ln for ln in _pricing_warnings(_calls) if "bundled price map is not a dict" in ln]
    assert len(hits) == 1, hits
    model_pricing.reset_cache_for_tests()


def test_seam_passes_an_unexpected_packaged_file_through_for_pricing_to_judge(monkeypatch):
    """The seam must not paper over a reshaped litellm file (e.g. by turning
    it into an empty dict): that would disable the bundled layer silently."""
    from narranexus.platform.agent_framework.llm.litellm_client import LitellmClient

    LitellmClient.model_cost_map()  # litellm imported, as it is in production
    from litellm.litellm_core_utils.get_model_cost_map import GetModelCostMap

    reshaped = [{"model": "claude-sonnet-4-20250514"}]
    monkeypatch.setattr(
        GetModelCostMap, "load_local_model_cost_map", staticmethod(lambda: reshaped)
    )
    assert LitellmClient.bundled_model_cost_map() is reshaped

    model_pricing.reset_cache_for_tests()
    hits = [
        ln for ln in _pricing_warnings(model_pricing._load_bundled_table)
        if "bundled price map is not a dict" in ln
    ]
    assert len(hits) == 1
    assert model_pricing._load_bundled_table() is None
    model_pricing.reset_cache_for_tests()


@pytest.mark.parametrize("key", ["sample_spec", "fallback_generalizations", "SAMPLE_SPEC"])
def test_non_model_keys_of_the_price_tables_are_never_a_price(monkeypatch, key):
    """litellm's tables carry a schema template ("sample_spec", priced at 0)
    and alias rules next to the models; neither is a model."""
    from narranexus.platform.agent_framework.llm.litellm_client import LitellmClient

    template = {"input_cost_per_token": 0.0, "output_cost_per_token": 0.0}
    raw = {
        "sample_spec": dict(template),
        "fallback_generalizations": {**template, "rules": []},
        "claude-sonnet-4-20250514": _litellm_entry((3e-06, 1.5e-05, None, None)),
    }
    model_pricing.reset_cache_for_tests()
    monkeypatch.setattr(model_pricing, "_load_litellm_table", lambda: dict(raw))
    monkeypatch.setattr(LitellmClient, "bundled_model_cost_map", classmethod(lambda cls: dict(raw)))

    assert price_for(key) is None
    assert price_for(f"some-route/{key}") is None
    assert set(model_pricing._load_bundled_table()) == {"claude-sonnet-4-20250514"}
    model_pricing.reset_cache_for_tests()


def test_real_bundled_map_never_prices_its_non_model_keys():
    model_pricing.reset_cache_for_tests()
    bundled = model_pricing._load_bundled_table()
    assert bundled and "sample_spec" not in bundled
    assert "fallback_generalizations" not in bundled
    model_pricing.reset_cache_for_tests()


def test_snapshot_model_without_cache_write_rate_bills_cache_writes_at_input(layered):
    """Same rule as a litellm entry that lacks cache_creation_input_token_cost:
    cache-write tokens are priced at the model's input rate (which is also what
    the gateway charges). Cache reads use the snapshot's cache-read rate."""
    c = calculate_cost(
        "deepseek-ai/DeepSeek-V4.1-Flash",
        1_000_000, 100_000,
        cache_read_tokens=2_000_000, cache_creation_tokens=500_000,
    )
    assert c["input_cost"] == pytest.approx(0.30)
    assert c["output_cost"] == pytest.approx(0.12)
    assert c["cache_cost"] == pytest.approx(500_000 * 0.3e-6 + 2_000_000 * 0.006e-6)
    assert c["total_cost"] == pytest.approx(0.30 + 0.12 + 0.15 + 0.012)


def test_snapshot_model_without_cache_read_rate_bills_cache_reads_at_input(layered):
    c = calculate_cost("Qwen/Qwen3.5-Omni-Flash", 0, 0, cache_read_tokens=1_000_000)
    assert c["cache_cost"] == pytest.approx(0.40)


def test_real_bundled_map_through_the_seam_prices_a_retired_id_without_network(monkeypatch):
    """The bundled map is litellm's packaged file, read through LitellmClient
    (the guard above forbids importing litellm here) and never fetched."""
    import httpx

    from narranexus.platform.agent_framework.llm.litellm_client import LitellmClient

    LitellmClient.model_cost_map()  # litellm imported, as it is in production

    def _no_network(*_a, **_kw):
        raise AssertionError("the bundled map must not touch the network")

    monkeypatch.setattr(httpx, "get", _no_network)
    monkeypatch.setattr(httpx.Client, "send", _no_network)
    bundled = LitellmClient.bundled_model_cost_map()
    assert len(bundled) > 1000
    entry = bundled["claude-sonnet-4-20250514"]
    assert entry["input_cost_per_token"] > 0


def test_real_tables_price_both_platform_default_models():
    """Smoke over the real remote map, the real snapshot and the real bundled
    map: the platform's default models are no longer booked at $0."""
    model_pricing.reset_cache_for_tests()
    for model_id in ("deepseek-ai/DeepSeek-V4.1-Flash", "Qwen/Qwen3.5-Omni-Flash"):
        price = price_for(model_id)
        assert price is not None, model_id
        assert price.input_per_token > 0


@pytest.mark.parametrize("module_name", ["model_pricing", "_gateway_prices"])
def test_pricing_modules_do_not_import_litellm(module_name):
    """The same statement check as above, over the generated snapshot too."""
    import importlib
    import re
    from pathlib import Path

    module = importlib.import_module(f"narranexus.platform.utils.{module_name}")
    stmt = re.compile(r"^\s*(import\s+litellm|from\s+litellm[\s.])")
    src = Path(module.__file__).read_text(encoding="utf-8")
    assert [ln for ln in src.splitlines() if stmt.match(ln)] == []
