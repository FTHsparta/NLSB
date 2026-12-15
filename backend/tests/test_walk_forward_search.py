"""Phase 12C: walk-forward's capped in-sample search (`app.robustness.search`).

The contract, in the order these tests pin it:
  1. A grid of at most MAX_CONFIGS_PER_FOLD configurations is searched exactly
     as before this phase -- same candidates, same order. Every strategy with
     three or fewer tunable numbers falls here.
  2. A larger grid is searched as a sample of exactly that many, which always
     contains the stated configuration, never repeats one, and is the same
     sample every time (pinned literally, so a seed or algorithm change
     cannot slip through as "still deterministic").
  3. The sampler is uniform, and its index arithmetic is the inverse of
     `itertools.product`'s ordering.
  4. Walk-forward evaluates exactly the planned configurations on every
     fold, still breaks ties toward the stated values, and reports the plan.
"""

from __future__ import annotations

import itertools
import random
from collections import Counter

import numpy as np
import pandas as pd
import pytest

from app.engine.backtest import BacktestResult
from app.robustness import walk_forward as wf_module
from app.robustness.params import extract_tunable_params
from app.robustness.search import (
    MAX_CONFIGS_PER_FOLD,
    SEARCH_SEED,
    SearchPlan,
    _config_at,
    _flat_index,
    _floyd_sample,
    candidate_configs,
    plan_search,
)
from app.robustness.walk_forward import fold_count, run_walk_forward


def _indicator(ind_id: str, kind: str, period: int) -> dict:
    return {"id": ind_id, "type": kind, "params": {"period": period}, "source": "close"}


def _ir(*, extra_thresholds: int = 0) -> dict:
    """RSI(14) < 30 entry, RSI > 70 exit (3 tunables), plus `extra_thresholds`
    more numeric conditions ANDed onto the entry -- one tunable each."""
    entry = [{"left": "rsi14", "op": "<", "right": 30}]
    entry += [{"left": "rsi14", "op": ">", "right": 5 + i} for i in range(extra_thresholds)]
    return {
        "asset": {"ticker": "SPY", "asset_class": "equity"},
        "indicators": [_indicator("rsi14", "RSI", 14)],
        "entry": {"all_of": entry} if len(entry) > 1 else entry[0],
        "exit": {"left": "rsi14", "op": ">", "right": 70},
        "position": {"direction": "long", "size": "full"},
        "risk": None,
    }


def _two_tunable_ir() -> dict:
    """Period + entry threshold; the exit is the always-false sentinel."""
    return {
        "asset": {"ticker": "SPY", "asset_class": "equity"},
        "indicators": [_indicator("rsi14", "RSI", 14)],
        "entry": {"left": "rsi14", "op": "<", "right": 30},
        "exit": {"left": "close", "op": "<", "right": "close"},
        "position": {"direction": "long", "size": "full"},
        "risk": None,
    }


def _stated(tunables) -> dict:
    return {t.param_id: t.value for t in tunables}


# --- 1. Small grids: exactly as before --------------------------------------


def test_a_small_grid_is_searched_exactly_as_before_in_product_order():
    tunables = extract_tunable_params(_ir())
    plan = plan_search(tunables)

    assert plan == SearchPlan(grid_size=125, configs_per_fold=125, sampled=False, seed=None)
    expected = [
        dict(zip([t.param_id for t in tunables], values))
        for values in itertools.product(*[t.grid for t in tunables])
    ]
    assert candidate_configs(tunables, plan) == expected


def test_three_numbers_is_the_largest_strategy_searched_in_full():
    """The cap is the full grid of a three-number strategy -- so 3 is
    unsampled and 4 is the first sampled size, by construction."""
    three = plan_search(extract_tunable_params(_ir()))
    four = plan_search(extract_tunable_params(_ir(extra_thresholds=1)))

    assert MAX_CONFIGS_PER_FOLD == 125 == three.grid_size
    assert not three.sampled
    assert four == SearchPlan(grid_size=625, configs_per_fold=125, sampled=True, seed=SEARCH_SEED)


def test_a_strategy_with_no_tunables_searches_its_single_configuration():
    assert plan_search([]) == SearchPlan(grid_size=1, configs_per_fold=1, sampled=False, seed=None)
    assert candidate_configs([], plan_search([])) == [{}]


