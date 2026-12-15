"""Which parameter configurations walk-forward searches on each fold.

Phase 12C. Walk-forward used to search the FULL Cartesian product of every
tunable parameter's grid -- five values per parameter, so 5**P
configurations on every fold, re-run on every fold. That is 125 for a
three-number strategy and 3,125 for five. Over eleven years of daily bars
(seven folds) it was the difference between a run measured at 19 seconds
and the README's own example strategy at 509: about twenty-two thousand
backtests for one request, growing fivefold with every number added.
Nothing in the grid design was wrong; the product was.

The rule now, one sentence long: search the full grid when it has at most
`MAX_CONFIGS_PER_FOLD` configurations, and otherwise a fixed-seed uniform
random sample of exactly that many, which always includes the configuration
the user actually stated.

Why 125: it is the full grid of any strategy with three or fewer tunable
numbers, so every such strategy is searched exactly as it was before this
phase -- same candidates, same order, bit-identical results -- and only the
strategies that were taking minutes to hours change at all.

Why random sampling, rather than a coarser grid or coordinate descent: a
coarser grid silently changes what "nearby" means for every strategy, and
coordinate descent finds a different (local) optimum depending on parameter
order. Uniform random search is the standard answer (Bergstra & Bengio,
"Random Search for Hyper-Parameter Optimization", JMLR 2012), and its
guarantee does not depend on the grid's dimension: 125 independent draws
land at least one configuration in the best 5% of the full grid with
probability 1 - 0.95**125 ~= 99.8%, whether that grid holds 625 points or
9.8 million. Drawing without replacement, as here, only improves on that.

Why the stated configuration is always included: `walk_forward._select_best`
breaks ties toward the stated values, and a search that could not see them
would quietly change what a tie means.

Determinism: the sample is a pure function of the grids and `SEARCH_SEED`,
drawn with Floyd's algorithm (Bentley & Floyd, "Programming Pearls: A
Sample of Brilliance", CACM 1987) using nothing but `random.Random.random()`
-- the one method whose output CPython guarantees for a given seed across
versions. `random.sample` carries no such guarantee. And the grid is indexed
in the order of each parameter's CONTENT (`TunableParam.identity`), not the
order the IR happens to list it in, so the same strategy on the same data
always searches the same configurations -- however the translator ordered
its indicators and conditions, today and after an interpreter upgrade.

Disclosure: the plan travels with every walk-forward result
(`WalkForwardResult.search`), so a reader can see whether the walk-forward
axis searched everything or a sample, and how large each was. A result that
cannot say what it was computed from is the failure Phase 12B removed; this
keeps it removed.
"""

from __future__ import annotations

import itertools
import math
import random
from dataclasses import dataclass

from app.robustness.params import TunableParam

MAX_CONFIGS_PER_FOLD = 125

# Named for the phase that introduced it. Any fixed value would do; what
# matters is that it never changes, because changing it changes which
# configurations a sampled search evaluates -- and therefore results.
SEARCH_SEED = 0x12C


@dataclass(frozen=True)
class SearchPlan:
    """What walk-forward searches on each fold's in-sample window."""

    grid_size: int  # configurations in the full grid (product of per-parameter grids)
    configs_per_fold: int  # configurations actually evaluated on each fold
    sampled: bool  # True when configs_per_fold < grid_size
    seed: int | None  # SEARCH_SEED when sampled, else None


def plan_search(tunables: list[TunableParam], max_configs: int = MAX_CONFIGS_PER_FOLD) -> SearchPlan:
    """How many configurations each fold evaluates, and whether that is the
    whole grid. Pure arithmetic -- the budget layer calls this before a run
    to count its backtests without performing any."""
    if max_configs < 1:
        raise ValueError(f"max_configs must be at least 1, got {max_configs!r}")
    grid_size = math.prod(len(t.grid) for t in tunables)  # 1 when there are no tunables
    configs = min(grid_size, max_configs)
    sampled = configs < grid_size
    return SearchPlan(
        grid_size=grid_size,
        configs_per_fold=configs,
        sampled=sampled,
        seed=SEARCH_SEED if sampled else None,
    )


def candidate_configs(tunables: list[TunableParam], plan: SearchPlan) -> list[dict]:
    """The configurations `plan` searches, as {param_id: value} dicts.

    Unsampled: the full grid in `itertools.product` order, exactly as
    walk-forward enumerated it before Phase 12C. Sampled: the stated
    configuration plus `configs_per_fold - 1` others drawn uniformly without
    replacement, returned in that same product order.
    """
    if not tunables:
        return [{}]

    ids = [t.param_id for t in tunables]
    grids = [t.grid for t in tunables]

    if not plan.sampled:
        return [dict(zip(ids, values)) for values in itertools.product(*grids)]

    # Index the grid in CONTENT order, not list order. The translator may
    # list the same strategy's indicators and conditions in any order; if the
    # mixed-radix index followed list position, two orderings of one strategy
    # would draw different samples -- and could reach different verdicts.
    # A stable sort keeps exact duplicates (identical conditions) in list
    # order, where swapping them changes nothing.
    canon = sorted(tunables, key=lambda t: t.identity)
    canon_ids = [t.param_id for t in canon]
    canon_grids = [t.grid for t in canon]

    stated = _flat_index([t.grid.index(t.value) for t in canon], canon_grids)
    rng = random.Random(plan.seed)
    others = _floyd_sample(plan.grid_size - 1, plan.configs_per_fold - 1, rng)
    # Draw from the grid with the stated configuration removed, then map
    # back: indices at or past it shift up by one, so it is never drawn twice.
    chosen = sorted({stated, *(i + 1 if i >= stated else i for i in others)})
    configs = [dict(zip(canon_ids, _config_at(i, canon_grids))) for i in chosen]
    return [{pid: config[pid] for pid in ids} for config in configs]


def _floyd_sample(population: int, k: int, rng: random.Random) -> set[int]:
    """`k` distinct integers drawn uniformly from range(population).

    Floyd's algorithm: k iterations, O(k) memory, and every k-subset equally
    likely -- so sampling from a grid of millions never materializes it.
    Draws come only from `rng.random()`, whose sequence CPython guarantees.
    """
    if not 0 <= k <= population:
        raise ValueError(f"cannot draw {k} distinct values from {population}")
    chosen: set[int] = set()
    for j in range(population - k, population):
        t = int(rng.random() * (j + 1))  # uniform on [0, j]
        chosen.add(j if t in chosen else t)
    return chosen


def _flat_index(digits: list[int], grids: list[tuple]) -> int:
    """Position of a configuration in `itertools.product(*grids)` order,
    i.e. a mixed-radix number whose last digit varies fastest."""
    index = 0
    for digit, grid in zip(digits, grids):
        index = index * len(grid) + digit
    return index


def _config_at(index: int, grids: list[tuple]) -> tuple:
    """Inverse of `_flat_index`: the configuration at that product position."""
    values = []
    for grid in reversed(grids):
        index, digit = divmod(index, len(grid))
        values.append(grid[digit])
    return tuple(reversed(values))
