"""page_flow.py — the retry / solve / blocked decision, as DATA.

Shared by all three browser engines and the HTTP path so they cannot
quietly disagree about whether a response is worth retrying, worth paying
a solver for, or worth reporting as a block. Three copies of that triage
drift, and the drift is silent: one engine reporting exit 3 where its twin
reports exit 0 on the same product.

Policy and pure algorithms only. No JavaScript crosses this boundary —
Selenium's `execute_script` takes a function BODY with an explicit
`return` while Playwright and pyppeteer take `() => expr`, so a shared
module that carried a snippet would acquire one driver's dialect. What the
engines share here is a NAME for an operation and a decision about it.

TikTok Shop answers a request several ways
------------------------------------------
and most of them want a different response, which is why this module
exists on this site at all:

    content              a product page with a product on it
    product_unavailable  the shop served a page with no product on it
    challenge            the slide-puzzle captcha — the common case here
    empty_success        HTTP 200, content-length 0 — a REFUSAL
    waf_challenge        TikTok's WAF "Please wait..." interstitial
    error                an HTTP status the site gave us
    parse_error          a page the site served that we failed to read — OUR bug

`empty_success` is the one a naive engine gets wrong. Measured 2026-09-22
on TikTok's video-feed route (next door to tiktok-video-scraper's routes), every way it was asked — headless Chromium, headful Chromium, a
Windows user agent, after accepting the EU cookie consent, and through a
residential exit in Peru — TikTok answered:

    HTTP 200   content-type: application/json   content-length: 0

No status to key on, no body to parse, no marker to match. Folded into
"empty" it reads as a product with no data and the run reports exit 0;
named separately it rotates an exit and reports exit 3. This repo's own
route has not produced it, and it is carried anyway, because the cost of
being wrong about it is a silent wrong answer.
"""

from __future__ import annotations

import re
import time
from typing import Callable, Optional

from product_parser import (STATE_CHALLENGE, STATE_CONTENT,
                            STATE_EMPTY_SUCCESS, STATE_ERROR,
                            STATE_PARSE_ERROR, STATE_PRODUCT_UNAVAILABLE,
                            STATE_RISK_REFUSED,
                            STATE_UNKNOWN, STATE_WAF_CHALLENGE,
                            detect_page_state)

# ---------------------------------------------------------------------------
# Readiness — for the browser engines only
# ---------------------------------------------------------------------------
#
# The browser engines do not read the product out of the DOM — it is in
# the page SOURCE, in the router's loader data. So what they wait for
# is not a rendered grid but a document that has finished arriving. That is
# a much weaker requirement than most repos in this family have, and
# stating it here keeps an engine from growing a tile-counting wait that
# measures the wrong thing.
#
# A run that never sees the selector still works — the payload is parsed
# out of the source either way — so this is a wait, not a gate.
#
# `[class*="product"]` and `main` are what a painted product page carries;
# `body` is the floor that always matches, which is why the minimum is 1
# rather than the >1 a LISTING wait requires. A product page
# holds exactly one product, so "more than one match" is not a thing that
# can be waited for here.
READY_SELECTOR = '[class*="product"], main, body'
MIN_CARD_MATCHES = 1
CONTENT_TIMEOUT_MS = 45_000
READY_POLL_MS = 500


def ready_selector(mode: str = "product") -> str:
    return READY_SELECTOR


def min_matches(mode: str = "product") -> int:
    return MIN_CARD_MATCHES


def content_timeout_ms(mode: str = "product") -> int:
    return CONTENT_TIMEOUT_MS


def wait_for_count(count: Callable[[str], int], selector: str, minimum: int,
                   timeout_ms: int = CONTENT_TIMEOUT_MS,
                   poll_ms: int = READY_POLL_MS) -> int:
    """Poll `count(selector)` until it reaches `minimum`, or time out.

    The caller passes a counting primitive rather than a snippet, and the
    primitive must be a protocol call — `querySelectorAll` through the
    driver — never an evaluated STRING. A site whose
    Content-Security-Policy lacks `unsafe-eval` kills
    `wait_for_function`-style string evaluation. TikTok's CSP does carry
    `unsafe-eval` today (measured 2026-09-22), so this is insurance rather
    than a workaround — and it is also the only spelling all three drivers
    share, since Selenium takes a function BODY where the other two take
    `() => expr`.
    """
    deadline = time.time() + (timeout_ms / 1000.0)
    seen = 0
    while True:
        try:
            seen = count(selector)
        except Exception:
            seen = 0
        if seen >= minimum or time.time() >= deadline:
            return seen
        time.sleep(poll_ms / 1000.0)


