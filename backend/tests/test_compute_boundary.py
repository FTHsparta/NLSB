"""Phase 12C: the compute boundary (`app.compute`, `app.engine.meter`).

Four limits stand between a request and the engine, and each is pinned here
at the layer it lives in AND at the HTTP boundary a stranger actually hits:

  1. Strategy size: more than MAX_TUNABLE_PARAMS adjustable numbers, or more
     than MAX_COMPARISONS conditions, is declined at /translate (before any
     gate) and at /confirm (direct POST).
  2. Run size: a run's backtests are counted before it starts -- exactly, as
     the meter proves against real runs, sampled and unsampled -- and a
     window too long for the budget is refused with a start date that still
     fits a month later, never clamped. No-exit strategies are exempt.
  3. Concurrency: at most N runs at once and a short line behind them; a
     full line is refused at once (503), a waiter that times out gets a 503
     with Retry-After, and a client with a run already in flight gets a
     429. Cheap refusals never queue, a run slot is released on every path
     including a crash, and /health never needs a worker thread.
  4. Wall clock: a run past its deadline stops within one backtest -- the
     per-candidate `except Exception` in the sweeps cannot swallow it -- and
     the route answers 504 with the run's actual cost.

Plus the disclosure invariant: every result reports the search it ran.
"""

from __future__ import annotations

import json
import re
import threading
import time

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app import compute
from app.engine import meter as meter_module
from app.engine.meter import DeadlineExceeded, metered_run
from app.robustness.robustness import run_robustness
from app.robustness.search import MAX_CONFIGS_PER_FOLD, SEARCH_SEED
from app.translation import service
from app.translation.defaults import SEVERITY_WARNING, Assumption
from app.translation.interpreter import IRInterpreterError


# --- Helpers ---------------------------------------------------------------


class FakeLLMClient:
    def __init__(self, response: str):
        self._response = response

    def complete(self, *, system, user):
        return self._response


def _indicator(ind_id: str, kind: str, period: int) -> dict:
    return {"id": ind_id, "type": kind, "params": {"period": period}, "source": "close"}


def _full_ir(*, tunables: int = 3) -> dict:
    """A schema-valid full IR with exactly `tunables` adjustable numbers:
    RSI period + entry 30 + exit 70, plus extra ANDed entry thresholds."""
    assert tunables >= 3
    entry = [{"left": "rsi14", "op": "<", "right": 30}]
    entry += [{"left": "rsi14", "op": ">", "right": 1 + i} for i in range(tunables - 3)]
    return {
        "asset": {"ticker": "SPY", "asset_class": "equity"},
        "indicators": [_indicator("rsi14", "RSI", 14)],
        "entry": {"all_of": entry} if len(entry) > 1 else entry[0],
        "exit": {"left": "rsi14", "op": ">", "right": 70},
        "position": {"direction": "long", "size": "full"},
        "risk": None,
    }


def _two_tunable_ir() -> dict:
    ir = _full_ir()
    ir["exit"] = {"left": "close", "op": "<", "right": "close"}  # no numeric constant
    return ir


def _price_data(n: int, start: str = "2015-01-01") -> pd.DataFrame:
    block = np.concatenate([-np.ones(20), np.ones(20)])
    reps = int(np.ceil((n - 1) / len(block)))
    deltas = np.tile(block, reps)[: n - 1]
    close = 100 + np.concatenate([[0], np.cumsum(deltas)])
    idx = pd.date_range(start, periods=n, freq="D")
    series = pd.Series(close, index=idx, dtype=float)
    return pd.DataFrame({"Open": series, "High": series, "Low": series, "Close": series})


