"""Abuse protection & boundary hardening for the public HTTP surface.

This module is a *gate*, not business logic. It holds the three things that
must run before any LLM-calling route reaches the Anthropic client -- the
per-IP rate limiter, the daily spend circuit breaker, and the input size
cap -- plus ticker validation for the confirm path and one-time logging
setup. `app.main` composes these in front of the existing route handlers;
none of it changes what the LLM emits or how the IR is validated.

Security boundary (unchanged): the LLM still emits only validated IR JSON,
and nothing here or downstream ever executes model-emitted code.

Every configurable knob reads its environment variable *at call time* (not
at import) so tests can set a low limit / small cap without reimporting the
app, and so `.env` changes take effect on restart without code edits.
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
from datetime import datetime, timezone

from fastapi import HTTPException, Request
from slowapi import Limiter
from slowapi.util import get_remote_address

logger = logging.getLogger("app.abuse")


# --- Rate limiting (per client IP) ------------------------------------------

# Used when neither the forwarded header nor the direct peer yields anything.
# Degrading to one shared bucket is acceptable; raising out of the key function
# (which runs before the route) is not.
UNKNOWN_CLIENT = "unknown"


def trust_proxy_headers() -> bool:
    """Default OFF: only turn this on where the service actually sits behind a
    proxy we control (Railway/Render), never for a directly-exposed process."""
    return os.environ.get("NLSB_TRUST_PROXY_HEADERS", "false").lower() == "true"


def client_identity(request: Request) -> str:
    """Rate-limit bucket key: the visitor's address, not the proxy's.

    In production the service sits behind Railway's edge proxy, so the TCP peer
    (`request.client.host`, what slowapi's default `get_remote_address` returns)
    is the PROXY for every visitor -- collapsing all traffic into ONE per-IP
    bucket, where real users block each other. Railway's proxy sets the true
    client address as the FIRST (leftmost) entry of `X-Forwarded-For`, so that
    is what we key on when `NLSB_TRUST_PROXY_HEADERS` says we are behind it.

    TRADEOFF (accepted): trusting the leftmost entry means a determined client
    can send its own `X-Forwarded-For` and rotate the value to evade the per-IP
    limit. We accept that because the per-IP limiter is not what protects
    spend -- the GLOBAL daily circuit breaker (`SpendBreaker`) is, and it counts
    every request regardless of who claims to be sending it. The per-IP limit
    exists to stop accidental and casual overuse (a stuck retry loop, one
    enthusiastic user), which it still does correctly. Trusting the leftmost
    entry is also Railway's own documented recommendation, since its edge
    controls that position; keying on the rightmost entry instead would be
    spoof-proof but would break the moment the hop count changes.

    We deliberately do NOT consult `X-Real-IP`: on Railway it is currently set
    to the CDN edge IP rather than the visitor's when traffic routes through
    the CDN (a known upstream bug), so it would silently reintroduce exactly
    the shared-bucket failure this function exists to fix.
    """
    if trust_proxy_headers():
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            # Handles both a single value and a comma-separated multi-hop chain.
            first = forwarded.split(",")[0].strip()
            if first:
                return first
    try:
        direct = get_remote_address(request)
    except Exception:  # pragma: no cover - malformed scope, never worth a 500
        direct = ""
    return direct or UNKNOWN_CLIENT


# One process-wide limiter with in-memory ("memory://") fixed-window storage.
# In-memory is acceptable for a single-process V1; a multi-process deploy
# would need a shared store (e.g. Redis) for the counts to be global.
limiter = Limiter(key_func=client_identity, storage_uri="memory://")


def rate_limiting_enabled() -> bool:
    return os.environ.get("NLSB_RATE_LIMIT_ENABLED", "true").lower() == "true"


def _rate_limit_exempt() -> bool:
    """slowapi `exempt_when`: skip the limit entirely when disabled. Lets the
    test suite (and a local dev run) turn rate limiting off without removing
    the decorators that prove the gate exists in production."""
    return not rate_limiting_enabled()


def llm_rate_limit_value() -> str:
    """Shared budget for the two LLM-calling routes (/translate + /correct)."""
    per_min = os.environ.get("NLSB_RATE_LIMIT_LLM_PER_MIN", "10")
    per_day = os.environ.get("NLSB_RATE_LIMIT_LLM_PER_DAY", "60")
    return f"{per_min}/minute;{per_day}/day"


def confirm_rate_limit_value() -> str:
    per_min = os.environ.get("NLSB_RATE_LIMIT_CONFIRM_PER_MIN", "20")
    return f"{per_min}/minute"


def events_rate_limit_value() -> str:
    """Generous relative to the other routes on purpose: one visitor legitimately
    emits several funnel events per session, and this endpoint does no LLM work
    and no price fetch. The IP is used to bucket the limit and is never stored."""
    per_min = os.environ.get("NLSB_RATE_LIMIT_EVENTS_PER_MIN", "60")
    return f"{per_min}/minute"


# A single shared_limit object applied to BOTH /translate and /correct makes
# them draw from ONE budget per IP (scope="llm"), exactly as specified.
llm_rate_limit = limiter.shared_limit(
    llm_rate_limit_value, scope="llm", exempt_when=_rate_limit_exempt
)
confirm_rate_limit = limiter.limit(confirm_rate_limit_value, exempt_when=_rate_limit_exempt)
events_rate_limit = limiter.limit(events_rate_limit_value, exempt_when=_rate_limit_exempt)


def reset_rate_limiter() -> None:
    """Clear all counters. For tests only -- the limiter's storage is
    process-global and would otherwise leak counts between test cases."""
    try:
        limiter.reset()
    except Exception:  # pragma: no cover - storage without reset support
        logger.warning("rate limiter storage does not support reset()")


# --- Daily LLM spend circuit breaker ----------------------------------------


class SpendBreaker:
    """Process-level counter of LLM-calling requests per UTC day, with a hard
    cap. In-memory and single-process only (a V1 limitation): the count is not
    shared across workers and resets on restart. Each counted request may make
    up to `MAX_RETRIES` underlying model calls; this counts *requests that are
    allowed to call the model*, reserved before the client is invoked.

    Check-and-increment is ONE locked operation (`reserve`). It used to be two
    calls -- a non-mutating `check()` and a later `record()` -- which is a
    check-then-act race: route handlers are sync `def`, so FastAPI runs them
    in anyio's 40-thread pool, and every thread could pass `check()` at the
    cap before any of them reached `record()`. `self._count += 1` is not
    atomic either. Under concurrency that let the cap overshoot by roughly the
    number of in-flight requests.
    """

    def __init__(self) -> None:
        self._day: object = None
        self._count = 0
        self._lock = threading.Lock()

    @staticmethod
    def _cap() -> int:
        return int(os.environ.get("NLSB_LLM_DAILY_CAP", "200"))

    def _roll_day(self) -> None:
        """Caller must hold `_lock`."""
        today = datetime.now(timezone.utc).date()
        if today != self._day:
            self._day = today
            self._count = 0

    def reserve(self) -> bool:
        """Claim one unit of today's budget. True if the caller may spend.

        Atomic: the rollover, the cap comparison, and the increment all happen
        under one lock, so exactly `cap` callers can win per UTC day no matter
        how many threads race. Budget is consumed at reserve time and is never
        refunded -- a translate that fails downstream may still have cost real
        API calls, so an unspent reservation is the safe way to be wrong.
        """
        with self._lock:
            self._roll_day()
            if self._count >= self._cap():
                logger.warning("daily LLM spend cap reached (%d); short-circuiting", self._cap())
                return False
            self._count += 1
            return True

    def reset(self) -> None:
        """For tests only: clear the process-global counter between cases."""
        with self._lock:
            self._day = None
            self._count = 0

    @property
    def count(self) -> int:
        with self._lock:
            self._roll_day()
            return self._count


spend_breaker = SpendBreaker()


def enforce_spend_budget() -> None:
    """Reserve one unit of daily budget or raise the 503 the frontend maps.

    Call this immediately before the model is invoked and AFTER every cheap
    validation, so a request that was going to be rejected anyway never burns
    budget. The status and detail string are load-bearing -- the frontend
    already renders this exact shape.
    """
    if not spend_breaker.reserve():
        raise HTTPException(
            status_code=503,
            detail="The service has hit its daily usage limit — try again tomorrow.",
        )


# --- Input caps & validation ------------------------------------------------


def max_nl_chars() -> int:
    return int(os.environ.get("NLSB_MAX_NL_CHARS", "2000"))


def enforce_text_size(*texts: str) -> None:
    """Reject oversized free-text before the LLM is called (422). Guards each
    provided NL field independently."""
    cap = max_nl_chars()
    for text in texts:
        if text is not None and len(text) > cap:
            logger.warning("rejected oversized input (%d chars > cap %d)", len(text), cap)
            raise HTTPException(
                status_code=422,
                detail=f"Your strategy description is too long ({len(text)} characters). "
                f"Please shorten it to at most {cap} characters.",
            )


# Conservative: 1-10 chars, uppercase letters / digits / dot / hyphen. Covers
# real symbols (SPY, BRK.B, RDS-A) while rejecting anything that could be an
# injection or a wildcard fed to yfinance.
_TICKER_RE = re.compile(r"^[A-Z0-9.\-]{1,10}$")


def enforce_ticker(ticker: str) -> None:
    if not isinstance(ticker, str) or not _TICKER_RE.match(ticker):
        logger.warning("rejected malformed ticker %r", ticker)
        raise HTTPException(
            status_code=422,
            detail=f"{ticker!r} is not a valid ticker symbol. Use 1–10 uppercase "
            "letters, digits, '.', or '-' (e.g. SPY, BRK.B).",
        )


# --- Request body size cap --------------------------------------------------


def max_body_bytes() -> int:
    return int(os.environ.get("NLSB_MAX_BODY_BYTES", "65536"))


def body_length_exceeds_cap(content_length: str | None) -> bool:
    """True when a declared Content-Length exceeds the cap. Absent/malformed
    headers return False (the IR complexity cap below is the structural
    backstop for a body that arrives without a declared length)."""
    if not content_length:
        return False
    try:
        return int(content_length) > max_body_bytes()
    except (TypeError, ValueError):
        return False


# --- IR structural sanitization (pre-validation) ----------------------------
#
# `/confirm` takes a client-supplied IR and schema-validates it, but the
# recursive schema validator (and the robustness engine downstream) trust
# two things the JSON layer does not guarantee:
#   * bounded nesting -- a deeply nested condition tree (~200 `all_of`
#     levels) blows Python's recursion limit and turns into a
#     RecursionError-driven 500 BEFORE the schema can reject it; and
#   * finite numbers -- a lenient client can send NaN/Infinity (json.loads
#     accepts them), which jsonschema treats as valid numbers but which
#     crash later as `int(nan)` inside the sensitivity grid.
# This single iterative pass (its own traversal can never recurse) rejects an
# over-deep, over-large, or non-finite IR with a clean 422 before validation
# or any engine work runs.


def max_ir_depth() -> int:
    return int(os.environ.get("NLSB_MAX_IR_DEPTH", "40"))


def max_ir_nodes() -> int:
    return int(os.environ.get("NLSB_MAX_IR_NODES", "2000"))


def enforce_ir_complexity(ir: object) -> None:
    """Reject an IR whose nesting depth or node count exceeds the cap, or that
    contains a non-finite number, BEFORE the recursive schema validator sees
    it. Iterative by construction so the guard itself cannot raise
    RecursionError on hostile input."""
    depth_cap = max_ir_depth()
    node_cap = max_ir_nodes()
    nodes = 0
    stack: list[tuple[object, int]] = [(ir, 1)]
    while stack:
        node, depth = stack.pop()
        nodes += 1
        if depth > depth_cap:
            logger.warning("rejected over-deep IR (depth > %d)", depth_cap)
            raise HTTPException(
                status_code=422,
                detail="This strategy's entry/exit logic is nested too deeply. "
                "Please simplify it.",
            )
        if nodes > node_cap:
            logger.warning("rejected over-large IR (nodes > %d)", node_cap)
            raise HTTPException(
                status_code=422,
                detail="This strategy has too many elements to process. Please simplify it.",
            )
        # bool is a subclass of int but never float; only genuine floats can be
        # NaN/Infinity, so this rejects exactly the non-finite numeric case.
        if isinstance(node, float) and not math.isfinite(node):
            logger.warning("rejected non-finite number in IR (%r)", node)
            raise HTTPException(
                status_code=422,
                detail="Strategy contains a non-finite number (NaN or Infinity), "
                "which isn't a valid value.",
            )
        if isinstance(node, dict):
            for value in node.values():
                stack.append((value, depth + 1))
        elif isinstance(node, list):
            for value in node:
                stack.append((value, depth + 1))


# --- Logging setup ----------------------------------------------------------

_LOGGING_CONFIGURED = False

_TOKEN_QUERY_RE = re.compile(r"([?&]token=)[^&\s\"]*", re.IGNORECASE)


class RedactTokenQueryFilter(logging.Filter):
    """Blank out `token=` query values before uvicorn writes its access line.

    The events read routes accept `?token=` so the dashboard opens from a
    browser, and uvicorn logs every path WITH its query string -- so without
    this the shared secret lands in the platform logs on every read. Rewrites
    the record's string args in place; never drops a record."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                _TOKEN_QUERY_RE.sub(r"\1[REDACTED]", a) if isinstance(a, str) else a
                for a in record.args
            )
        return True


_ACCESS_LOG_REDACTOR = RedactTokenQueryFilter()


def configure_logging() -> None:
    """Configure stdlib logging once at startup. Never logs secrets. Idempotent
    so repeated imports (e.g. under the test runner) don't stack handlers."""
    global _LOGGING_CONFIGURED
    if _LOGGING_CONFIGURED:
        return
    level_name = os.environ.get("NLSB_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # uvicorn has already applied its own logging config by the time the app
    # is imported, so a filter added here sticks.
    logging.getLogger("uvicorn.access").addFilter(_ACCESS_LOG_REDACTOR)
    _LOGGING_CONFIGURED = True