# What each driver raises once the browser behind it is gone. Measured
# 2026-11-27 by killing a local Chromium under each driver: Playwright over
# CDP still reported is_closed() False and is_connected() True, so the
# exception is the only reliable sign. Matched by class NAME and text so
# this module needs no driver installed. A page that is merely navigating
# raises something else ("page is navigating", "Execution context was
# destroyed") and stays a quiet retry.
_BROWSER_GONE_TYPES = ("TargetClosedError", "InvalidSessionIdException")
_BROWSER_GONE_MARKERS = (
    "Target page, context or browser has been closed",         # Playwright
    "Session closed. Most likely the page has been closed",    # pyppeteer
    "invalid session id",                                      # Selenium
)
# pyppeteer, when Chromium dies while a call is already in flight:
# "Protocol error Runtime.callFunctionOn: Target closed."
_TARGET_CLOSED_RE = re.compile(r"Protocol error [\w.]+: Target closed")


def browser_gone(exc: BaseException) -> bool:
    """True when `exc` means the browser itself is gone, not a busy page."""
    text = str(exc)
    return (type(exc).__name__ in _BROWSER_GONE_TYPES
            or any(marker in text for marker in _BROWSER_GONE_MARKERS)
            or bool(_TARGET_CLOSED_RE.search(text)))


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def classify(html, status: Optional[int] = None, url: str = "",
             mode: str = "product") -> str:
    """Name what TikTok answered with. See product_parser.detect_page_state.

    The argument ORDER is the contract: every caller writes
    `classify(html, status, url)`. A sibling repo was recorded
    whose two engines called `classify(html, url=...)` against a callee
    taking `status` second, and both crashed on their FIRST fetch —
    invisible to import, `--help`, `compileall` and four hundred green
    offline assertions, because none of those calls a function the way a
    live run does. `smoke_test.py` binds every call site against this
    signature for exactly that reason.

    `status` is threaded through rather than dropped. It is the only
    signal a 503 or a 403 gives, and a classifier that never receives it
    has to guess from a body that may not exist — which, on this site, is
    literally the case: the refusal that matters here HAS no body.
    """
    return detect_page_state(html, status, url)


STATE_POLICY = {
    # A product page with a product on it.
    STATE_CONTENT: {"retry": False, "solve": False, "blocked": False,
                    "parse": True},
    # The shop served a page with no product on it: the listing is gone
    # or the id was wrong. A real answer, so EXIT_NO_PRODUCTS rather than
    # EXIT_BLOCKED, and no retry — the question has been answered.
    STATE_PRODUCT_UNAVAILABLE: {"retry": False, "solve": False,
                                "blocked": False, "parse": False},
    # The slide-puzzle interstitial. `solve` is False: this repo implements
    # no solver for ByteDance's puzzle, so a solve on this state would be a
    # promise with nothing behind it. `retry` and `blocked` are True: a
    # different profile is what has actually worked (tiktok-shop-scraper).
    # TikTok's risk landing page (see product_parser.detect_page_state):
    # the product frame was withheld from THIS client. Blocked, so a retry
    # rotates when a pool allows it; nothing to solve, since the page
    # carries no widget. Measured on two captures, both local browsers.
    STATE_RISK_REFUSED: {"retry": True, "solve": False, "blocked": True,
                         "parse": False},
    STATE_CHALLENGE: {"retry": True, "solve": False, "blocked": True,
                      "parse": False},
    # TikTok's zero-byte HTTP 200 — a refusal wearing a success. Carried
    # here as readiness: the shop route has not produced it, but the
    # shared module recognises it and a state without a policy entry
    # falls silently through to `unknown`.
    STATE_EMPTY_SUCCESS: {"retry": True, "solve": False, "blocked": True,
                          "parse": False},
    # TikTok's WAF interstitial: HTTP 200, 1,462 bytes, "Please wait...",
    # carrying a JavaScript challenge.
    #
    # `blocked` True is what makes `--transport auto` do the right thing:
    # the engines switch to a browser for any state that counts as
    # blocked, and a browser is the measured remedy — 3 of 3 cleared on
    # the very exits that refused a plain HTTP client.
    #
    # `solve` False, and that is measured rather than defaulted: the page
    # carries no widget, no sitekey and no captcha of any kind, so paying
    # a solver would buy a request the API cannot fulfil (detected
    # != paying).
    STATE_WAF_CHALLENGE: {"retry": True, "solve": False, "blocked": True,
                          "parse": False},
    # An HTTP error that is not a recognised refusal — a 500, a gateway's
    # own page, a truncated body. A wait, not a spend.
    STATE_ERROR: {"retry": True, "solve": False, "blocked": False,
                  "parse": False},
    # A page the site plainly served, with its own assets all over it, that
    # this parser failed to read. OUR bug, and it gets its own name so it
    # cannot be reported as "no such product" — which would send the
    # reader to check the product id instead of the parser.
    # One retry in case a response was truncated, and always worth a dump.
    STATE_PARSE_ERROR: {"retry": True, "solve": False, "blocked": False,
                        "parse": False},
    # Neither the site nor a recognised refusal — a proxy's own response,
    # Chromium's network-error page (which carries the site's hostname in
    # its title and would fool a title check), an upstream error.
    STATE_UNKNOWN: {"retry": True, "solve": False, "blocked": False,
                    "parse": False},
}