@pytest.fixture
def api():
    """A client for the CURRENT `app.main`, resolved per test: test_docs_exposure
    reloads that module, and a client or override bound to a previous
    generation would silently test the wrong app (see conftest)."""
    import app.main as main

    def _use_prices(frame: pd.DataFrame):
        main.app.dependency_overrides[main.get_price_fetcher] = lambda: (
            lambda ticker, start, end=None, **kwargs: frame
        )

    client = TestClient(main.app)
    client.use_prices = _use_prices
    yield client
    main.app.dependency_overrides.clear()


def _confirm(client, ir, *, assumptions=(), start="2015-01-01"):
    return client.post(
        "/confirm",
        json={"ir": ir, "assumptions": list(assumptions), "ticker": "SPY", "start": start},
    )


# --- 1. Strategy size --------------------------------------------------------


def test_the_strategy_size_limit_admits_ten_numbers_and_declines_eleven():
    assert compute.MAX_TUNABLE_PARAMS == 10
    assert compute.complexity_reason(_full_ir(tunables=10)) is None

    reason = compute.complexity_reason(_full_ir(tunables=11))
    assert reason is not None
    assert "11 adjustable numbers" in reason
    assert "at most 10" in reason


def test_translate_declines_an_oversized_strategy_before_any_gate_exists(monkeypatch):
    def _spy(*args, **kwargs):
        raise AssertionError("an oversized strategy must not reach the engine")

    monkeypatch.setattr(service, "run_robustness", _spy)
    monkeypatch.setattr(service, "run_ir_backtest", _spy)
    sparse = {
        "asset": {"ticker": "SPY"},
        "indicators": [{"id": "rsi14", "type": "RSI"}],
        "entry": {"all_of": [{"left": "rsi14", "op": ">", "right": k} for k in range(1, 11)]},
        "exit": {"left": "rsi14", "op": ">", "right": 70},
    }  # defaulted period + 10 entry thresholds + 1 exit threshold = 12 numbers

    response = service.translate("eleven-plus conditions", llm_client=FakeLLMClient(json.dumps(sparse)))

    assert response.status == "unsupported"
    assert response.ir is None and response.restatement is None
    assert "12 adjustable numbers" in response.message


def test_confirm_route_declines_an_oversized_strategy_with_400(api):
    api.use_prices(_price_data(200))
    resp = _confirm(api, _full_ir(tunables=11))

    assert resp.status_code == 400
    assert "adjustable numbers" in resp.json()["detail"]


def _many_comparisons_ir(n: int) -> dict:
    """Two indicators and `n` indicator-vs-indicator comparisons: only two
    tunable numbers, so the tunable cap alone would never notice it."""
    crosses = [{"left": "ema9", "op": "crosses_above", "right": "ema21"} for _ in range(n - 1)]
    return {
        "asset": {"ticker": "SPY", "asset_class": "equity"},
        "indicators": [_indicator("ema9", "EMA", 9), _indicator("ema21", "EMA", 21)],
        "entry": {"any_of": crosses} if len(crosses) > 1 else crosses[0],
        "exit": {"left": "ema9", "op": "crosses_below", "right": "ema21"},
        "position": {"direction": "long", "size": "full"},
        "risk": None,
    }


def test_the_comparison_limit_admits_twenty_conditions_and_declines_twenty_one():
    """Comparisons between indicators carry no tunable number, yet each one is
    re-evaluated in every backtest; 480 of them measured at 7x a typical
    backtest's cost. The tunable cap cannot see them -- this cap does."""
    assert compute.MAX_COMPARISONS == 20
    assert compute.complexity_reason(_many_comparisons_ir(20)) is None

    reason = compute.complexity_reason(_many_comparisons_ir(21))
    assert reason is not None and "21 conditions" in reason and "at most 20" in reason


