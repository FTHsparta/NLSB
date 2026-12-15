"""The compute boundary: how much work one /confirm run may do, and how many
runs may happen at once.

Phase 12C. Before this phase, /confirm had no request timeout, no
concurrency limit, and no bound on its own work: one uvicorn process with a
40-thread pool was the whole capacity story, and walk-forward searched
5**P parameter configurations per fold. The README's own example strategy
(five tunable numbers) measured 509 seconds of compute for a single request;
a seven-number strategy extrapolated to about four hours. Nothing stopped a
visitor from starting twenty of those a minute.

Four limits now stand between a request and the engine. Each answers a
different question, and they are listed in the order a request meets them.

1. Strategy size -- `MAX_TUNABLE_PARAMS` (10). Refused at /translate, before
   the gate exists, and again at /confirm for anyone POSTing directly --
   the same two-ended refusal Phase 12's stop-loss fix uses. It exists
   because limit 2 counts backtests, and a backtest count is only a
   faithful proxy for time if each backtest's cost is bounded: every
   backtest recomputes every indicator the strategy declares.

2. Run size -- `NLSB_MAX_BACKTESTS_PER_RUN` (4,000). Counted before anything
   runs, from the SAME fold schedule (`walk_forward.fold_count`) and search
   plan (`search.plan_search`) the run itself uses, so the count cannot
   drift from the work. Walk-forward's per-fold search is already capped
   (`app.robustness.search`), so the count grows with the window, not
   exponentially with the strategy; this limit therefore only bites on very
   long windows, and when it does the request is refused -- never clamped --
   with the earliest start date that fits. Refuse-rather-than-clamp is the
   Phase 12B rule, and it applies here for the same reason: quietly testing
   a shorter window than the one requested answers a different question.

3. Concurrency -- `NLSB_CONFIRM_MAX_CONCURRENT` (1), with up to
   `NLSB_CONFIRM_QUEUE_SECONDS` (30) of waiting for a slot. One, because
   the work is GIL-bound: measured on this codebase, the same 80 backtests
   took 15% LONGER split across two threads than run on one. A second
   concurrent run adds no throughput; it halves both runs' speed and
   doubles everyone's wait. One at a time, a short line, then a 503 that
   says plainly what happened. Raise it only after moving runs into
   processes.

4. Wall clock -- `NLSB_CONFIRM_DEADLINE_SECONDS` (150). The backstop for
   whatever a backtest count cannot see: slower hardware than it was
   calibrated on, contention from /translate threads. Enforced between
   backtests by `app.engine.meter`, so an overdue run stops within one
   backtest instead of running to completion for a client that is gone.

The defaults put a typical run (default window, three numbers: ~900
backtests) at about 20 seconds and the largest accepted run (~3,900
backtests, a 34-year window) at about 95 on the machine they were measured
on. Every run logs its planned and actual
backtest counts and wall-clock time, so the production numbers needed to
re-calibrate them are in the platform logs, not in anyone's memory.

Every knob reads its environment variable at call time, matching the
NLSB_* convention in `app.abuse`.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import pandas as pd

from app.engine.meter import DeadlineExceeded, RunMeter, metered_run
from app.robustness.params import extract_tunable_params
from app.robustness.search import plan_search
from app.robustness.walk_forward import (
    DEFAULT_IN_SAMPLE_BARS,
    DEFAULT_OUT_OF_SAMPLE_BARS,
    DEFAULT_STEP_BARS,
    fold_count,
)

logger = logging.getLogger("app.compute")

# A code constant, not an env knob: it decides which strategies Deflate will
# test at all, so it belongs with the methodology (and on /methodology),
# not with per-host tuning.
MAX_TUNABLE_PARAMS = 10

# Backtests a full run performs beyond sensitivity and walk-forward: the
# return series behind the regime breakdown, and the one behind the
# deflated Sharpe ratio (`robustness.run_robustness`).
_FIXED_BACKTESTS = 2


# --- Knobs ------------------------------------------------------------------


def max_backtests_per_run() -> int:
    return int(os.environ.get("NLSB_MAX_BACKTESTS_PER_RUN", "4000"))


def max_concurrent_runs() -> int:
    return max(1, int(os.environ.get("NLSB_CONFIRM_MAX_CONCURRENT", "1")))


def queue_seconds() -> float:
    return max(0.0, float(os.environ.get("NLSB_CONFIRM_QUEUE_SECONDS", "30")))


def deadline_seconds() -> float:
    return float(os.environ.get("NLSB_CONFIRM_DEADLINE_SECONDS", "150"))


# --- 1. Strategy size ---------------------------------------------------------


def complexity_reason(ir: dict) -> str | None:
    """Reason to decline *ir* for size, or None if it is small enough to test.

    Plain English, written for the person who typed the strategy: it is shown
    verbatim on the existing "unsupported" surface at /translate.
    """
    count = len(extract_tunable_params(ir))
    if count <= MAX_TUNABLE_PARAMS:
        return None
    return (
        f"This strategy has {count} adjustable numbers (indicator periods and "
        f"thresholds), and Deflate tests at most {MAX_TUNABLE_PARAMS} in one run: "
        "every one multiplies the parameter combinations the robustness checks "
        "have to search. Restate it with fewer conditions or indicators."
    )


# --- 2. Run size ----------------------------------------------------------------


class RunTooLargeError(ValueError):
    """The run would exceed the per-run backtest budget. Client-fixable (a
    later start date), so the HTTP layer maps it to 422 like a coverage
    refusal."""


@dataclass(frozen=True)
class RunPlan:
    """The backtests a full robustness run will perform, counted in advance."""

    tunables: int
    sensitivity_backtests: int
    folds: int
    grid_size: int
    configs_per_fold: int
    backtests: int


def plan_run(
    ir: dict,
    n_bars: int,
    *,
    in_sample_bars: int = DEFAULT_IN_SAMPLE_BARS,
    out_of_sample_bars: int = DEFAULT_OUT_OF_SAMPLE_BARS,
    step_bars: int = DEFAULT_STEP_BARS,
) -> RunPlan:
    """Count a full run's backtests without performing any.

    sensitivity: one per grid point of every tunable parameter;
    walk-forward: per fold, every searched configuration in-sample plus one
                  out-of-sample test of the winner;
    plus the regime and deflated-Sharpe return series.
    An upper bound that is exact whenever no candidate errors (an errored
    fold skips its out-of-sample test) -- pinned against the meter's real
    count in `test_compute_boundary.py`.
    """
    tunables = extract_tunable_params(ir)
    search = plan_search(tunables)
    sensitivity = sum(len(t.grid) for t in tunables)
    folds = fold_count(
        n_bars,
        in_sample_bars=in_sample_bars,
        out_of_sample_bars=out_of_sample_bars,
        step_bars=step_bars,
    )
    return RunPlan(
        tunables=len(tunables),
        sensitivity_backtests=sensitivity,
        folds=folds,
        grid_size=search.grid_size,
        configs_per_fold=search.configs_per_fold,
        backtests=sensitivity + folds * (search.configs_per_fold + 1) + _FIXED_BACKTESTS,
    )


def enforce_run_budget(ir: dict, price_data: pd.DataFrame, budget: int) -> RunPlan:
    """Return the run's plan, or refuse with the earliest start date that fits."""
    plan = plan_run(ir, len(price_data))
    if plan.backtests <= budget:
        return plan
    logger.warning(
        "refused run: %d backtests planned (%d folds), budget %d", plan.backtests, plan.folds, budget
    )
    raise RunTooLargeError(_too_large_message(plan, price_data, budget))


