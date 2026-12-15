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
import json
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


def _readme_ir(*, reverse: bool) -> dict:
    """The README's own example (five numbers, a 3,125-configuration grid),
    listed in one order -- or with every list reversed. Same strategy,
    different IR, exactly the freedom the translator has."""
    indicators = [_indicator("rsi14", "RSI", 14), _indicator("sma50", "SMA", 50), _indicator("sma200", "SMA", 200)]
    entry = [{"left": "rsi14", "op": "<", "right": 30}, {"left": "sma50", "op": ">", "right": "sma200"}]
    if reverse:
        indicators.reverse()
        entry.reverse()
    return {
        "asset": {"ticker": "SPY", "asset_class": "equity"},
        "indicators": indicators,
        "entry": {"all_of": entry},
        "exit": {"left": "rsi14", "op": ">", "right": 70},
        "position": {"direction": "long", "size": "full"},
        "risk": None,
    }


def _content_of(ir: dict, config: dict) -> frozenset:
    """A configuration described by what it sets, not where the IR keeps it."""
    identity = {t.param_id: t.identity for t in extract_tunable_params(ir)}
    return frozenset((identity[pid], value) for pid, value in config.items())


def test_the_sample_does_not_depend_on_the_order_the_strategy_is_listed_in():
    forward, backward = _readme_ir(reverse=False), _readme_ir(reverse=True)
    fwd_tunables, bwd_tunables = extract_tunable_params(forward), extract_tunable_params(backward)
    # The positional ids really do differ between the two listings...
    assert {t.param_id for t in fwd_tunables} != {t.param_id for t in bwd_tunables}

    fwd = {_content_of(forward, c) for c in candidate_configs(fwd_tunables, plan_search(fwd_tunables))}
    bwd = {_content_of(backward, c) for c in candidate_configs(bwd_tunables, plan_search(bwd_tunables))}

    # ...and the sampled configurations, described by content, are identical.
    assert len(fwd) == MAX_CONFIGS_PER_FOLD
    assert fwd == bwd


def test_walk_forward_picks_the_same_configuration_however_the_strategy_is_listed(monkeypatch):
    """End to end: a score that depends only on WHAT a configuration sets
    (never on list positions) must yield the same winner on every fold for
    both listings -- the property the sampled search exists to preserve."""

    def content_score(ir):
        content = sorted((t.identity[:-1], t.value) for t in extract_tunable_params(ir))
        return random.Random(repr(content)).random(), 20

    monkeypatch.setattr(wf_module, "run_ir_backtest", _recording_stub(content_score, []))
    kwargs = dict(in_sample_bars=40, out_of_sample_bars=20, step_bars=20)
    results = {}
    for reverse in (False, True):
        ir = _readme_ir(reverse=reverse)
        result = run_walk_forward(ir, _price_data(120), **kwargs)
        results[reverse] = [_content_of(ir, fold.chosen_params) for fold in result.folds]

    assert len(results[False]) == 4
    assert results[False] == results[True]


def _twin_rsi_ir(*, swap: bool) -> dict:
    """Two RSI(14)s with identical content and different jobs -- one drives
    the entry, the other the exit -- plus enough thresholds to force a
    sampled search. Content alone cannot tell the twins apart; their role can."""
    indicators = [_indicator("rsi_in", "RSI", 14), _indicator("rsi_out", "RSI", 14)]
    if swap:
        indicators.reverse()
    return {
        "asset": {"ticker": "SPY", "asset_class": "equity"},
        "indicators": indicators,
        "entry": {"all_of": [{"left": "rsi_in", "op": "<", "right": 30}, {"left": "rsi_in", "op": ">", "right": 5}]},
        "exit": {"left": "rsi_out", "op": ">", "right": 70},
        "position": {"direction": "long", "size": "full"},
        "risk": None,
    }


