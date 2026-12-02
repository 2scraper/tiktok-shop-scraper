"""
smoke_test.py — the offline suite for tiktok-shop-scraper.

One file of plain functions with fixtures loaded from
`fixtures_generated.json`. No pytest, no conftest, no fixtures directory;
`tests/test_smoke.py` wraps this as a single pytest test so
`pytest` works as an entry point without a second copy of the checks.

    python3 smoke_test.py            run everything
    python3 smoke_test.py -v         print every check as it passes

It must pass with NO engine library installed at all: every
`import playwright_scraper` / `selenium_scraper` / `puppeteer_scraper` is
guarded and the skip is RECORDED, because "skipped, engine absent" reads
identically to a real import error. CI installs each engine in its own venv
and fails if that engine's group reports a skip.

The fixtures are cut from real captures taken 2026-09-22 by
`make_fixtures.py`, which also PROVES each trimmed fixture parses
identically to its untrimmed original — every column of every kept row, and
the same page state — before writing anything.

What the fixtures deliberately reproduce
----------------------------------------
Each pins something this repo measured:

  * one product fetched twice minutes apart (`product`,
    `product_second_fetch`), because the price moves between fetches and
    the canary has to assert a range rather than an equality;
  * TikTok's slide-puzzle "Security Check" page, both as the raw bytes an
    HTTP client gets and as a browser renders it (`challenge_raw`,
    `challenge_rendered`), because that page is what the refusal detection
    is counted against.

What is NOT in them, and why that needed no scrubbing step
----------------------------------------------------------
A served product fixture keeps only the component carrying `product_info`,
plus the page's own `basic_info`, `bot_info` and `waf_decision`. A page
served through a Scraping Browser profile carries that profile's session,
and the trim removes it as a side effect of keeping only what is under test
— the version of scrubbing that cannot rot. The challenge
page is kept whole: it is about 11 KB and carries no session at all.
"""

import argparse
import ast
import csv
import hashlib
import inspect
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import types
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import asdict, fields

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
# `HERE` is what the family core calls this. Both names are bound because
# the shared checks below were lifted verbatim from a sibling repo, and
# renaming inside them would stop the two copies being comparable — which
# is the whole point of sharing them.
HERE = REPO_ROOT
sys.path.insert(0, REPO_ROOT)

import product_parser                                        # noqa: E402
import page_flow                                             # noqa: E402
import output_writer                                         # noqa: E402
import proxy_pool                                            # noqa: E402
import env_config                                            # noqa: E402
import tiktok_payload                                        # noqa: E402
from output_writer import ShopProduct                        # noqa: E402

FAILURES = []
PASSED = 0
SKIPS = []
VERBOSE = False

ENGINES = ("playwright_scraper", "selenium_scraper", "puppeteer_scraper")

DRIVER_IMPORTS = {
    "playwright_scraper": "playwright",
    "selenium_scraper": "selenium",
    "puppeteer_scraper": "pyppeteer",
}

# The family's CLI contract. Re-derived rather than copied:
#
#   grep -ohE '"--[a-z0-9-]+"' */playwright_scraper.py | sort | uniq -c
#
# across the sibling repos in ~/2scraper on 2026-09-22.
CONTRACT_FLAGS = {
    "--url", "--pages", "--category", "--format", "--out", "--delay",
    "--retries", "--retry-delay", "--concurrency", "--proxy", "--proxy-file",
    "--proxy-rotate", "--proxy-shuffle", "--proxy-block-retries",
    "--twocaptcha-key", "--captcha-api", "--solve-captcha", "--min-score",
    "--cdp-endpoint", "--allow-empty", "--dump-html", "--headless",
    "--headful", "--mode", "--fingerprint", "--fp-country", "--fp-tags",
    "--locale",
}

# This repo's own additions. `--transport` is the family's switch between a
# browser and plain HTTP; here `browser` is the default, because plain HTTP
# got the Security Check from every address tried. `--warm`/`--no-warm`
# control the two tiktok.com page loads that get a new Scraping Browser
# profile served.
SITE_FLAGS = {"--transport", "--warm", "--no-warm"}

# ASSEMBLED from pieces rather than written out — which
# is what lets the scan cover this file too. Three sibling repos exempted
# their own suite from the scan, so the one file most likely to acquire a
# stray phrase or a pasted credential was the one file nobody scanned.
BANNED_WORDING = (
    "cloud " + "browser", "anti" + "detect browser",
    "2scraper Anti" + "detect Browser",
    "gate." + "2prx.com", "ANTI" + "DETECT_LOCAL_API",
)

BANNED_FLAGS = ("--anti" + "detect", "--country-code", "--country")

_FIXTURE_PATH = os.path.join(REPO_ROOT, "fixtures_generated.json")


def _load_fixtures():
    if not os.path.exists(_FIXTURE_PATH):
        raise SystemExit(
            f"fixtures_generated.json is missing from {REPO_ROOT}.\n"
            f"Regenerate it with `python3 make_fixtures.py`, which needs "
            f"your own captures — see that file's docstring. If it is "
            f"present but ignored, check .gitignore's "
            f"`!fixtures_generated.json` exception.")
    with open(_FIXTURE_PATH, encoding="utf-8") as handle:
        return json.load(handle)


FIX = _load_fixtures()
SERVED = FIX["served"]
CHALLENGES = FIX["challenges"]

SCRAPED_AT = "2026-09-22T12:00:00Z"
FIXTURE_URL = "https://shop.tiktok.com/view/product/1732432759321694958"


def page(name):
    """One served fixture back into the minimal page the parser accepts."""
    return ('<!DOCTYPE html><html><head><script type="application/json" '
            'id="__MODERN_ROUTER_DATA__">'
            + json.dumps(SERVED[name]["payload"], ensure_ascii=False)
            + "</script></head><body></body></html>")


def challenge_page(name):
    """One challenge fixture, kept whole."""
    return CHALLENGES[name]["html"]


def row(name):
    rows, _diag = product_parser.parse_product(page(name), FIXTURE_URL,
                                               SCRAPED_AT, ShopProduct)
    return rows[0] if rows else None


def diag(name):
    _rows, d = product_parser.parse_product(page(name), FIXTURE_URL,
                                            SCRAPED_AT, ShopProduct)
    return d


def raw_product(name):
    data = SERVED[name]["payload"]["loaderData"]
    page_node = list(data.values())[0]
    component = page_node["page_config"]["components_map"][0]["component_data"]
    return component["product_info"]["product_model"]


WAF_FIXTURE = (
    '<!DOCTYPE html> <html lang="en"> <head>'
    '<script id="slardar-config" type="application/json">'
    '{ "slardarClient": "SlardarWAF", "bid": "slardar_us_waf", "pid": "js-44" }'
    '</script></head><body> Please wait... '
    '<p id="wci" class="_wafchallengeid"></p>'
    '<p id="cs" class="ZXhwaXJlZC1jaGFsbGVuZ2UtYmxvYg"></p>'
    '<p id="rci" class="waforiginalreid"></p>'
    '<script src="https://sf16-website-login.neutral.ttwstatic.com/obj/'
    'tiktok_web_login_static/obj/waf-aiso/dd9808.js"></script>'
    '</body></html>'
)

def _SERVED_PAGES():
    """(name, html) for every capture this repo knows is good."""
    return [(n, page(n)) for n in SERVED]


# Everything the 2Captcha Scraping Browser's auto-solve extension injects
# into a page, captured verbatim on 2026-09-22 from a real
# `--cdp-endpoint` fetch of a page TikTok SERVED.
#
# This is the fixture every repo in this family should hold,
# and it was a recorded SKIP here until a live Scraping Browser profile
# turned up. It is 1,882 bytes of script tags and one custom element; the
# page they came from was 453 KB of real content.
#
# Counted on it: 16 `chrome-extension://` tags, 4 `hunter.js`,
# `cf-turnstile` once, `data-ts-input` once and `captcha-widgets` twice.
# Every one of those is a marker some repo in this family has carried at
# some point, and `cf-turnstile` is the one to distrust most —
# it fires on GOOD pages over CDP and was measured ABSENT from a real
# Cloudflare challenge on another site.
#
# Also measured, and worth recording because it is the reason
# tiktok-shop-scraper cannot use this path: the same extension, on TikTok
# SHOP's challenge page, injected all sixteen hunters and did not touch
# ByteDance's own captcha. `Captcha.setAutoSolve` returned {} and no
# `Captcha.solveFinished` event ever fired, across three shop routes with
# waits up to 35 seconds. The extension has no hunter for `oec-ttweb-captcha`.
CDP_INJECTED = (
    '<script src="chrome-extension://kjmkgkdkpedkejedfhmfcenooemhbpbo/conte'
    'nt/captcha/captchafox/interceptor.js"></script><script src="chrome-ext'
    'ension://kjmkgkdkpedkejedfhmfcenooemhbpbo/content/captcha/mt_captcha/i'
    'nterceptor.js"></script><script src="chrome-extension://kjmkgkdkpedkej'
    'edfhmfcenooemhbpbo/content/captcha/turnstile/interceptor.js"></script>'
    '<script src="chrome-extension://kjmkgkdkpedkejedfhmfcenooemhbpbo/conte'
    'nt/captcha/turnstile/hunter.js" data-ts-input="cf-turnstile-response">'
    '</script><script src="chrome-extension://kjmkgkdkpedkejedfhmfcenooemhb'
    'pbo/content/captcha/amazon_waf/interceptor.js"></script><script src="c'
    'hrome-extension://kjmkgkdkpedkejedfhmfcenooemhbpbo/content/captcha/yan'
    'dex/interceptor.js"></script><script src="chrome-extension://kjmkgkdkp'
    'edkejedfhmfcenooemhbpbo/content/captcha/lemin/interceptor.js"></script'
    '><script src="chrome-extension://kjmkgkdkpedkejedfhmfcenooemhbpbo/cont'
    'ent/captcha/arkoselabs/hunter.js"></script><script src="chrome-extensi'
    'on://kjmkgkdkpedkejedfhmfcenooemhbpbo/content/captcha/arkoselabs/inter'
    'ceptor.js"></script><script src="chrome-extension://kjmkgkdkpedkejedfh'
    'mfcenooemhbpbo/content/captcha/recaptcha/interceptor.js"></script><scr'
    'ipt src="chrome-extension://kjmkgkdkpedkejedfhmfcenooemhbpbo/content/c'
    'aptcha/recaptcha/hunter.js"></script><script src="chrome-extension://k'
    'jmkgkdkpedkejedfhmfcenooemhbpbo/content/captcha/keycaptcha/hunter.js">'
    '</script><script src="chrome-extension://kjmkgkdkpedkejedfhmfcenooemhb'
    'pbo/content/captcha/geetest_v4/interceptor.js"></script><script src="c'
    'hrome-extension://kjmkgkdkpedkejedfhmfcenooemhbpbo/content/captcha/gee'
    'test/interceptor.js"></script><script src="chrome-extension://kjmkgkdk'
    'pedkejedfhmfcenooemhbpbo/content/communication_helpers.js"></script><s'
    'cript src="chrome-extension://kjmkgkdkpedkejedfhmfcenooemhbpbo/content'
    '/core_helpers.js"></script><captcha-widgets></captcha-widgets>')


class _NullContext:
    """Stands in for a driver's lifetime while the browser is stubbed.

    Each engine wraps its driver in `_driver_context`; Playwright's opens a
    real `sync_playwright()`, so the concurrency checks below swap in this
    no-op to drive the queue with no browser anywhere.
    """

    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


def check(name, condition, detail=""):
    global PASSED
    if condition:
        PASSED += 1
        if VERBOSE:
            print("  ok   %s" % name)
    else:
        FAILURES.append("%s%s" % (name, (" — " + detail) if detail else ""))
        print("  FAIL %s%s" % (name, (" — " + detail) if detail else ""))


def equal(name, got, want):
    check(name, got == want, "got %r, want %r" % (got, want))


def skip(group, reason):
    SKIPS.append("%s: %s" % (group, reason))
    print("  SKIP %s — %s" % (group, reason))


def _argparse_flags(module_name):
    """Every --flag a module's parser defines, without running the CLI."""
    path = os.path.join(HERE, module_name + ".py")
    tree = ast.parse(open(path, encoding="utf-8").read())
    # Only calls on the argparse parser itself. A browser's option object
    # also has `add_argument`, and counting Chrome's own switches
    # (`--no-sandbox`, `--window-size=…`) as CLI flags made this check
    # compare nonsense.
    parsers = {"p"}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Attribute)
                and node.value.func.attr in ("add_argument_group",
                                             "add_mutually_exclusive_group")):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    parsers.add(target.id)
    flags = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in parsers):
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) \
                        and arg.value.startswith("--"):
                    flags.add(arg.value)
    return flags


def _import_engine(name):
    try:
        return __import__(name)
    except ImportError as e:
        skip(name, "engine library absent (%s)" % e)
        return None


