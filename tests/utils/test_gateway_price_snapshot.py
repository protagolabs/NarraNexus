"""
@file_name: test_gateway_price_snapshot.py
@author: Bin Liang
@date: 2026-12-03
@description: The committed gateway price snapshot is exactly what the
generator renders from the gateway's price list, and the generator is strict.

``tests/utils/fixtures/gateway_models.json`` is the deploy repo's
``models.json`` the snapshot was generated from (its ``models``, ``currency``
and ``defaults``; the prose fields the generator ignores are dropped). A
hand-edit of ``_gateway_prices.py``, or a regeneration from a different price
list without refreshing the fixture, fails the round-trip test.
"""
from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

import pytest

from narranexus.platform.utils import _gateway_prices

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).parent / "fixtures" / "gateway_models.json"
SNAPSHOT = ROOT / "src" / "narranexus" / "platform" / "utils" / "_gateway_prices.py"


def _load_generator():
    spec = importlib.util.spec_from_file_location(
        "sync_gateway_prices", ROOT / "scripts" / "dev" / "sync_gateway_prices.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def gen():
    return _load_generator()


@pytest.fixture
def doc():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_committed_snapshot_round_trips_from_the_fixture(gen, doc):
    rendered = gen.render(doc, source_date=_gateway_prices.SOURCE_DATE)
    assert SNAPSHOT.read_text(encoding="utf-8") == rendered, (
        "_gateway_prices.py does not match the fixture: regenerate it with "
        "scripts/dev/sync_gateway_prices.py and refresh the fixture together"
    )


def test_render_is_deterministic_and_order_independent(gen, doc):
    first = gen.render(doc, source_date="2026-10-16")
    shuffled = copy.deepcopy(doc)
    shuffled["models"] = list(reversed(shuffled["models"]))
    for entry in shuffled["models"]:
        # Key order inside an entry must not matter either.
        items = list(entry.items())
        entry.clear()
        entry.update(reversed(items))
    assert gen.render(shuffled, source_date="2026-10-16") == first
    assert gen.render(doc, source_date="2026-10-16") == first


def test_snapshot_carries_every_gateway_model_with_its_rates(doc):
    prices = _gateway_prices.GATEWAY_PRICES_PER_1M
    assert set(prices) == {m["id"] for m in doc["models"]}
    for m in doc["models"]:
        assert prices[m["id"]] == (
            float(m["input_per_1m"]),
            float(m["output_per_1m"]),
            None if "cache_read_per_1m" not in m else float(m["cache_read_per_1m"]),
        )


def test_defaults_are_not_a_price(gen, doc):
    """The gateway's `defaults` row is its billing safety net for unlisted
    models, not a rate: it must not reach the snapshot in any form."""
    changed = copy.deepcopy(doc)
    changed["defaults"] = {"input_per_1m": 123.0, "output_per_1m": 456.0}
    assert gen.render(changed, source_date="x") == gen.render(doc, source_date="x")


def test_header_states_source_date_and_that_it_is_generated(gen, doc):
    text = gen.render(doc, source_date="2026-10-16")
    head = text.split('"""', 2)[1]
    assert "GENERATED" in head and "Do not edit by hand" in head
    assert "models.json" in head
    assert "2026-10-16" in head
    assert "stale" in head.lower()


def test_source_hash_tracks_the_price_list(gen, doc):
    changed = copy.deepcopy(doc)
    changed["models"][0]["input_per_1m"] = changed["models"][0]["input_per_1m"] + 1
    assert gen.models_sha256(changed["models"]) != gen.models_sha256(doc["models"])
    assert _gateway_prices.SOURCE_MODELS_SHA256 == gen.models_sha256(doc["models"])


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d.update(currency="EUR"), "currency"),
        (lambda d: d["models"].append(dict(d["models"][0])), "duplicate"),
        (lambda d: d["models"].append({**d["models"][0], "id": d["models"][0]["id"].upper()}), "duplicate"),
        (lambda d: d["models"][0].update(cache_write_per_1m=1.0), "unknown field"),
        (lambda d: d["models"][0].pop("output_per_1m"), "output_per_1m"),
        (lambda d: d["models"][0].update(input_per_1m=-1), "input_per_1m"),
        (lambda d: d["models"][0].update(input_per_1m="0.3"), "input_per_1m"),
        (lambda d: d["models"][0].update(id=""), "id"),
        (lambda d: d.pop("models"), "models"),
    ],
)
def test_generator_rejects_a_price_list_it_cannot_represent(gen, doc, mutate, message):
    mutate(doc)
    with pytest.raises(ValueError, match=message):
        gen.render(doc, source_date="2026-10-16")


def test_cli_checks_by_default_and_writes_on_request(gen, tmp_path, monkeypatch):
    out = tmp_path / "_gateway_prices.py"
    monkeypatch.setattr(gen, "OUT", out)
    args = [str(FIXTURE), "--source-date", _gateway_prices.SOURCE_DATE]

    out.write_text("stale\n", encoding="utf-8")
    assert gen.main(args) == 1
    assert out.read_text(encoding="utf-8") == "stale\n"

    assert gen.main([*args, "--write"]) == 0
    assert out.read_text(encoding="utf-8") == SNAPSHOT.read_text(encoding="utf-8")
    assert gen.main(args) == 0