def _too_large_message(plan: RunPlan, price_data: pd.DataFrame, budget: int) -> str:
    lead = (
        f"This date range is too long for one run: walk-forward validation would need "
        f"{plan.folds} folds, about {plan.backtests:,} simulations, and a single run is "
        f"limited to {budget:,}."
    )
    per_fold = plan.configs_per_fold + 1
    fixed = plan.sensitivity_backtests + _FIXED_BACKTESTS
    max_folds = (budget - fixed) // per_fold
    if max_folds < 1:
        # Only reachable if the budget is configured below a single fold.
        return f"{lead} Even the shortest window with walk-forward validation exceeds that limit."
    # The longest history that yields `max_folds` folds, keeping the requested
    # end: fold_count(n) <= max_folds  <=>  n <= IS + OOS + max_folds*step - 1.
    max_bars = DEFAULT_IN_SAMPLE_BARS + DEFAULT_OUT_OF_SAMPLE_BARS + max_folds * DEFAULT_STEP_BARS - 1
    first = pd.Timestamp(price_data.index[len(price_data) - max_bars])
    last = pd.Timestamp(price_data.index[-1])
    years = (last - first).days / 365.25
    return (
        f"{lead} A start date on or after {first.date().isoformat()} fits "
        f"(about {years:.0f} years of history)."
    )