def _padded_ir(groups: int) -> dict:
    """A two-condition strategy whose entry is wrapped in `groups - 1`
    single-child and/or groups (plus the exit's none): semantically
    identical to the unpadded strategy, but every group is extra schema
    validation and evaluation work in every backtest."""
    entry = {"left": "ema9", "op": "crosses_above", "right": "ema21"}
    for _ in range(groups):
        entry = {"all_of": [entry]}
    return {
        "asset": {"ticker": "SPY", "asset_class": "equity"},
        "indicators": [_indicator("ema9", "EMA", 9), _indicator("ema21", "EMA", 21)],
        "entry": entry,
        "exit": {"left": "ema9", "op": "crosses_below", "right": "ema21"},
        "position": {"direction": "long", "size": "full"},
        "risk": None,
    }


def test_the_group_limit_admits_twenty_and_or_groups_and_declines_twenty_one():
    """Padding a tree with single-child groups passes the comparison cap and
    the 40-level structural depth cap, and measured at up to 2.8x a typical
    backtest's cost on one machine. Groups are capped on their own."""
    assert compute.MAX_GROUPS == 20
    assert compute.complexity_reason(_padded_ir(20)) is None

    reason = compute.complexity_reason(_padded_ir(21))
    assert reason is not None and "21 and/or groups" in reason and "at most 20" in reason


def test_confirm_route_declines_too_many_conditions_with_400(api):
    api.use_prices(_price_data(200))
    resp = _confirm(api, _many_comparisons_ir(21))

    assert resp.status_code == 400
    assert "conditions" in resp.json()["detail"]
    assert compute.run_slots.active == 0


# --- 2. Run size -------------------------------------------------------------


@pytest.mark.parametrize(
    "ir_factory, n_bars, expected",
    [
        # Full grid: 2 tunables (10 sensitivity points), 25 configs, 7 folds.
        (_two_tunable_ir, 200, 10 + 7 * (25 + 1) + 2),
        # Sampled: 4 tunables (20 points), 625-config grid searched at 125, 2 folds.
        (lambda: _full_ir(tunables=4), 100, 20 + 2 * (125 + 1) + 2),
    ],
    ids=["full-grid", "sampled"],
)
def test_the_plan_counts_exactly_the_backtests_a_real_run_performs(ir_factory, n_bars, expected):
    windows = dict(in_sample_bars=60, out_of_sample_bars=20, step_bars=20)
    ir = ir_factory()
    price_data = _price_data(n_bars)
    plan = compute.plan_run(ir, len(price_data), **windows)

    with metered_run(None) as meter:
        run_robustness(ir, price_data, [], **windows)

    assert meter.backtests == plan.backtests == expected


def test_the_default_window_fits_the_default_budget_with_room_to_spare():
    """Eleven years of daily bars (~2,770, seven folds) plan 899 backtests for
    a typical three-number strategy. The default window grows with time --
    2015 to today was ~3,000 bars and eight folds by late 2026, 1,025
    backtests -- and even the largest strategy Deflate accepts stays far
    inside the 4,000 budget on it."""
    assert compute.plan_run(_full_ir(tunables=3), 2770).backtests == 15 + 7 * 126 + 2 == 899
    assert compute.plan_run(_full_ir(tunables=3), 3003).backtests == 15 + 8 * 126 + 2 == 1025
    assert compute.plan_run(_full_ir(tunables=10), 3003).backtests < compute.max_backtests_per_run()


def test_a_too_long_window_is_refused_with_a_start_date_that_still_fits_a_month_later():
    """The suggestion keeps the requested end, and with no end date that end
    is "today" -- so a start that fits to the exact bar would be refused again
    the next trading day. It must fit with SUGGESTION_SLACK_BARS of new history
    on top, and be no more conservative than that slack requires."""
    ir = _full_ir()  # 15 sensitivity + 126 per fold + 2
    price_data = _price_data(1600)
    budget = 200  # fits one fold (143), not two (269)
    slack = compute.SUGGESTION_SLACK_BARS

    with pytest.raises(compute.RunTooLargeError) as exc_info:
        compute.enforce_run_budget(ir, price_data, budget)

    message = str(exc_info.value)
    suggested = re.search(r"on or after (\d{4}-\d{2}-\d{2})", message).group(1)
    bars_from_suggestion = len(price_data) - price_data.index.get_loc(pd.Timestamp(suggested))

    # Fits today, and still fits once a month of new bars has arrived...
    assert compute.plan_run(ir, bars_from_suggestion).backtests <= budget
    assert compute.plan_run(ir, bars_from_suggestion + slack).backtests <= budget
    # ...and is exactly that conservative: one more bar beyond the slack would not fit.
    assert compute.plan_run(ir, bars_from_suggestion + slack + 1).backtests > budget
    assert "years of history" in message


