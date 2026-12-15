# Deflate

A backtester for people who want an honest answer. A strategy written in plain
English becomes a validated JSON spec. The user confirms what was stated and
what was assumed, and only then does anything run. The result is a robustness
verdict (PASS / SHAKY / LIKELY OVERFIT / UNTESTABLE) explained in plain words.

The GitHub repo is still named `NLSB`, and the rename to Deflate was
user-facing only, so env vars keep the `NLSB_` prefix. Live at deflate.app.

## Read first

- **`LOG.md` is the project's memory.** Read the last two or three entries
  before you start, and end every change with a new one (format below).
  Entries from Phase 12 onward are appended in date order at the bottom of
  the file. Older entries above them run newest-first.
- **`/methodology` is the public promise.** Its copy lives in
  `frontend/components/chrome/howDeflateWorksContent.ts`. If you change what
  the system does, keep that page true.

## Map

```
backend/app/
  main.py            HTTP boundary: /health, /translate, /correct, /confirm, /events*
  compute.py         compute boundary: strategy size, run budget, run slots, deadline
  abuse.py           rate limits, LLM spend breaker, input + IR structural caps, logging
  translation/       translator (LLM -> sparse IR), defaults (we fill gaps, record
                     assumptions), renderer (deterministic restatement), service
                     (orchestration + refusals), interpreter (whitelisted, no eval),
                     strategy_ir.schema.json
  engine/            backtest.py (vectorbt; _build_ir_portfolio is the ONE path from IR
                     to a portfolio), indicators, signals, meter.py (run meter/deadline)
  robustness/        params (tunables + grids), search (per-fold search plan),
                     sensitivity, walk_forward, deflated_sharpe, regime, verdict,
                     robustness.py (orchestrator; RESULT_KEYS is the result contract)
  data/market_data   yfinance fetch, data guards, coverage refusal, price cache
  storage/           server-side funnel counts (no IPs, no user agents, no strategy text)
backend/scripts/     fixture dumpers (they write frontend/fixtures/)
frontend/
  app/               routes: /, /backtest, /methodology
  components/        translation/ (flow + confirm gate), robustness/ (results), chrome/
  lib/               api, errors, analytics; robustness/types.ts mirrors backend shapes
  fixtures/          GENERATED from the real orchestrator; never hand-edit
```

## Invariants

Each of these is pinned by tests. Do not trade one away for convenience.

1. **No model-written code ever runs.** The LLM emits JSON only. That JSON is
   schema-validated into an IR, which a whitelisted interpreter turns into
   signals. There is no `exec` or `eval` anywhere.
2. **`/confirm` is the only run path.** `/translate` and `/correct` cannot
   reach the engine, and nothing runs until the user confirms the gate.
3. **What you confirm is what runs.** If the engine can't honestly simulate
   something the IR says (stops; more than 10 tunable numbers, 20
   conditions or 20 and/or groups), refuse it deterministically in our
   code at both ends: "unsupported" at translate, 4xx at confirm. Never
   rely on the prompt to refuse, and never display a capability that won't
   run.
4. **The display corollary.** The frontend renders backend judgment
   verbatim. No thresholds, no verdict logic, no re-derived classifications
   in the UI. A caption may branch only on a backend-emitted enum or boolean.
5. **Every result says what it was computed from:** the realized window and
   the walk-forward search plan. Refuse rather than clamp. Decline rather
   than silently approximate.
6. **Statistics traps** (see `deflated_sharpe.py`): PSR and DSR take
   per-period Sharpe, never annualized, and non-excess kurtosis.
7. **Thin evidence means UNTESTABLE,** never a confident verdict built on
   unstable inputs.
8. **Privacy:** no event carries strategy text, and the event store has no
   column that could rebuild a session.
9. **Secrets:** never in code, logs or responses. `/health` reports key
   presence as a boolean only, and access logs redact `token=`.

## Working rules

- **Green before handback** means all of these pass:
  - backend: `pytest -m "not live"`
  - frontend: `npx vitest run`, `npx tsc --noEmit`, `npm run lint` and `npm run build`

  A commit that passes tests but not `next build` is not green. Check each
  command's own exit status, never a pipe's.
- **All prior tests stay green and unmodified.** If a test's meaning really
  changes, rewrite it on purpose and call it out in LOG.md. Never weaken a
  pinned assertion quietly.
- **Name tests after what they pin.** Test names read as claims, e.g.
  `test_a_request_refused_on_its_merits_never_waits_for_a_slot`.
- **Regenerate fixtures, don't edit them.** After any change to result
  shape or verdicts, run `python -m scripts.dump_robustness_fixtures` (and
  `dump_translation_fixtures`) from `backend/`. The diff should be exactly
  the change you intended. `tests/test_robustness_fixtures.py` pins each
  builder's purpose.
- **Configuration** is an `NLSB_*` env var read at call time, not import
  time. Document every knob in DEPLOY.md's table and in `.env.example`. Add
  any new process-global state to `backend/conftest.py`'s per-test reset.
- **State is per-process and in memory:** rate limiter, caches, spend
  breaker and run slots. Production runs a single instance with a single
  worker.
- **No real LLM calls in tests.** `conftest.py` makes it an error, and
  `live`-marked tests are deselected in CI.
- **Dependencies:** Python 3.14.2. Install with
  `pip install -r requirements.txt -c requirements.lock.txt`, and
  regenerate the lock if you add a dependency. The frontend runs a Next.js
  newer than most training data, so read `node_modules/next/dist/docs/`
  before touching Next APIs (see `frontend/AGENTS.md`).
- **Windows dev:** `from __future__ import annotations` must stay the first
  statement in its module. The `taskkill` port-reset ritual is dev-only and
  never belongs in a start command.

## Commands

```bash
# backend
cd backend && python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -c requirements.lock.txt
pytest -m "not live"
uvicorn app.main:app --reload            # needs ANTHROPIC_API_KEY in backend/.env

# frontend
cd frontend && npm ci
npx vitest run && npx tsc --noEmit && npm run lint && npm run build

# fixtures (after backend result/verdict changes)
cd backend && python -m scripts.dump_robustness_fixtures && python -m scripts.dump_translation_fixtures
```

## LOG.md entry format

```
## YYYY-MM-DD — Phase N: <the finding, not just the feature>

**Lesson — <the generalizable insight, first>.** Then what changed and why:
judgment calls, rejected alternatives, and measurements as numbers rather than
adjectives.

**Invariants:** which ones held, and how you know.

Suite: backend a -> b, frontend c -> d; tsc, eslint, next build clean.

Next: <the honest next step>.
```

## Git and deploy

Work on a branch and open a pull request. `main` auto-deploys the backend to
Railway (root `backend`, `Procfile`, health check `/health`) and the frontend
to Vercel (root `frontend`). `NEXT_PUBLIC_API_BASE_URL` is inlined at build
time; backend vars are read at runtime. The CORS allowlist uses exact
origins. Everything else is in DEPLOY.md.

## Known drift (as of Phase 12C)

Some docs promise more than the code does. Don't build on these claims; fix
them when you touch the area.

- **README:** "v1 scope" promises crypto data via ccxt (installed, never
  imported) and shareable result URLs with SQLite result storage (not built).
- **`docs/architecture.md`:** describes a `/api/backtest` endpoint (the real
  flow is `/translate`, then `/confirm`) and a naive baseline engine in
  `app/engines/naive/`, which is empty.
- **Results:** a full result has no headline-metrics block (return,
  drawdown, win rate, buy-and-hold comparison). Parked since 2026-07-22.