def should_retry(state: str) -> bool:
    return STATE_POLICY.get(state, STATE_POLICY[STATE_UNKNOWN])["retry"]


def should_solve(state: str) -> bool:
    return STATE_POLICY.get(state, STATE_POLICY[STATE_UNKNOWN])["solve"]


def counts_as_blocked(state: str) -> bool:
    return STATE_POLICY.get(state, STATE_POLICY[STATE_UNKNOWN])["blocked"]


def should_parse(state: str) -> bool:
    return STATE_POLICY.get(state, STATE_POLICY[STATE_UNKNOWN])["parse"]


# Whether a blocked page is worth re-fetching at all. CONSULTED by the
# engines rather than merely documented — setting it False really does stop
# the retry loop. (a policy constant nothing reads is the
# same defect as dead code, and this family shipped one for months.)
RETRY_ON_BLOCKED = True

# Retries to spend on a refusal when there is no pool to rotate through.
# Without a pool every retry leaves from the same address that was just
# refused, so more than one is repetition rather than a second attempt.
BLOCK_RETRIES_WITHOUT_POOL = 1

# ---------------------------------------------------------------------------
# The solve budget
# ---------------------------------------------------------------------------
#
# One paid solve per page. This constant has
# read like an enforced limit in every repo in this family and was not one:
# every engine calls the captcha handler TWICE per attempt — once before
# the response is classified, so a challenge is cleared before anything is
# judged, and once after, for the state that says the page really is gated
# — and only the second call was counted. Measured from an address where a
# challenge rendered on every fetch, one page bought THREE solves.
#
# So the budget is not a number engines are trusted to respect. It is a
# function both call sites go through, and `smoke_test.py` asserts that the
# number of call sites equals the number of guards equals the number of
# increments.
SOLVES_PER_PAGE = 1


class SolveBudget:
    """One page's paid-solve allowance, shared by both call sites.

    `spend()` returns True at most SOLVES_PER_PAGE times and counts the
    spend itself, so neither caller can forget to.
    """

    def __init__(self, limit: int = SOLVES_PER_PAGE):
        self.limit = max(0, int(limit))
        self.spent = 0

    def may_spend(self) -> bool:
        return self.spent < self.limit

    def spend(self) -> bool:
        if not self.may_spend():
            return False
        self.spent += 1
        return True

    def __repr__(self) -> str:                # pragma: no cover - debugging
        return f"SolveBudget(spent={self.spent}/{self.limit})"


# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------


def pagination_is_addressable(url: str = "", mode: str = "product") -> bool:
    """Yes: every product has its own address.

    What the concurrency machinery would need is therefore present — and
    it is still clamped to one, by `concurrency_limit`, because the access
    runs through a Scraping Browser profile and that allows ONE live
    connection. Several `pid`s, one run each, is
    how this route parallelises.
    """
    return True


def pages_to_plan(pages_requested: int, pages_available: Optional[int]) -> int:
    """How many pages a run may ask for, given what is known to exist.

    Here `pages_available` is the number of products `--url` named, and
    capping at it matters: asking for the eleventh of ten products is not
    an empty page, it is an index error waiting to happen. A product page
    is one product, and states no page count of its own.
    """
    wanted = max(1, int(pages_requested or 1))
    if pages_available and pages_available > 0:
        return min(wanted, int(pages_available))
    return wanted


def concurrency_limit(cdp_endpoint: Optional[str]) -> Optional[int]:
    """1 when workers would collide, else None for "no limit imposed here".

    The Scraping Browser API allows ONE live connection per profile, so N
    workers sharing a `pid` collide with `profile_locked`. Several `pid`s,
    one run each, is the way to parallelise that path.
    """
    return 1 if cdp_endpoint else None


def concurrency_for_mode(mode: str, concurrency: int) -> int:
    """Products are independently addressable, so nothing is clamped here.

    The real cap on this route is `concurrency_limit`, which returns 1
    whenever a Scraping Browser endpoint is in use — and that is the only
    configuration measured to work.
    """
    return max(1, int(concurrency or 1))


def non_negative_int(text: str) -> int:
    """argparse type for a count that may be 0 but never negative.

    `--retries` counts EXTRA attempts, so 0 is legal and still fetches the
    page once. A negative value used to be accepted and silently read as 0;
    it is now refused up front as a usage error (exit 2) naming the flag.
    """
    import argparse
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid int value: {text!r}")
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or more, got {value}")
    return value


def positive_int(text: str) -> int:
    """argparse type for a count that must be at least 1 (pages, seconds)."""
    import argparse
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid int value: {text!r}")
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, got {value}")
    return value


def non_negative_float(text: str) -> float:
    """argparse type for a delay in seconds: 0 or more.

    A negative delay would otherwise reach `time.sleep` and crash the run
    mid-way (exit 1) instead of being refused as a usage error (exit 2).
    """
    import argparse
    import math
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid float value: {text!r}")
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or more, got {text}")
    return value