def test_a_window_that_fits_returns_its_plan_untouched():
    plan = compute.enforce_run_budget(_full_ir(), _price_data(1600), budget=10_000)
    assert plan.folds == 3 and plan.backtests == 15 + 3 * 126 + 2


def test_a_budget_too_small_for_any_fold_says_so_instead_of_suggesting_nonsense():
    with pytest.raises(compute.RunTooLargeError, match="Even the shortest window"):
        compute.enforce_run_budget(_full_ir(), _price_data(1600), budget=50)


def test_no_exit_strategies_are_exempt_from_the_run_budget():
    """Walk-forward never runs on the no-exit path, so a long window costs a
    handful of backtests there -- refusing it would refuse nothing real."""
    no_exit = [Assumption(field="exit", value=None, reason="no exit stated", severity=SEVERITY_WARNING)]
    result = service.confirm_robustness(_full_ir(), _price_data(1600), no_exit, max_backtests=1)
    assert result["kind"] == "no_exit"


def test_confirm_route_maps_a_too_long_window_to_422(api, monkeypatch):
    monkeypatch.setenv("NLSB_MAX_BACKTESTS_PER_RUN", "200")
    api.use_prices(_price_data(1300))

    resp = _confirm(api, _full_ir())

    assert resp.status_code == 422
    assert "start date on or after" in resp.json()["detail"]
    assert compute.run_slots.active == 0


# --- 3. Concurrency ------------------------------------------------------------


def test_run_slots_cap_concurrency_and_give_up_after_the_queue_wait():
    slots = compute.RunSlots()
    assert slots.acquire(timeout=0)
    assert not slots.acquire(timeout=0.05)
    slots.release()
    assert slots.acquire(timeout=0)
    slots.release()
    assert slots.active == 0


def test_a_waiting_run_takes_the_slot_as_soon_as_it_frees():
    slots = compute.RunSlots()
    assert slots.acquire(timeout=0)
    got_it = threading.Event()

    def _waiter():
        if slots.acquire(timeout=5):
            got_it.set()

    waiter = threading.Thread(target=_waiter)
    waiter.start()
    assert not got_it.wait(0.1)  # still queued behind the running slot
    slots.release()
    assert got_it.wait(2)
    waiter.join()


def test_the_concurrency_cap_is_read_at_call_time(monkeypatch):
    monkeypatch.setenv("NLSB_CONFIRM_MAX_CONCURRENT", "2")
    slots = compute.RunSlots()
    assert slots.acquire(timeout=0) and slots.acquire(timeout=0)
    assert not slots.acquire(timeout=0)


def test_releasing_an_idle_slot_is_a_loud_bug_not_a_silent_one():
    with pytest.raises(RuntimeError):
        compute.RunSlots().release()


def test_a_full_line_is_refused_at_once_instead_of_holding_a_thread(monkeypatch):
    """Every waiter holds one of the server's shared worker threads, so the
    line is short and a request that finds it full must not wait at all --
    not even for its own (long) timeout."""
    monkeypatch.setenv("NLSB_CONFIRM_MAX_WAITING", "1")
    slots = compute.RunSlots()
    assert slots.acquire(timeout=0)  # running
    waiter = threading.Thread(target=slots.acquire, kwargs={"timeout": 2})
    waiter.start()
    deadline = time.monotonic() + 2
    while slots.waiting < 1 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert slots.waiting == 1  # the line is now full

    started = time.monotonic()
    assert not slots.acquire(timeout=30)
    assert time.monotonic() - started < 0.5

    slots.release()  # the waiter takes the slot...
    waiter.join()
    slots.release()  # ...and gives it back
    assert slots.active == 0 and slots.waiting == 0


