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

1. Strategy size -- `MAX_TUNABLE_PARAMS` (10), `MAX_COMPARISONS` (20) and
   `MAX_GROUPS` (20 and/or groups). Refused at /translate, before the gate
   exists, and again at /confirm for anyone POSTing directly: the two-ended
   refusal the stop-loss fix uses. These exist because limit 2 counts
   backtests, and a count is only a faithful proxy for time if each
   backtest's cost is bounded. Every backtest recomputes every indicator
   (one per period parameter, so at most 10), re-evaluates every
   comparison -- including those between two indicators, which carry no
   tunable number at all -- and re-validates the IR, whose cost grows with
   every and/or group, even a single-child one that changes nothing.
   Measured on a 756-bar in-sample window: a typical strategy costs 17-25
   ms per backtest depending on the machine; 480 comparisons, which nothing
   capped before (the 2,000-node limit is a structural guard, not a cost
   one), cost 154 ms. Indicators were the other variable cost -- RSI's
   smoothing is a Python loop, recomputed for every candidate -- until the
   run's indicator memo (`app.engine.meter`) made each series a one-time
   cost per price frame. With it, the costliest shape all three caps admit
   (ten RSIs, twenty comparisons, twenty groups) runs at ~1.3-1.4x a
   typical strategy's cost per backtest.

2. Run size -- `NLSB_MAX_BACKTESTS_PER_RUN` (4,000). Counted before anything
   runs, from the SAME fold schedule (`walk_forward.fold_count`) and search
   plan (`search.plan_search`) the run itself uses, so the count cannot
   drift from the work. Walk-forward's per-fold search is already capped
   (`app.robustness.search`), so the count grows with the window, not
   exponentially with the strategy; this limit therefore only bites on very
   long windows, and when it does the request is refused -- never clamped --
   with a start date that fits. Refuse-rather-than-clamp is the Phase 12B
   rule, and it applies for the same reason: quietly testing a shorter
   window than the one requested answers a different question.

3. Concurrency -- `NLSB_CONFIRM_MAX_CONCURRENT` (1). One, because the work
   is GIL-bound: measured on this codebase, the same 80 backtests took 15%
   LONGER split across two threads than run on one. A second concurrent run
   adds no throughput; it halves both runs' speed. Behind the running slot
   is a short line: at most `NLSB_CONFIRM_MAX_WAITING` (4) requests wait,
   for at most `NLSB_CONFIRM_QUEUE_SECONDS` (30), and a client may have only
   one run in flight -- running or waiting -- at a time (429). The line is
   short on purpose: every waiter holds one of the server's 40 worker
   threads, which /translate shares, so an unbounded line starves the rest
   of the API. Anyone past it gets an immediate 503 that says so. Raise the
   concurrency only after moving runs into processes.

4. Wall clock -- `NLSB_CONFIRM_DEADLINE_SECONDS` (180). The backstop for
   whatever a backtest count cannot see: slower hardware than the defaults
   were measured on, contention from /translate threads. Enforced between
   backtests by `app.engine.meter`, so an overdue run stops within one
   backtest instead of running to completion for a client that is gone.

On the machine the defaults were measured on, a typical run on the default
window (2015 to today -- eight folds as of late 2026, ~1,025 backtests)
takes 20-25 seconds. The largest accepted run (~3,900 backtests, a 34-year
window) takes 82 seconds for a typical strategy and 108 for the costliest
shape the caps admit -- 40% under the deadline, room for hardware a fifth
slower with a quarter to spare.
Every run logs its planned and actual backtest counts and wall-clock time,
so the production numbers needed to re-calibrate are in the platform logs,
not in anyone's memory.

Every knob reads its environment variable at call time, matching the
NLSB_* convention in `app.abuse`.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import pandas as pd

from app.engine.meter import DeadlineExceeded, RunMeter, metered_run
from app.robustness.params import count_comparisons, count_groups, extract_tunable_params
from app.robustness.search import plan_search
from app.robustness.walk_forward import (
    DEFAULT_IN_SAMPLE_BARS,
    DEFAULT_OUT_OF_SAMPLE_BARS,
    DEFAULT_STEP_BARS,
    fold_count,
)