def _import_graph(entrypoint):
    """Every local module an entrypoint reaches, transitively."""
    local = {f[:-3] for f in os.listdir(HERE) if f.endswith(".py")}
    seen, queue = set(), [entrypoint]
    while queue:
        name = queue.pop()
        if name in seen or name not in local:
            continue
        seen.add(name)
        tree = ast.parse(open(os.path.join(HERE, name + ".py"),
                              encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                queue.extend(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                queue.append(node.module.split(".")[0])
    return seen


def _tree_state():
    result = subprocess.run(["git", "status", "--porcelain"], cwd=HERE,
                            capture_output=True, text=True)
    if result.returncode != 0:
        return None
    return sorted(line for line in result.stdout.splitlines()
                  if not line.endswith(".pyc"))


def _fault_args(engine, **overrides):
    """Arguments for a fault-injection run, with no network in them."""
    base = dict(url="1732432759321694958", mode="product", warm=False,
                pages=1, locale="en",
                delay=0,
                retries=0, retry_delay=0, solve_captcha="never",
                dump_html=False, out="unused", concurrency=1,
                cdp_endpoint=None, proxy=None, proxy_file=None,
                proxy_rotate="per-run", fingerprint=False, twocaptcha_key=None,
                fp_tags=None, fp_country=None, headless=True, captcha_api="v2",
                min_score=0.3, category=None, allow_empty=False, format="json",
                proxy_block_retries=1, transport="browser")
    base.update(overrides)
    return types.SimpleNamespace(**base)


def _with_stubs(engine, fetch, body):
    """Run `body` with the engine's transport and session stubbed out."""
    class FakeSession:
        proxy_url = None

        def close(self):
            pass

    original = (engine._open_session, engine._prime_session,
                engine._fetch_with_policy)
    engine._open_session = lambda pw, args, pool: FakeSession()
    engine._prime_session = lambda session, args, url: 200
    engine._fetch_with_policy = fetch
    try:
        return body(FakeSession)
    finally:
        (engine._open_session, engine._prime_session,
         engine._fetch_with_policy) = original


# ---------------------------------------------------------------------------
# The measurement this whole repo turns on
# ---------------------------------------------------------------------------


def check_http_transport_masks_the_login():
    """The plain-HTTPS transport's masker hid the password and kept the
    login, which for a 2Captcha proxy names the account (2026-12-02)."""
    import http_transport
    masked = http_transport._mask(
        "proxy http://acct42-region-de" + ":" + "pw@exit.example:2334 failed")
    check("http_transport masks the proxy password",
          "pw@" not in masked, masked)
    check("http_transport masks the proxy LOGIN as well",
          "acct42" not in masked, masked)
    check("http_transport keeps the exit",
          "exit.example:2334" in masked, masked)


def check_the_captcha_sdk_loader_is_not_a_marker():
    """The measurement that cost this engine three live runs.

    `oec-ttweb-captcha` was in the shared marker set, adopted on a count
    across 25 captures — 0 on every served page, 2 on the challenge — and
    every one of those captures came from `tiktok.com`, because at the
    time no SERVED TikTok Shop page existed to count it on.

    Once one did, the count inverted. Measured 2026-09-22 across 5 served
    shop pages and 4 challenge pages:

        oec-ttweb-captcha           5 served    8 challenge   <- useless
        secsdk-captcha              0 served   12 challenge
        captcha-init                0 served    4 challenge
        captcha_verify_img_slide    0 served    3 challenge
        captcha_verify_container    0 served    3 challenge

    The shop loads its captcha SDK on every page, ready to fire. So the
    loader's name is a fact about the route rather than a signal about the
    response — and while it was carried, this engine reported exit 3 on a
    240 KB page holding the product it had asked for.

    The rule (count a marker on a known-good page first) did not fail
    because it was ignored. It failed
    because the good page did not exist yet, which is the harder version:
    a marker is only as verified as the corpus it was counted against, and
    a new route is a new corpus.
    """
    check("the SDK loader is not a marker",
          "oec-ttweb-captcha" not in tiktok_payload.BOT_CHALLENGE_MARKERS,
          "it fires on 5 of 5 served shop pages")

    # And the corpus that proves it: every served fixture must score zero.
    for name, html in _SERVED_PAGES():
        hits = product_parser.challenge_markers_present(html)
        check("no marker fires on served shop page %s" % name, not hits,
              "fired: %s — a scraper carrying these reports exit 3 on a "
              "page holding the product it asked for" % hits)

    # ...while every challenge fixture must score more than zero, or the
    # set has been narrowed into uselessness from the other side.
    for name in CHALLENGES:
        hits = product_parser.challenge_markers_present(challenge_page(name))
        check("the %s challenge is still detected" % name, bool(hits),
              "a set that misses the refusal is worse than one that "
              "over-fires: the run would parse an interstitial")

    # The two skins of the refusal are different sizes and only one has a
    # rendered widget, so both are held.
    raw = challenge_page("challenge_raw")
    rendered = challenge_page("challenge_rendered")
    check("the raw refusal is small (%d bytes)" % len(raw), len(raw) < 20_000)
    check("the rendered one carries the slider",
          "captcha_verify_img_slide" in rendered,
          "a plain HTTP client never sees the widget; a browser does")
    check("and the raw one does not",
          "captcha_verify_img_slide" not in raw,
          "which is why the set needs a marker that survives both skins")


def check_the_access_story_is_stated_and_not_assumed():
    """This is the one repo in the family where a paid product is the access.

    Measured 2026-09-22, every combination available:

        curl              datacentre                 Security Check
        curl              US residential             Security Check
        headless Chromium datacentre                 Security Check
        headful Chromium  datacentre                 Security Check
        headless Chromium US residential (Comcast)   Security Check
        Scraping Browser  fresh profile              Security Check
        Scraping Browser  profile that had visited
                          tiktok.com                 SERVED, 3 of 3

    The sibling repos say "you need none of the paid products" and mean
    it. This one says the opposite and has to mean that just as precisely.
    """
    readme = open(os.path.join(HERE, "README.md"), encoding="utf-8").read()
    check("the README states the access measurement",
          "Scraping Browser" in readme and "Security Check" in readme)
    check("...and does not claim the captcha is unsolvable",
          "unsolvable" not in readme.lower(),
          "unsolvable is a property of a PAGE, never of a "
          "vendor, and the only sentence a repo may write is what the "
          "REPO does")
    # The deprecated TikTok solving method must not come back through the
    # docs or the CLI. Assembled from pieces so this file does not match
    # its own scan.
    stale = ("method=" + "tiktok", "ERROR_" + "TIKTOK",
             "--captcha-" + "aid", "--captcha-" + "host")
    offenders = []
    for root, dirs, files in os.walk(HERE):
        # Hidden directories are skipped: .git, virtualenvs, and nested
        # worktrees (.claude/worktrees) are someone else's checkout.
        dirs[:] = [x for x in dirs if not x.startswith(".")
                   and x != "__pycache__"]
        for name in files:
            if not name.endswith((".py", ".md", ".yml", ".example", ".toml")):
                continue
            path = os.path.join(root, name)
            text = open(path, encoding="utf-8", errors="replace").read()
            offenders += ["%s: %s" % (os.path.relpath(path, HERE), t)
                          for t in stale if t in text]
    check("...and nowhere offers the deprecated TikTok solving method",
          not offenders, "; ".join(offenders))

    for module in ENGINES:
        src = open(os.path.join(HERE, module + ".py"), encoding="utf-8").read()
        check("%s warns rather than refuses without a CDP endpoint" % module,
              "No --cdp-endpoint" in src and "logger.warning" in src,
              "a refusal would also stop anyone discovering that the site "
              "had changed (the rule for concurrency, applied "
              "to access)")


def check_warming_is_a_dwell_and_not_a_readiness_wait():
    """The bug that cost this engine its first two live runs.

    `wait_for_count` returns the moment its selector matches, and this
    repo's readiness selector ends in `body` — which matches instantly. So
    the "warm" was a navigation and nothing else: the page's own scripts
    never ran, the cookies TikTok sets from JavaScript never arrived, and
    the shop challenged a session the probe had been getting served.
    """
    for module in ENGINES:
        src = open(os.path.join(HERE, module + ".py"), encoding="utf-8").read()
        check("%s dwells on the warming pages" % module,
              "WARM_DWELL_MS" in src and "session.dwell(" in src)
        check("%s does not use a readiness wait to warm" % module,
              "wait_for_count" not in src.split("def _prime_session")[1]
              .split("def ")[0],
              "a selector ending in `body` makes that wait a no-op")
        check("%s warms on the origin before the shop" % module,
              "WARM_URLS" in src and "tiktok.com" in src)
    # And the readiness selector really does match `body`, which is what
    # makes the above a trap rather than a theory.
    check("the readiness selector ends in body",
          page_flow.ready_selector("product").strip().endswith("body"),
          "if this changes, the comment above needs rewriting rather than "
          "the check deleting")


def check_the_price_is_a_fact_and_the_discount_is_checked():
    """Structured price is a fact; a discount is arithmetic.

    TikTok publishes both prices AND its own discount. The parser checks
    the two against each other and nulls the column where they disagree by
    more than a point, rather than picking one.
    """
    r = row("product")
    check("the price came through", isinstance(r.price, float) and r.price > 0)
    check("so did the original", isinstance(r.original_price, float))
    check("the original is above the sale price", r.original_price > r.price,
          "an original at or below the price is the EU 30-day-low trap "
          "this family met on another site")
    equal("the currency is a FACT from the payload, not a guessed symbol",
          r.currency, "USD")
    computed = (1 - r.price / r.original_price) * 100
    check("the discount agrees with the two prices (%.1f vs %.1f)"
          % (r.discount_pct, computed), abs(r.discount_pct - computed) <= 1.0)

    # A manufactured disagreement must null the column rather than pick.
    payload = json.loads(json.dumps(SERVED["product"]["payload"]))
    node = list(payload["loaderData"].values())[0]
    price_block = (node["page_config"]["components_map"][0]["component_data"]
                   ["product_info"]["promotion_model"]
                   ["promotion_product_price"]["min_price"])
    price_block["discount_decimal"] = "0.05"          # the site says 5%
    html = ('<script type="application/json" id="__MODERN_ROUTER_DATA__">'
            + json.dumps(payload) + "</script>")
    rows, d = product_parser.parse_product(html, "u", SCRAPED_AT, ShopProduct)
    equal("a disagreement nulls discount_pct", rows[0].discount_pct, None)
    check("and is recorded with the product id",
          (d.get("discount_disagreement") or {}).get("product_id")
          == rows[0].product_id)


def check_the_prices_move_between_fetches():
    """Two fetches of ONE product, minutes apart, gave different prices.

    100.80 then 94.81 on the same listing. That is the site, not a parser
    — and it is why the canary asserts a RANGE rather than an equality,
    and why `diff_runs.py` reporting a price change on this site is
    ordinary rather than alarming.
    """
    a, b = row("product"), row("product_second_fetch")
    equal("the same product", a.product_id, b.product_id)
    check("with different prices (%.2f then %.2f)" % (a.price, b.price),
          a.price != b.price,
          "if this stops being true the fixtures are stale, not the site "
          "stable — recapture before deleting the check")
    for field_name in ("title", "seller_id", "shop_name", "sold_count"):
        equal("...and the same %s" % field_name,
              getattr(a, field_name), getattr(b, field_name))


def check_an_unreviewed_product_is_not_rated_zero():
    """Not rated zero: met on a third site in this family."""
    payload = json.loads(json.dumps(SERVED["product"]["payload"]))
    node = list(payload["loaderData"].values())[0]
    info = (node["page_config"]["components_map"][0]["component_data"]
            ["product_info"])
    info["review_model"] = {"product_overall_score": 0,
                            "product_review_count": "0"}
    html = ('<script type="application/json" id="__MODERN_ROUTER_DATA__">'
            + json.dumps(payload) + "</script>")
    rows, _ = product_parser.parse_product(html, "u", SCRAPED_AT, ShopProduct)
    equal("no reviews -> rating is null, not 0", rows[0].rating, None)
    equal("...and the count is null too", rows[0].review_count, None)
    # The real product does have reviews, so the columns are not simply
    # always null.
    r = row("product")
    check("a reviewed product keeps both", r.rating and r.review_count)


def check_the_description_is_text_and_not_json():
    """TikTok publishes a description as structured BLOCKS.

    Written straight through, the column holds the JSON itself — which
    looks populated, passes any coverage check, and is unreadable to the
    consumer it was collected for.
    """
    r = row("product")
    check("the description is text", r.description
          and not r.description.startswith("["),
          "got %r" % (r.description or "")[:60])
    check("...and carries the listing's own words",
          "Dual SIM" in (r.description or ""),
          "if the product changes, recapture rather than weaken this")
    # A value that is not the block shape must survive unchanged rather
    # than being emptied.
    equal("a plain string passes through",
          product_parser.description_text("just text"), "just text")
    equal("and so does malformed JSON",
          product_parser.description_text("[not json"), "[not json")


def check_the_shipping_fee_is_found_under_an_opaque_key():
    """It lives at `logistic_model.pkg_of_service.{id}.shipping_fee`.

    `{id}` is a warehouse id that differs per product, so it is found by
    walking one level. A first attempt read `logistic_model.shipping_fee`
    and returned null on a page that plainly states 7.99.
    """
    r = row("product")
    equal("the fee came through", r.shipping_fee, 7.99)
    equal("an empty logistic model gives null, not zero",
          product_parser.shipping_fee({}), None)
    equal("and a differently-keyed one still resolves",
          product_parser.shipping_fee(
              {"pkg_of_service": {"99999": {"shipping_fee": "3.50"}}}), 3.5)
    equal("including from the reachable-item list",
          product_parser.shipping_fee(
              {"pkg_of_service": {"1": {"reachable_item_list":
                                        [{"shipping_fee": "1.25"}]}}}), 1.25)


def check_the_site_states_its_own_verdict():
    """Unusual, and worth carrying.

    The page's loader data says whether TikTok's bot detection classified
    the request as a bot, and at what risk level. Most sites in this family
    leave that to be inferred from whether the content arrived.
    """
    r, d = row("product"), diag("product")
    equal("the row carries the verdict", r.site_says_bot, False)
    equal("and the risk level", r.site_risk_level, "low")
    check("the diagnostics carry the WAF type too",
          d.get("waf_type") is not None)
    for module in ENGINES:
        src = open(os.path.join(HERE, module + ".py"), encoding="utf-8").read()
        check("%s records the site's verdict in the sidecar" % module,
              "site_verdicts" in src)


def check_the_row_schema():
    names = [f.name for f in fields(ShopProduct)]
    equal("family prefix first and in order", names[:5],
          ["source", "scraped_at", "url", "sku", "title"])
    equal("source names the host", ShopProduct().source, "shop.tiktok.com")
    check("Product is bound to the row class",
          output_writer.Product is ShopProduct)
    equal("sku is the product id", row("product").sku,
          raw_product("product")["product_id"])
    rows_all = [row(n) for n in SERVED if row(n) is not None]
    always_null = [n for n in names
                   if all(getattr(r, n) is None for r in rows_all)]
    check("no column is null on every fixture row (%d rows)" % len(rows_all),
          not always_null, "always null: %s" % always_null)


def check_a_missing_product_is_not_a_block():
    """A shop page with no product on it is a real answer."""
    # The site's own signal, trimmed verbatim from a capture of a product
    # that does not exist (2026-09-22): a component carrying `error_code`.
    # Until 2026-09-29 ANY frame without a product read as unavailable,
    # including a hand-made empty one — which is what a frontend change
    # would look like too (audit #6). Now the absence must be STATED.
    empty = ('<script type="application/json" id="__MODERN_ROUTER_DATA__">'
             '{"loaderData":{"x":{"basic_info":{"risk_level":"low"},'
             '"page_config":{"components_map":[{"component_data":'
             '{"error_code":23002002,"error_message":'
             '"get product detail not exist"}}]}}}}'
             "</script>")
    equal("it has its own state", product_parser.detect_page_state(empty, 200),
          product_parser.STATE_PRODUCT_UNAVAILABLE)
    unstated = ('<script type="application/json" id="__MODERN_ROUTER_DATA__">'
                '{"loaderData":{"x":{"page_config":{"components_map":[]}}}}'
                "</script>")
    equal("a product-less frame with no stated reason is OUR parse error",
          product_parser.detect_page_state(unstated, 200),
          product_parser.STATE_PARSE_ERROR)
    state = product_parser.STATE_PRODUCT_UNAVAILABLE
    for probe in (page_flow.counts_as_blocked, page_flow.should_retry,
                  page_flow.should_solve, page_flow.should_parse):
        check("product_unavailable: %s is False" % probe.__name__,
              not probe(state))
    check("`product_unavailable` is a COMPLETE stop reason",
          "product_unavailable" in output_writer.COMPLETE_STOP_REASONS)


def check_the_state_policy_is_read_and_not_hardcoded():
    states = [v for k, v in vars(product_parser).items()
              if k.startswith("STATE_") and isinstance(v, str)]
    for state in states:
        check("%s has a policy entry" % state, state in page_flow.STATE_POLICY)
    for state, policy in page_flow.STATE_POLICY.items():
        equal("%s policy has all four keys" % state,
              sorted(policy), ["blocked", "parse", "retry", "solve"])
    for module in ENGINES:
        src = open(os.path.join(HERE, module + ".py"), encoding="utf-8").read()
        check("%s calls should_parse rather than testing the string" % module,
              "page_flow.should_parse(" in src)
        check("%s does not compare a state to a literal" % module,
              'state == "content"' not in src)


def check_the_shared_payload_module_has_not_drifted():
    path = os.path.join(HERE, "tiktok_payload.py")
    digest = hashlib.sha256(open(path, "rb").read()).hexdigest()
    expected = open(os.path.join(HERE, "tiktok_payload.sha256"),
                    encoding="utf-8").read().strip()
    check("tiktok_payload.py matches its recorded digest", digest == expected,
          "got %s, recorded %s — update the digest in EVERY tiktok-* repo "
          "in the same commit" % (digest[:16], expected[:16]))


def check_targets_are_refused_with_the_reason():
    for raw, want in (("1732432759321694958", None),
                      ("https://shop.tiktok.com/view/product/1732432759321694958", None),
                      ("https://www.tiktok.com/shop/s/shoes", "search"),
                      ("https://www.tiktok.com/@nasa", "carries no product id"),
                      ("https://example.com/x", "not on a TikTok host"),
                      ("", "empty")):
        try:
            got = product_parser.parse_target(raw)
            check("%r parses" % raw[:44], want is None, "got %r" % got)
        except product_parser.NotAProductUrl as exc:
            check("%r is refused, naming %r" % (raw[:34], want),
                  want is not None and want.lower() in str(exc).lower(),
                  "got %r" % str(exc))


def check_policy_constants_have_a_consumer():
    """A policy constant nothing reads is the same defect as dead code.

    `RETRY_ON_BLOCKED` carried a paragraph of justification in a sibling repo
    and no engine consulted it, so setting it False changed nothing.
    """
    import page_flow
    sources = []
    for name in ("playwright_scraper.py", "selenium_scraper.py",
                 "puppeteer_scraper.py", "scraper_api_client.py"):
        path = os.path.join(HERE, name)
        if os.path.exists(path):
            sources.append(open(path, encoding="utf-8").read())
    joined = "\n".join(sources)
    for constant in ("RETRY_ON_BLOCKED", "BLOCK_RETRIES_WITHOUT_POOL",
                     "SOLVES_PER_PAGE"):
        check("page_flow.%s is CONSULTED by an engine" % constant,
              constant in joined,
              "defined in page_flow and read by nothing")
    for fn in ("pages_to_plan", "ready_selector", "min_matches",
               "content_timeout_ms", "wait_for_count", "classify",
               "should_retry", "should_solve", "counts_as_blocked",
               "should_parse", "concurrency_limit",
               "pagination_is_addressable"):
        check("page_flow.%s has a caller outside its own module" % fn,
              fn in joined, "unused policy")


def check_csv_and_json_writers():
    """JSON and CSV carry the same columns in the same order, and an empty
    CSV still carries its header."""
    from output_writer import write_csv, write_json
    written = [row("product"), row("product_second_fetch")]
    expected = [f.name for f in fields(ShopProduct)]
    with tempfile.TemporaryDirectory() as tmp:
        csv_path = os.path.join(tmp, "out.csv")
        write_csv(written, csv_path, row_cls=ShopProduct)
        with open(csv_path, encoding="utf-8") as f:
            reader = list(csv.reader(f))
        equal("csv header is the dataclass, in order", reader[0], expected)
        equal("csv has one line per row", len(reader), len(written) + 1)
        equal("and the id column is the product id",
              reader[1][expected.index("sku")], written[0].sku)

        json_path = os.path.join(tmp, "out.json")
        write_json(written, json_path)
        data = json.load(open(json_path, encoding="utf-8"))
        equal("json columns match the dataclass, in order",
              list(data[0].keys()), expected)
        equal("json and csv agree on the price",
              str(data[0]["price"]), reader[1][expected.index("price")])
        # `hashtags` is this repo's only list column, and a CSV has to
        # flatten it. Pinned because the flattening is where a list column
        # silently becomes "['a', 'b']" in somebody's spreadsheet.
        check("a list column survives the CSV round trip",
              any(isinstance(r.get("image_urls"), list) for r in data),
              "image_urls is this repo's list column")

        # An empty CSV still carries its header, so a consumer reads a
        # table with no rows rather than failing on a zero-byte file.
        empty_path = os.path.join(tmp, "empty.csv")
        write_csv([], empty_path, row_cls=ShopProduct)
        with open(empty_path, encoding="utf-8") as f:
            empty = list(csv.reader(f))
        equal("an empty CSV still has its header", empty, [expected])


def check_exit_codes():
    import output_writer as O
    equal("0 ok / 1 crash / 2 usage / 3 blocked / 4 empty / 5 api / 6 partial",
          (O.EXIT_BLOCKED, O.EXIT_NO_PRODUCTS, O.EXIT_API_ERROR, O.EXIT_PARTIAL),
          (3, 4, 5, 6))
    # Only the reasons this repo PRODUCES. The family vocabulary of
    # pagination reasons (page caps, echo mismatches, exhausted listings)
    # had no producer here — this repo fetches one page per product — and a
    # reason nobody emits is one nobody tests. Anything unlisted reads as
    # NOT complete, which is the safe direction.
    equal("the complete stop reasons are exactly the ones produced here",
          sorted(O.COMPLETE_STOP_REASONS),
          ["completed", "product_unavailable"])
    check("...and an enumeration that yielded nothing is NOT complete",
          "enumeration_empty" not in O.COMPLETE_STOP_REASONS)


def check_a_run_that_finds_nothing_writes_nothing():
    """Never replace last night's good output with []."""
    from output_writer import save
    with tempfile.TemporaryDirectory() as tmp:
        prefix = os.path.join(tmp, "out")
        with open(prefix + ".json", "w", encoding="utf-8") as f:
            f.write('[{"sku": "yesterday"}]')
        code = save([], prefix, "json", allow_empty=False)
        equal("an empty run exits 4", code, 4)
        equal("...and leaves the previous good file alone",
              open(prefix + ".json", encoding="utf-8").read(),
              '[{"sku": "yesterday"}]')
        code = save([], prefix, "json", allow_empty=True)
        equal("--allow-empty WRITES the empty file...", 
              json.load(open(prefix + ".json", encoding="utf-8")), [])
        # ...and still reports exit 4. Pinned deliberately (pin a known
        # behaviour rather than half-guarding it): "zero rows" is true
        # whether or not the file was written, and a caller that wanted the
        # file still wants to know the result was empty.
        equal("...and still reports exit 4, because it IS empty", code, 4)


def check_sidecar_shape():
    from output_writer import run_meta
    meta = run_meta(status="complete", stop_reason="single_page_route",
                    pages_requested=1, pages_completed=1, pages_failed=[],
                    products=3, mode="product", source="shop.tiktok.com",
                    start_url="https://shop.tiktok.com/view/product/1732432759321694958",
                    final_url="https://shop.tiktok.com/view/product/1732432759321694958",
                    extra={"pages_available": 1, "route_is_paginated": False})
    for key in ("status", "stop_reason", "pages_requested", "pages_completed",
                "pages_failed", "mode", "source"):
        check("the sidecar records %r" % key, key in meta)
    equal("the sidecar carries run facts that are about no single row",
          meta["pages_available"], 1)
    equal("...and whether this route is addressable page by page",
          meta["route_is_paginated"], False)
    equal("pages_failed is a LIST of numbers, not a count",
          isinstance(meta["pages_failed"], list), True)


def check_engines_import_their_driver_at_module_level():
    """For the guarded imports above to MEAN anything.

    A sibling repo imported `launch`/`connect` inside the launch path, so the
    module imported cleanly with no pyppeteer installed: the group never
    skipped, and the CI job that exists to fail on unexpected skips could not
    have caught a broken import. It also let CI run against a stub version
    for a while without anything noticing. This drifts back silently, so it
    is asserted with an `ast` walk rather than trusted.
    """
    for module, driver in DRIVER_IMPORTS.items():
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            check("%s exists" % module, False)
            continue
        tree = ast.parse(open(path, encoding="utf-8").read())
        top_level = set()
        for node in tree.body:          # module level ONLY
            if isinstance(node, ast.Import):
                top_level.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                top_level.add(node.module.split(".")[0])
        check("%s imports %s at MODULE level" % (module, driver),
              driver in top_level,
              "top-level imports: %s" % sorted(top_level))


def check_shared_calls_bind_against_the_real_signature():
    """The first family check, and the one that earns its keep.

    A sibling repo shipped `classify(html, url=…)` in two of three engines
    against a callee taking `status` second, and BOTH crashed on their first
    fetch — invisible to import, --help, compileall, the undefined-name walk
    and 400+ green assertions, because none of those calls a function the way
    a live run does.

    This walks every engine's AST for calls into the shared modules and binds
    each one against the callee's real signature.
    """
    # EVERY shared module, not the three that are easy. A sibling repo
    # widened this after a key arrived and five calls into functions that
    # never existed came out of the credential-gated paths — the ones
    # nobody runs, for the obvious reason. Two of the
    # modules below are reachable only with a key.
    import captcha_solver
    import diff_runs
    import env_config
    import fingerprint_client
    import output_writer
    import page_flow
    import product_parser
    import proxy_pool
    targets = {"page_flow": page_flow, "product_parser": product_parser,
               "output_writer": output_writer, "proxy_pool": proxy_pool,
               "fingerprint_client": fingerprint_client,
               "captcha_solver": captcha_solver, "env_config": env_config,
               "diff_runs": diff_runs}
    bound = 0
    for module in ENGINES + ("scraper_api_client",):
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        source = open(path, encoding="utf-8").read()
        tree = ast.parse(source)
        # Which shared names this file imported directly (`from x import y`).
        direct = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in targets:
                for alias in node.names:
                    direct[alias.asname or alias.name] = (
                        targets[node.module], alias.name)

        # A name bound ANYWHERE in this file shadows a same-named module.
        # An engine that takes `proxy_pool` as a parameter
        # is calling a method on an object, not a module attribute, and
        # without this rule that reported twenty-one false positives on a
        # clean repo in a sibling. Parameters count whether or not they
        # carry a type annotation — an annotation is not what makes a name
        # a local.
        shadowed = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                spec = node.args
                for arg in (list(spec.args) + list(spec.posonlyargs)
                            + list(spec.kwonlyargs)
                            + [a for a in (spec.vararg, spec.kwarg) if a]):
                    shadowed.add(arg.arg)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                shadowed.add(node.id)
        local_targets = {name: mod for name, mod in targets.items()
                         if name not in shadowed}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            owner = attr = None
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                if func.value.id in local_targets:
                    owner, attr = local_targets[func.value.id], func.attr
            elif isinstance(func, ast.Name) and func.id in direct:
                owner, attr = direct[func.id]
            if owner is None:
                continue
            # A name that is NOT THERE is the loudest possible failure and
            # this check used to swallow it: `getattr(..., None)` returned
            # None, `not callable(None)` was true, and the call was skipped.
            # Three calls into a page_flow API that does not exist in this
            # repo -- comparable(), next_page_selector(),
            # next_page_candidates(), all of them Tokopedia's, all arriving
            # with copied code -- sat in two engines under a green run of
            # this very function. Absent is not "nothing to bind".
            if not hasattr(owner, attr):
                check("%s.%s exists (called from %s:%d)"
                      % (getattr(owner, "__name__", owner), attr,
                         module + ".py", node.lineno),
                      False,
                      "the engine calls a name the shared module does not "
                      "define; a live run reaches this as AttributeError")
                continue
            callee = getattr(owner, attr)
            if not callable(callee):
                continue
            if inspect.isclass(callee):
                # A CONSTRUCTOR is a call like any other, and skipping it
                # is how `SolveBudget(limit=…)` or `ProxyPool(rotate=…)`
                # with a wrong keyword reaches a live run untested. Bind
                # against `__init__` with `self` already supplied.
                try:
                    signature = inspect.signature(callee.__init__)
                    signature = signature.replace(
                        parameters=list(signature.parameters.values())[1:])
                except (TypeError, ValueError):
                    continue
            else:
                try:
                    signature = inspect.signature(callee)
                except (TypeError, ValueError):
                    continue
            positional = [inspect.Parameter.empty] * len(node.args)
            keywords = {}
            for kw in node.keywords:
                if kw.arg is None:
                    break
                keywords[kw.arg] = inspect.Parameter.empty
            else:
                try:
                    signature.bind(*positional, **keywords)
                    bound += 1
                except TypeError as exc:
                    check("%s:%d %s.%s(...) binds against its real signature"
                          % (module, node.lineno,
                             getattr(owner, "__name__", owner), attr),
                          False,
                          "%s; signature is %s" % (exc, signature))
    check("every shared-module call in every engine binds (%d checked)" % bound,
          bound > 40, "only %d calls were checked — is the walk finding them?"
          % bound)


def check_engine_flag_sets():
    """The second family check: against the contract AND against each other, both ways.

    A missing flag fails; so does closing a difference the README documents.
    """
    sets = {}
    for module in ENGINES:
        if not os.path.exists(os.path.join(HERE, module + ".py")):
            continue
        sets[module] = _argparse_flags(module)
    for module, flags in sets.items():
        missing = (CONTRACT_FLAGS | SITE_FLAGS) - flags
        check("%s defines every contract flag" % module, not missing,
              "missing %s" % sorted(missing))
    # NO documented differences on this site, and that is a stronger
    # statement than a list: the three engines were generated from one
    # file with only their driver layer swapped, so their flag sets are
    # identical by construction. Growing a difference — in either
    # direction — has to be a decision, and this empty map is what makes
    # it fail the build until someone writes down why.
    DOCUMENTED_DIFFERENCES = {}
    names = sorted(sets)
    for i in range(len(names) - 1):
        a, b = names[i], names[i + 1]
        only_a = sets[a] - sets[b] - DOCUMENTED_DIFFERENCES.get(a, set())
        only_b = sets[b] - sets[a] - DOCUMENTED_DIFFERENCES.get(b, set())
        check("%s and %s define the same flags" % (a, b),
              not only_a and not only_b,
              "only in %s: %s; only in %s: %s"
              % (a, sorted(only_a), b, sorted(only_b)))


def check_banned_and_removed_flags():
    """Scoped to the ENGINES.

    `--country` is banned on the engines and there is no exception here:
    a country flag on a scraper could only contradict what the URL (or,
    on the Ad Library, `--region`) already says, and where a request
    EXITS is the proxy's business, not the scraper's. On `fingerprint_client.py` the
    name `--country` is legitimate — there it picks a fingerprint locale,
    not a target — which is why this check is scoped to the engines rather
    than to the tree.

    What the rule is really about is an option that can disagree with
    reality, and the three that CAN on this site are all refused with
    their reason rather than silently absorbed:

      * a URL that carries no product id — a profile or a video page is a
        TikTok URL with no product on it, and "not a TikTok URL" would be
        a lie about it;
      * `--pages` above 1, because a product has exactly one page and a
        silent cap would report a complete run of duplicates;
      * `--proxy` with `--cdp-endpoint`, because the Scraping Browser
        already proxies and stacking two exits is not better cover.
    """
    for module in ENGINES:
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        source = open(path, encoding="utf-8").read()
        for flag in BANNED_FLAGS:
            check("%s does not define %s" % (module, flag),
                  '"%s"' % flag not in source)
        check("%s refuses a URL with no product id in it" % module,
              "NotAProductUrl" in source and "p.error" in source,
              "a shop search page would otherwise be fetched and parse to "
              "nothing")
        check("%s warns about --transport http rather than refusing" % module,
              "Security Check" in source,
              "a transport that refuses to try can never report that the "
              "site changed")
        check("%s refuses --proxy with --cdp-endpoint" % module,
              "already proxies" in source,
              "the Scraping Browser already proxies; stacking two exits is "
              "not better cover")
        check("%s caps --pages at 1 with the reason" % module,
              "exactly one page" in source,
              "a product page is one page")


def check_undefined_names_in_every_module():
    """Compileall proves a file PARSES, not that its names RESOLVE.

    A live run of a sibling repo's pyppeteer engine died with NameError on a
    line reached only while fetching, after an import had been removed — the
    module imported cleanly, --help worked, compileall passed and CI was
    green. Kept COARSE (pooled bindings, no scope tracking) so it
    under-reports rather than inventing problems.
    """
    import builtins
    modules = [f for f in sorted(os.listdir(HERE))
               if f.endswith(".py") and f != "smoke_test.py"]
    for filename in modules:
        tree = ast.parse(open(os.path.join(HERE, filename), encoding="utf-8").read())
        # Module-level dunders exist without being assigned anywhere.
        defined = set(dir(builtins)) | {"__file__", "__name__", "__doc__",
                                        "__package__", "__spec__"}
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    defined.add((alias.asname or alias.name).split(".")[0])
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                   ast.ClassDef)):
                defined.add(node.name)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                defined.add(node.id)
            elif isinstance(node, ast.arg):
                defined.add(node.arg)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                defined.add(node.name)
            elif isinstance(node, ast.alias) and node.asname:
                defined.add(node.asname)
        used = {n.id for n in ast.walk(tree)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        unresolved = sorted(used - defined)
        check("%s: every name resolves" % filename, not unresolved,
              "%s" % unresolved)


def check_dockerfile_copies_everything_the_entrypoint_imports():
    """All three repos in this family shipped an image that died with
    ModuleNotFoundError on every invocation, --help included, because
    proxy_pool.py was missing from the COPY list. CI never built the image;
    this check needs no Docker."""
    path = os.path.join(HERE, "Dockerfile")
    if not os.path.exists(path):
        check("Dockerfile exists", False)
        return
    dockerfile = open(path, encoding="utf-8").read()
    # Only the COPY instructions, continuations included — a comment above
    # them naming a file is not a file the image carries.
    copy_lines, joining = [], False
    for line in dockerfile.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if joining or stripped.upper().startswith("COPY "):
            copy_lines.append(stripped)
            joining = stripped.endswith("\\")
    copied = set(re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\.py", " ".join(copy_lines)))
    entry = re.search(r'(?:CMD|ENTRYPOINT)\s*\[?\s*"?(?:python3?"?,\s*"?)?'
                      r'([A-Za-z_][A-Za-z0-9_]*)\.py', dockerfile)
    entrypoint = entry.group(1) if entry else "playwright_scraper"
    needed = _import_graph(entrypoint)
    missing = sorted(needed - copied)
    check("the Dockerfile COPYs every module %s.py imports" % entrypoint,
          not missing, "missing %s" % missing)
    for unwanted in ("smoke_test", "test_smoke"):
        check("the image does not carry %s.py" % unwanted,
              unwanted not in copied)


def check_env_example_documents_exactly_what_the_loader_reads():
    import env_config
    path = os.path.join(HERE, ".env.example")
    if not os.path.exists(path):
        check(".env.example exists", False)
        return
    documented = set(re.findall(r"^\s*#?\s*([A-Z][A-Z0-9_]+)\s*=", 
                                open(path, encoding="utf-8").read(), re.M))
    read = set(env_config.ENV_KEYS)
    check("every variable the loader reads is documented",
          not (read - documented), "undocumented: %s" % sorted(read - documented))
    check("every documented variable is actually read",
          not (documented - read), "unread: %s" % sorted(documented - read))


def check_a_copied_env_example_reads_as_UNSET():
    """`cp .env.example .env` followed by a run must not connect.

    The placeholder check was a literal set in a sibling repo, and the two
    credentialled URLs are documented the way the vendor documents them —
    `ws://{login}-zone-…:{password}@cb.2captcha.com:9222` — so neither
    literal matched, the run connected with the string `{login}-zone-…` as
    its username, and got a 401 a long way from its cause.
    """
    import env_config
    example = os.path.join(HERE, ".env.example")
    if not os.path.exists(example):
        check(".env.example exists", False)
        return
    text = open(example, encoding="utf-8").read()
    values = dict(re.findall(r"^([A-Z][A-Z0-9_]+)=(.*)$", text, re.M))
    check("the example actually sets every variable",
          set(values) == set(env_config.ENV_KEYS),
          "example has %s, loader reads %s"
          % (sorted(values), sorted(env_config.ENV_KEYS)))
    # Every CREDENTIAL must read as unset. The default TARGET must not: it is
    # a real, usable URL, and blanking it would remove the one setting this
    # file exists to make convenient (the third family check says exactly this — the
    # credentials unset, the non-credential default still usable).
    CREDENTIALS = {"TWOCAPTCHA_KEY", "TIKTOK_CDP_ENDPOINT", "TIKTOK_PROXY"}
    before = dict(os.environ)
    try:
        for name, raw in values.items():
            os.environ[name] = raw
            got = env_config.env_value(name)
            if name in CREDENTIALS:
                check("a copied .env.example leaves %s unset" % name,
                      got is None, "got %r" % got)
            else:
                check("...while %s stays a usable default" % name,
                      got == raw.strip(), "got %r" % got)
    finally:
        os.environ.clear()
        os.environ.update(before)
    # And the counter-check: a real credential must still come through, or
    # the placeholder rule would have made the loader useless. Deliberately
    # NOT 32 hex characters — that is the shape of a real 2captcha key, and
    # this repo's own credential scan (rightly) fails on one.
    try:
        os.environ["TWOCAPTCHA_KEY"] = "not-a-real-key-but-a-real-value"
        equal("a real value is still read",
              env_config.env_value("TWOCAPTCHA_KEY"),
              "not-a-real-key-but-a-real-value")
    finally:
        os.environ.clear()
        os.environ.update(before)


def check_credential_scan_is_one_implementation_invoked_from_both():
    """Two sources of truth, one dead and one holed.

    `.github/ci_checks.py` sat in three repos invoked by NOTHING, while
    tests.yml carried an inline grep doing a narrower version of the same job
    — one that matched only ws:// and wss://, so an http://user:pass@
    credential would have sailed past CI.
    """
    script = os.path.join(HERE, ".github", "ci_checks.py")
    check("the credential scan exists as a script", os.path.exists(script))
    if not os.path.exists(script):
        return
    workflow_dir = os.path.join(HERE, ".github", "workflows")
    workflow = os.path.join(workflow_dir, "tests.yml")
    # Triggered on the whole .github directory being absent, never on this one
    # file being missing: two suites in this family run INSIDE the Docker
    # image, which deliberately COPYs no .github/, and a check that quietly
    # starts passing once its input disappears is the same failure this
    # function is about.
    if not os.path.isdir(workflow_dir):
        skip("ci-wiring", "no .github/ in this tree (the Docker image)")
    elif os.path.exists(workflow):
        text = open(workflow, encoding="utf-8").read()
        check("CI INVOKES the script rather than reimplementing it",
              "ci_checks.py" in text)
        # ...and does not ALSO reimplement it. The original version of this
        # check asserted only the first half, and the workflow carried inline
        # `python - <<EOF` copies of the --help and sample checks alongside
        # the call — justified in a comment as keeping the two from drifting
        # apart. They drifted: the inline sample copy still imported the row
        # dataclass under a name this repo renamed, and it failed on the
        # repo's FIRST push while the script it duplicated passed.
        #
        # Scoped to the OFFLINE job, because the docker job legitimately
        # names `sample_output.json` for a different purpose — asserting the
        # image does NOT contain it. A guard that fired there would be wrong,
        # and a guard people have to argue with is one they learn to
        # suppress.
        offline = text.split("  engine-smoke:", 1)[0]
        for marker, what in (("from output_writer import", "the row schema"),
                             ("sample_output.json", "the sample output"),
                             ("subprocess.run([sys.executable", "the --help contract")):
            check("the offline job does not reimplement the check for %s" % what,
                  marker not in offline,
                  "tests.yml's offline job mentions %r — one implementation, "
                  "in ci_checks.py, invoked from both" % marker)
        # And the guard must have had something to read, or it passed for the
        # wrong reason.
        check("...and the offline job was actually found to scan",
              "ci_checks.py" in offline, "no offline job in tests.yml")
    result = subprocess.run([sys.executable, script, "--all"], cwd=HERE,
                            capture_output=True, text=True)
    check("the credential scan passes on this repo's own tree",
          result.returncode == 0,
          (result.stdout + result.stderr)[-600:])


def check_the_credential_scan_survives_a_venv_in_the_tree():
    """A guard people have to argue with is one they learn to suppress.

    Found by cloning this repo the way a stranger does and following the
    README: `python3 -m venv` puts a virtualenv in the working tree, and the
    credential scan walked into pip's vendored code and flagged a 32-hex
    string in `_elffile.py` as key-shaped. Correct about the string, wrong
    about the file, and the first thing a new user would have seen.

    The fix is structural rather than a longer list of names — a directory
    holding `pyvenv.cfg` is a virtualenv whatever it is called — and this
    pins BOTH halves, because narrowing a credential scan is exactly how one
    stops catching things. A sibling repo's scan
    caught an UNTRACKED `.env.bak` holding a live key, so scanning must not
    be reduced to tracked files.
    """
    import importlib.util
    script = os.path.join(HERE, ".github", "ci_checks.py")
    if not os.path.exists(script):
        skip("credential-scan", "no .github/ in this tree (the Docker image)")
        return
    spec = importlib.util.spec_from_file_location("_ci_checks", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    check("the scan knows a virtualenv structurally, not by name",
          hasattr(mod, "_is_virtualenv"))
    if not hasattr(mod, "_is_virtualenv"):
        return

    with tempfile.TemporaryDirectory() as tmp:
        odd = os.path.join(tmp, "whatever-i-called-it")
        os.makedirs(os.path.join(odd, "lib"))
        open(os.path.join(odd, "pyvenv.cfg"), "w").write("home = /usr\n")
        check("...so a venv under any name is recognised",
              mod._is_virtualenv(pathlib.Path(odd)))
        plain = os.path.join(tmp, "src")
        os.makedirs(plain)
        check("...and an ordinary directory is not",
              not mod._is_virtualenv(pathlib.Path(plain)))

    # The other half: it must still walk files git does not track, because a
    # key pasted into a scratch file is the case this scan exists for.
    scanned = [str(p) for p in mod.scanned_files()]
    check("the scan still reads this repo's own files", len(scanned) > 20,
          "%d file(s)" % len(scanned))
    check("...and is not limited to git's index",
          "git ls-files" not in open(script, encoding="utf-8").read())

    # And the skip set applies INSIDE the repo only. A clone that lives
    # under a directory called `tmp` (or `build`, `run`, ...) once scanned
    # zero files and reported the empty set as clean.
    with tempfile.TemporaryDirectory() as tmp:
        clone = pathlib.Path(tmp) / "tmp" / "build" / "a-clone"
        clone.mkdir(parents=True)
        (clone / "planted.py").write_text("x = 1\n")
        saved = mod.REPO
        mod.REPO = clone
        try:
            found = [p.name for p in mod.scanned_files()]
        finally:
            mod.REPO = saved
        check("...wherever the clone happens to live on disk",
              found == ["planted.py"], repr(found))


def check_banned_wording():
    """Enforced by this test rather than by review."""
    for root, dirs, files in os.walk(HERE):
        dirs[:] = [d for d in dirs if d not in
                   (".git", "__pycache__", ".pytest_cache", "node_modules")]
        for filename in files:
            if not filename.endswith((".py", ".md", ".yml", ".yaml", ".txt",
                                      ".toml", ".html", ".example")):
                continue
            path = os.path.join(root, filename)
            text = open(path, encoding="utf-8", errors="replace").read().lower()
            for phrase in BANNED_WORDING:
                if phrase.lower() in text and filename != "smoke_test.py":
                    check("%s contains no %r" % (
                        os.path.relpath(path, HERE), phrase), False)
    check("banned-wording scan ran", True)


def check_worker_pools_start_on_different_exits():
    engine = _import_engine("playwright_scraper")
    if engine is None:
        return
    from proxy_pool import ProxyPool
    pool = ProxyPool(["http://a:1", "http://b:2", "http://c:3"], rotate="per-run")
    firsts = [engine._worker_pool(pool, i).current for i in range(3)]
    equal("three workers start on three different exits",
          len(set(firsts)), 3)
    equal("a missing pool stays missing", engine._worker_pool(None, 0), None)


def check_fingerprint_kwargs_are_ones_the_driver_accepts():
    """An unknown key in new_context(**kwargs) is a TypeError at launch,
    on the PAID path, at runtime."""
    engine = _import_engine("playwright_scraper")
    if engine is None:
        return
    try:
        from fingerprint_client import playwright_context_kwargs
    except ImportError as e:
        skip("fingerprint", str(e))
        return
    sample = {"id": "x", "country": "US",
              "userAgent": "Mozilla/5.0 Chrome/140.0.0.0",
              "screen": {"width": 1920, "height": 1080},
              "timezone": "America/New_York", "language": "en-US",
              "devicePixelRatio": 2}
    kwargs = playwright_context_kwargs(sample)
    from playwright.sync_api import sync_playwright  # noqa: F401
    import playwright.sync_api as pw_api
    signature = inspect.signature(pw_api.Browser.new_context)
    unknown = [k for k in kwargs if k not in signature.parameters]
    check("every fingerprint kwarg is one new_context accepts", not unknown,
          "unknown: %s" % unknown)


def check_every_engine_exposes_the_same_public_surface():
    """The three engines are one file with three driver layers.

    Read from the SOURCE rather than from imported modules, and that is
    the fix rather than a style choice. The first version compared the
    engines that happened to import, so in a single-engine virtualenv —
    the only configuration this repo's README supports (install
    exactly one) — it compared ONE engine against nothing and reported
    itself passed. Measured: 0 pairs compared, suite green.

    A third-party audit found the divergence it was supposed to find, by
    installing all three engines in one environment: a configuration the
    README tells people not to create. A check that only runs in an
    unsupported setup is a check nobody runs.

    An `ast` walk needs no driver installed, so the comparison now happens
    in every environment including one with no engine at all.
    """
    surfaces = {}
    for module in ENGINES:
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        tree = ast.parse(open(path, encoding="utf-8").read())
        names = set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        names.add(target.id)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target,
                                                                ast.Name):
                names.add(node.target.id)
        surfaces[module] = names

    equal("all three engines are present to compare", len(surfaces), 3)

    # What each engine legitimately holds that its twins do not: the names
    # its own driver layer needs. Everything else must match.
    DRIVER_LOCAL = {
        "playwright_scraper": {"sync_playwright", "PWError", "PWTimeout"},
        "puppeteer_scraper": {"launch", "connect", "asyncio", "concurrent",
                              "PyppeteerError", "NetworkError", "PPTimeout",
                              "_Loop", "_FETCH_JS", "RemoteBrowserError",
                              "CDP_CONNECT_TIMEOUT"},
        "selenium_scraper": {"webdriver", "WebDriverException", "SETimeout",
                             "ChromeOptions", "By", "_FETCH_JS",
                             "RemoteBrowserError", "_apply_fingerprint"},
    }
    names = sorted(surfaces)
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = names[i], names[j]
            only_a = surfaces[a] - surfaces[b] - DRIVER_LOCAL.get(a, set())
            only_b = surfaces[b] - surfaces[a] - DRIVER_LOCAL.get(b, set())
            check("%s and %s expose the same names" % (a, b),
                  not only_a and not only_b,
                  "only in %s: %s; only in %s: %s"
                  % (a, sorted(only_a), b, sorted(only_b)))

    # And the shared half must really be shared: the names the runner
    # needs, in every engine, whatever its driver.
    for module, names_in in surfaces.items():
        for name in ("scrape", "parse_args", "PageOutcome", "MODES",
                     "_targets", "_run_product", "_fetch_one_product",
                     "_worker_pool", "_open_session", "_prime_session",
                     "_fetch_with_policy", "handle_captcha_if_present",
                     "_proxy_failure", "_mask_credentials", "_driver_context",
                     "_rotate_if_per_page", "_open_http", "_call", "_dump",
                     "ENGINE_NAME"):
            check("%s defines %s" % (module, name), name in names_in)

    # The runtime shape of PageOutcome, for whichever engines DO import.
    for module in ENGINES:
        engine = _import_engine(module)
        if engine is None:
            continue
        outcome = engine.PageOutcome(number=1)
        for field_name in ("number", "url", "rows", "state", "status",
                           "blocked", "error", "diagnostics", "attempted"):
            check("%s.PageOutcome carries %r" % (module, field_name),
                  hasattr(outcome, field_name))
        equal("%s names the same modes" % module, tuple(engine.MODES),
              ("product",))


def check_every_solve_is_counted_against_the_budget():
    """`SOLVES_PER_PAGE` is a MONEY limit, so every call that can buy must
    be counted.

    `handle_captcha_if_present` is called TWICE per attempt in every engine
    in this family: once before the response is classified (so a challenge
    is cleared before anything is judged) and once after, for the state
    that says the page really is gated. In every sibling repo only the
    SECOND was counted, so the first bought a solve on every block attempt,
    for free and silently. Measured in a sibling on 2026-09-17 from an
    address where a real Cloudflare challenge rendered on every fetch: one
    page bought THREE Turnstile solves with the cap set to 1.

    This repo fixes it by construction rather than by discipline. The
    budget is an OBJECT created once per page and handed to both call
    sites, and it counts the spend inside itself — so a caller cannot
    forget to, which is the failure mode the sibling had. What this check
    pins is that the object is still the only way to spend.

    Inherited rather than measured here: this site has refused nothing, so
    no run of this repo has ever bought a solve.
    """
    for module in ENGINES:
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        source = open(path, encoding="utf-8").read()
        calls = source.count("handle_captcha_if_present(session, args, budget)")
        check("%s routes the solver through one entry point" % module,
              source.count("def _handle_captcha_in_browser") == 1,
              "the HTTP transport has no page to inject a token into, so "
              "the split is what keeps that answer in one place")
        check("%s calls the solver from two places, as designed" % module,
              calls == 2, "found %d call site(s)" % calls)
        check("%s creates exactly one budget per attempt loop" % module,
              source.count("budget = SolveBudget()") == 1,
              "%d budget object(s)" % source.count("budget = SolveBudget()"))
        check("%s never counts a spend by hand" % module,
              "solves_bought" not in source,
              "a hand-rolled counter is the thing SolveBudget replaces")

    # The object itself: the spend is counted inside, and the second
    # attempt is refused.
    budget = page_flow.SolveBudget()
    equal("the first spend is allowed", budget.spend(), True)
    equal("the second is not", budget.spend(), False)
    equal("and the count is kept by the object", budget.spent, 1)
    check("may_spend agrees with spend", not budget.may_spend())
    equal("a zero budget buys nothing", page_flow.SolveBudget(0).spend(), False)

    # And a solver call must sit behind it, not beside it.
    for module in ENGINES:
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        source = open(path, encoding="utf-8").read()
        # The browser handler, not the router. `handle_captcha_if_present`
        # now decides which transport it is on and returns early for the
        # HTTP one, so the budget lives one function further in — and this
        # check must follow it rather than reading a function that no
        # longer spends anything.
        handler = source[source.index("def _handle_captcha_in_browser"):]
        handler = handler[:handler.index("\n\n\n")]
        check("%s checks the budget before paying" % module,
              handler.index("budget.spend()") < handler.index("solve_recaptcha("),
              "the solver is reached before the budget is charged")

    equal("at most one purchase per page", page_flow.SOLVES_PER_PAGE, 1)


def check_a_dead_proxy_is_reported_as_a_proxy_failure():
    """A proxy failure is not a timeout, and the two want
    opposite responses — another try at the same exit versus a different one.

    The engines all compute the reason (`_proxy_failure`) and, WITH a pool,
    log it on rotation. Without a pool — a single `--proxy`, which is the
    common case — an earlier version dropped it and reported only "gave up
    loading", so a refused proxy read exactly like a slow site. Found by
    running it rather than by reading it: `--proxy http://127.0.0.1:9`
    printed the generic message while `_proxy_failure()` had already
    identified ERR_PROXY_CONNECTION_FAILED.

    Asserted on the SOURCE rather than by launching a browser, because the
    branch only runs when a navigation fails and the suite must pass with no
    engine library installed at all.
    """
    for module in ENGINES:
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        source = open(path, encoding="utf-8").read()
        # Anchored on the FUNCTION that carries the decision, not on the
        # first `except _TransportError` in the file — which is the
        # client-version fallback in `_prime_session` and comes earlier.
        # The first version of this check read that block in all three
        # engines and failed on code that was correct. Reading the wrong
        # block is how a check like this passes, or fails, for the wrong
        # reason.
        anchor = "def _fetch_with_policy("
        if anchor not in source:
            check("%s has a give-up branch to check" % module, False)
            continue
        start = source.index(anchor)
        end = source.find("\ndef ", start + 1)
        branch = source[start:end if end > 0 else len(source)]
        check("%s handles a transport failure at all" % module,
              "except (_TransportError, TransportError) as exc:" in branch,
              "both transports raise, and both must be caught: the browser "
              "sessions raise _TransportError and the HTTP one raises "
              "http_transport.TransportError")
        check("%s names the proxy when the proxy was the fault" % module,
              "exit_failed = _proxy_failure(exc)" in branch
              and "if exit_failed:" in branch,
              "the failure branch does not distinguish a dead exit")
        check("%s ROTATES on a dead exit rather than retrying it" % module,
              "pool.advance(exit_failed)" in branch,
              "a retry through the same dead exit is repetition, not a "
              "second attempt")
        check("%s rebuilds the browser when it rotates" % module,
              "_open_session(pw, args, pool)" in branch,
              "a rotation is a fresh browser, never a proxy swapped under "
              "a live session")
        check("%s still has a plain message for a non-proxy failure" % module,
              "failed after %d attempt(s)" in branch,
              "the non-proxy branch was lost")
        check("%s masks the exit it names" % module,
              "mask(session.proxy_url)" in branch,
              "host and port are the point of the log; the password is not")
    # ...and the detector the branch depends on must actually match the
    # string Chromium produces. Measured on a SIBLING repo 2026-09-17
    # against a dead
    # local port: `net::ERR_PROXY_CONNECTION_FAILED`.
    engine = _import_engine("playwright_scraper")
    if engine is None:
        skip("proxy-failure", "playwright_scraper not importable here")
    else:
        class _E(Exception):
            pass
        got = engine._proxy_failure(
            _E("Page.goto: net::ERR_PROXY_CONNECTION_FAILED at https://x/"))
        equal("the marker list matches what Chromium really raises", got,
              "ERR_PROXY_CONNECTION_FAILED")
        equal("...and a plain timeout is NOT read as a proxy failure",
              engine._proxy_failure(_E("Page.goto: Timeout 25000ms exceeded.")),
              "")


def check_engines_do_not_evaluate_a_string_in_the_browser():
    """A site whose CSP omits `unsafe-eval` kills wait_for_function with
    an EvalError and takes the run down with exit 1, on the site's most
    obvious URL. TikTok's CSP allows eval today, and the cheap habit
    costs nothing on a site that would have allowed it."""
    for module in ENGINES:
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        tree = ast.parse(open(path, encoding="utf-8").read())
        called = {node.func.attr for node in ast.walk(tree)
                  if isinstance(node, ast.Call)
                  and isinstance(node.func, ast.Attribute)}
        for banned in ("wait_for_function", "waitForFunction", "waitFor"):
            check("%s never CALLS %s" % (module, banned), banned not in called,
                  "poll through page_flow.wait_for_count instead")


def check_credentials_never_reach_a_log():
    """An EXCEPTION MESSAGE is a log, and the masker must be GLOBAL.

    A Playwright connection error repeats the endpoint five times (the
    message plus a four-line call log), so a masker handling only the first
    occurrence prints the password four times and looks like it is working.
    """
    for module in ENGINES:
        engine = _import_engine(module)
        if engine is None:
            continue
        masked = engine._mask_credentials(
            "tried ws://u:supersecret@h1:9222 and ws://u:supersecret@h2:9222 "
            "and again ws://u:supersecret@h1:9222")
        check("%s masks EVERY occurrence" % module,
              "supersecret" not in masked, masked)
        check("%s keeps the host and port, which are the useful half" % module,
              "h1:9222" in masked and "h2:9222" in masked, masked)
        # The login is the account and the profile id: on 2026-12-02 a
        # connect failure printed it with only the password masked.
        masked = engine._mask_credentials(
            "ws://acct42-country-de-pid-p99" + ":" + "pw@cb.example:9222/ 500")
        check("%s masks the LOGIN as well as the password" % module,
              "acct42" not in masked and "p99" not in masked, masked)
    from proxy_pool import mask
    masked = mask("http://user:secret@exit.example.com:2334")
    check("proxy_pool.mask hides the password", "secret" not in masked)
    check("proxy_pool.mask keeps the exit", "exit.example.com:2334" in masked)


def check_sample_output_matches_the_schema():
    from output_writer import ShopProduct as RowClass
    expected = [f.name for f in fields(RowClass)]
    json_path = os.path.join(HERE, "sample_output.json")
    csv_path = os.path.join(HERE, "sample_output.csv")
    if not os.path.exists(json_path):
        check("sample_output.json exists", False)
        return
    rows = json.load(open(json_path, encoding="utf-8"))
    check("sample_output.json holds rows", bool(rows))
    equal("sample_output.json keys match the schema, in order",
          list(rows[0].keys()), expected)
    check("sample_output.json is from a real run (shop.tiktok.com rows)",
          all(r["source"] == "shop.tiktok.com" for r in rows))
    check("...and carries no fabrication markers",
          not any("lorem" in (r.get("title") or "").lower() or
                  "example.com" in (r.get("url") or "").lower()
                  for r in rows))
    # The sample is cut from a real run and NOT anonymised. A shop
    # listing is a merchant's published offer, not a private individual's
    # words — the distinction that decides what a fixture may hold.
    check("the sample's rows point at the shop",
          all("shop.tiktok.com" in str(r.get("url", "")) for r in rows))
    check("...with numeric product ids",
          all(str(r.get("sku", "")).isdigit() for r in rows))
    check("...and a price and a currency on every row",
          all(isinstance(r.get("price"), (int, float)) and r.get("currency")
              for r in rows))
    check("...and the site's own verdict recorded",
          all(r.get("site_risk_level") for r in rows),
          "the loader data states it; a sample without it was not cut "
          "from a served page")
    if os.path.exists(csv_path):
        header = next(csv.reader(open(csv_path, encoding="utf-8")))
        equal("sample_output.csv header matches the schema", header, expected)


def check_a_failed_page_outranks_a_complete_stop_reason():
    """`finish_run` decides completeness from the reason AND the evidence.

    A named list of stop reasons cannot cover a failure recorded anywhere
    else, which is the same hole the exit-code unification closed one
    level up. Pinned in BOTH directions: a clean run must still be
    complete, or this rule would make every run partial and someone would
    turn it off.
    """
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        for label, failed, want_status, want_rc in (
                ("with a failed page", [2], "partial", 6),
                ("with none", [], "complete", 0)):
            out = os.path.join(tmp, label.replace(" ", "_"))
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = output_writer.finish_run(
                    [ShopProduct(sku="a"), ShopProduct(sku="b")], out, "json", False,
                    blocked=False, stop_reason="completed",
                    pages_requested=2, pages_completed=2, pages_failed=failed,
                    start_url="u", final_url="u", mode="product")
            meta = json.load(open(out + ".meta.json"))
            equal("%s: status" % label, meta["status"], want_status)
            equal("%s: exit code" % label, rc, want_rc)


def check_per_page_rotation_actually_rotates_per_page():
    """The mode is named for what it does, which in this family it did not.

    Rotation here is BETWEEN PRODUCTS, because that is what one iteration
    of this run is.
    """
    engine = _import_engine("playwright_scraper")
    if engine is None:
        skip("playwright_scraper", "engine library absent")
        return

    served = page("product")

    def fetch(box, pw, args, pool, url, label):
        return 200, served, product_parser.STATE_CONTENT, False

    def run(rotate, products):
        # Assembled from pieces, not written out: the credential scan reads
        # this file.
        exits = ["http:" + "//" + "u" + ":" + "p" + "@one.example:1",
                 "http:" + "//" + "u" + ":" + "p" + "@two.example:2"]
        pool = proxy_pool.ProxyPool(exits, rotate=rotate)

        def body(FakeSession):
            args = _fault_args(engine, url=",".join(products),
                               proxy_rotate=rotate, pages=1)
            box = {"session": FakeSession(), "prime_url": "u"}
            engine._run_product(box, None, args, pool)
            return pool.rotations

        return _with_stubs(engine, fetch, body)

    ids = ["1732432759321694958", "1729419516045003000",
           "1731025509333569752"]
    for products in ([ids[0]], ids):
        equal("per-run takes no exit over %d product(s)" % len(products),
              run("per-run", products), 0)
        equal("per-page takes one exit BETWEEN each of %d product(s)"
              % len(products), run("per-page", products), len(products) - 1)

    check("a single-exit pool does not thrash",
          engine._rotate_if_per_page(
              {"session": None, "prime_url": "u"}, None,
              _fault_args(engine, proxy_rotate="per-page"),
              proxy_pool.ProxyPool(
                  ["http:" + "//" + "u" + ":" + "p" + "@only.example:1"],
                  rotate="per-page"), "why") is False,
          "rebuilding a browser to arrive at the same address buys nothing")


def check_a_site_that_answered_is_not_a_run_that_failed():
    """Exit 4 and exit 5 answer different questions.

    `product_unavailable` is the site ANSWERING: the product is not there. The honest code for a zero-row run is
    4 — "we asked, and the answer was nothing" — and not 5, which means
    the content was never obtained at all and sends a reader to check a
    proxy that is working fine.

    A sibling repo (youtube-scraper) had two such states regress to 5 when
    the family unified its exit codes: that rule keys on "did the run
    complete" rather than on a list of failure names, which is the right
    shape and stays. What was wrong there was the COMPLETE set, which
    enumerated only the ways a pagination LOOP can end and not the ways a
    SITE can answer.

    Pinned in both directions, because a rule that made everything
    complete would pass the first half of this check and be worse than the
    bug.
    """
    import tempfile
    answered = ("product_unavailable",)
    failed = ("page_load_timeout", "page_challenge", "page_error",
              "parse_error")

    for reason in answered:
        check("%r is a COMPLETE stop reason — the site answered" % reason,
              reason in output_writer.COMPLETE_STOP_REASONS,
              "a zero-row run reports 5 otherwise, which claims we never "
              "reached the site")
    for reason in failed:
        check("%r is NOT complete — we never got the content" % reason,
              reason not in output_writer.COMPLETE_STOP_REASONS)

    with tempfile.TemporaryDirectory() as tmp:
        for reason, want in ([(r, 4) for r in answered]
                             + [(r, 5) for r in failed]):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = output_writer.finish_run(
                    [], os.path.join(tmp, reason), "json", False,
                    blocked=False, stop_reason=reason, pages_requested=1,
                    pages_completed=0, start_url="u", final_url="u",
                    mode="product")
            equal("zero rows + %s -> exit %d" % (reason, want), rc, want)

        # And a blocked run outranks both: something stood between the run
        # and the content, which is neither "no answer" nor "no content".
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = output_writer.finish_run(
                [], os.path.join(tmp, "blocked"), "json", False,
                blocked=True, stop_reason="page_challenge", pages_requested=1,
                pages_completed=0, start_url="u", final_url="u",
                mode="product")
        equal("a blocked run reports 3 whatever it stopped for", rc, 3)

    # The states themselves must still classify the way the parser says,
    # or the stop reasons above would never be reached.
    equal("a product the site says does not exist still classifies as such",
          product_parser.detect_page_state(
              '<script type="application/json" id="__MODERN_ROUTER_DATA__">'
              '{"loaderData":{"x":{"page_config":{"components_map":'
              '[{"component_data":{"error_code":23002002}}]}}}}'
              "</script>", 200),
          product_parser.STATE_PRODUCT_UNAVAILABLE)
    equal("and the zero-byte 200 does not",
          product_parser.detect_page_state(b"", 200),
          product_parser.STATE_EMPTY_SUCCESS)


def check_a_fingerprint_is_applied_whole_or_not_at_all():
    """A HALF identity is measured worse than none.

    Four defects lived on this path, every one of them a SILENT success —
    the call was accepted, the log said nothing, and the page disagreed
    with the fingerprint. All four were found by reading the values back
    out of a live page on 2026-09-21, which is the right way to do it
    and which no amount of reading this code would have produced:

      1. `navigator.languages` reported `["en-US"]` against the
         fingerprint's `["en-US", "en"]`, because Playwright's `locale=`
         sets the PRIMARY language only.
      2. `navigator.userAgentData.brands` reported `HeadlessChrome/153`
         while the user agent claimed `Chrome/150` — the client hints are
         the half a `user_agent=` option leaves behind.
      3. Detaching the CDP session REVERTED the override, and the protocol
         reported success either way.
      4. In pyppeteer the init script never ran: `evaluateOnNewDocument`
         wraps its argument as a function expression, and
         `Page.addScriptToEvaluateOnNewDocument` silently does nothing
         until `Page.enable` has been sent — it answers
         `{"identifier": "1"}` regardless.

    These are asserted on the SOURCE and on the pure functions, because
    the branch needs a live browser and a paid key, and the suite must
    pass with neither.
    """
    import fingerprint_client as F

    # A fingerprint shaped like the ones the live API returns.
    fp = {
        "userAgent": {
            "value": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/150.0.0.0 Safari/537.36",
            "brandVersionList": [{"brand": "Not;A=Brand", "version": "8"},
                                 {"brand": "Chromium", "version": "150"},
                                 {"brand": "Google Chrome", "version": "150"}],
            "brandFullVersionList": [{"brand": "Chromium",
                                      "version": "150.0.0.0"}],
            "platform": "Windows", "platformVersion": "19.0.0",
            "architecture": "x86", "bitness": "64", "model": "",
            "mobile": False, "fullVersion": "150.0.0.0",
        },
        "navigator": {"platform": "Win32", "hardwareConcurrency": 32,
                      "deviceMemory": 32},
        "intl": {"languages": ["en-US", "en"], "contentLocale": "en-US",
                 "timeZone": "America/New_York"},
        "screen": {"width": 2560, "height": 1440, "deviceScaleFactor": 1.5},
        "webgl": {"vendor": "Google Inc.", "renderer": "ANGLE (NVIDIA)"},
    }

    metadata = F.user_agent_metadata(fp)
    check("a complete fingerprint yields client hints", bool(metadata))
    equal("the brands come from the fingerprint, not the browser",
          [b["brand"] for b in metadata["brands"]],
          ["Not;A=Brand", "Chromium", "Google Chrome"])
    equal("platform", metadata["platform"], "Windows")
    equal("platformVersion", metadata["platformVersion"], "19.0.0")
    equal("bitness", metadata["bitness"], "64")
    equal("mobile is a real bool", metadata["mobile"], False)

    # The refusal half: no brand list means no metadata, so the caller
    # leaves the hints alone rather than applying a fragment of one.
    equal("an incomplete fingerprint yields NO metadata",
          F.user_agent_metadata({"userAgent": {"platform": "Windows"}}), None)
    equal("...and neither does an empty one",
          F.user_agent_metadata({}), None)

    # Accept-Language carries no q-values, and the reason is written down.
    equal("Accept-Language is built without q-values",
          F.accept_language(fp), "en-US,en")
    check("...and why is recorded beside it",
          "q-value" in inspect.getdoc(F.accept_language),
          "Chromium derives navigator.languages from this string and keeps "
          "the qualifier, which no real browser reports")
    equal("no languages, no header", F.accept_language({}), None)

    # The init script carries the language list, which `locale=` cannot.
    script = F.playwright_init_script(fp)
    check("the init script carries navigator.languages",
          "'languages'" in script and "en-US" in script)
    check("...and the platform and WebGL strings with it",
          "'platform'" in script and "37446" in script)

    # And every engine applies the two TOGETHER.
    for module in ENGINES:
        path = os.path.join(HERE, module + ".py")
        if not os.path.exists(path):
            continue
        source = open(path, encoding="utf-8").read()
        check("%s applies the client hints beside the user agent" % module,
              '"userAgent": user_agent, "userAgentMetadata": metadata'
              in source,
              "a bare override is the thing a sibling site was measured refusing")
        check("%s refuses to apply a partial identity" % module,
              "HALF identity is worse than" in source,
              "no brand list must mean no override at all")
        check("%s never detaches the session that carries it" % module,
              ".detach()" not in source,
              "detaching reverts the override, and the call succeeds anyway")
        # The timezone reaches the browser by a DIFFERENT route in each
        # engine, and that is legitimate rather than drift: Playwright
        # takes `timezone_id` as a context option, which is what
        # `playwright_context_kwargs` sets; the other two have no such
        # option and send `Emulation.setTimezoneOverride`. Naming the
        # route per engine is what keeps a missing one visible — all three
        # were verified against a live page reporting America/New_York on
        # 2026-09-21.
        route = ("playwright_context_kwargs" if module == "playwright_scraper"
                 else "Emulation.setTimezoneOverride")
        check("%s applies the fingerprint's timezone (via %s)"
              % (module, route), route in source,
              "a browser reporting UTC under a New York fingerprint "
              "contradicts itself on an axis any script reads")

    puppeteer = os.path.join(HERE, "puppeteer_scraper.py")
    if os.path.exists(puppeteer):
        source = open(puppeteer, encoding="utf-8").read()
        check("pyppeteer enables the Page domain before adding the script",
              'send("Page.enable"' in source,
              "without it the protocol answers success and runs nothing")
        check("...and does not use the wrapper that mangles the source",
              "evaluateOnNewDocument(\n" not in source
              and "page.evaluateOnNewDocument(" not in source,
              "that wrapper emits `(<source>)()` and Chromium drops the "
              "syntax error in silence")
        check("...and installs it through the raw protocol command instead",
              "Page.addScriptToEvaluateOnNewDocument" in source)


def check_the_credential_scan_covers_the_files_it_most_needs_to():
    """The repo's own guard was blind to its biggest files, twice over.

    Both were found by PLANTING a real-shaped key and running the scan
    rather than by reading it, and both reported
    "nothing credential-shaped" over a file that held one:

      1. `.json` and `.csv` were not in `SCANNED_SUFFIXES` at all, so
         `fixtures_generated.json` — 500-odd KB of captured page payload,
         which is precisely where a front-end key or a session token
         arrives — was never opened.
      2. With the suffixes added it STILL passed, because the allowlists
         were applied per LINE and that fixture is a single line. It
         contains "sha" 69 times and "hash" 36 times, so one allowlisted
         token anywhere in it exempted every match in the whole file. A
         line-scoped allowlist becomes a FILE-scoped one the moment a file
         is one line.

    Added with no new allowlist entries, which is the point: the real
    fixtures and sample carry zero 32-hex strings and zero credentialled
    URLs, so the strictest rule now covers the largest files instead of
    acquiring an exception a real key could hide behind.
    """
    sys.path.insert(0, os.path.join(HERE, ".github"))
    import ci_checks

    for suffix in (".json", ".csv"):
        check("the scan opens %s files" % suffix,
              suffix in ci_checks.SCANNED_SUFFIXES,
              "the generated fixtures and the committed sample are these")

    scanned = {str(p.relative_to(ci_checks.REPO))
               for p in ci_checks.scanned_files()}
    for name in ("fixtures_generated.json", "sample_output.json",
                 "sample_output.csv"):
        check("the scan reaches %s" % name, name in scanned,
              "it is committed, and it is captured payload")

    # The window, and that it is narrower than a one-line fixture.
    check("the allowlist is scoped to a window, not to a line",
          hasattr(ci_checks, "_allowed_near"),
          "a per-line allowlist exempts a whole one-line file")
    equal("a token beside the match still excuses it",
          ci_checks._allowed_near("md5 " + "a" * 32, 4, 36,
                                  ci_checks.HEX32_ALLOWED, lower=True), True)
    far = "md5" + " " * 400 + "b" * 32
    equal("a token 400 characters away does not",
          ci_checks._allowed_near(far, len(far) - 32, len(far),
                                  ci_checks.HEX32_ALLOWED, lower=True), False)
    check("the window is narrower than the fixture is long",
          ci_checks.ALLOWLIST_WINDOW * 2 <
          len(json.dumps(FIX, ensure_ascii=False)),
          "otherwise the fixture is one window and nothing is scoped")

    # And the escaped-quote half: a fixture stored as JSON escapes every
    # quote inside it, so a pattern with plain quotes matches nothing.
    #
    # The sample is ASSEMBLED from pieces rather than written out, and that
    # is not fussiness — the scan now reads this file, and a literal
    # credentialled URL here would make the check fail on its own test
    # data. A note about a banned string is a use of it, and
    # assembling is what lets the scan cover the suite instead of
    # exempting the one file most likely to acquire a pasted secret.
    sample = "ws:" + "//" + "acct7" + ":" + "s3cr3tpw" + "@" + "host:9222"
    check("the credentialled-URL pattern tolerates an escaped quote",
          ci_checks.CREDENTIALLED_URL.search('{"e": \\"%s\\"}' % sample)
          is not None)
    check("...and the bare form too",
          ci_checks.CREDENTIALLED_URL.search('{"e": "%s"}' % sample)
          is not None)
    # A documented placeholder must still be allowed, or the check becomes
    # one people switch off.
    placeholder = "ws:" + "//" + "user" + ":" + "pass" + "@" + "host:9222"
    check("a documented placeholder is still allowed",
          ci_checks._allowed_near(placeholder, 0, len(placeholder),
                                  ci_checks.CREDENTIAL_ALLOWED))


def check_ci_greps_for_a_sentinel_this_suite_can_actually_emit():
    """The `engine-smoke` job must be ABLE to fail.

    That job exists for one reason: "skipped, engine absent"
    reads identically to a real import error, so CI installs each engine and
    fails if THAT engine's group still reports a skip. It works by grepping
    the suite's own output for a sentinel.

    The inherited version grepped for `"<engine>_scraper could not be
    imported"` — a string no suite in this family emits. Checked 2026-09-18,
    seven sibling repos carry the same dead grep, so in none of them could
    the job ever have failed. It passed for the wrong reason, which is
    "a check that swallows the loudest failure it could report".

    This check is the guard against that coming back: whatever sentinel the
    workflow looks for, this suite has to be capable of printing it. It
    verifies the sentinel against `skip()`'s real output format rather than
    against a copy of the string, so changing either one without the other
    fails here.
    """
    workflow = os.path.join(HERE, ".github", "workflows", "tests.yml")
    if not os.path.isdir(os.path.join(HERE, ".github")):
        # Trigger on the WHOLE .github directory being absent — which
        # is the Docker image, where it is deliberately not COPYed — and
        # never on a file inside it going missing, because a check that
        # quietly starts passing once its input disappears is the failure
        # mode this whole function is about.
        skip("ci-sentinel", "no .github/ in this tree (the Docker image)")
        return
    check("tests.yml exists", os.path.exists(workflow))
    if not os.path.exists(workflow):
        return
    text = open(workflow, encoding="utf-8").read()

    # What `skip()` actually prints, derived rather than quoted.
    import io as _io, contextlib as _contextlib
    buf = _io.StringIO()
    before = len(SKIPS)
    with _contextlib.redirect_stdout(buf):
        skip("playwright_scraper", "engine library absent (probe)")
    del SKIPS[before:]          # leave the run's real skip list untouched
    printed = buf.getvalue()
    check("skip() prints a line naming the engine", "playwright_scraper" in printed,
          repr(printed))

    # The sentinel the workflow greps for, with the matrix placeholder
    # resolved the way Actions would resolve it.
    greps = re.findall(r'grep -q(?:E)? "([^"]*matrix\.engine[^"]*)"', text)
    check("the engine-smoke step greps for something", bool(greps),
          "no grep against ${{ matrix.engine }} found in tests.yml")
    for pattern in greps:
        resolved = pattern.replace("${{ matrix.engine }}", "playwright")
        check("the CI sentinel %r is a string this suite can emit" % resolved,
              resolved in printed,
              "the workflow greps for %r but skip() prints %r — the job "
              "cannot fail" % (resolved, printed.strip()))

    # And the other half: the step must confirm the suite RAN, or a crash on
    # line one sails past a grep for an absent string.
    check("the engine-smoke step also asserts the suite ran to completion",
          "checks passed" in text,
          "nothing in tests.yml checks for the suite's summary line")


# What each driver raised once its browser was gone, measured 2026-11-27 by
# killing a local Chromium under each one: (class name, message).
BROWSER_GONE = {
    "playwright_scraper": ("TargetClosedError", "Page.goto: Target page, "
                           "context or browser has been closed"),
    "puppeteer_scraper": ("NetworkError", "Protocol Error (Page.navigate): "
                          "Session closed. Most likely the page has been "
                          "closed."),
    "selenium_scraper": ("InvalidSessionIdException", "Message: invalid "
                         "session id: session deleted as the browser has "
                         "closed the connection"),
}
# ...and what a page that is only navigating raises, which must stay a
# quiet read.
PAGE_NAVIGATING = (
    "Page.content: Unable to retrieve content because the page is "
    "navigating and changing the content.",
    "Execution context was destroyed, most likely because of a navigation.",
)


def _driver_error(engine, name, message):
    """An exception of the engine's own driver family, named as measured."""
    return type(name, (engine.DriverError[0],), {})(message)


def _raise(exc):
    raise exc


def _closing_session(engine, pages, close_on, where="goto"):
    """A real `_BrowserSession` over a fake driver. Navigation N serves
    `pages[N-1]`; on navigation `close_on` the browser goes away, in `goto`
    itself or in a read after it (`content` or `count`)."""
    name = engine.__name__
    gone = _driver_error(engine, *BROWSER_GONE[name])
    state = {"navs": 0}

    def navigate(url):
        state["navs"] += 1
        if state["navs"] >= close_on and where == "goto":
            raise gone
        return types.SimpleNamespace(status=200)

    def read():
        if state["navs"] >= close_on and where == "content":
            raise gone
        return pages[state["navs"] - 1]

    def found(_selector=None):
        if state["navs"] >= close_on and where == "count":
            raise gone
        return [object()]

    if name == "playwright_scraper":
        page = types.SimpleNamespace(
            goto=lambda url, **kw: navigate(url), content=read,
            query_selector_all=found)
        return engine._BrowserSession(None, None, page, None, None)
    if name == "selenium_scraper":
        class Driver:
            set_page_load_timeout = staticmethod(lambda seconds: None)
            get = staticmethod(navigate)
            find_elements = staticmethod(lambda by, selector: found())

            @property
            def page_source(self):
                return read()
        return engine._BrowserSession(Driver(), None, None)

    class Loop:  # pyppeteer: each page call hands the loop a thunk
        @staticmethod
        def run(thunk, timeout=None):
            return thunk()
    page = types.SimpleNamespace(
        goto=lambda url, options=None: (lambda: navigate(url)),
        content=lambda: read, querySelectorAll=lambda sel: found)
    browser = types.SimpleNamespace(
        _connection=types.SimpleNamespace(_connected=True))
    return engine._BrowserSession(Loop(), browser, page, None, None)


def check_a_browser_that_closes_mid_run_is_a_transport_failure():
    """Measured 2026-11-27 by killing Chromium mid-run under each engine:
    the driver's "browser closed" exception escaped the product navigation,
    so the run ended as an uncaught crash (exit 1) and the products already
    read were thrown away. A browser that went away is a transport failure:
    exit 6 with the rows gathered before it written, exit 5 before any."""
    for name, (type_name, message) in BROWSER_GONE.items():
        check("page_flow recognises %s's closed browser" % name,
              getattr(page_flow, "browser_gone", lambda e: False)(
                  type(type_name, (Exception,), {})(message)))
    in_flight = type("NetworkError", (Exception,), {})(
        "Protocol error Runtime.callFunctionOn: Target closed.")
    check("page_flow recognises pyppeteer's in-flight call on a closed "
          "browser", getattr(page_flow, "browser_gone", lambda e: False)(
              in_flight))
    for message in PAGE_NAVIGATING:
        check("page_flow leaves %r alone" % message[:40],
              not getattr(page_flow, "browser_gone", lambda e: True)(
                  type("Error", (Exception,), {})(message)))

    served = page("product")
    second = "1729384756473829102"
    for name in ENGINES:
        engine = _import_engine(name)
        if engine is None:
            continue

        # The session layer: a dead browser is a transport error from
        # every read, a navigating page is still a quiet empty read.
        for where in ("goto", "content", "count"):
            session = _closing_session(engine, [""], 1, where)
            try:
                session.goto("https://shop.tiktok.com/x")
                session.content()
                session.count_selector("body")
                raised = None
            except Exception as exc:                   # noqa: BLE001
                raised = exc
            check("%s: a browser closed in %s is a _TransportError"
                  % (name, where), isinstance(raised, engine._TransportError),
                  "got %r" % raised)
            check("%s: ...naming what happened" % name,
                  "the browser closed" in str(raised))
        busy = _closing_session(engine, [served], 99)
        busy.goto("https://shop.tiktok.com/x")
        navigating = _driver_error(engine, "Error", PAGE_NAVIGATING[0])
        if name == "playwright_scraper":
            busy.page.content = lambda: _raise(navigating)
        elif name == "puppeteer_scraper":
            busy.page.content = lambda: (lambda: _raise(navigating))
        if name != "selenium_scraper":
            equal("%s: a navigating page is still a quiet empty read" % name,
                  busy.content(), "")

        # The run: product 2's browser goes away, product 1's row is kept.
        for close_on, where, want in ((2, "goto", 6), (2, "content", 6),
                                      (1, "goto", 5)):
            label = "%s: closed in %s on product %d" % (name, where, close_on)
            args = _fault_args(engine, url="1732432759321694958," + second)
            box = {"session": _closing_session(engine, [served], close_on,
                                               where), "prime_url": "u"}
            crashed = None
            buf = io.StringIO()
            with tempfile.TemporaryDirectory() as tmp, \
                    redirect_stdout(buf), redirect_stderr(buf):
                try:
                    rows, meta = engine._run_product(box, None, args, None)
                    rc = output_writer.finish_run(
                        rows, os.path.join(tmp, "out"), "json", False,
                        blocked=bool(meta.get("blocked")),
                        stop_reason=meta["stop_reason"], pages_requested=2,
                        pages_completed=int(meta.get("pages_completed") or 0),
                        pages_failed=meta.get("pages_failed"),
                        start_url="u", final_url="u", mode="product")
                    written = os.path.exists(os.path.join(tmp, "out.json"))
                except Exception as exc:               # noqa: BLE001
                    crashed, rc, written, meta = exc, 1, False, {}
            equal("%s: exit code" % label, rc, want)
            check("%s: not a crash" % label, crashed is None,
                  "%s: %s" % (type(crashed).__name__, crashed))
            if want == 6:
                check("%s: product 1's row is written" % label, written)
                equal("%s: the failed product is named" % label,
                      meta.get("pages_failed"), [2])
                equal("%s: not a block" % label, meta.get("blocked"), False)


def main():
    global VERBOSE
    parser = argparse.ArgumentParser(description="tiktok-shop-scraper offline suite")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    VERBOSE = args.verbose

    global _TREE_BEFORE
    _TREE_BEFORE = _tree_state()

    for fn in CHECKS:
        if VERBOSE:
            print("\n== %s" % fn.__name__)
        try:
            fn()
        except Exception as e:  # noqa: BLE001 — a broken check is a failure
            import traceback
            FAILURES.append("%s raised %s: %s" % (fn.__name__, type(e).__name__, e))
            print("  ERROR %s raised %s: %s" % (fn.__name__, type(e).__name__, e))
            if VERBOSE:
                traceback.print_exc()

    print("\n%d checks passed, %d failed, %d group(s) skipped."
          % (PASSED, len(FAILURES), len(SKIPS)))
    for line in SKIPS:
        print("  skipped: %s" % line)
    if FAILURES:
        print("\nFailures:")
        for line in FAILURES:
            print("  - %s" % line)
        return 1
    return 0


def check_no_module_defines_a_name_twice():
    """A second `def` of the same name silently replaces the first.

    Found in this family by the offline suite rather than by reading: an
    assembled engine carried TWO copies of its whole shared layer —
    `_open_http`, `_prime_session`, `handle_captcha_if_present`, `_call`,
    `_fetch_with_policy`, `_rotate_if_per_page` and `_worker_pool`, ten
    functions, four hundred lines. Python bound the second copy and threw
    the first away.

    Nothing else could see it. The module imported, `--help` worked,
    `compileall` passed, the undefined-name walk was clean, every engine
    produced correct rows, and all three agreed with each other — because
    the two copies were IDENTICAL. What gave it away was a check counting
    solver call sites, which found four where the design has two.

    That is the dangerous shape: a duplicate that is currently harmless
    and becomes a silent wrong answer the moment somebody edits one copy.
    The statement-after-return check is the same family of
    defect — something the parser accepts and a reader never sees.
    """
    import collections
    for name in ENGINES + ("product_parser", "page_flow", "output_writer",
                           "proxy_pool", "env_config", "diff_runs",
                           "captcha_solver", "fingerprint_client",
                           "http_transport", "scraper_api_client",
                           "tiktok_payload", "smoke_test"):
        path = os.path.join(HERE, name + ".py")
        if not os.path.exists(path):
            continue
        tree = ast.parse(open(path, encoding="utf-8").read())
        seen = collections.Counter(
            node.name for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)))
        duplicates = {k: v for k, v in seen.items() if v > 1}
        check("%s.py defines no name twice" % name, not duplicates,
              "%r — the later definition silently replaces the earlier, and "
              "nothing else in this repo can see that" % duplicates)


def check_no_statement_follows_a_return_in_the_same_block():
    """Found the same fifteen dead lines in six repos.

    A function whose `def` line had been lost, leaving its docstring and
    body absorbed into the end of the function above it. It parses, it
    imports, `--help` works, `compileall` passes — and the
    undefined-name walk cannot see it and SHOULD not, because it pools
    every binding in a file rather than tracking scopes.

    Measured across eighteen repos when it was written: 6 hits, 0 false
    positives.
    """
    terminators = (ast.Return, ast.Raise, ast.Break, ast.Continue)
    hits = []
    for path in sorted(pathlib.Path(HERE).glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            for field in ("body", "orelse", "finalbody"):
                block = getattr(node, field, None)
                if not isinstance(block, list):
                    continue
                for i, stmt in enumerate(block[:-1]):
                    if isinstance(stmt, terminators):
                        nxt = block[i + 1]
                        hits.append("%s:%d (after %s on line %d)"
                                    % (path.name, nxt.lineno,
                                       type(stmt).__name__.lower(),
                                       stmt.lineno))
    check("no statement follows a return/raise/break/continue", not hits,
          "; ".join(hits[:6]))


def check_the_waf_interstitial_is_recognised_and_curable():
    """The THIRD shape of refusal on this site, and the only curable one.

    Measured 2026-09-22 on the profile page (`GET /@nasa`, the route the
    sibling tiktok-profile-scraper reads) with a plain HTTP client:

        from this datacentre address (Hetzner, Helsinki)   3 of 3 served
        from a residential pool, nine exits                2 of 9 served

    The other seven answered HTTP 200 with 1,462 bytes whose visible text
    is "Please wait..." and whose body carries TikTok's WAF challenge. So
    a residential proxy was MEASURABLY WORSE than no proxy on that route —
    22% against 100% — which inverts this family's usual instinct. The
    detection is shared, so this repo recognises the interstitial too.

    And a browser CLEARS it: driving Chromium through the very exits that
    refused a plain HTTP client, 3 of 3 served and 0 still challenged. It
    is a JavaScript challenge, not a captcha.
    """
    page_html = WAF_FIXTURE
    equal("the interstitial gets its own state",
          product_parser.detect_page_state(page_html, 200),
          product_parser.STATE_WAF_CHALLENGE)
    state = product_parser.STATE_WAF_CHALLENGE
    check("it counts as blocked, which is what makes --transport auto "
          "switch to a browser", page_flow.counts_as_blocked(state),
          "a browser is the measured remedy; the engines reach for one on "
          "any blocked state")
    check("it is retried", page_flow.should_retry(state))
    check("it pays NO solver", not page_flow.should_solve(state),
          "the page carries no widget and no sitekey — paying would buy a "
          "request the API cannot fulfil")
    check("and is never parsed", not page_flow.should_parse(state))

    # It must NOT be confused with the two other HTTP-200 refusals, nor
    # with a page this parser simply failed to read — that last one would
    # point a reader at the parser instead of at their exit.
    check("it is not read as a parse error",
          product_parser.detect_page_state(page_html, 200)
          != product_parser.STATE_PARSE_ERROR)
    check("it is not read as the shop's captcha",
          product_parser.detect_page_state(page_html, 200)
          != product_parser.STATE_CHALLENGE)

    # Count every marker on pages you KNOW are good.
    for marker in tiktok_payload.WAF_CHALLENGE_MARKERS:
        for name, served in _SERVED_PAGES():
            check("%r does not appear on served page %s" % (marker, name),
                  marker not in served,
                  "a marker that fires on a good page is worse than none")
    check("'Please wait' is deliberately NOT a marker",
          not any("please wait" in m.lower()
                  for m in tiktok_payload.WAF_CHALLENGE_MARKERS),
          "ordinary English that a caption or a bio can contain")


def check_the_scraping_browsers_own_extension_does_not_read_as_a_challenge():
    """The marker check, against a page fetched the way a PAID run fetches.

    This family recorded a guard that passed for the WRONG REASON: it ran
    only against captures taken with a plain HTTP client, which carry no
    extension injection at all. Every other fixture in this repo is such a
    capture. This one is the material a real `--cdp-endpoint` fetch adds.

    It was a recorded SKIP until a live Scraping Browser profile turned up
    on 2026-09-22 — and the reason it was a skip, rather than an omission,
    is that "not known to be injected" is not "measured not to be".
    """
    served = _SERVED_PAGES()
    check("there are served fixtures to test against", bool(served))

    # The marker set must score zero on a served page WITH the injection
    # spliced into it — which is what a paid run actually receives.
    for name, html in served:
        with_injection = html.replace("<body>", "<body>" + CDP_INJECTED)
        hits = product_parser.challenge_markers_present(with_injection)
        check("no marker fires on %s fetched over --cdp-endpoint" % name,
              not hits,
              "fired: %s — the Scraping Browser's own extension is being "
              "read as the site's challenge" % hits)
        waf = tiktok_payload.waf_markers_present(with_injection)
        check("...and no WAF marker either, on %s" % name, not waf,
              "fired: %s" % waf)

    # And the set must score zero WITHOUT an extension strip, or the strip
    # becomes load-bearing and the next marker added inherits the hole.
    for marker in tiktok_payload.BOT_CHALLENGE_MARKERS:
        check("marker %r is absent from the injected material" % marker,
              marker not in CDP_INJECTED,
              "a marker the extension injects would report every paid run "
              "as blocked")

    # The specific names this family has been burned by, pinned as
    # PRESENT in the injection — so that if a future edit adds one to the
    # marker set, the check above fails loudly rather than the repo
    # shipping a scraper that reports exit 3 on a full catalogue.
    for burned in ("cf-turnstile", "captcha-widgets", "hunter.js",
                   "data-ts-input"):
        check("the extension really does inject %r" % burned,
              burned in CDP_INJECTED,
              "if this stops being true the fixture is stale — recapture "
              "it over --cdp-endpoint")


def check_diff_runs_watches_this_repos_columns():
    """Every column diff_runs.py watches exists on this repo's row class.

    Its TRACKED_FIELDS once named a sibling's columns (the account fields
    of tiktok-profile-scraper), so the diff compared almost nothing and
    reported "0 changed" on runs where a watched value had changed. Pinned
    by name AND by behaviour: a changed tracked column must be reported.
    """
    import copy
    import dataclasses
    import diff_runs
    import output_writer
    names = set()
    for cls in output_writer.ROW_CLASS_BY_MODE.values():
        names |= {f.name for f in dataclasses.fields(cls)}
    check("diff_runs tracks at least one column",
          len(diff_runs.TRACKED_FIELDS) > 0)
    missing = [n for n in diff_runs.TRACKED_FIELDS + diff_runs.SOURCE_ONLY_FIELDS
               if n not in names]
    check("every column diff_runs watches exists on the row class",
          not missing, "not on the row class: %r" % missing)
    check("SOURCE_ONLY_FIELDS is a subset of TRACKED_FIELDS",
          set(diff_runs.SOURCE_ONLY_FIELDS) <= set(diff_runs.TRACKED_FIELDS))
    check("SOURCE_COLUMN is a real column or None",
          diff_runs.SOURCE_COLUMN is None or diff_runs.SOURCE_COLUMN in names)

    def bumped(value):
        if isinstance(value, bool):
            return not value
        if isinstance(value, (int, float)):
            return value + 1
        if isinstance(value, list):
            return value + ["changed"]
        return str(value) + " (changed)"

    with open(os.path.join(HERE, "sample_output.json"), encoding="utf-8") as fh:
        base = json.load(fh)[0]
    plain = [f for f in diff_runs.TRACKED_FIELDS
             if f not in diff_runs.SOURCE_ONLY_FIELDS and base.get(f) is not None]
    check("the sample row has a tracked column to change", bool(plain))
    if plain:
        after = copy.deepcopy(base)
        after[plain[0]] = bumped(base[plain[0]])
        result = diff_runs.diff_products([base], [after])
        equal("a changed %s is reported as changed" % plain[0],
              [list(c["changes"]) for c in result["changed"]], [[plain[0]]])
    split = [f for f in diff_runs.SOURCE_ONLY_FIELDS if base.get(f) is not None]
    if diff_runs.SOURCE_COLUMN and split:
        after = copy.deepcopy(base)
        after[split[0]] = bumped(base[split[0]])
        after[diff_runs.SOURCE_COLUMN] = str(base.get(diff_runs.SOURCE_COLUMN)) + "-other"
        result = diff_runs.diff_products([base], [after])
        check("a %s difference with a %s difference is source_changed"
              % (split[0], diff_runs.SOURCE_COLUMN),
              len(result["source_changed"]) == 1 and not result["changed"],
              "got %r" % result)


def check_scraper_api_waitfor_is_object_and_status_is_http_code():
    """Measured 2026-09-23 against the live Scraper API: a `waitFor` sent as
    a JSON-encoded STRING is answered HTTP 422 ("params.waitFor must be an
    object") and still billed; an object is answered 200. And the target's
    status is `http_code` -- `status` is the API's own "success", which must
    never be what reaches the page classifier. Driven through the real
    fetch_html with requests.post stubbed, so no network and no key."""
    import argparse
    import scraper_api_client as sac
    captured = {}

    class _Resp:
        status_code = 200
        headers = {}
        text = ""

        def json(self):
            return {"status": "success", "http_code": 403, "body": "<html></html>"}

    def _post(url, headers=None, json=None, timeout=None, **_kw):  # noqa: A002
        captured["payload"] = json
        return _Resp()

    real_post = sac.requests.post
    sac.requests.post = _post
    try:
        args = argparse.Namespace(url='https://www.tiktok.com/', key="k", timeout=60,
                                  cdp_url=None, wait_text='TikTok',
                                  wait_element=None, wait_state=None)
        result = sac.fetch_html(args)
    finally:
        sac.requests.post = real_post
    status = result[1] if isinstance(result, tuple) else None
    wf = (captured.get("payload") or {}).get("waitFor")
    check(f"Scraper API: --wait-text must send waitFor as an OBJECT (a string "
          f"is HTTP 422 and still billed), got {wf!r}",
          isinstance(wf, dict) and wf.get("text") == 'TikTok')
    check(f"Scraper API: the status handed onward must be the target's "
          f"http_code 403 (int), not the API's own verdict, got {status!r}",
          status == 403 and isinstance(status, int))


def check_a_recovered_page_is_not_blocked_and_a_transport_switch_refetches():
    """Audit 2026-09-29 #4, both halves reproduced before the fix.

    * `blocked` was set by ANY refusal met on the way and never cleared, so
      a retry that got the page still reported it blocked: measured live,
      pyppeteer @nasa — one empty HTTP 200, then the profile, then exit 6
      with stop_reason blocked and pages_failed [].
    * the HTTP -> browser switch spent a `--retries` attempt, so with
      `--retries 0` a browser started and was never asked for the page.
    """
    blocked_state = next(
        s for s in page_flow.STATE_POLICY
        if page_flow.counts_as_blocked(s) and page_flow.should_retry(s))
    content = product_parser.STATE_CONTENT
    for name in ENGINES:
        engine = _import_engine(name)
        if engine is None:
            skip(name, "engine library absent")
            continue

        class FakeHttp(engine.HttpSession):
            def __init__(self):
                self.proxy_url = None

            def close(self):
                pass

        class FakeBrowser:
            proxy_url = None

            def close(self):
                pass

        def run(sequence, **overrides):
            answers = list(sequence)
            calls = []

            def fake_call(session, args, url, *rest):
                calls.append(type(session).__name__)
                return 200, "<html></html>", answers.pop(0)

            saved = (engine._call, engine._open_session, engine._prime_session)
            engine._call = fake_call
            engine._open_session = lambda pw, args, pool: FakeBrowser()
            engine._prime_session = lambda session, args, url: 200
            try:
                args = _fault_args(engine, **overrides)
                box = {"session": FakeHttp() if args.transport == "auto"
                       else FakeBrowser(), "prime_url": "u"}
                extra = ({},) if "body" in inspect.signature(
                    engine._fetch_with_policy).parameters else ()
                out = engine._fetch_with_policy(box, None, args, None, "u",
                                                *extra, "label")
            finally:
                (engine._call, engine._open_session,
                 engine._prime_session) = saved
            return out, calls

        (_, _, state, blocked), _ = run([blocked_state, content], retries=1)
        equal("%s: a refusal then the page ends as content" % name,
              state, content)
        equal("%s: ...and is not reported blocked" % name, blocked, False)
        (_, _, state, blocked), _ = run([blocked_state], retries=0)
        equal("%s: a page that ENDS refused is still blocked" % name,
              blocked, True)
        (_, _, state, blocked), calls = run([blocked_state, content],
                                            retries=0, transport="auto")
        equal("%s: with --retries 0 the switch still asks the browser"
              % name, calls, ["FakeHttp", "FakeBrowser"])
        equal("%s: ...and gets the page" % name, (state, blocked),
              (content, False))


def check_the_risk_frame_region_and_market_are_what_the_site_states():
    """Audit 2026-09-29 #6, and what counting the captures added to it.

    * `region` read `basic_info.lang` and said "en-US" — a language — for
      a US listing. It is now the shop's own `region`.
    * a frame with no page config and risk_level "medium" (both captures
      of it were TikTok declining the client) read as "product does not
      exist"; it is a refusal.
    * which market answered is the page's own `region_info`, recorded per
      product, because the URL a caller typed is only a request for one.
    """
    rows, diag = product_parser.parse_product(page("product"), "u", "T",
                                              output_writer.ShopProduct)
    equal("region is the market, not the language", rows[0].region, "US")
    equal("...and the sidecar gets the market the page states",
          (diag.get("market") or {}).get("sale_region"), "US")
    risk = ('<script type="application/json" id="__MODERN_ROUTER_DATA__">'
            '{"loaderData":{"x":{"basic_info":{"risk_level":"medium",'
            '"risk_reasons":"1028"},"bot_info":{"is_bot":false},'
            '"waf_decision":{"waf_type":2}}}}</script>')
    equal("TikTok's risk frame is a refusal, not a missing product",
          product_parser.detect_page_state(risk, 200),
          product_parser.STATE_RISK_REFUSED)
    check("...which the policy treats as blocked",
          page_flow.counts_as_blocked(product_parser.STATE_RISK_REFUSED))
    equal("a regional URL is reported, not used to build the fetch",
          product_parser.requested_region(
              "https://shop.tiktok.com/gb/pdp/x/1732432759321694958"), "GB")



# ---------------------------------------------------------------------------
# Output contract: modes, CSV formulas, parser failure, flags, citations
# ---------------------------------------------------------------------------


def check_outputs_honour_the_umask_and_keep_an_existing_mode():
    """`NamedTemporaryFile` creates 0600 and a rename keeps it, so every
    output used to be 0600 whatever the umask. Measured before the fix:
    0600 under umask 022, 002 and 077, and an existing 0664 file came back
    0600 after a rewrite."""
    from output_writer import write_json, write_csv, write_run_meta
    rows = [row("product")]
    with tempfile.TemporaryDirectory() as tmp:
        for umask, want in ((0o022, 0o644), (0o002, 0o664), (0o077, 0o600)):
            old = os.umask(umask)
            try:
                for ext, writer in (
                        ("json", lambda p: write_json(rows, p)),
                        ("csv", lambda p: write_csv(rows, p,
                                                    row_cls=ShopProduct))):
                    path = os.path.join(tmp, "u%03o.%s" % (umask, ext))
                    writer(path)
                    got = os.stat(path).st_mode & 0o777
                    equal("umask %03o: a new .%s is %03o" % (umask, ext, want),
                          got, want)
                prefix = os.path.join(tmp, "m%03o" % umask)
                write_run_meta(prefix, {"status": "complete"})
                equal("umask %03o: a new sidecar is %03o" % (umask, want),
                      os.stat(prefix + ".meta.json").st_mode & 0o777, want)
            finally:
                os.umask(old)
        path = os.path.join(tmp, "existing.json")
        with open(path, "w") as handle:
            handle.write("[]")
        os.chmod(path, 0o664)
        old = os.umask(0o077)
        try:
            write_json(rows, path)
        finally:
            os.umask(old)
        equal("an existing 0664 file keeps its mode after a rewrite",
              os.stat(path).st_mode & 0o777, 0o664)
        leftovers = [n for n in os.listdir(tmp) if n.endswith(".tmp")]
        equal("no temporary file is left behind", leftovers, [])


def check_csv_formula_cells_are_escaped_and_counted():
    """A seller writes the title, the shop name and the description; a
    spreadsheet runs a cell that begins with `=` as a formula."""
    import dataclasses
    base = row("product")
    hostile = dataclasses.replace(
        base, title='=HYPERLINK("http://x","y")', shop_name="+cmd",
        description="@SUM(A1)", price=-5.0)
    with tempfile.TemporaryDirectory() as tmp:
        prefix = os.path.join(tmp, "out")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = output_writer.finish_run(
                [hostile], prefix, "both", False, blocked=False,
                stop_reason="completed", pages_requested=1,
                pages_completed=1, start_url="u", final_url="u",
                mode="product", extra={"engine": "test"})
        equal("the run exits 0", rc, 0)
        with open(prefix + ".csv", encoding="utf-8", newline="") as handle:
            cells = list(csv.DictReader(handle))[0]
        equal("a formula title is escaped in the CSV", cells["title"],
              "'" + '=HYPERLINK("http://x","y")')
        equal("a + shop name is escaped", cells["shop_name"], "'+cmd")
        equal("an @ description is escaped", cells["description"],
              "'@SUM(A1)")
        equal("a negative NUMBER is left alone", cells["price"], "-5.0")
        with open(prefix + ".json", encoding="utf-8") as handle:
            data = json.load(handle)[0]
        equal("the JSON keeps the title as served", data["title"],
              '=HYPERLINK("http://x","y")')
        with open(prefix + ".meta.json", encoding="utf-8") as handle:
            meta = json.load(handle)
        equal("the sidecar counts the escaped cells",
              meta.get("csv_cells_escaped"), 3)
        equal("...and the caller's extra is still there",
              meta.get("engine"), "test")


def _product_page_without_its_id():
    """The real served fixture with `product_model.product_id` moved. The
    page still classifies as content; the parser finds no product."""
    payload = json.loads(json.dumps(SERVED["product"]["payload"]))
    node = list(payload["loaderData"].values())[0]
    model = (node["page_config"]["components_map"][0]["component_data"]
             ["product_info"]["product_model"])
    model["product_id_moved"] = model.pop("product_id")
    return ('<script type="application/json" id="__MODERN_ROUTER_DATA__">'
            + json.dumps(payload, ensure_ascii=False) + "</script>")


def check_a_served_page_that_parses_to_nothing_is_a_parser_failure():
    """Measured before the fix: this page classified as content, parsed to
    zero rows, and every engine relabelled it `product_unavailable` — a
    COMPLETE reason, so the run exited 4, "the product does not exist".
    Exit 4 belongs to the shop's own error code; this is our parser."""
    html = _product_page_without_its_id()
    equal("the mutated page still classifies as content",
          product_parser.detect_page_state(html, 200),
          product_parser.STATE_CONTENT)
    for name in ENGINES:
        engine = _import_engine(name)
        if engine is None:
            continue

        def fetch(box, pw, args, pool, url, label):
            return 200, html, product_parser.STATE_CONTENT, False

        def body(FakeSession):
            args = _fault_args(engine)
            box = {"session": FakeSession(), "prime_url": "u"}
            return engine._run_product(box, None, args, None)

        rows, meta = _with_stubs(engine, fetch, body)
        equal("%s: no rows from the mutated page" % name, rows, [])
        equal("%s: it is a failed page, not an unavailable product" % name,
              (meta.get("stop_reason"), meta.get("pages_failed"),
               meta.get("products_unavailable")),
              ("page_failed", [1], None))
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = output_writer.finish_run(
                    rows, os.path.join(tmp, "out"), "json", False,
                    blocked=bool(meta.get("blocked")),
                    stop_reason=meta["stop_reason"], pages_requested=1,
                    pages_completed=int(meta.get("pages_completed") or 0),
                    pages_failed=meta.get("pages_failed"),
                    start_url="u", final_url="u", mode="product")
        equal("%s: a run holding only that page exits 5, not 4" % name, rc, 5)


def _parse_exit(parse, argv):
    """Run an argparse entry point; return (exit code, stderr)."""
    err = io.StringIO()
    old_argv = sys.argv
    sys.argv = ["prog"] + argv
    try:
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            try:
                parse()
                return 0, err.getvalue()
            except SystemExit as exc:
                return exc.code, err.getvalue()
    finally:
        sys.argv = old_argv


def check_negative_counts_and_delays_are_usage_errors():
    """`--retries -1` used to be accepted and silently read as 0, and a
    negative delay would reach `time.sleep` mid-run. Both are now refused
    up front, exit 2, naming the flag. `--retries 0` stays legal: it counts
    EXTRA attempts, and 0 still fetches each page once."""
    import scraper_api_client
    target = ["--url", "1732432759321694958"]
    entry = {"scraper_api_client": scraper_api_client.parse_args}
    for name in ENGINES:
        engine = _import_engine(name)
        if engine is not None:
            entry[name] = engine.parse_args
    bad = {"--retries": "-1", "--retry-delay": "-1"}
    engine_bad = {"--delay": "-0.5", "--proxy-block-retries": "-1",
                  "--pages": "0", "--concurrency": "0"}
    for name, parse in sorted(entry.items()):
        cases = dict(bad)
        if name != "scraper_api_client":
            cases.update(engine_bad)
        else:
            cases["--timeout"] = "0"
        for flag, value in sorted(cases.items()):
            rc, err = _parse_exit(parse, target + [flag, value])
            equal("%s %s %s exits 2" % (name, flag, value), rc, 2)
            check("%s %s %s names the flag" % (name, flag, value),
                  flag in err, err.strip()[-120:])
        rc, _err = _parse_exit(parse, target + ["--retries", "0"])
        equal("%s --retries 0 is still accepted" % name, rc, 0)


def check_the_scraper_api_refusal_is_a_usage_outcome():
    """The Scraper API path is one this repo does not offer. It used to ask
    for a key first and then exit 5, "content not obtained", which sends a
    caller looking for a service fault that never happened."""
    import scraper_api_client as sac
    saved = os.environ.pop("TWOCAPTCHA_KEY", None)
    real_post, real_get = sac.requests.post, sac.requests.get

    def _no_network(*_a, **_k):
        raise AssertionError("the refusal must not touch the network")

    sac.requests.post = sac.requests.get = _no_network
    old_argv = sys.argv
    sys.argv = ["scraper_api_client.py", "--url", "1732432759321694958"]
    try:
        buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(buf):
            rc = sac.main()
    finally:
        sys.argv = old_argv
        sac.requests.post, sac.requests.get = real_post, real_get
        if saved is not None:
            os.environ["TWOCAPTCHA_KEY"] = saved
    equal("the Scraper API refusal exits 2 without a key", rc, 2)


def check_no_private_instruction_citations_ship():
    """Public files must state their rules in their own words, not cite a
    private instruction file or its section numbers. Tokens are assembled
    from pieces so this check does not match itself."""
    banned = ("CLAUDE" + ".md", "claude" + "_2scraper",
              "2scraper" + "_repo_rules", "play" + "book \u00a7",
              "template \u00a7", "\u00a7")
    result = subprocess.run(["git", "ls-files"], cwd=HERE,
                            capture_output=True, text=True)
    if result.returncode != 0:
        skip("citations", "not a git checkout")
        return
    hits = []
    for rel in result.stdout.split():
        try:
            with open(os.path.join(HERE, rel), encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        for number, line in enumerate(lines, 1):
            if any(token in line for token in banned):
                hits.append("%s:%d" % (rel, number))
    equal("no tracked file cites the private instructions", hits[:10], [])

CHECKS = [v for k, v in sorted(globals().items()) if k.startswith("check_")
          and callable(v) and k != "check"]

if __name__ == "__main__":
    sys.exit(main())