def test_one_client_cannot_hold_two_places(monkeypatch):
    registry = compute.InFlightClients()
    with registry.claim("203.0.113.7"):
        with pytest.raises(compute.ClientBusy):
            with registry.claim("203.0.113.7"):
                pass
        with registry.claim("198.51.100.2"):  # anyone else is unaffected
            pass
    with registry.claim("203.0.113.7"):  # and the claim was released
        pass


def test_confirm_route_answers_429_when_this_client_already_has_a_run_in_flight(api):
    import app.main as main
    from starlette.requests import Request

    api.use_prices(_price_data(200))
    # TestClient requests arrive from one fixed peer; claim it as a run in flight.
    me = main.abuse.client_identity(Request({"type": "http", "headers": [], "client": ("testclient", 50000)}))
    with compute.in_flight.claim(me):
        resp = _confirm(api, _full_ir())

    assert resp.status_code == 429
    assert resp.json()["detail"] == compute.CLIENT_BUSY_DETAIL
    assert compute.run_slots.active == 0
    assert me not in compute.in_flight


def test_health_never_needs_a_worker_thread():
    """Queued /confirm requests occupy worker threads; /health answers on the
    event loop, so the platform's health check can't be starved into
    restarting the container mid-run."""
    import inspect

    import app.main as main

    assert inspect.iscoroutinefunction(main.health)


@pytest.mark.parametrize("raw", ["nan", "inf", "-5", "soon"])
def test_a_malformed_deadline_falls_back_to_the_default_instead_of_disabling_it(monkeypatch, raw):
    """`float("nan")` parses, and a NaN deadline would never fire -- every
    comparison with NaN is False. Malformed values must not switch it off."""
    monkeypatch.setenv("NLSB_CONFIRM_DEADLINE_SECONDS", raw)
    assert compute.deadline_seconds() == 180.0


def test_confirm_route_answers_503_with_retry_after_when_no_slot_frees(api, monkeypatch):
    monkeypatch.setenv("NLSB_CONFIRM_QUEUE_SECONDS", "0.05")
    api.use_prices(_price_data(200))
    assert compute.run_slots.acquire(timeout=0)  # another run is in progress
    try:
        resp = _confirm(api, _full_ir())
    finally:
        compute.run_slots.release()

    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "60"
    assert resp.json()["detail"] == compute.BUSY_DETAIL


def test_a_request_refused_on_its_merits_never_waits_for_a_slot(api, monkeypatch):
    """Cheap refusals run before the guard: with every slot taken and no
    queue at all, a stop-bearing IR still gets its own 400, not a 503."""
    monkeypatch.setenv("NLSB_CONFIRM_QUEUE_SECONDS", "0")
    api.use_prices(_price_data(200))
    stop_bearing = {**_full_ir(), "risk": {"stop_loss_pct": 0.05, "take_profit_pct": None}}
    assert compute.run_slots.acquire(timeout=0)
    try:
        resp = _confirm(api, stop_bearing)
    finally:
        compute.run_slots.release()

    assert resp.status_code == 400
    assert "stop-loss" in resp.json()["detail"]


def test_the_slot_is_released_when_a_run_crashes(api, monkeypatch):
    import app.main as main

    def _boom(*args, **kwargs):
        raise RuntimeError("engine fell over")

    monkeypatch.setattr(service, "run_robustness", _boom)
    api.use_prices(_price_data(200))
    # The production 500 handler answers, but Starlette re-raises for the
    # server log; let the client see the response instead of the exception.
    crash_client = TestClient(main.app, raise_server_exceptions=False)

    resp = _confirm(crash_client, _full_ir())

    assert resp.status_code == 500
    assert "engine fell over" not in resp.text
    assert compute.run_slots.active == 0