def test_plan_search_rejects_a_cap_below_one():
    with pytest.raises(ValueError):
        plan_search(extract_tunable_params(_ir()), 0)


# --- 2. Large grids: a fixed sample that always holds the stated config -----


@pytest.mark.parametrize("extra", [1, 2, 4, 7])
def test_a_large_grid_is_sampled_to_exactly_the_cap_with_no_repeats(extra):
    tunables = extract_tunable_params(_ir(extra_thresholds=extra))
    configs = candidate_configs(tunables, plan_search(tunables))

    assert len(configs) == MAX_CONFIGS_PER_FOLD
    assert len({tuple(sorted(c.items())) for c in configs}) == MAX_CONFIGS_PER_FOLD


@pytest.mark.parametrize("extra", [1, 2, 4, 7])
def test_the_sample_always_contains_the_stated_configuration(extra):
    tunables = extract_tunable_params(_ir(extra_thresholds=extra))
    configs = candidate_configs(tunables, plan_search(tunables))
    assert _stated(tunables) in configs


def test_the_stated_configuration_is_kept_even_at_a_clipped_grid_edge():
    """period=1 clips its grid to (1, 3, 5): the stated value sits at index 0,
    the boundary where an off-by-one in the skip-the-stated mapping would show."""
    ir = _ir(extra_thresholds=2)
    ir["indicators"][0]["params"]["period"] = 1
    tunables = extract_tunable_params(ir)
    assert tunables[0].grid == (1, 3, 5)

    for cap in (1, 2, 7, 125):
        configs = candidate_configs(tunables, plan_search(tunables, cap))
        assert _stated(tunables) in configs
        assert len(configs) == cap


def test_every_sampled_config_lies_on_the_grid():
    tunables = extract_tunable_params(_ir(extra_thresholds=3))
    grids = {t.param_id: set(t.grid) for t in tunables}
    for config in candidate_configs(tunables, plan_search(tunables)):
        assert all(config[pid] in grids[pid] for pid in grids)


def test_the_sample_is_identical_on_every_call():
    tunables = extract_tunable_params(_ir(extra_thresholds=4))
    plan = plan_search(tunables)
    assert candidate_configs(tunables, plan) == candidate_configs(tunables, plan)


def test_the_sample_is_pinned_literally():
    """Determinism alone would not catch a changed seed or sampler: both are
    still deterministic. Pinning the actual configurations does. If this
    fails, the walk-forward results of every sampled strategy just changed --
    that needs a LOG.md entry, not an updated literal."""
    tunables = extract_tunable_params(_two_tunable_ir())
    configs = candidate_configs(tunables, plan_search(tunables, 5))

    assert [(c["indicators.rsi14.period"], c["entry.right"]) for c in configs] == [
        (10, 24),
        (12, 30),
        (12, 33),
        (14, 30),
        (14, 33),
    ]


# --- 3. The sampler and its index arithmetic ---------------------------------


def test_floyd_sample_returns_k_distinct_values_in_range():
    rng = random.Random(1)
    for population, k in [(1, 1), (10, 0), (10, 10), (1000, 37)]:
        sample = _floyd_sample(population, k, rng)
        assert len(sample) == k
        assert all(0 <= v < population for v in sample)


def test_floyd_sample_rejects_impossible_requests():
    with pytest.raises(ValueError):
        _floyd_sample(3, 4, random.Random(0))


def test_floyd_sample_is_uniform():
    """Every element of range(6) should appear in a 3-sample half the time.
    12,000 draws put the binomial standard error near 0.0046; 0.02 is a
    four-sigma band, so this is a real check that never flakes."""
    rng = random.Random(7)
    trials = 12_000
    counts = Counter()
    for _ in range(trials):
        counts.update(_floyd_sample(6, 3, rng))
    for value in range(6):
        assert abs(counts[value] / trials - 0.5) < 0.02


def test_flat_index_and_config_at_invert_itertools_product():
    grids = [(1, 2, 3), ("a", "b", "c", "d"), (True, False)]
    for index, config in enumerate(itertools.product(*grids)):
        assert _config_at(index, grids) == config
        digits = [grid.index(value) for grid, value in zip(grids, config)]
        assert _flat_index(digits, grids) == index