def test_twin_indicators_with_different_roles_sample_the_same_way_in_either_order():
    """Only the indicators list is reordered here, so every param_id is the
    same in both listings and the samples can be compared directly. (Comparing
    by `identity` would be circular: it is the thing under test.)"""
    a, b = _twin_rsi_ir(swap=False), _twin_rsi_ir(swap=True)
    ta, tb = extract_tunable_params(a), extract_tunable_params(b)
    assert plan_search(ta).sampled  # 5 tunables: 3,125 configurations
    assert {t.param_id for t in ta} == {t.param_id for t in tb}

    sample_a = {frozenset(c.items()) for c in candidate_configs(ta, plan_search(ta))}
    sample_b = {frozenset(c.items()) for c in candidate_configs(tb, plan_search(tb))}

    assert sample_a == sample_b


def test_the_last_tie_break_does_not_depend_on_parameter_order():
    """Two candidates tied on Sharpe, distance from the stated values and
    magnitude: only the final canonical tie-break separates them, and it
    must pick the same one however the parameters are listed."""
    ir = _readme_ir(reverse=False)
    tunables = extract_tunable_params(ir)
    rsi_period = next(t for t in tunables if t.param_id == "indicators.rsi14.period")
    entry_threshold = next(t for t in tunables if t.param_id == "entry.all_of.0.right")
    pair = [rsi_period, entry_threshold]
    stated = {t.param_id: t.value for t in tunables}

    def candidate(period, threshold):
        return {**stated, rsi_period.param_id: period, entry_threshold.param_id: threshold}

    # 14 -> 16 and 30 -> 28 versus 14 -> 12 and 30 -> 32: same distance (4),
    # same magnitude, same Sharpe.
    scored = [(candidate(16, 28), 1.0, 20, 0.1, None), (candidate(12, 32), 1.0, 20, 0.1, None)]
    forward = wf_module._select_best(scored, stated, pair)
    backward = wf_module._select_best(scored, stated, list(reversed(pair)))

    assert forward[0] == backward[0]


def test_a_parameter_identity_describes_content_not_position():
    tunables = {t.param_id: t for t in extract_tunable_params(_readme_ir(reverse=False))}
    rsi14 = ("indicator", "RSI", "close", 14)
    sma50, sma200 = ("indicator", "SMA", "close", 50), ("indicator", "SMA", "close", 200)
    entry_group = (
        "all_of",
        (("comparison", "<", rsi14, ("number", 30.0)), ("comparison", ">", sma50, sma200)),
    )
    rsi14_roles = (
        ("entry", "left", "<", ("number", 30.0), (entry_group,)),
        ("exit", "left", ">", ("number", 70.0), ()),
    )

    assert tunables["indicators.sma200.period"].identity == (
        "period", "SMA", "close", 200, (("entry", "right", ">", sma50, (entry_group,)),),
    )
    assert tunables["entry.all_of.0.right"].identity == (
        "threshold", "entry", "right", "<", (*rsi14, rsi14_roles), 30, (entry_group,),
    )


def _apply(ir: dict, tunables, config: dict) -> dict:
    """The concrete strategy a configuration describes."""
    from app.robustness.params import set_in_copy

    out = ir
    for t in tunables:
        out = set_in_copy(out, t.path, config[t.param_id])
    return out


def _canonical(cond):
    """A condition tree with every group's children sorted -- an independent,
    deliberately naive restatement of "AND and OR are commutative", so tests
    can compare strategies without trusting the identity under test."""
    for key in ("all_of", "any_of"):
        if key in cond:
            return {key: sorted((_canonical(c) for c in cond[key]), key=json.dumps)}
    return cond


def _strategies_searched(ir: dict) -> set[str]:
    tunables = extract_tunable_params(ir)
    out = set()
    for config in candidate_configs(tunables, plan_search(tunables)):
        concrete = _apply(ir, tunables, config)
        out.add(json.dumps({
            "indicators": sorted(concrete["indicators"], key=lambda i: i["id"]),
            "entry": _canonical(concrete["entry"]),
            "exit": _canonical(concrete["exit"]),
        }, sort_keys=True))
    return out