def test_the_slot_is_held_for_exactly_the_run(api, monkeypatch):
    seen = []

    def _observe(*args, **kwargs):
        seen.append(compute.run_slots.active)
        return run_robustness(*args, **kwargs)

    monkeypatch.setattr(service, "run_robustness", _observe)
    api.use_prices(_price_data(200))

    resp = _confirm(api, _full_ir())

    assert resp.status_code == 200
    assert seen == [1]
    assert compute.run_slots.active == 0


# --- 4. Wall clock ------------------------------------------------------------


def test_the_meter_counts_inside_a_run_and_is_inert_outside_one():
    meter_module.tick()  # no active run: nothing to count, nothing to raise
    with metered_run(None) as meter:
        for _ in range(3):
            meter_module.tick()
    assert meter.backtests == 3
    assert meter_module.active_meter() is None


def test_deadline_exceeded_cannot_be_swallowed_by_except_exception():
    assert issubclass(DeadlineExceeded, BaseException)
    assert not issubclass(DeadlineExceeded, Exception)


@pytest.mark.parametrize(
    "deadline, where",
    [(10, "sensitivity sweep (15 grid points)"), (40, "walk-forward in-sample search")],
)
def test_an_overdue_run_stops_within_one_backtest_despite_the_sweeps_catch_alls(deadline, where):
    """A clock that advances one second per reading: the run must stop after
    exactly `deadline` backtests, wherever that lands. Sensitivity and
    walk-forward both catch Exception per candidate; if the deadline were an
    Exception, either sweep would record it as a failed candidate and carry
    on -- so the cut is placed inside each of them in turn."""
    ticks = iter(range(10_000))
    with pytest.raises(DeadlineExceeded) as exc_info:
        with metered_run(deadline, clock=lambda: float(next(ticks))):
            run_robustness(_full_ir(), _price_data(1300), [])

    assert exc_info.value.meter.backtests == deadline, where


def test_the_indicator_memo_changes_speed_not_results(monkeypatch):
    """A metered run computes each indicator series once per price frame and
    reuses it across the candidates that share it. Reuse must be invisible:
    the whole result, serialized, is identical to an unmetered run's -- while
    RSI's smoothing loop runs a small fraction as often."""
    from app.translation import interpreter

    calls = {"n": 0}
    real_rsi = interpreter.wilder_rsi

    def counting_rsi(*args, **kwargs):
        calls["n"] += 1
        return real_rsi(*args, **kwargs)

    monkeypatch.setattr(interpreter, "wilder_rsi", counting_rsi)
    ir = {
        "asset": {"ticker": "SPY", "asset_class": "equity"},
        "indicators": [_indicator("rsi14", "RSI", 14), _indicator("rsi7", "RSI", 7)],
        "entry": {"all_of": [{"left": "rsi14", "op": "<", "right": 30}, {"left": "rsi7", "op": "<", "right": 20}]},
        "exit": {"left": "rsi14", "op": ">", "right": 70},
        "position": {"direction": "long", "size": "full"},
        "risk": None,
    }  # five tunables: a sampled search, so both the grid and the sample are exercised
    windows = dict(in_sample_bars=60, out_of_sample_bars=20, step_bars=20)
    price_data = _price_data(90)  # one fold: enough to share a slice across 125 candidates

    plain = run_robustness(ir, price_data, [], **windows)
    calls_plain, calls["n"] = calls["n"], 0
    with metered_run(None):
        memoized = run_robustness(ir, price_data, [], **windows)
    calls_memoized = calls["n"]

    assert json.dumps(memoized, sort_keys=True) == json.dumps(plain, sort_keys=True)
    assert calls_memoized * 5 < calls_plain


