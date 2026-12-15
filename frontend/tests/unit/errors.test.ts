/**
 * `describeError` (Phase 12C addition): deliberate refusals speak for
 * themselves. A 422, 429, 503 or 504 from this API carries a sentence the
 * backend wrote for the user -- the start date that fits, that a run is
 * already in flight, that every run slot is busy, that a run hit its time
 * limit -- and that sentence is now the visible
 * message. Everything else keeps the friendly status-based copy, and the raw
 * text always stays available in `detail`.
 */
import { describe, expect, it } from "vitest";

import { describeError } from "@/lib/translation/errors";

function rejected(path: string, status: number, body: string): Error {
  // The exact shape `postJson` in lib/translation/api.ts throws.
  return new Error(`${path} failed (${status}): ${body}`);
}

const TOO_LONG =
  "This date range is too long for one run: walk-forward validation would need 61 folds, " +
  "about 7,703 simulations, and a single run is limited to 4,000. A start date on or after " +
  "1991-01-01 fits (about 35 years of history).";
const BUSY =
  "Deflate is busy running other backtests right now — this isn't a problem with your strategy. " +
  "Please try again in a minute.";
const ALREADY_RUNNING =
  "A backtest from your network is already running or waiting to run. Please try again once it has finished.";
const STOPPED =
  "This backtest was stopped after 150 seconds and 6,012 simulations, the limit for a single run. " +
  "A shorter date range or a strategy with fewer adjustable numbers will finish sooner.";

describe("deliberate refusals (422 / 429 / 503 / 504) show the backend's own sentence", () => {
  it.each([
    [422, TOO_LONG],
    [429, ALREADY_RUNNING],
    [503, BUSY],
    [504, STOPPED],
  ])("%i: the visible message is the detail, verbatim; the raw text is preserved", (status, sentence) => {
    const err = rejected("/confirm", status, JSON.stringify({ detail: sentence }));
    const described = describeError(err, "confirm");

    expect(described.message).toBe(sentence);
    expect(described.status).toBe(status);
    expect(described.detail).toBe(err.message);
    expect(described.message).not.toMatch(/\(\d{3}\)/);
  });

  it("makes the daily usage limit's own wording visible instead of a generic 'try again shortly'", () => {
    const sentence = "The service has hit its daily usage limit — try again tomorrow.";
    const described = describeError(rejected("/translate", 503, JSON.stringify({ detail: sentence })), "translate");
    expect(described.message).toBe(sentence);
  });
});

describe("anything else keeps the friendly status-based copy", () => {
  it("a proxy's non-JSON 504 falls back to the timeout copy", () => {
    const described = describeError(rejected("/confirm", 504, "<html>Gateway Timeout</html>"), "confirm");
    expect(described.message).toMatch(/timed out while running the backtest/i);
  });

  it("FastAPI's list-shaped validation 422 falls back to the generic copy", () => {
    const body = JSON.stringify({ detail: [{ loc: ["body", "ticker"], msg: "field required" }] });
    const described = describeError(rejected("/confirm", 422, body), "confirm");
    expect(described.message).toMatch(/couldn't be processed while running the backtest/i);
  });

  it("an empty detail string falls back rather than showing a blank banner", () => {
    const described = describeError(rejected("/confirm", 422, JSON.stringify({ detail: "  " })), "confirm");
    expect(described.message).toMatch(/couldn't be processed/i);
  });

  it("a 500 never headlines its detail, even when the body is a readable JSON sentence", () => {
    const body = JSON.stringify({ detail: "An unexpected error occurred. Please try again later." });
    const described = describeError(rejected("/confirm", 500, body), "confirm");
    expect(described.message).toMatch(/not a problem with your strategy/i);
    expect(described.message).not.toContain("unexpected error occurred");
  });

  it("a 400 (an IR the engine won't run) keeps the generic copy too", () => {
    const body = JSON.stringify({ detail: "Operand 'rsi9' is neither a known indicator id nor a price field." });
    const described = describeError(rejected("/confirm", 400, body), "confirm");
    expect(described.message).toMatch(/couldn't be processed/i);
  });
});

it("a 429 without a JSON sentence keeps the rate-limited copy", () => {
  const described = describeError(rejected("/correct", 429, "rate limited"), "correct");
  expect(described.message).toMatch(/rate-limited while applying your correction/i);
});