logger = logging.getLogger("app.compute")

# Code constants, not env knobs: they decide which strategies Deflate will
# test at all, so they belong with the methodology (and on /methodology),
# not with per-host tuning.
MAX_TUNABLE_PARAMS = 10
MAX_COMPARISONS = 20
MAX_GROUPS = 20

# Backtests a full run performs beyond sensitivity and walk-forward: the
# return series behind the regime breakdown, and the one behind the
# deflated Sharpe ratio (`robustness.run_robustness`).
_FIXED_BACKTESTS = 2

# Slack built into a suggested start date. With no end date the window runs
# to "today", so a suggestion that fits to the exact bar is refused again as
# soon as one more trading day exists. A month of bars keeps it valid.
SUGGESTION_SLACK_BARS = 21


# --- Knobs ------------------------------------------------------------------


def _seconds_knob(name: str, default: float) -> float:
    """A non-negative, finite number of seconds. A malformed value falls back
    to the default, loudly: `float("nan")` parses, and a NaN deadline would
    silently switch the deadline off (every comparison with NaN is False)."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        logger.warning("%s=%r is not a finite, non-negative number; using %g", name, raw, default)
        return default
    return value


def max_backtests_per_run() -> int:
    return int(os.environ.get("NLSB_MAX_BACKTESTS_PER_RUN", "4000"))


def max_concurrent_runs() -> int:
    return max(1, int(os.environ.get("NLSB_CONFIRM_MAX_CONCURRENT", "1")))


def max_waiting_runs() -> int:
    return max(0, int(os.environ.get("NLSB_CONFIRM_MAX_WAITING", "4")))


def queue_seconds() -> float:
    return _seconds_knob("NLSB_CONFIRM_QUEUE_SECONDS", 30.0)


def deadline_seconds() -> float:
    return _seconds_knob("NLSB_CONFIRM_DEADLINE_SECONDS", 180.0)


# --- 1. Strategy size ---------------------------------------------------------


def complexity_reason(ir: dict) -> str | None:
    """Reason to decline *ir* for size, or None if it is small enough to test.

    Plain English, written for the person who typed the strategy: it is shown
    verbatim on the existing "unsupported" surface at /translate.
    """
    numbers = len(extract_tunable_params(ir))
    if numbers > MAX_TUNABLE_PARAMS:
        return (
            f"This strategy has {numbers} adjustable numbers (indicator periods and "
            f"thresholds), and Deflate tests at most {MAX_TUNABLE_PARAMS} in one run: "
            "every one multiplies the parameter combinations the robustness checks "
            "have to search. Restate it with fewer conditions or indicators."
        )
    comparisons = count_comparisons(ir)
    if comparisons > MAX_COMPARISONS:
        return (
            f"This strategy has {comparisons} conditions, and Deflate tests at most "
            f"{MAX_COMPARISONS} in one run: every condition is re-checked in each of the "
            "thousands of backtests the robustness checks perform. Restate it with "
            "fewer conditions."
        )
    groups = count_groups(ir)
    if groups > MAX_GROUPS:
        return (
            f"This strategy combines its conditions through {groups} and/or groups, "
            f"and Deflate tests at most {MAX_GROUPS} in one run. Restate it with "
            "simpler logic."
        )
    return None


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
    count, sampled and unsampled, in `test_compute_boundary.py`.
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
    """Return the run's plan, or refuse with a start date that fits."""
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
    # Less a month of slack, so the suggestion survives the bars that arrive
    # between this refusal and the user's retry.
    tight = DEFAULT_IN_SAMPLE_BARS + DEFAULT_OUT_OF_SAMPLE_BARS + max_folds * DEFAULT_STEP_BARS - 1
    max_bars = max(1, tight - SUGGESTION_SLACK_BARS)
    first = pd.Timestamp(price_data.index[len(price_data) - max_bars])
    last = pd.Timestamp(price_data.index[-1])
    years = (last - first).days / 365.25
    return (
        f"{lead} A start date on or after {first.date().isoformat()} fits "
        f"(about {years:.0f} years of history)."
    )


