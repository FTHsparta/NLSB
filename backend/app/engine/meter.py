"""Run meter: counts the backtests a run performs and stops it at its deadline.

Phase 12C. Every simulated portfolio in the robustness suite -- each
sensitivity grid point, each walk-forward candidate, the regime and DSR
return series -- is built by `app.engine.backtest`, which calls `tick()`
once per portfolio. That single choke point is what makes a deadline cheap
and exact: a run is a loop of ~20 ms backtests, so checking the clock
between them stops an overdue run within one backtest of its limit, with no
process pool, no pickling, and no thread that has to be killed from outside.

The active meter rides a `ContextVar`, the idiomatic carrier for a
request-scoped deadline: the HTTP layer opens one around a single /confirm
run (`app.compute.confirm_guard`), every backtest underneath it sees that
meter and only that meter, and a direct caller -- a unit test, the fixture
dumper, the Phase 1 slice -- has no meter at all, so `tick()` is a no-op and
nothing about the engine changes for it. Each request handler runs in its own
copy of the context, so two runs can never see each other's meter.

A metered run also memoizes indicator series. Walk-forward evaluates up to
125 configurations per fold on the same in-sample slice, and before this
every one of them recomputed every indicator the strategy declares -- yet a
fold only ever needs one series per (indicator, period) pair, five per
indicator. RSI's Wilder smoothing is a Python loop, so a ten-RSI strategy
paid for ~1,250 loops per fold where 50 would do, which made it the costliest
thing an accepted strategy could ask for and the main reason a backtest
count was a loose proxy for time. The memo is keyed on the price frame's
identity (the frame is held, so the identity cannot be reused) and on the
indicator's type, source and period; a cached series is the same object the
same function produced, so results are bit-identical -- pinned in
`test_compute_boundary.py` by running a full robustness analysis with and
without a meter and comparing the serialized results.

`DeadlineExceeded` is a `BaseException`, NOT an `Exception`, and that is the
load-bearing decision in this module. Walk-forward and sensitivity both wrap
every candidate in `except Exception` on purpose -- one bad grid point must
not abort a sweep -- so an ordinary exception raised at the deadline would be
recorded as a failed candidate and the run would carry on regardless. That
is exactly why `asyncio.CancelledError` moved to `BaseException` in Python
3.8: cancellation must not be swallowable by code that is correctly
defensive about everything else. The HTTP layer catches it by name.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


class DeadlineExceeded(BaseException):
    """The active run went past its deadline. Deliberately a BaseException --
    see the module docstring for why `except Exception` must not catch it."""

    def __init__(self, meter: "RunMeter") -> None:
        self.meter = meter
        super().__init__(
            f"run exceeded its {meter.deadline_seconds:g}s deadline after "
            f"{meter.backtests} backtests ({meter.elapsed:.1f}s)"
        )


@dataclass
class RunMeter:
    """Backtests performed and wall-clock time spent by one run.

    `clock` is injectable so tests can drive the deadline deterministically
    instead of sleeping; production always uses `time.monotonic`.
    """

    deadline_seconds: float | None
    clock: Callable[[], float] = field(default=time.monotonic, repr=False)
    backtests: int = 0
    started: float = field(init=False)
    _memo: dict = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        self.started = self.clock()

    def indicator_memo(self, price_data: object) -> dict:
        """The run's memo of indicator series computed on `price_data`. The
        frame itself is kept alongside its memo, so `id(price_data)` cannot
        be recycled for a different frame while the run is alive."""
        frame, memo = self._memo.get(id(price_data), (None, None))
        if frame is not price_data:
            memo = {}
            self._memo[id(price_data)] = (price_data, memo)
        return memo

    @property
    def elapsed(self) -> float:
        return self.clock() - self.started

    def tick(self) -> None:
        """Count one backtest; raise if the run is already past its deadline.

        Checked BEFORE the backtest it counts, so an overdue run stops
        without starting another simulation it would only throw away."""
        if self.deadline_seconds is not None and self.elapsed > self.deadline_seconds:
            raise DeadlineExceeded(self)
        self.backtests += 1


_active: ContextVar[RunMeter | None] = ContextVar("nlsb_run_meter", default=None)


def tick() -> None:
    """Called by the engine once per simulated portfolio. A no-op outside a
    metered run, so direct callers of the engine are unaffected."""
    meter = _active.get()
    if meter is not None:
        meter.tick()


def active_meter() -> RunMeter | None:
    return _active.get()


def indicator_memo(price_data: object) -> dict | None:
    """The active run's indicator memo for `price_data`, or None outside a
    metered run (direct callers compute every series, exactly as before)."""
    meter = _active.get()
    return None if meter is None else meter.indicator_memo(price_data)


@contextmanager
def metered_run(
    deadline_seconds: float | None, *, clock: Callable[[], float] = time.monotonic
) -> Iterator[RunMeter]:
    """Meter every backtest performed inside the block, and stop the block at
    `deadline_seconds` (None = count only, never stop)."""
    meter = RunMeter(deadline_seconds=deadline_seconds, clock=clock)
    token = _active.set(meter)
    try:
        yield meter
    finally:
        _active.reset(token)