# --- 3. Concurrency ---------------------------------------------------------------


class ComputeBusy(Exception):
    """No run slot came free within the queue wait. Maps to 503."""


BUSY_DETAIL = (
    "Deflate is busy running other backtests right now — this isn't a problem "
    "with your strategy. Please try again in a minute."
)


class RunSlots:
    """At most `max_concurrent_runs()` runs at once; later arrivals wait in
    line up to a timeout instead of piling onto a saturated process.

    The cap is re-read on every acquire (the NLSB_* call-time convention),
    which is why this is a counter under a Condition rather than a
    `threading.Semaphore`, whose size is fixed at construction.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._active = 0

    @property
    def active(self) -> int:
        with self._cond:
            return self._active

    def acquire(self, timeout: float) -> bool:
        give_up_at = time.monotonic() + timeout
        with self._cond:
            while self._active >= max_concurrent_runs():
                remaining = give_up_at - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            self._active += 1
            return True

    def release(self) -> None:
        with self._cond:
            if self._active <= 0:
                raise RuntimeError("RunSlots.release() called with no run in progress")
            self._active -= 1
            self._cond.notify()

    def reset(self) -> None:
        """For tests only: slots are process-global."""
        with self._cond:
            self._active = 0
            self._cond.notify_all()


run_slots = RunSlots()


# --- 4. Wall clock ----------------------------------------------------------------


def deadline_detail(meter: RunMeter) -> str:
    return (
        f"This backtest was stopped after {meter.elapsed:.0f} seconds and "
        f"{meter.backtests:,} simulations, the limit for a single run. A shorter "
        "date range or a strategy with fewer adjustable numbers will finish sooner."
    )


@contextmanager
def confirm_guard() -> Iterator[RunMeter]:
    """Hold a run slot and meter the run, for exactly the duration of the run.

    Passed to `service.confirm_robustness` as its `run_guard`, which enters it
    only AFTER every cheap check has passed -- the same shape as the spend
    gate `before_llm` -- so a request that was going to be refused anyway
    never waits in line or occupies a slot. Raises `ComputeBusy` if no slot
    frees up in time; lets `DeadlineExceeded` propagate. The slot is released
    on every path, and every run logs its outcome and actual cost.
    """
    if not run_slots.acquire(timeout=queue_seconds()):
        logger.warning("confirm run refused: no slot free within %.0fs", queue_seconds())
        raise ComputeBusy(BUSY_DETAIL)
    outcome = "error"
    try:
        with metered_run(deadline_seconds()) as meter:
            try:
                yield meter
                outcome = "ok"
            except DeadlineExceeded:
                outcome = "deadline"
                raise
            finally:
                logger.info(
                    "confirm run %s: %d backtests in %.1fs", outcome, meter.backtests, meter.elapsed
                )
    finally:
        run_slots.release()