# --- 3. Concurrency ---------------------------------------------------------------


class ComputeBusy(Exception):
    """The line for a run slot is full, or no slot came free within the
    queue wait. Maps to 503 with Retry-After."""


class ClientBusy(Exception):
    """This client already has a run in flight (running or waiting). Maps
    to 429."""


BUSY_DETAIL = (
    "Deflate is busy running other backtests right now — this isn't a problem "
    "with your strategy. Please try again in a minute."
)

# Keyed on the visitor's network address, not on a person -- several
# people behind one office network or mobile carrier share it -- so the
# sentence says "your network" rather than claiming the run is theirs.
CLIENT_BUSY_DETAIL = (
    "A backtest from your network is already running or waiting to run. "
    "Please try again once it has finished."
)


class RunSlots:
    """At most `max_concurrent_runs()` runs at once, and at most
    `max_waiting_runs()` more waiting in line for up to a timeout. A request
    that finds the line full is refused at once instead of holding a worker
    thread for nothing.

    The caps are re-read on every acquire (the NLSB_* call-time convention),
    which is why this is a counter under a Condition rather than a
    `threading.Semaphore`, whose size is fixed at construction.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._active = 0
        self._waiting = 0

    @property
    def active(self) -> int:
        with self._cond:
            return self._active

    @property
    def waiting(self) -> int:
        with self._cond:
            return self._waiting

    def acquire(self, timeout: float) -> bool:
        give_up_at = time.monotonic() + timeout
        with self._cond:
            if self._active < max_concurrent_runs():
                self._active += 1
                return True
            if self._waiting >= max_waiting_runs():
                return False  # the line is full: refuse now, hold no thread
            self._waiting += 1
            try:
                while self._active >= max_concurrent_runs():
                    remaining = give_up_at - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(remaining)
                self._active += 1
                return True
            finally:
                self._waiting -= 1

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
            self._waiting = 0
            self._cond.notify_all()


class InFlightClients:
    """At most one run in flight -- running or waiting -- per client, so a
    single visitor (double-clicking, several tabs, a script) cannot occupy
    the slot and the whole line. Keyed on `abuse.client_identity`; like the
    per-IP rate limit, it stops accidents and casual overuse, not someone
    rotating forwarded-for headers, and the global limits above still bound
    what that person can cost."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: set[str] = set()

    @contextmanager
    def claim(self, client: str | None) -> Iterator[None]:
        if client is None:
            yield
            return
        with self._lock:
            if client in self._clients:
                raise ClientBusy(CLIENT_BUSY_DETAIL)
            self._clients.add(client)
        try:
            yield
        finally:
            with self._lock:
                self._clients.discard(client)

    def __contains__(self, client: str) -> bool:
        with self._lock:
            return client in self._clients

    def reset(self) -> None:
        """For tests only: the registry is process-global."""
        with self._lock:
            self._clients.clear()


run_slots = RunSlots()
in_flight = InFlightClients()


# --- 4. Wall clock ----------------------------------------------------------------


def deadline_detail(meter: RunMeter) -> str:
    return (
        f"This backtest was stopped after {meter.elapsed:.0f} seconds and "
        f"{meter.backtests:,} simulations, the limit for a single run. A shorter "
        "date range or a simpler strategy will finish sooner."
    )


@contextmanager
def confirm_guard(client: str | None = None) -> Iterator[RunMeter]:
    """Hold a run slot and meter the run, for exactly the duration of the run.

    Passed to `service.confirm_robustness` as its `run_guard`, which enters it
    only AFTER every cheap check has passed -- the same shape as the spend
    gate `before_llm` -- so a request that was going to be refused anyway
    never waits in line or occupies a slot. Raises `ClientBusy` if `client`
    already has a run in flight and `ComputeBusy` if no slot frees up in time;
    lets `DeadlineExceeded` propagate. The slot and the client's claim are
    released on every path, and every run logs its outcome and actual cost.
    """
    with in_flight.claim(client):
        if not run_slots.acquire(timeout=queue_seconds()):
            logger.warning("confirm run refused: no slot free (%d waiting)", run_slots.waiting)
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