def test_the_memo_never_lends_a_series_across_a_period_of_a_different_type():
    """JSON Schema counts 14.0 as an integer and Python hashes 14.0 == 14, but
    the indicator code does not treat them alike. A float period fails the
    same way with or without the memo -- the memo must never let it borrow a
    series computed for an int period that an unmetered run would not have
    used (an independent review found exactly that)."""
    ir = {
        "asset": {"ticker": "SPY", "asset_class": "equity"},
        "indicators": [_indicator("rsi_a", "RSI", 14), _indicator("rsi_b", "RSI", 14)],
        "entry": {"left": "rsi_a", "op": "<", "right": 30},
        "exit": {"left": "rsi_b", "op": ">", "right": 70},
        "position": {"direction": "long", "size": "full"},
        "risk": None,
    }
    ir["indicators"][1]["params"]["period"] = 14.0
    windows = dict(in_sample_bars=60, out_of_sample_bars=20, step_bars=20)

    with pytest.raises(TypeError):
        run_robustness(ir, _price_data(90), [], **windows)
    with pytest.raises(TypeError), metered_run(None):
        run_robustness(ir, _price_data(90), [], **windows)


def test_confirm_route_maps_the_deadline_to_504_and_frees_the_slot(api, monkeypatch):
    monkeypatch.setenv("NLSB_CONFIRM_DEADLINE_SECONDS", "0")
    api.use_prices(_price_data(200))

    resp = _confirm(api, _full_ir())

    assert resp.status_code == 504
    assert "stopped after" in resp.json()["detail"]
    assert compute.run_slots.active == 0


# --- Disclosure ------------------------------------------------------------------


def test_every_confirm_result_reports_the_walk_forward_search(api):
    api.use_prices(_price_data(200))
    resp = _confirm(api, _full_ir())

    assert resp.status_code == 200
    assert resp.json()["walk_forward"]["search"] == {
        "grid_size": 125,
        "configs_per_fold": 125,
        "sampled": False,
        "seed": None,
    }


def test_a_sampled_search_is_disclosed_with_its_seed():
    windows = dict(in_sample_bars=60, out_of_sample_bars=20, step_bars=20)
    result = run_robustness(_full_ir(tunables=4), _price_data(100), [], **windows)

    assert result["walk_forward"]["search"] == {
        "grid_size": 625,
        "configs_per_fold": MAX_CONFIGS_PER_FOLD,
        "sampled": True,
        "seed": SEARCH_SEED,
    }


def test_the_direct_confirm_path_also_declines_an_oversized_strategy():
    with pytest.raises(IRInterpreterError, match="adjustable numbers"):
        service.confirm(_full_ir(tunables=11), _price_data(200))


def test_the_methodology_page_states_the_limits_the_code_enforces():
    """/methodology states the Phase 12C constants in words, and copy is the
    one place a changed constant would go stale silently. This crosses the
    repo boundary on purpose -- the fixture dumpers already do -- so changing
    any of them without its sentence fails here, in the backend suite,
    next to the code that changed."""
    from pathlib import Path

    copy = (
        Path(__file__).resolve().parents[2] / "frontend" / "components" / "chrome" / "howDeflateWorksContent.ts"
    ).read_text(encoding="utf-8")
    words = {10: "ten", 20: "twenty"}

    assert f"when there are {MAX_CONFIGS_PER_FOLD} or fewer" in copy
    assert f"a fixed, repeatable sample of {MAX_CONFIGS_PER_FOLD}" in copy
    assert f"more than {words[compute.MAX_TUNABLE_PARAMS]} adjustable numbers" in copy
    assert f"more than {words[compute.MAX_COMPARISONS]} conditions" in copy
    # One number states both limits on the page, so the two caps must agree.
    assert compute.MAX_GROUPS == compute.MAX_COMPARISONS
    assert f"more than {words[compute.MAX_GROUPS]} conditions or and/or groups" in copy