def _branchy_ir(*, swap: bool) -> dict:
    """"RSI < 30 and close > SMA200, OR RSI < 30 and EMA20 > SMA50": the
    same threshold, with identical content, in two different branches.
    Swapping the branches is the same strategy."""
    branches = [
        {"all_of": [{"left": "rsi14", "op": "<", "right": 30}, {"left": "close", "op": ">", "right": "sma200"}]},
        {"all_of": [{"left": "rsi14", "op": "<", "right": 30}, {"left": "ema20", "op": ">", "right": "sma50"}]},
    ]
    if swap:
        branches.reverse()
    return {
        "asset": {"ticker": "SPY", "asset_class": "equity"},
        "indicators": [
            _indicator("rsi14", "RSI", 14), _indicator("sma200", "SMA", 200),
            _indicator("ema20", "EMA", 20), _indicator("sma50", "SMA", 50),
        ],
        "entry": {"any_of": branches},
        "exit": {"left": "rsi14", "op": ">", "right": 70},
        "position": {"direction": "long", "size": "full"},
        "risk": None,
    }


def _twins_in_one_group_ir(*, swap: bool) -> dict:
    """Two RSI(14) twins, each compared with "< 30" inside ONE OR group, one
    of them also driving the exit. Same content, same group, different jobs:
    only the role of the indicator each threshold is compared against tells
    the two thresholds apart. Swapping the OR's children is the same strategy."""
    branches = [{"left": "rsi_a", "op": "<", "right": 30}, {"left": "rsi_b", "op": "<", "right": 30}]
    if swap:
        branches.reverse()
    return {
        "asset": {"ticker": "SPY", "asset_class": "equity"},
        "indicators": [_indicator("rsi_a", "RSI", 14), _indicator("rsi_b", "RSI", 14)],
        "entry": {"any_of": branches},
        "exit": {"left": "rsi_b", "op": ">", "right": 70},
        "position": {"direction": "long", "size": "full"},
        "risk": None,
    }


@pytest.mark.parametrize(
    "factory",
    [
        _branchy_ir,
        lambda swap: _readme_ir(reverse=swap),
        lambda swap: _twin_rsi_ir(swap=swap),
        _twins_in_one_group_ir,
    ],
    ids=["same-threshold-in-two-branches", "readme-reversed", "twin-indicators", "twins-in-one-group"],
)
def test_two_listings_of_one_strategy_search_the_same_strategies(factory):
    """The strongest form of the order-independence claim, checked without
    trusting `identity`: apply every sampled configuration, restate each
    resulting strategy canonically, and require the two listings to have
    searched exactly the same set of strategies."""
    a, b = factory(swap=False), factory(swap=True)
    assert plan_search(extract_tunable_params(a)).sampled

    assert _strategies_searched(a) == _strategies_searched(b)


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


def _reference_folds(n_bars: int, is_bars: int, oos_bars: int, step: int) -> list[tuple[int, int]]:
    """The fold schedule as walk-forward defined it before Phase 12C,
    restated independently: every start 0, step, 2*step, ... whose in-sample
    plus out-of-sample span still fits inside the history."""
    folds = []
    start = 0
    while start + is_bars + oos_bars <= n_bars:
        folds.append((start, start + is_bars))
        start += step
    return folds


@pytest.mark.parametrize("n_bars", [0, 59, 60, 61, 79, 80, 81, 99, 100, 250])
def test_fold_count_matches_the_original_schedule_at_every_boundary(monkeypatch, n_bars):
    """`fold_count` is what the budget counts from before a run, and since
    Phase 12C walk-forward iterates it too -- so comparing the two would
    compare it with itself. The check that means something is against the
    original while-loop schedule, restated independently above, including
    where each fold's windows start."""
    monkeypatch.setattr(wf_module, "run_ir_backtest", _recording_stub(lambda ir: (1.0, 20), []))
    kwargs = dict(in_sample_bars=40, out_of_sample_bars=20, step_bars=20)
    price_data = _price_data(max(n_bars, 1)).iloc[:n_bars]
    expected = _reference_folds(n_bars, 40, 20, 20)

    result = run_walk_forward(_two_tunable_ir(), price_data, **kwargs)

    assert fold_count(n_bars, **kwargs) == len(expected) == len(result.folds)
    for fold, (is_start, oos_start) in zip(result.folds, expected):
        assert fold.is_start == str(price_data.index[is_start].date())
        assert fold.oos_start == str(price_data.index[oos_start].date())


def test_fold_count_rejects_a_non_positive_step():
    with pytest.raises(ValueError):
        fold_count(1000, step_bars=0)