# --- 4. Walk-forward runs the plan, and says so ------------------------------


def _oscillating_close(n: int) -> pd.Series:
    block = np.concatenate([-np.ones(20), np.ones(20)])
    reps = int(np.ceil((n - 1) / len(block)))
    deltas = np.tile(block, reps)[: n - 1]
    close = 100 + np.concatenate([[0], np.cumsum(deltas)])
    return pd.Series(close, index=pd.date_range("2015-01-01", periods=n, freq="D"), dtype=float)


def _price_data(n: int) -> pd.DataFrame:
    close = _oscillating_close(n)
    return pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close})


def _recording_stub(score, calls):
    """Stand-in for run_ir_backtest that records each IR it was asked to run."""

    def _stub(ir, price_data, fees=0.0, slippage=0.0, init_cash=10_000):
        calls.append(ir)
        sharpe, trades = score(ir)
        return BacktestResult(
            total_return=0.0,
            annualized_return=0.0,
            sharpe_ratio=sharpe,
            max_drawdown=0.0,
            win_rate=0.5,
            num_trades=trades,
            start=str(price_data.index[0].date()),
            end=str(price_data.index[-1].date()),
        )

    return _stub


def test_walk_forward_evaluates_exactly_the_planned_configs_on_every_fold(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(wf_module, "run_ir_backtest", _recording_stub(lambda ir: (1.0, 20), calls))
    ir = _ir(extra_thresholds=1)  # 625-config grid -> sampled to 125

    result = run_walk_forward(ir, _price_data(80), in_sample_bars=40, out_of_sample_bars=20, step_bars=20)

    assert len(result.folds) == 2
    assert len(calls) == len(result.folds) * (MAX_CONFIGS_PER_FOLD + 1)  # IS search + one OOS each


def test_walk_forward_still_breaks_ties_toward_the_stated_values_when_sampling(monkeypatch):
    monkeypatch.setattr(wf_module, "run_ir_backtest", _recording_stub(lambda ir: (1.0, 20), []))
    ir = _ir(extra_thresholds=3)  # 15,625-config grid, sampled
    stated = _stated(extract_tunable_params(ir))

    result = run_walk_forward(ir, _price_data(80), in_sample_bars=40, out_of_sample_bars=20, step_bars=20)

    assert result.search.sampled
    assert all(fold.chosen_params == stated for fold in result.folds)


def test_walk_forward_reports_the_search_it_ran(monkeypatch):
    monkeypatch.setattr(wf_module, "run_ir_backtest", _recording_stub(lambda ir: (1.0, 20), []))
    kwargs = dict(in_sample_bars=40, out_of_sample_bars=20, step_bars=20)

    full = run_walk_forward(_two_tunable_ir(), _price_data(80), **kwargs)
    sampled = run_walk_forward(_ir(extra_thresholds=2), _price_data(80), **kwargs)

    assert full.search == SearchPlan(grid_size=25, configs_per_fold=25, sampled=False, seed=None)
    assert sampled.search == SearchPlan(grid_size=3125, configs_per_fold=125, sampled=True, seed=SEARCH_SEED)


@pytest.mark.parametrize("n_bars", [0, 59, 60, 61, 79, 80, 81, 99, 100, 250])
def test_fold_count_is_exactly_the_number_of_folds_walk_forward_makes(monkeypatch, n_bars):
    """`fold_count` is what the budget layer counts from before a run, so it
    must agree with the run itself at every boundary, not just typical sizes."""
    monkeypatch.setattr(wf_module, "run_ir_backtest", _recording_stub(lambda ir: (1.0, 20), []))
    kwargs = dict(in_sample_bars=40, out_of_sample_bars=20, step_bars=20)
    price_data = _price_data(max(n_bars, 1)).iloc[:n_bars]

    result = run_walk_forward(_two_tunable_ir(), price_data, **kwargs)

    assert fold_count(n_bars, **kwargs) == len(result.folds)


def test_fold_count_rejects_a_non_positive_step():
    with pytest.raises(ValueError):
        fold_count(1000, step_bars=0)
