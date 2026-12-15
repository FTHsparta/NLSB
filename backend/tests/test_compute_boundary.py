"""Phase 12C: the compute boundary (`app.compute`, `app.engine.meter`).

Four limits stand between a request and the engine, and each is pinned here
at the layer it lives in AND at the HTTP boundary a stranger actually hits:

  1. Strategy size: more than MAX_TUNABLE_PARAMS adjustable numbers is
     declined at /translate (before any gate) and at /confirm (direct POST).
  2. Run size: a run's backtests are counted before it starts -- exactly, as
     the meter proves against a real run -- and a window too long for the
     budget is refused with the start date that fits (tightly: one bar more
     would not), never clamped. No-exit strategies are exempt.
  3. Concurrency: at most N runs at once; the rest wait briefly, then get a
     503 with Retry-After. Cheap refusals never queue, and a run slot is
     released on every path, including a crash.
  4. Wall clock: a run past its deadline stops within one backtest -- the
     per-candidate `except Exception` in the sweeps cannot swallow it -- and
     the route answers 504 with the run's actual cost.

Plus the disclosure invariant: every result reports the search it ran.
"""

from __future__ import annotations

import json
import re
import threading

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


# --- 2. Run size -------------------------------------------------------------


def test_the_plan_counts_exactly_the_backtests_a_real_run_performs():
    windows = dict(in_sample_bars=60, out_of_sample_bars=20, step_bars=20)
    ir = _two_tunable_ir()
    price_data = _price_data(200)
    plan = compute.plan_run(ir, len(price_data), **windows)
    assert plan.folds == 7

    with metered_run(None) as meter:
        run_robustness(ir, price_data, [], **windows)

    assert meter.backtests == plan.backtests == 10 + 7 * (25 + 1) + 2


def test_the_default_window_fits_the_default_budget_with_room_to_spare():
    """The default 2015-to-today window is ~2,770 bars (7 folds): a typical
    three-number strategy plans 899 backtests, and even the largest strategy
    Deflate accepts stays far inside the 4,000 budget."""
    assert compute.plan_run(_full_ir(tunables=3), 2770).backtests == 15 + 7 * 126 + 2 == 899
    assert compute.plan_run(_full_ir(tunables=10), 2770).backtests < compute.max_backtests_per_run()


def test_a_too_long_window_is_refused_with_the_tightest_start_date_that_fits():
    ir = _full_ir()  # 15 sensitivity + 126 per fold + 2
    price_data = _price_data(1600)
    budget = 200  # fits one fold (143), not two (269)

    with pytest.raises(compute.RunTooLargeError) as exc_info:
        compute.enforce_run_budget(ir, price_data, budget)

    message = str(exc_info.value)
    suggested = re.search(r"on or after (\d{4}-\d{2}-\d{2})", message).group(1)
    position = price_data.index.get_loc(pd.Timestamp(suggested))
    fitting_bars = len(price_data) - position

    # Starting there fits; starting one bar earlier would not.
    assert compute.plan_run(ir, fitting_bars).backtests <= budget
    assert compute.plan_run(ir, fitting_bars + 1).backtests > budget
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
    """/methodology states both Phase 12C constants in words, and copy is the
    one place a changed constant would go stale silently. This crosses the
    repo boundary on purpose -- the fixture dumpers already do -- so changing
    either constant without its sentence fails here, in the backend suite,
    next to the code that changed."""
    from pathlib import Path

    copy = (
        Path(__file__).resolve().parents[2] / "frontend" / "components" / "chrome" / "howDeflateWorksContent.ts"
    ).read_text(encoding="utf-8")
    words = {10: "ten"}

    assert f"when there are {MAX_CONFIGS_PER_FOLD} or fewer" in copy
    assert f"a fixed, repeatable sample of {MAX_CONFIGS_PER_FOLD}" in copy
    assert f"more than {words[compute.MAX_TUNABLE_PARAMS]} adjustable numbers" in copy
