"""
API Server - connects the dashboard frontend to the real database
====================================================================
Run with:
    pip install --break-system-packages fastapi uvicorn
    uvicorn api_server:app --reload --port 8000

Endpoints:
    GET /api/stocks              -> latest flagged stocks (scanned_stocks)
    GET /api/macro-news          -> latest macro news items (macro_news)
    GET /api/market-movers       -> whole-US-market today's biggest movers
    GET /api/sector-performance  -> the 11 SPDR sector ETFs: 1D table + normalized period chart
    GET /api/heatmap             -> S&P 500 / Nasdaq 100 sector-grouped treemap data
    GET /api/earnings-calendar   -> this week's earnings dates for notable/large-cap names
    GET /api/market-ticker       -> S&P 500 / Nasdaq / Dow / VIX / Bitcoin / Ethereum / Gold, for the top ticker strip
    GET /api/daily-digest        -> non-AI daily news digest (critical items + one highlight per category)
    GET /api/technical-setup/{ticker} -> deep-dive: is a chart pattern currently forming/approaching for this ticker
    GET /api/watchlist-setups    -> same pattern scan as above, run across the whole watchlist at once
    GET /api/demo-portfolio      -> the historical test as a paper-trading account (score / fixed amount / stop-target exit)
    GET /api/article-preview     -> short attributed excerpt of a news article (drawer detail)
    POST /api/auth/google        -> exchange a Google sign-in credential for our session token
    GET /api/auth/me             -> the signed-in user (requires Authorization: Bearer)
    GET /api/scheduler/status    -> built-in scheduler: next slots, recent dispatches
    GET /api/data-health         -> latest report of data_health.py: is the data fresh, does it add up
    GET /api/ticker-search?q=    -> find any US stock/ETF by ticker or company name (compare picker)
    GET /api/econ-calendar       -> upcoming US economic events (CPI/NFP/FOMC/...) with forecast/previous/actual (econ_calendar.py)

CORS: only the origins in ALLOWED_ORIGINS (see below).
"""

import contextvars
import functools
import json
import math
import os
import re
import time
import io
import hmac
import html
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextlib import asynccontextmanager, contextmanager
from datetime import date, datetime as dt, timedelta, timezone
from typing import List, Optional
from zoneinfo import ZoneInfo

import pandas as pd
import numpy as np
import requests
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field
import yfinance as yf
import psycopg2
import psycopg2.extras

try:
    import jwt as pyjwt                                   # PyJWT: our own session token
    from google.oauth2 import id_token as google_id_token # verifies the Google sign-in credential
    from google.auth.transport import requests as google_requests
except Exception as _auth_import_err:  # server still boots; auth endpoints answer 503
    pyjwt = google_id_token = google_requests = None
    print(f"[warn] auth libraries missing: {_auth_import_err}")

import econ_calendar  # US economic calendar
from translation_fixes import prep_en, fix_he, cut_short   # shared EN->HE translation fixes (also used by pipeline_b)
from news_links import is_google_news, decode_google_news_url   # v18d: Google News link -> real article (also pipeline_b)
from news_links import PROMO_RE, is_unwanted_headline, clean_publisher, strip_outlet_suffix   # v28: headline clean-up
from news_links import story_groups                                                          # v47: one line per story
from news_links import is_advice_outlet                                                      # v56: shown rows too
from news_links import outlet_key                                                               # v115: "Bloomberg.com" = "Bloomberg"
from news_links import is_foreign_language                                             # v114: a stock's headlines
from news_links import home_score, home_strong, HOME_MIN_SCORE                                           # v78: the home page's news
import push_alerts    # v19: push notifications (watchlist signals, price alerts) — also used by the scanner
import breaking_news  # v90: the rules of "market-moving news" alerts (no network, no database: the loop is in this file)
import fundamentals as fundlib   # v21: SEC fundamentals build + stored copies (also the nightly warm-up job)
import scheduler      # starts the GitHub Actions workflows at exact ET times (see scheduler.py): providers -> processing -> uniform events (see econ_calendar.py)
import db_meter       # v38: counts what each endpoint reads from the database (data_health.py reports it)
import visits         # v70: the visitor log (a table in the database)
from price_splits import price_pinned_by_deal     # v107: a stock bought for cash gets a message, not patterns
from price_splits import fix_unadjusted_splits, install_close_fix   # v65: splits Yahoo has not applied yet (also the scanner)
from price_splits import FUTURES_ROOTS, futures_contract   # v102: a futures change inside one contract
install_close_fix()   # v93: a daily bar Yahoo sends without its close (every yfinance call of the server)
db_meter.install("server", flush_every=db_meter.SERVER_FLUSH_EVERY, prune=True)

DB_URL = os.environ.get("SWING_DB_PATH") or os.environ.get("DATABASE_URL")

def _nan_to_none(o):
    """Postgres REAL columns can hold NaN (a missing market cap or return
    that slipped in as NaN instead of NULL). Python's JSON encoder refuses to
    serialize NaN/Infinity, so ONE bad row used to turn a whole endpoint into
    a 500 ("could not load heatmap" / "could not load backtest data") while
    every other endpoint kept working. Converting them to null here makes
    every endpoint NaN-proof."""
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {k: _nan_to_none(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_nan_to_none(v) for v in o]
    return o


class SafeJSONResponse(JSONResponse):
    def render(self, content) -> bytes:
        return json.dumps(
            _nan_to_none(content), ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        ).encode("utf-8")


_DOCS_ON = os.environ.get("ENABLE_DOCS", "0") == "1"
@asynccontextmanager
async def _lifespan(_app):
    """v72b: what runs when the server goes down (every upload to GitHub restarts it). Not atexit: uvicorn ends by raising the
    stop signal again, and the process is gone before atexit."""
    yield
    _write_waiting_visits()


app = FastAPI(title="Swing Desk API", default_response_class=SafeJSONResponse, lifespan=_lifespan,
              docs_url="/docs" if _DOCS_ON else None, redoc_url=None,
              openapi_url="/openapi.json" if _DOCS_ON else None)

# Allowed frontend origins for CORS. Set via the ALLOWED_ORIGINS env var
# (comma-separated) on whatever host runs this — e.g.
#   ALLOWED_ORIGINS=https://your-new-domain.com,https://your-frontend.vercel.app
# so moving to a new domain or a different hosting provider is a config
# change, not a code change. Falls back to the current known origins if the
# env var isn't set (keeps working as-is with no setup needed).
_default_origins = "https://swing-desk-tau.vercel.app,http://localhost:8000,http://localhost:3000"
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", _default_origins).split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    # v34: PUT was missing, so the browser refused PUT /api/trades/{id} — editing or closing a trade always failed
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
    max_age=600,
)


# ------------------------------------------------------------------
# SECURITY LAYER (v14): security headers + per-IP rate limiting.
# Rate limit is in-memory (one Render instance). If the site ever runs on several
# instances, move the counters to Redis / the database / a CDN rule.
# ------------------------------------------------------------------
_PROXY_HOPS = int(os.environ.get("TRUSTED_PROXY_HOPS", "1") or 1)   # how many proxies sit in front of the app
_rl_lock = threading.Lock()
_rl_hits: dict = {}          # (bucket, ip) -> deque[timestamps]
_RL_MAX_KEYS = 20000

# (name, path prefixes, max requests, per seconds). First match wins; "default" last.
_RATE_RULES = [
    ("auth",   ("/api/auth/google", "/api/auth/refresh"), 20, 60),
    ("track",  ("/api/track",), 60, 60),
    ("heavy",  ("/api/article-preview", "/api/lookup", "/api/fundamentals", "/api/ticker-search",
                "/api/stock-news", "/api/technical-setup", "/api/watchlist-setups", "/api/price-compare",
                "/api/sector-comparison", "/api/signal-history", "/api/backtest", "/api/demo-portfolio",
                "/api/pattern-stats", "/api/company-profile", "/api/quotes", "/api/earnings-moves"), 40, 60),
    ("seo",    ("/api/seo",), 600, 60),     # v35: asked by the site's own pages (one address); answered from memory
    ("default", ("/api/",), 240, 60),
]

_MAX_BODY_BYTES = 64 * 1024   # v34: the largest real request (a trade with a long note) is ~3 KB
# v34: the endpoints that take a stock symbol in the path — anything that cannot be a symbol stops here, before Yahoo,
# the SEC or the database are asked about it
_TICKER_PATH_RE = re.compile(r"^/api/(?:lookup|technical-setup|fundamentals|stock-news|sector-comparison|signal-history|"
                             r"insider|street|ai-note|funds/stock|company-profile|seo/stock)/([^/]*)$")
_TICKER_OK_RE = re.compile(r"^[A-Za-z0-9.\-^=]{1,12}$")


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    parts = [x.strip() for x in xff.split(",") if x.strip()]
    if parts and len(parts) >= _PROXY_HOPS:
        return parts[-_PROXY_HOPS]
    return request.client.host if request.client else "unknown"


_RL_LONGEST_WINDOW = 60
_rl_swept = {"at": 0.0}


def _rl_trim(now: float) -> None:
    """v64 (security review 18.11.2026): past _RL_MAX_KEYS every counter used to be wiped, so whoever sent requests from
    20,000 addresses (cheap with IPv6) reset the limit of everybody, themselves included. Now only counters with no request
    in the last minute go; if that is not enough, the quarter that was quiet the longest. Called with _rl_lock held."""
    if len(_rl_hits) <= _RL_MAX_KEYS or now - _rl_swept["at"] < 5:
        return
    _rl_swept["at"] = now
    for k in [k for k, dq in _rl_hits.items() if not dq or dq[-1] < now - _RL_LONGEST_WINDOW]:
        del _rl_hits[k]
    if len(_rl_hits) > _RL_MAX_KEYS:
        quiet = sorted(_rl_hits, key=lambda k: _rl_hits[k][-1])
        for k in quiet[:len(quiet) // 4]:
            del _rl_hits[k]


def _rate_limited(bucket: str, ip: str, limit: int, window: int) -> bool:
    now = time.time()
    key = (bucket, ip)
    with _rl_lock:
        _rl_trim(now)
        dq = _rl_hits.get(key)
        if dq is None:
            dq = _rl_hits[key] = deque()
        while dq and dq[0] < now - window:
            dq.popleft()
        if len(dq) >= limit:
            return True
        dq.append(now)
    return False


def _refuse(request: Request, status: int, detail: str, headers: Optional[dict] = None) -> JSONResponse:
    """An answer from the middleware below. It sits outside the CORS layer, so the header is added here — without it the
    browser reports a network error instead of the status."""
    headers = dict(headers or {})
    origin = request.headers.get("origin")
    if origin in ALLOWED_ORIGINS:
        headers.update({"Access-Control-Allow-Origin": origin, "Vary": "Origin"})
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


# v87 (owner 9.12.2026: SNPS's reaction "took about half a minute and then said it could not load — surely there are more
# places like this"): how long each kind of request took today, in this server's memory (no database), so a slow screen
# is seen at the start of a work session in /api/data-health -> live.speed instead of by chance. A stock symbol in the
# path counts as one kind ("/api/lookup/*"). The site gives up on most requests after 20–25 seconds.
SPEED_SLOW_SEC = 8              # a visitor notices
SPEED_VERY_SLOW_SEC = 20        # the site may already have shown "could not load"
SPEED_WARN_VERY_SLOW = 2        # this many very slow answers of one kind today = warn
SPEED_WARN_SLOW_SHARE = 0.2     # ... or at least 5 slow ones that are this share of that kind
_speed_stats: dict = {}
_speed_lock = threading.Lock()


def _speed_key(path: str) -> str:
    m = _TICKER_PATH_RE.match(path)
    return path[:m.start(1)] + "*" if m else path


def _speed_note(path: str, sec: float) -> None:
    day = dt.now(ZoneInfo("America/New_York")).date().isoformat()
    key = _speed_key(path)
    with _speed_lock:
        if _speed_stats.get("day") != day:
            _speed_stats.clear()
            _speed_stats.update({"day": day, "kinds": {}})
        kinds = _speed_stats["kinds"]
        if key not in kinds and len(kinds) >= 300:
            return
        k = kinds.setdefault(key, {"n": 0, "slow": 0, "very_slow": 0, "max_sec": 0.0, "total_sec": 0.0})
        k["n"] += 1
        k["total_sec"] += sec
        k["max_sec"] = max(k["max_sec"], sec)
        if sec >= SPEED_SLOW_SEC:
            k["slow"] += 1
            k["last_slow_at"] = dt.now(timezone.utc).isoformat(timespec="seconds")
        if sec >= SPEED_VERY_SLOW_SEC:
            k["very_slow"] += 1


def speed_health(stats: Optional[dict] = None) -> dict:
    """{'status': ok|warn|info, 'slowest': [...]} — the kinds of request that were slow today (see above)."""
    with _speed_lock:
        s = json.loads(json.dumps(_speed_stats if stats is None else stats))
    kinds = s.get("kinds") or {}
    if not kinds:
        return {"status": "info", "detail": "no request since the server started today"}
    rows = []
    for key, k in kinds.items():
        if k["slow"]:
            rows.append({"kind": key, "n": k["n"], "slow": k["slow"], "very_slow": k["very_slow"],
                         "avg_sec": round(k["total_sec"] / k["n"], 1), "max_sec": round(k["max_sec"], 1),
                         "last_slow_at": k.get("last_slow_at")})
    rows.sort(key=lambda r: (-r["very_slow"], -r["max_sec"]))
    bad = [r for r in rows if r["very_slow"] >= SPEED_WARN_VERY_SLOW
           or (r["slow"] >= 5 and r["slow"] >= SPEED_WARN_SLOW_SHARE * r["n"])]
    n = sum(k["n"] for k in kinds.values())
    return {"day": s.get("day"), "requests": n, "status": "warn" if bad else "ok", "slowest": rows[:8],
            "detail": (f"slow today: {', '.join(r['kind'] for r in bad)}" if bad
                       else f"{n} requests today, {sum(r['slow'] for r in rows)} over {SPEED_SLOW_SEC} s")}


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    path = request.url.path
    if request.method != "OPTIONS" and path != "/api/ping":
        for name, prefixes, limit, window in _RATE_RULES:
            if path.startswith(prefixes):
                if _rate_limited(name, _client_ip(request), limit, window):
                    return _refuse(request, 429, "too many requests — slow down", {"Retry-After": str(window)})
                break
    if request.method in ("POST", "PUT", "DELETE"):
        try:
            too_big = int(request.headers.get("content-length") or 0) > _MAX_BODY_BYTES
        except ValueError:
            too_big = True
        if too_big:
            return _refuse(request, 413, "request too large")
        # v50: a body sent in chunks has no Content-Length, so the limit above never saw it. The site never sends one.
        if "chunked" in (request.headers.get("transfer-encoding") or "").lower():
            return _refuse(request, 411, "content-length required")
    m = _TICKER_PATH_RE.match(path)
    if m and not _TICKER_OK_RE.match(m.group(1)):
        return _refuse(request, 404, "ticker not found")
    meter = db_meter.set_source(db_meter.request_source(path))
    started = time.perf_counter()
    try:
        response = await call_next(request)
    finally:
        db_meter.reset_source(meter)
        if path.startswith("/api/") and request.method != "OPTIONS":
            _speed_note(path, time.perf_counter() - started)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    response.headers.setdefault("X-Robots-Tag", "noindex")     # v34: the API is not a page for search engines
    if path.startswith(("/api/auth", "/api/watchlist", "/api/trades", "/api/alerts", "/api/push")):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


# v35: Google runs the site's script when it reads a page, and it obeys this file for every request the script makes. v34's
# "Disallow: /" left the home page it saw empty. Allowed: what the home page asks for, all kept in memory
# (_cached_answer), so a crawl does not reach the database. Everything per stock stays closed: a crawl over 860 stocks
# would wake the database and hit Yahoo. A stock page has its own text in its HTML (api/page.js on Vercel).
_ROBOTS_ALLOW = ("/api/stocks", "/api/macro-news", "/api/key-news", "/api/market-movers", "/api/market-ticker",
                 "/api/pattern-stats", "/api/market-breadth", "/api/insider-buys", "/api/focus", "/api/today")


@app.get("/robots.txt", include_in_schema=False)
def robots_txt():
    allow = "".join(f"Allow: {p}\n" for p in _ROBOTS_ALLOW)
    return PlainTextResponse(f"User-agent: *\n{allow}Disallow: /\n")


# ------------------------------------------------------------------
# v34: ANSWERS FROM MEMORY. Every browser used to ask for the scanner + news every 20 seconds, even in a background tab,
# and each answer opened a database connection — so one open tab kept the database awake all day (the free Neon plan
# has 100 compute-hours a month; awake around the clock at the smallest size = 180). Most of this data changes only when
# a GitHub job writes it, and the jobs start at hh:00 and hh:30 and finish within ~5 minutes. So an answer is kept until
# the next hh:07 / hh:37 — the moment the database is awake anyway — whatever the number of visitors. Faster for
# them (a database connection costs ~1 s here), and visitors alone can no longer wake the database.
# Never for answers that depend on the signed-in user.
# ------------------------------------------------------------------
_REFRESH_OFFSET_MIN = 7


def _next_refresh_mark(now: Optional[float] = None) -> float:
    """Seconds since 1970 of the next hh:07 / hh:37 (a whole-hour time zone difference does not move them)."""
    now = time.time() if now is None else now
    offset = _REFRESH_OFFSET_MIN * 60
    return ((now - offset) // 1800 + 1) * 1800 + offset


# v94: the daily summary is written by two more runs on a trading day, at 09:15 (just before the open) and 16:10 ET (right
# after the close). Their answer is picked up a few minutes later, with a second look in case the AI was slow. The
# database is awake then: the run itself has just used it.
_DIGEST_MARKS_ET = ((9, 20), (9, 26), (16, 15), (16, 22))


def _digest_refresh_mark(now: Optional[float] = None) -> float:
    """The next refresh mark of the daily summary: hh:07 / hh:37, or one of _DIGEST_MARKS_ET on a weekday if it is sooner."""
    now = time.time() if now is None else now
    best = _next_refresh_mark(now)
    et = dt.fromtimestamp(now, ZoneInfo("America/New_York"))
    if et.weekday() < 5:
        for h, m in _DIGEST_MARKS_ET:
            t = et.replace(hour=h, minute=m, second=0, microsecond=0).timestamp()
            if now < t < best:
                best = t
    return best


def _cached_answer(ttl_sec: Optional[int] = None, max_keys: int = 64, mark=None):
    """Keeps an endpoint's answer per set of parameters: ttl_sec seconds, or (None) until the next refresh mark (`mark`: a
    function that gives it, instead of hh:07 / hh:37). Only one
    computation per key at a time — the others wait for it. When it fails (database asleep or over quota, Yahoo down) the
    last good answer is served, however old it is."""
    def deco(fn):
        store, locks, guard = {}, {}, threading.Lock()

        def fresh(key):
            hit = store.get(key)
            return hit if hit and time.time() < hit[0] else None

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            key = (args, tuple(sorted(kwargs.items())))
            hit = fresh(key)
            if hit:
                return hit[1]
            with guard:
                lock = locks.setdefault(key, threading.Lock())
            try:
                with lock:
                    hit = fresh(key)
                    if hit:
                        return hit[1]
                    try:
                        value = fn(*args, **kwargs)
                    except Exception as e:  # noqa: BLE001
                        stale = store.get(key)
                        if stale is None:
                            raise
                        print(f"[warn] {fn.__name__}: {type(e).__name__} — serving the last good answer")
                        return stale[1]
                    if len(store) >= max_keys:
                        store.clear()
                    store[key] = (time.time() + ttl_sec if ttl_sec else (mark or _next_refresh_mark)(), value)
                    return value
            finally:
                with guard:
                    locks.pop(key, None)
        return wrapper
    return deco


# Admin-only endpoints (analytics, debug): send header  X-Admin-Token: <ADMIN_TOKEN>.
# Without ADMIN_TOKEN set in Render these endpoints are switched off entirely.
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")


def require_admin(x_admin_token: Optional[str] = Header(default=None)):
    if not ADMIN_TOKEN or len(ADMIN_TOKEN) < 16:
        raise HTTPException(status_code=404, detail="not found")
    if not x_admin_token or not hmac.compare_digest(x_admin_token, ADMIN_TOKEN):
        raise HTTPException(status_code=404, detail="not found")   # 404, not 403: do not reveal the endpoint exists



# BRK.B / BF.B style class-share tickers: Yahoo (and the SEC/DB in this
# project) use a DASH ("BRK-B"), TradingView uses a DOT ("BRK.B"). Users
# type either, so every endpoint funnels the raw ticker through here first.
_CLASS_SHARE_DOT_RE = re.compile(r"^([A-Z]{1,5})\.([A-Z])$")


def _canon_ticker(raw: str) -> str:
    t = (raw or "").upper().strip()
    m = _CLASS_SHARE_DOT_RE.match(t)
    return f"{m.group(1)}-{m.group(2)}" if m else t


# v50 (security review 15.11.2026): the free Neon plan stops the database for the rest of the month after 5 GB of data read
# from it, and anybody could use that up from outside: one search request read 203 KB (measured), 240 requests a minute are
# allowed per address, so ~11 minutes of a simple loop from one computer would have finished November's last 0.54 GB.
# Each endpoint below now takes only the values the site really sends, and behind them is this limit: what the server reads
# from the database for visitors in one day (UTC), by db_meter's count. Past it, a public request gets no connection:
# _cached_answer serves the last good answer, anything else answers 503. Signed-in people's own data (watchlist, trades,
# alerts), the scheduler and the alert loop are not counted and never stopped.
# A normal day of the server is ~3 MB (usage.db, 12.11.2026). Worst case: 20 MB x 30 days = 0.6 GB of the 5 GB.
# More visitors one day -> raise PUBLIC_DB_BUDGET_MB in Render; /api/data-health shows today's count.
PUBLIC_DB_BUDGET_MB = float(os.environ.get("PUBLIC_DB_BUDGET_MB", "20") or 20)
# v64 (security review 18.11.2026): signed-in people's own data had no limit at all, and anybody can sign in with a free
# Google account — one account in a loop (240 requests a minute, each a connection, ~5-10 KB) would have used up
# November's last 0.5 GB in a few hours. Now: their own limit, together for all signed-in people, far above real use
# (a signed-in person all day ~1 MB). Worst case 30 MB x 30 days = 0.9 GB. The scheduler and the alert loop: never stopped.
PERSONAL_DB_BUDGET_MB = float(os.environ.get("PERSONAL_DB_BUDGET_MB", "30") or 30)
_ALWAYS_ALLOWED = ("server scheduler", "server alerts", "server breaking news")
_PERSONAL_SOURCES = ("server /api/auth", "server /api/watchlist", "server /api/trades", "server /api/alerts",
                     "server /api/push")
_BUDGET_EXEMPT = _ALWAYS_ALLOWED + _PERSONAL_SOURCES      # not counted in the visitors' budget
_budget_logged = {"at": 0.0}


class DatabaseBudgetReached(psycopg2.OperationalError):
    """Today's limit of database reads for visitors is used up (answered as 503, like a database that is down)."""


def _public_db_mb_today() -> float:
    return db_meter.bytes_today(skip=_BUDGET_EXEMPT) / 1e6


def _personal_db_mb_today() -> float:
    return (db_meter.bytes_today(skip=_ALWAYS_ALLOWED) - db_meter.bytes_today(skip=_BUDGET_EXEMPT)) / 1e6


def _budget_allows(source: str, used_mb: float, budget_mb: float,
                   personal_mb: float = 0.0, personal_budget_mb: float = float("inf")) -> bool:
    if source.startswith(_ALWAYS_ALLOWED):
        return True
    if source.startswith(_PERSONAL_SOURCES):
        return personal_mb < personal_budget_mb
    return used_mb < budget_mb


def get_conn():
    source = db_meter.current_source()
    personal = source.startswith(_PERSONAL_SOURCES)
    if not _budget_allows(source, 0.0 if personal else _public_db_mb_today(), PUBLIC_DB_BUDGET_MB,
                          _personal_db_mb_today() if personal else 0.0, PERSONAL_DB_BUDGET_MB):
        if time.time() - _budget_logged["at"] > 600:
            _budget_logged["at"] = time.time()
            which = (f"signed-in people's database reads passed {PERSONAL_DB_BUDGET_MB:.0f} MB" if personal else
                     f"visitors' database reads passed {PUBLIC_DB_BUDGET_MB:.0f} MB")
            print(f"[SECURITY WARNING] {which} today — those requests get the answers in memory or 503 until midnight UTC "
                  f"(last: {source})")
        raise DatabaseBudgetReached("daily database budget reached")
    # v35c: without a time limit a database that does not answer holds the request (and a server thread) for minutes
    conn = psycopg2.connect(DB_URL, connect_timeout=15)
    return conn


@app.exception_handler(psycopg2.OperationalError)
async def _database_unavailable(request: Request, exc):
    """v35c: the database is suspended or down (over a Neon quota, a restart). A clear 503 with the CORS header, so the page
    can say "not available right now"; an unhandled error reached the browser as a network failure."""
    print(f"[warn] database unavailable on {request.url.path}: {str(exc)[:160]}")
    return JSONResponse({"detail": "database unavailable"}, status_code=503, headers={"Retry-After": "60"})


@contextmanager
def db_cursor(dict_cursor: bool = False):
    """Guarantees the connection is always closed, even if the query
    raises. Every endpoint below used to open a connection and close it
    manually at the end of the function — meaning ANY exception mid-query
    (a bad value, a transient network blip to Postgres, etc.) skipped the
    close() call and leaked the connection. With the dashboard polling
    every 20-60s all day, that leak very plausibly accumulates until the
    connection pool is exhausted by evening — a strong candidate for why
    the evening scan (which also needs its own DB connection) has been
    failing while the morning scan works fine on a fresh/idle pool."""
    conn = get_conn()
    cur = None
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) if dict_cursor else conn.cursor()
        yield conn, cur
    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass
        try:
            conn.close()
        except Exception:
            pass


def _add_next_report_columns(cur):
    # v35e: the scanner fills them; here too, so the stock page's question works before its first run
    cur.execute("ALTER TABLE IF EXISTS stock_estimates ADD COLUMN IF NOT EXISTS next_report DATE;")
    cur.execute("ALTER TABLE IF EXISTS stock_estimates ADD COLUMN IF NOT EXISTS next_report_est BOOLEAN;")


def _sanitize_legacy_earnings(cur):
    """The scanner owns earnings_calendar, but it only runs on a schedule. Doing
    the same one-time cleanup here removes the wrong (unverifiable, previous-
    quarter) revenue/EPS values the moment the API is redeployed. Idempotent."""
    cur.execute("SELECT to_regclass('earnings_calendar')")
    if cur.fetchone()[0] is None:
        return
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS revenue_period_end DATE;")
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS eps_source_date DATE;")
    # v27: options-implied move (the scanner's refresh_implied_moves fills it) — here too, so the SELECT below
    # works before the first scanner run
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS implied_move_pct REAL;")
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS implied_move_expiry DATE;")
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS implied_move_at TIMESTAMPTZ;")
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS company_name TEXT;")   # v27: Nasdaq's name
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS eps_from_release BOOLEAN DEFAULT FALSE;")   # v33
    cur.execute("""UPDATE earnings_calendar SET revenue_actual = NULL, revenue_surprise_pct = NULL
                   WHERE revenue_actual IS NOT NULL AND revenue_period_end IS NULL;""")
    cur.execute("""UPDATE earnings_calendar SET eps_actual = NULL, eps_estimate = NULL, surprise_pct = NULL
                   WHERE (eps_actual IS NOT NULL OR eps_estimate IS NOT NULL) AND eps_source_date IS NULL;""")


def init_db():
    """Create tables if they don't exist yet."""
    conn = get_conn()
    cur = conn.cursor()
    try:
        _sanitize_legacy_earnings(cur)
        _add_next_report_columns(cur)
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"[warn] init_db: legacy earnings cleanup skipped: {e}")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS scanned_stocks (
            id SERIAL PRIMARY KEY,
            ticker TEXT NOT NULL,
            trigger_text_he TEXT,
            trigger_text_en TEXT,
            swing_score INTEGER,
            entry_price REAL,
            support_level REAL,
            resistance_targets TEXT,
            social_volume_spike_pct REAL,
            ai_summary_he TEXT,
            ai_summary_en TEXT,
            market_cap REAL,
            avg_volume_20d REAL,
            breakout_volume_pct REAL,
            exchange TEXT,
            change_pct REAL,
            timestamp TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS macro_news (
            id SERIAL PRIMARY KEY,
            category_tag TEXT NOT NULL,
            summary_he TEXT,
            summary_en TEXT,
            impact_level TEXT,
            source_url TEXT,
            timestamp TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS ui_strings (
            string_key TEXT PRIMARY KEY,
            he TEXT NOT NULL,
            en TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS analytics_events (
            id SERIAL PRIMARY KEY,
            event_type TEXT NOT NULL,
            entity_id TEXT,
            session_id TEXT,
            timestamp TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS universe_movers (
            ticker TEXT PRIMARY KEY,
            change_pct REAL,
            close_price REAL,
            timestamp TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS watchlist (
            ticker TEXT PRIMARY KEY,
            added_at TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            google_sub TEXT UNIQUE NOT NULL,
            email TEXT NOT NULL,
            name TEXT,
            picture TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            last_login TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS sec_cik_cache (
            ticker TEXT PRIMARY KEY,
            cik10 TEXT NOT NULL,
            updated_at TIMESTAMPTZ DEFAULT NOW()
        );
    """)
    # Patches an already-deployed table that predates this column
    # (CREATE TABLE IF NOT EXISTS above is a no-op once the table exists).
    # Watchlist becomes per-user: old rows keep user_id NULL until the first
    # person signs in and claims them (see auth_google). Primary key moves
    # from (ticker) to a unique (user_id, ticker).
    cur.execute("ALTER TABLE watchlist ADD COLUMN IF NOT EXISTS user_id INTEGER;")
    cur.execute("ALTER TABLE watchlist DROP CONSTRAINT IF EXISTS watchlist_pkey;")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS watchlist_user_ticker_uq ON watchlist (user_id, ticker);")
    cur.execute("ALTER TABLE universe_movers ADD COLUMN IF NOT EXISTS in_sp500 BOOLEAN DEFAULT FALSE;")
    cur.execute("ALTER TABLE universe_movers ADD COLUMN IF NOT EXISTS in_nasdaq100 BOOLEAN DEFAULT FALSE;")
    cur.execute("ALTER TABLE universe_movers ADD COLUMN IF NOT EXISTS market_cap REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS change_pct REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sma50 REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sma150 REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sma200 REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS trend_stage TEXT;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS atr_value REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS atr_pct REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS rs_rating INTEGER;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS pattern_type TEXT;")
    # Demo-portfolio simulation outcomes (computed by the scanner: pipeline_a_scanner.backfill_sim_outcomes)
    for _col, _typ in (("sim_stop", "REAL"), ("sim_target", "REAL"), ("sim_exit_reason", "TEXT"),
                       ("sim_exit_price", "REAL"), ("sim_exit_days", "INTEGER"), ("sim_exit_date", "DATE"),
                       ("sim_exit_return", "REAL")):
        cur.execute(f"ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS {_col} {_typ};")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS forward_return_10d REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS forward_return_20d REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS days_to_earnings INTEGER;")
    # v18d: real article URL behind a Google News link (filled by the news pipeline / on first preview) — news_links.py
    cur.execute("ALTER TABLE IF EXISTS macro_news ADD COLUMN IF NOT EXISTS article_url TEXT;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sector TEXT;")   # v19 sector filter
    cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 0;")   # v38 sign out other devices
    # v34: the two largest tables had no index on what every page asks for, so each read went through the whole table
    cur.execute('CREATE INDEX IF NOT EXISTS scanned_stocks_ticker_ts ON scanned_stocks (ticker, "timestamp" DESC);')
    cur.execute('CREATE INDEX IF NOT EXISTS scanned_stocks_ts ON scanned_stocks ("timestamp" DESC);')
    cur.execute('CREATE INDEX IF NOT EXISTS macro_news_ts ON macro_news ("timestamp" DESC);')
    cur.execute("CREATE INDEX IF NOT EXISTS macro_news_article_url ON macro_news (article_url);")
    push_alerts.ensure_tables(cur)                                                     # v19 alerts
    fundlib.ensure_table(cur)                                                          # v21 stored fundamentals
    try:                                  # v39: the daily summary reads it before the job's first run; without the file, no section
        import analyst_ratings
        analyst_ratings.ensure_table(cur)
    except ImportError:
        pass
    # v24: the person's own trades — open ones are "my portfolio", closed ones the trade journal
    cur.execute("""CREATE TABLE IF NOT EXISTS trades (
        id SERIAL PRIMARY KEY,
        user_id INTEGER NOT NULL,
        ticker TEXT NOT NULL,
        side TEXT NOT NULL DEFAULT 'long' CHECK (side IN ('long', 'short')),
        opened_on DATE NOT NULL,
        entry_price REAL NOT NULL,
        shares REAL NOT NULL,
        stop REAL, target REAL,
        setup TEXT, note TEXT,
        closed_on DATE, exit_price REAL,
        fees REAL DEFAULT 0,
        created_at TIMESTAMPTZ DEFAULT NOW(), updated_at TIMESTAMPTZ DEFAULT NOW())""")
    cur.execute("CREATE INDEX IF NOT EXISTS trades_user ON trades (user_id)")
    conn.commit()
    cur.close()
    conn.close()


# ------------------------------------------------------------------
# Accounts: "Sign in with Google" -> our own session token.
# The browser gets a Google credential, we verify it with Google's public
# keys, find/create the user row, and hand back a signed token (90 days, renewed on each visit)
# that the browser sends as "Authorization: Bearer <token>". No cookies,
# so it works across vercel.app / onrender.com and later a custom domain.
# Render env vars: JWT_SECRET (required, long random string) and optionally
# GOOGLE_CLIENT_ID (defaults to the project's public client ID below).
# ------------------------------------------------------------------
GOOGLE_CLIENT_ID = os.environ.get(
    "GOOGLE_CLIENT_ID",
    "99592999743-akoj9qjfku8l6uio597m4dl08shi0onv.apps.googleusercontent.com",
)
JWT_SECRET = os.environ.get("JWT_SECRET", "")
JWT_TTL_DAYS = 90
if JWT_SECRET and len(JWT_SECRET) < 32:
    print("[SECURITY WARNING] JWT_SECRET is shorter than 32 characters — replace it with a long random string in Render.")


def _auth_ready() -> bool:
    return bool(JWT_SECRET) and pyjwt is not None and google_id_token is not None


def _issue_token(user_id: int, version: int = 0) -> str:
    now = dt.now(timezone.utc)
    return pyjwt.encode(
        {"sub": str(user_id), "tv": int(version or 0), "iat": int(now.timestamp()),
         "exp": int((now + timedelta(days=JWT_TTL_DAYS)).timestamp())},
        JWT_SECRET, algorithm="HS256",
    )


# v38: a token used to be good until it expired, whatever happened: a device left signed in (a computer at work) or a
# deleted account kept working for up to 90 days, and the only way out was a new JWT_SECRET, signing everybody out.
# Now each token carries the account's token_version ("tv"; tokens from before v38 = 0). "Sign out other devices" adds
# one, and every older token stops working. The version is kept here for TOKEN_CHECK_SEC: a signed-in page asks the
# database at most once in that time per person, and its own answer comes from the database anyway.
TOKEN_CHECK_SEC = 300
_token_versions: dict = {}           # user id -> (token_version, or None = no such account; when read)
_token_lock = threading.Lock()


def _token_version(user_id: int) -> Optional[int]:
    now = time.time()
    with _token_lock:
        hit = _token_versions.get(user_id)
    if hit and now - hit[1] < TOKEN_CHECK_SEC:
        return hit[0]
    with db_cursor() as (conn, cur):
        cur.execute("SELECT token_version FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
    version = int(row[0] or 0) if row else None
    _remember_token_version(user_id, version)
    return version


def _remember_token_version(user_id: int, version: Optional[int]) -> None:
    with _token_lock:
        if len(_token_versions) > 10000:
            _token_versions.clear()
        _token_versions[user_id] = (version, time.time())


def current_user_id(authorization: Optional[str] = Header(default=None)) -> int:
    """FastAPI dependency: the signed-in user's id, or 401 (bad or expired token, signed out by "other devices", no account)."""
    if not _auth_ready():
        raise HTTPException(status_code=503, detail="auth is not configured on the server")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="login required")
    try:
        payload = pyjwt.decode(authorization[7:].strip(), JWT_SECRET, algorithms=["HS256"])
        user_id, version = int(payload["sub"]), int(payload.get("tv") or 0)
    except Exception:
        raise HTTPException(status_code=401, detail="invalid or expired token")
    current = _token_version(user_id)
    if current is None:
        raise HTTPException(status_code=401, detail="user not found")
    if version != current:
        raise HTTPException(status_code=401, detail="signed out on this device")
    _check_user_rate(user_id)
    return user_id


# v64 (security review 18.11.2026): the limits per address do not stop one account used from many addresses, and every
# request of a signed-in person reaches the database (and some, Yahoo — see _per_user_answer). The site itself sends a few
# a minute (a page load ~6, a refresh every 5 minutes); these are far above that.
USER_REQ_PER_MIN = 60
USER_REQ_PER_DAY = 3000
_user_day = {"day": None, "n": {}}


def _check_user_rate(user_id: int) -> None:
    if _rate_limited("user", f"u{user_id}", USER_REQ_PER_MIN, 60):
        raise HTTPException(status_code=429, detail="too many requests — slow down", headers={"Retry-After": "60"})
    today = dt.now(timezone.utc).date()
    with _rl_lock:
        if _user_day["day"] != today:
            _user_day["day"], _user_day["n"] = today, {}
        n = _user_day["n"][user_id] = _user_day["n"].get(user_id, 0) + 1
    if n > USER_REQ_PER_DAY:
        if n == USER_REQ_PER_DAY + 1:
            print(f"[SECURITY WARNING] account {user_id} passed {USER_REQ_PER_DAY} requests today — refused until midnight UTC")
        raise HTTPException(status_code=429, detail="daily limit reached — try again tomorrow")


class GoogleLogin(BaseModel):
    credential: str


@app.post("/api/auth/google")
def auth_google(body: GoogleLogin):
    if not _auth_ready():
        raise HTTPException(status_code=503, detail="auth is not configured on the server")
    try:
        info = google_id_token.verify_oauth2_token(
            body.credential, google_requests.Request(), GOOGLE_CLIENT_ID, clock_skew_in_seconds=10,
        )
    except Exception as e:
        print(f"[warn] google credential rejected: {e}")
        raise HTTPException(status_code=401, detail="invalid Google credential")
    if not info.get("email_verified"):
        raise HTTPException(status_code=401, detail="Google email is not verified")

    sub = info["sub"]
    email = info.get("email") or ""
    name = info.get("name") or email
    picture = info.get("picture")
    with db_cursor(dict_cursor=True) as (conn, cur):
        cur.execute("SELECT COUNT(*) AS n FROM users")
        is_first_user = cur.fetchone()["n"] == 0
        cur.execute(
            """INSERT INTO users (google_sub, email, name, picture) VALUES (%s, %s, %s, %s)
               ON CONFLICT (google_sub) DO UPDATE
                 SET email = EXCLUDED.email, name = EXCLUDED.name,
                     picture = EXCLUDED.picture, last_login = NOW()
               RETURNING id, token_version""",
            (sub, email, name, picture),
        )
        row = cur.fetchone()
        user_id, version = row["id"], row["token_version"] or 0
        if is_first_user:
            # The very first account (the owner) inherits the old shared watchlist.
            cur.execute("UPDATE watchlist SET user_id = %s WHERE user_id IS NULL", (user_id,))
        conn.commit()
    _remember_token_version(user_id, version)
    return {"token": _issue_token(user_id, version),
            "user": {"id": user_id, "email": email, "name": name, "picture": picture}}


@app.post("/api/auth/refresh")
def auth_refresh(user_id: int = Depends(current_user_id)):
    """Swap a still-valid token for a fresh one (called on every page load). current_user_id has just checked the
    account and its token version (from memory or the database), so this needs no query of its own."""
    return {"token": _issue_token(user_id, _token_version(user_id))}


@app.post("/api/auth/logout-others")
def auth_logout_others(user_id: int = Depends(current_user_id)):
    """v38: every other device signed in to this account is signed out at once; this one gets a new token."""
    with db_cursor() as (conn, cur):
        cur.execute("UPDATE users SET token_version = COALESCE(token_version, 0) + 1 WHERE id = %s RETURNING token_version",
                    (user_id,))
        row = cur.fetchone()
        conn.commit()
    if not row:
        raise HTTPException(status_code=401, detail="user not found")
    _remember_token_version(user_id, row[0])
    return {"token": _issue_token(user_id, row[0])}


@app.get("/api/auth/me")
def auth_me(user_id: int = Depends(current_user_id)):
    with db_cursor(dict_cursor=True) as (conn, cur):
        cur.execute("SELECT id, email, name, picture FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="user not found")
    return dict(row)


@app.get("/api/auth/export")
def auth_export(user_id: int = Depends(current_user_id)):
    """Everything the site stores about the signed-in user (privacy: right of access)."""
    with db_cursor(dict_cursor=True) as (conn, cur):
        cur.execute("SELECT id, email, name, picture, created_at, last_login FROM users WHERE id = %s", (user_id,))
        u = cur.fetchone()
        if not u:
            raise HTTPException(status_code=401, detail="user not found")
        cur.execute("SELECT ticker, added_at FROM watchlist WHERE user_id = %s ORDER BY added_at", (user_id,))
        wl = [dict(r) for r in cur.fetchall()]
        cur.execute("""SELECT ticker, direction, price, created_at, triggered_at, triggered_price FROM price_alerts
                       WHERE user_id = %s ORDER BY created_at""", (user_id,))
        alerts = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT created_at, lang, watch_signals FROM push_subscriptions WHERE user_id = %s", (user_id,))
        devices = [dict(r) for r in cur.fetchall()]
        cur.execute("""SELECT ticker, side, opened_on, entry_price, shares, stop, target, setup, note, closed_on,
                              exit_price, fees, created_at FROM trades WHERE user_id = %s ORDER BY opened_on, id""", (user_id,))
        trades = [dict(r) for r in cur.fetchall()]                                       # v24
        cur.execute("""SELECT sent_at, kind, title, body, result FROM push_sent WHERE user_id = %s
                       ORDER BY sent_at DESC LIMIT 500""", (user_id,))
        sent = [dict(r) for r in cur.fetchall()]                                         # v80s
    return {"user": dict(u), "watchlist": wl, "price_alerts": alerts, "notification_devices": devices, "trades": trades,
            "notifications_sent": sent,
            "note": "Anonymous usage statistics are currently not linked to your account and are not included."}


@app.delete("/api/auth/me")
def auth_delete_me(user_id: int = Depends(current_user_id)):
    """Permanently delete the account and its personal data (privacy: right to erasure)."""
    with db_cursor() as (conn, cur):
        cur.execute("DELETE FROM watchlist WHERE user_id = %s", (user_id,))
        for table in ("push_subscriptions", "price_alerts", "push_log", "push_sent", "trades"):   # v19 alerts, v24 trades, v80s (fixed names)
            cur.execute(f"DELETE FROM {table} WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM users WHERE id = %s", (user_id,))
        conn.commit()
    _remember_token_version(user_id, None)          # v38: its tokens stop working at once, on every device
    return {"deleted": True}


# Initialize DB tables on startup
try:
    init_db()
except Exception as e:
    print(f"DB init warning: {e}")

# Pre-build the economic calendar in the background so the first visitor
# does not wait for the government calendars + FRED downloads.
try:
    econ_calendar.warm_up(get_conn)
except Exception as e:
    print(f"Econ calendar warm-up skipped: {e}")

# Built-in scheduler (needs GITHUB_DISPATCH_TOKEN in Render; otherwise it stays off).
try:
    scheduler.start(get_conn)
except Exception as e:
    print(f"Scheduler not started: {e}")


STOCKS_REREAD_SEC = 6 * 3600
_stocks_last: dict = {}      # limit -> (time of the newest scan, when read, the answer)


STOCKS_LIMITS = (25, 60, 150, 300)        # v50: 300 different limits were 300 different database reads; the site asks for 150


def _deal_stocks(cur) -> List[str]:
    """v103: stocks whose price is pinned by a cash buyout (the scanner's save_deal_stocks). Their results of the last 45
    days are not shown. [] when it cannot be read."""
    try:
        cur.execute("SAVEPOINT deal_stocks")
        try:
            cur.execute("SELECT payload FROM econ_snapshots WHERE skey = 'deal-stocks'")
            row = cur.fetchone()
            cur.execute("RELEASE SAVEPOINT deal_stocks")
        except Exception:
            cur.execute("ROLLBACK TO SAVEPOINT deal_stocks")
            raise
        return sorted((json.loads(row["payload"]) if row else {}).get("tickers") or {})
    except Exception as e:  # noqa: BLE001
        print(f"[warn] cash-buyout list not read: {type(e).__name__}: {e}")
        return []


@app.get("/api/stocks")
def get_stocks_endpoint(limit: int = Query(default=25, ge=1, le=300)):   # v27: le 100 -> 300 (the scan covers ~2,000 stocks now)
    return get_stocks(min(c for c in STOCKS_LIMITS if c >= limit))[:limit]


@_cached_answer(max_keys=12)
def get_stocks(limit: int = 25):
    """One row per ticker (its most recent signal), not one row per scan
    run. The scan runs twice a day and INSERTs a fresh row for every match
    without deduping — a stock that keeps re-qualifying (e.g. a strong
    Stage-2 leader firing the same pattern run after run) used to eat a
    new slot every single time, crowding real variety out of a 60-row
    window that's well under one day's worth of raw scan output. DISTINCT
    ON collapses that to each ticker's latest signal. repeat_count_14d
    tells the frontend (and the user) how many times that ticker has
    actually shown up in the last 14 days, so repetition is visible
    instead of just felt."""
    with db_cursor(dict_cursor=True) as (conn, cur):
        # v35: 225 KB from the database for 150 rows, and a new scan comes only a few times a day: read again only after one
        # (or after STOCKS_REREAD_SEC, for the results added to older rows). Data leaving Neon is limited: see _recent_key_events.
        cur.execute("SELECT MAX(timestamp) AS t FROM scanned_stocks")
        newest = cur.fetchone()["t"]
        prev = _stocks_last.get(limit)
        if prev and prev[0] == newest and time.time() - prev[1] < STOCKS_REREAD_SEC:
            return prev[2]
        deals = _deal_stocks(cur)          # v103
        cur.execute(
            """
            SELECT s.*, COALESCE(rc.repeat_count_14d, 1) AS repeat_count_14d
            FROM (
                SELECT DISTINCT ON (ticker) *
                FROM scanned_stocks
                WHERE timestamp >= NOW() - INTERVAL '45 days' AND NOT (ticker = ANY(%s))
                ORDER BY ticker, timestamp DESC
            ) s
            LEFT JOIN (
                SELECT ticker, COUNT(*) AS repeat_count_14d
                FROM scanned_stocks
                WHERE timestamp >= NOW() - INTERVAL '14 days'
                GROUP BY ticker
            ) rc ON rc.ticker = s.ticker
            ORDER BY s.timestamp DESC
            LIMIT %s
            """,
            (deals, limit),
        )
        rows = cur.fetchall()
    sp = _sp500_map_nowait()
    result = []
    for r in rows:
        d = dict(r)
        # v19 sector filter: the scanner saves Yahoo's sector from now on; older rows (and any gap) take the S&P 500
        # list's GICS sector. One naming for both, so the site's filter has 11 sectors, not two spellings of each.
        d["sector"] = _norm_sector(d.get("sector") or (sp.get(d.get("ticker")) or {}).get("sector"))
        try:
            d["resistance_targets"] = json.loads(d["resistance_targets"] or "[]")
        except (json.JSONDecodeError, TypeError):
            d["resistance_targets"] = []
        result.append(d)
    if len(_stocks_last) >= 12:
        _stocks_last.clear()
    _stocks_last[limit] = (newest, time.time(), result)
    return result


@app.get("/api/backtest/patterns")
@_cached_answer(max_keys=2)
def get_backtest_patterns():
    """Distinct pattern types that have at least one resolved (10d) signal —
    for populating the pattern picker on the backtest page."""
    with db_cursor(dict_cursor=True) as (conn, cur):
        cur.execute(
            """
            SELECT DISTINCT pattern_type FROM scanned_stocks
            WHERE pattern_type IS NOT NULL AND forward_return_10d IS NOT NULL AND timestamp >= %s
            ORDER BY pattern_type
            """, (STATS_SINCE,)
        )
        rows = cur.fetchall()
    return [r["pattern_type"] for r in rows]


# ------------------------------------------------------------------
# Backtest helpers (v12).
#
# Why the old backtest looked absurd (11,662 "signals", max drawdown -100%,
# a win rate of 32.8% next to a positive average, "null%" cells):
#   1. The scanner stores EVERY match of EVERY run (twice a day, whole
#      universe) — the same ticker/pattern is re-inserted on each run, and
#      thousands of signals share the same couple of dates. Counting them all
#      treats one market day as thousands of independent observations.
#   2. The equity curve multiplied 10% of capital through EVERY signal one
#      after another: ~11.6k overlapping trades = ~1,100x the account at
#      risk, so ordinary losing days compounded straight to zero.
#   3. A NaN forward return (Postgres sorts NaN ABOVE every number, so
#      "NaN > 0" is TRUE) counted as a win in /api/pattern-stats and turned
#      AVG() into NaN, which JSON renders as null -> "null%".
# Fixes: only INDEPENDENT signals are counted (same ticker+pattern is counted
# once per holding period), the curve is built from equal-weight DAILY COHORTS
# (each day deploys 1/horizon of capital, like a real overlapping portfolio),
# NaN is excluded everywhere, and the response reports how thin the sample
# really is.
# ------------------------------------------------------------------
BACKTEST_COOLDOWN_DAYS = {10: 14, 20: 28}   # calendar days ~ 10 / 20 trading days
# v27 (owner, 2.11.2026): the statistics (backtest page, win-rate badges, demo portfolio, "what happened before")
# count only scan results from the v27 rules on — the quality gate, first-breakout-only, etc. The older results were
# measured (HISTORY §27.3כט) and mostly describe rules that no longer exist; they stay in the table, just not counted.
STATS_SINCE = "2026-11-03"


def _finite_float(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _independent_signals(rows, horizon):
    """rows: oldest first, each with ticker/pattern_type/timestamp/fwd_return.
    Keeps a signal only if the same ticker+pattern was not already counted
    within the holding period. Drops NaN/non-numeric returns."""
    cooldown = timedelta(days=BACKTEST_COOLDOWN_DAYS[horizon])
    last_kept = {}
    out = []
    for r in rows:
        ret = _finite_float(r["fwd_return"])
        if ret is None:
            continue
        key = (r["ticker"], r["pattern_type"])
        prev = last_kept.get(key)
        if prev is not None and r["timestamp"] - prev < cooldown:
            continue
        last_kept[key] = r["timestamp"]
        item = dict(r)
        item["fwd_return"] = ret
        out.append(item)
    return out


def _median(vals):
    v = sorted(vals)
    n = len(v)
    if n == 0:
        return None
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


# ------------------------------------------------------------------
# v81 (owner, 3.12.2026): every scan result next to the S&P 500 over the same days.
# A raw return says little on its own: in 3-17.11 the scans averaged -4.1% after 10 days, but SPY fell -3.4% over the
# same days, so against the market they were roughly even (-0.7%) and some patterns beat it clearly (HISTORY §27.3קח).
#   spy return : SPY close of the scan day -> SPY close `horizon` trading days later (the same bars the stock's
#                forward return counts: the scanner takes closes.iloc[horizon] from the scan day's own bar)
#   regime     : on the trading day BEFORE the scan (known at scan time), SPY close above / below its 50-day average
# SPY's daily closes come from Yahoo and are kept in memory (no database). If Yahoo does not answer, the answer simply
# has no comparison (the fields are null) and the page shows the old numbers only.
# ------------------------------------------------------------------
SPY_REGIME_DAYS = 50
_SPY_CACHE_SEC = 6 * 3600
_spy_cache = {"closes": None, "ts": 0.0}
_spy_lock = threading.Lock()


def _spy_closes():
    """[(date, close), ...] oldest first, SPY daily closes for ~2 years, or None."""
    c = _spy_cache
    if c["closes"] is not None and time.time() - c["ts"] < _SPY_CACHE_SEC:
        return c["closes"]
    with _spy_lock:
        if c["closes"] is not None and time.time() - c["ts"] < _SPY_CACHE_SEC:
            return c["closes"]
        try:
            hist = yf.Ticker("SPY").history(period="2y", interval="1d", auto_adjust=False)
            closes = hist["Close"].dropna()
            out = [(d.date(), float(v)) for d, v in closes.items() if math.isfinite(float(v))]
            now_et = dt.now(_EM_NY)
            # today's bar is not a closed day before the close (the same rule as the event history)
            if out and out[-1][0] == now_et.date() and (now_et.hour, now_et.minute) < (16, 5):
                out = out[:-1]
            if len(out) < SPY_REGIME_DAYS + 20:
                raise ValueError(f"only {len(out)} SPY closes")
            c.update(closes=out, ts=time.time())
        except Exception as e:
            print(f"[warn] SPY closes for the S&P comparison: {type(e).__name__}: {e}")
            if c["closes"] is None:
                return None
            c["ts"] = time.time() - _SPY_CACHE_SEC + 600   # keep the old copy, try again in 10 minutes
        return c["closes"]


def spy_context(day, horizon, closes):
    """(spy_return_pct or None, regime 'above'/'below' or None) for a scan made on `day` (a date).
    closes: [(date, close), ...] oldest first."""
    if not closes:
        return None, None
    import bisect
    dates = [d for d, _ in closes]
    i = bisect.bisect_left(dates, day)
    spy_ret = None
    if i < len(dates) and dates[i] == day and i + horizon < len(dates):
        spy_ret = round((closes[i + horizon][1] / closes[i][1] - 1) * 100, 2)
    regime = None
    if i >= SPY_REGIME_DAYS:   # i = index of the scan day (or of the first day after it): the day before is i - 1
        prior = [v for _, v in closes[i - SPY_REGIME_DAYS:i]]
        regime = "above" if prior[-1] > sum(prior) / len(prior) else "below"
    return spy_ret, regime


def _scan_day(ts):
    """The New York calendar day of a scan timestamp."""
    try:
        return ts.astimezone(_EM_NY).date() if getattr(ts, "tzinfo", None) else ts.date()
    except Exception:
        return ts.date()


def vs_spy_summary(items):
    """items: [{"ret": float, "spy": float or None}, ...] -> n with SPY, SPY average, average and median of
    (ret - spy), and the share that beat SPY. Nones when no item has SPY."""
    pairs = [(it["ret"], it["spy"]) for it in items if it.get("spy") is not None]
    if not pairs:
        return {"spy_n": 0, "spy_avg": None, "vs_spy_avg": None, "vs_spy_median": None, "beat_spy": None}
    rel = [r - s for r, s in pairs]
    return {"spy_n": len(pairs),
            "spy_avg": round(sum(s for _, s in pairs) / len(pairs), 2),
            "vs_spy_avg": round(sum(rel) / len(rel), 2),
            "vs_spy_median": round(_median(rel), 2),
            "beat_spy": round(100 * sum(1 for x in rel if x > 0) / len(rel), 1)}


@app.get("/api/backtest")
def get_backtest_endpoint(pattern: str = Query(default="all", max_length=60), horizon: int = Query(default=10)):
    # v50: only "all" or a pattern from the picker's own list (already in memory) reaches the database. Any other text
    # used to be a new database query each time.
    if horizon not in (10, 20):
        raise HTTPException(status_code=400, detail="horizon must be 10 or 20")
    if pattern != "all" and pattern not in get_backtest_patterns():
        raise HTTPException(status_code=404, detail="unknown pattern")
    return get_backtest(pattern, horizon)


@_cached_answer(max_keys=64)
def get_backtest(pattern: str = "all", horizon: int = 10):
    """Backtest over our own scan history, built ONLY from independent signals
    (see the note above): win rate, average/median return, and a cohort-based
    equity curve + drawdown, an RS-rating breakdown, period breakdowns, and the
    list of signals behind the numbers. `sample` says how much history there
    really is — a handful of scan days is a snapshot of one market regime, not
    statistical evidence.

    horizon must be 10 or 20 (trading days)."""
    if horizon not in (10, 20):
        raise HTTPException(status_code=400, detail="horizon must be 10 or 20")
    return_col = f"forward_return_{horizon}d"

    with db_cursor(dict_cursor=True) as (conn, cur):
        base = f"""
            SELECT ticker, timestamp, pattern_type, rs_rating, entry_price, {return_col} AS fwd_return
            FROM scanned_stocks
            WHERE pattern_type IS NOT NULL AND {return_col} IS NOT NULL AND {return_col} <> 'NaN' AND timestamp >= %s
        """
        if pattern and pattern != "all":
            cur.execute(base + " AND pattern_type = %s ORDER BY timestamp ASC", (STATS_SINCE, pattern))
        else:
            cur.execute(base + " ORDER BY timestamp ASC", (STATS_SINCE,))
        raw_rows = cur.fetchall()

    rows = _independent_signals(raw_rows, horizon)
    spy_closes = _spy_closes() if rows else None
    for r in rows:
        r["spy"], r["regime"] = spy_context(_scan_day(r["timestamp"]), horizon, spy_closes)
    empty = {
        "pattern": pattern, "horizon": horizon, "n": 0, "n_raw": len(raw_rows),
        "win_rate": None, "avg_return": None, "median_return": None, "max_drawdown": None,
        "equity_curve": [], "rs_breakdown": [], "signals": [],
        "sample": {"signals_raw": len(raw_rows), "signals_independent": 0, "distinct_days": 0,
                   "distinct_tickers": 0, "first_date": None, "last_date": None, "thin": True},
    }
    if not rows:
        return empty

    returns = [r["fwd_return"] for r in rows]
    n = len(rows)
    wins = [x for x in returns if x > 0]
    losses = [x for x in returns if x <= 0]
    win_rate = round(100 * len(wins) / n, 1)
    avg_return = round(sum(returns) / n, 2)
    median_return = round(_median(returns), 2)
    avg_win = round(sum(wins) / len(wins), 2) if wins else None
    avg_loss = round(sum(losses) / len(losses), 2) if losses else None
    gross_loss = abs(sum(losses))
    profit_factor = round(sum(wins) / gross_loss, 2) if gross_loss > 0 else None
    extreme = sum(1 for x in returns if abs(x) >= 50)   # likely splits / data errors / one-off events

    # Equity curve from equal-weight DAILY COHORTS: every scan day is one
    # basket (the average of that day's independent signals) that gets
    # 1/horizon of the account, so at most `horizon` baskets overlap — a
    # portfolio that could actually be run, unlike one "trade" per signal.
    by_day = {}
    for r in rows:
        by_day.setdefault(r["timestamp"].strftime("%Y-%m-%d"), []).append(r["fwd_return"])
    equity, peak, max_dd = 1.0, 1.0, 0.0
    equity_curve = []
    for day in sorted(by_day):
        vals = by_day[day]
        equity *= 1 + (sum(vals) / len(vals) / 100) / horizon
        peak = max(peak, equity)
        max_dd = min(max_dd, (equity - peak) / peak * 100)
        equity_curve.append({"date": day, "equity": round(equity, 4), "n": len(vals)})

    bucket_rows = {"80+": [], "50-79": [], "under_50": []}
    for r in rows:
        rs = r["rs_rating"]
        if rs is None:
            continue
        (bucket_rows["80+"] if rs >= 80 else bucket_rows["50-79"] if rs >= 50 else bucket_rows["under_50"]).append(r)
    rs_breakdown = []
    for label, items in bucket_rows.items():
        if items:
            rets = [x["fwd_return"] for x in items]
            vs = vs_spy_summary([{"ret": x["fwd_return"], "spy": x["spy"]} for x in items])
            rs_breakdown.append({
                "rs_bucket": label, "n": len(rets),
                "win_rate": round(100 * sum(1 for p in rets if p > 0) / len(rets), 1),
                "avg_return": round(sum(rets) / len(rets), 2),
                "vs_spy_avg": vs["vs_spy_avg"], "beat_spy": vs["beat_spy"],
            })

    # v81: against the S&P 500, overall and by the market's state on the scan day
    vs_all = vs_spy_summary([{"ret": r["fwd_return"], "spy": r["spy"]} for r in rows])
    regime_breakdown = []
    for regime in ("above", "below"):
        items = [r for r in rows if r["regime"] == regime]
        vs = vs_spy_summary([{"ret": r["fwd_return"], "spy": r["spy"]} for r in items])
        regime_breakdown.append({
            "regime": regime, "n": len(items),
            "avg_return": round(sum(r["fwd_return"] for r in items) / len(items), 2) if items else None,
            "vs_spy_avg": vs["vs_spy_avg"], "beat_spy": vs["beat_spy"],
        })

    def _period_breakdown(period_key_fn):
        buckets = {}
        for r in rows:
            buckets.setdefault(period_key_fn(r["timestamp"]), []).append(r["fwd_return"])
        return [{
            "period": key, "n": len(v),
            "win_rate": round(100 * sum(1 for p in v if p > 0) / len(v), 1),
            "avg_return": round(sum(v) / len(v), 2),
        } for key, v in sorted(buckets.items())]

    signals = [{
        "ticker": r["ticker"], "date": r["timestamp"].strftime("%Y-%m-%d"),
        "pattern_type": r["pattern_type"], "rs_rating": r["rs_rating"],
        "entry_price": r["entry_price"], "return": round(r["fwd_return"], 2),
        "vs_spy": round(r["fwd_return"] - r["spy"], 2) if r["spy"] is not None else None,
    } for r in rows]
    signals.reverse()   # newest first for the table (the curve above is chronological)

    distinct_days = len(by_day)
    return {
        "pattern": pattern, "horizon": horizon,
        "n": n, "n_raw": len(raw_rows),
        "win_rate": win_rate, "avg_return": avg_return, "median_return": median_return,
        "avg_win": avg_win, "avg_loss": avg_loss, "profit_factor": profit_factor,
        "extreme_returns": extreme,
        "max_drawdown": round(max_dd, 2),
        "equity_curve": equity_curve,
        "equity_method": "daily_cohorts",
        "rs_breakdown": rs_breakdown,
        "spy_n": vs_all["spy_n"], "spy_avg": vs_all["spy_avg"], "vs_spy_avg": vs_all["vs_spy_avg"],
        "vs_spy_median": vs_all["vs_spy_median"], "beat_spy": vs_all["beat_spy"],
        "regime_breakdown": regime_breakdown if spy_closes else [],
        "monthly_breakdown": _period_breakdown(lambda ts: ts.strftime("%Y-%m")),
        "quarterly_breakdown": _period_breakdown(lambda ts: f"{ts.year}-Q{(ts.month-1)//3+1}"),
        "signals": signals,
        "sample": {
            "signals_raw": len(raw_rows), "signals_independent": n,
            "distinct_days": distinct_days,
            "distinct_tickers": len({r["ticker"] for r in rows}),
            "first_date": min(by_day), "last_date": max(by_day),
            "thin": distinct_days < 20 or n < 100,
        },
    }


# ------------------------------------------------------------------
# Demo portfolio (v12): the "historical test" as a paper-trading account.
#
# Rules (the stop / target / time outcome of every signal is computed by the
# scanner, which has the daily bars — see pipeline_a_scanner.simulate_trade):
#   * every scan day, buy up to `top_per_day` signals with swing_score >= min_score
#     (best score first), a FIXED dollar amount each, no double position in one ticker
#   * a position is only opened if there is enough cash (that is what makes the
#     account size matter)
#   * exit at the stop (support), at the target (resistance), or after 20 trading days
#   * results count only CLOSED trades; trades still running are listed as open
# No fees or slippage. Equity = starting capital + realized P&L.
# ------------------------------------------------------------------
DEMO_SCORE_STEPS = (60, 70, 80, 90)
DEMO_DAY_BUCKETS = ((1, 3), (4, 7), (8, 14), (15, 20))


def _run_demo_portfolio(rows, min_score, top_per_day, amount, capital):
    """rows: evaluated signals, oldest first. Returns trades + summary stats."""
    by_day = {}
    for r in rows:
        if (r["swing_score"] or 0) >= min_score:
            by_day.setdefault(r["timestamp"].date(), []).append(r)

    cash = float(capital)
    open_pos = []          # positions still holding cash
    trades = []

    def release(upto):
        nonlocal cash, open_pos
        still = []
        for p in open_pos:
            if p["exit_date"] is not None and p["exit_date"] <= upto:
                cash += amount * (1 + p["return_pct"] / 100)
            else:
                still.append(p)
        open_pos = still

    for day in sorted(by_day):
        release(day)
        picked = 0
        held = {p["ticker"] for p in open_pos}
        for r in sorted(by_day[day], key=lambda x: (-(x["swing_score"] or 0), x["ticker"])):
            if picked >= top_per_day:
                break
            if r["ticker"] in held or cash < amount:
                continue
            exit_ret = _finite_float(r["sim_exit_return"]) if r["sim_exit_reason"] else None
            pos = {
                "ticker": r["ticker"], "pattern_type": r["pattern_type"], "score": r["swing_score"],
                "entry_date": day, "entry_price": r["entry_price"],
                "stop": r["sim_stop"], "target": r["sim_target"],
                "reason": r["sim_exit_reason"] if exit_ret is not None else None,
                "exit_date": r["sim_exit_date"] if exit_ret is not None else None,
                "exit_price": r["sim_exit_price"] if exit_ret is not None else None,
                "days": r["sim_exit_days"] if exit_ret is not None else None,
                "return_pct": exit_ret,
            }
            cash -= amount
            held.add(r["ticker"])
            open_pos.append(pos)
            trades.append(pos)
            picked += 1

    closed = [t for t in trades if t["return_pct"] is not None]
    opened = [t for t in trades if t["return_pct"] is None]
    for t in closed:
        t["pnl"] = round(amount * t["return_pct"] / 100, 2)

    wins = [t for t in closed if t["pnl"] > 0]
    losses = [t for t in closed if t["pnl"] <= 0]
    total_pnl = round(sum(t["pnl"] for t in closed), 2)
    gross_loss = abs(sum(t["pnl"] for t in losses))
    summary = {
        "trades_total": len(trades), "trades_closed": len(closed), "trades_open": len(opened),
        "win_rate": round(100 * len(wins) / len(closed), 1) if closed else None,
        "total_pnl": total_pnl,
        "total_return_pct": round(total_pnl / capital * 100, 2),
        "avg_return_pct": round(sum(t["return_pct"] for t in closed) / len(closed), 2) if closed else None,
        "avg_win": round(sum(t["pnl"] for t in wins) / len(wins), 2) if wins else None,
        "avg_loss": round(sum(t["pnl"] for t in losses) / len(losses), 2) if losses else None,
        "profit_factor": round(sum(t["pnl"] for t in wins) / gross_loss, 2) if gross_loss > 0 else None,
        "avg_days": round(sum(t["days"] for t in closed) / len(closed), 1) if closed else None,
        "cash_invested_open": round(len(opened) * amount, 2),
    }

    # realized equity curve, one point per exit date
    by_exit = {}
    for t in closed:
        by_exit.setdefault(t["exit_date"], 0.0)
        by_exit[t["exit_date"]] += t["pnl"]
    equity, peak, max_dd = float(capital), float(capital), 0.0
    curve = []
    if trades:
        curve.append({"date": min(t["entry_date"] for t in trades).isoformat(), "equity": round(equity, 2)})
    for d in sorted(by_exit):
        equity += by_exit[d]
        peak = max(peak, equity)
        max_dd = min(max_dd, (equity - peak) / peak * 100)
        curve.append({"date": d.isoformat(), "equity": round(equity, 2)})
    summary["max_drawdown"] = round(max_dd, 2)
    summary["final_equity"] = round(equity, 2)

    # how it looks after N days held, and how trades ended
    after_days = []
    for lo, hi in DEMO_DAY_BUCKETS:
        b = [t for t in closed if lo <= t["days"] <= hi]
        if b:
            after_days.append({
                "range": f"{lo}-{hi}", "n": len(b),
                "win_rate": round(100 * sum(1 for t in b if t["pnl"] > 0) / len(b), 1),
                "avg_return_pct": round(sum(t["return_pct"] for t in b) / len(b), 2),
                "pnl": round(sum(t["pnl"] for t in b), 2),
            })
    exits = []
    for reason in ("target", "stop", "time"):
        b = [t for t in closed if t["reason"] == reason]
        if b:
            exits.append({"reason": reason, "n": len(b),
                          "avg_return_pct": round(sum(t["return_pct"] for t in b) / len(b), 2),
                          "pnl": round(sum(t["pnl"] for t in b), 2)})

    return {"trades": trades, "summary": summary, "equity_curve": curve, "after_days": after_days, "exits": exits}


# v50: the four settings are the buttons of the page (renderDemoControls in index.html; a test compares the lists). They were
# free numbers, every combination was a new answer, and every new answer read the whole scan history from the database
# again, although that read does not depend on the settings at all. Now the history is read once per refresh
# (_demo_history), and a value that is not one of the buttons becomes the nearest button.
DEMO_CHOICES = {"min_score": (70, 75, 80, 85, 90), "top_per_day": (1, 3, 5), "amount": (500, 1000, 2000, 5000),
                "capital": (10000, 25000, 100000)}


def _nearest_choice(value, choices):
    return min(choices, key=lambda c: (abs(c - value), c))


@app.get("/api/demo-portfolio")
def get_demo_portfolio_endpoint(
    min_score: int = Query(default=80, ge=0, le=100),
    top_per_day: int = Query(default=3, ge=1, le=10),
    amount: int = Query(default=1000, ge=1, le=100000),
    capital: int = Query(default=10000, ge=1, le=10000000),
):
    asked = {"min_score": min_score, "top_per_day": top_per_day, "amount": amount, "capital": capital}
    return get_demo_portfolio(**{k: _nearest_choice(v, DEMO_CHOICES[k]) for k, v in asked.items()})


@_cached_answer(max_keys=1)
def _demo_history():
    with db_cursor(dict_cursor=True) as (conn, cur):
        cur.execute(
            """
            SELECT ticker, timestamp, swing_score, pattern_type, entry_price, sim_stop, sim_target,
                   sim_exit_reason, sim_exit_price, sim_exit_days, sim_exit_date, sim_exit_return
            FROM scanned_stocks
            WHERE pattern_type IS NOT NULL AND swing_score >= %s AND sim_stop IS NOT NULL
              AND (sim_exit_return IS NULL OR sim_exit_return <> 'NaN') AND timestamp >= %s
            ORDER BY timestamp ASC
            """,
            (min(DEMO_SCORE_STEPS), STATS_SINCE),
        )
        rows = cur.fetchall()
        cur.execute(
            """SELECT COUNT(*) AS pending FROM scanned_stocks
               WHERE pattern_type IS NOT NULL AND swing_score >= %s AND sim_stop IS NULL AND timestamp >= %s""",
            (min(DEMO_SCORE_STEPS), STATS_SINCE),
        )
        pending = cur.fetchone()["pending"]
    return rows, pending


@_cached_answer(max_keys=200)        # 5 x 3 x 4 x 3 = 180 combinations of the buttons, computed from memory
def get_demo_portfolio(min_score: int = 80, top_per_day: int = 3, amount: int = 1000, capital: int = 10000):
    """Replays the demo portfolio over our scan history (see the note above)."""
    rows, pending = _demo_history()
    main = _run_demo_portfolio(rows, min_score, top_per_day, amount, capital)

    by_min_score = []
    for step in DEMO_SCORE_STEPS:
        sm = _run_demo_portfolio(rows, step, top_per_day, amount, capital)["summary"]
        by_min_score.append({"min_score": step, "trades_closed": sm["trades_closed"], "win_rate": sm["win_rate"],
                             "total_pnl": sm["total_pnl"], "avg_return_pct": sm["avg_return_pct"]})

    trades = []
    for t in reversed(main["trades"][-60:]):   # newest first
        trades.append({
            "ticker": t["ticker"], "pattern_type": t["pattern_type"], "score": t["score"],
            "entry_date": t["entry_date"].isoformat(), "entry_price": t["entry_price"],
            "stop": t["stop"], "target": t["target"], "reason": t["reason"],
            "exit_date": t["exit_date"].isoformat() if t["exit_date"] else None,
            "exit_price": t["exit_price"], "days": t["days"], "return_pct": t["return_pct"], "pnl": t.get("pnl"),
        })

    days = sorted({r["timestamp"].date() for r in rows})
    closed_n = main["summary"]["trades_closed"]
    return {
        "params": {"min_score": min_score, "top_per_day": top_per_day, "amount": amount, "capital": capital,
                   "max_hold_days": 20},
        "summary": main["summary"], "equity_curve": main["equity_curve"],
        "after_days": main["after_days"], "exits": main["exits"], "by_min_score": by_min_score,
        "trades": trades,
        "sample": {"signals_evaluated": len(rows), "signals_pending_simulation": pending,
                   "scan_days": len(days), "first_date": days[0].isoformat() if days else None,
                   "last_date": days[-1].isoformat() if days else None,
                   "thin": len(days) < 20 or closed_n < 30},
    }


@app.get("/api/focus")
@_cached_answer(max_keys=2)
def get_focus():
    """v27 "today's focus": the latest day's picks (pipeline_a_scanner.save_focus_picks — RS >= 90, Stage 2 uptrend,
    ATR >= 3%, a chart pattern that is not in FOCUS_WEAK_PATTERNS, no report within 7 days, up to 5) and the public track record of every earlier pick: 10 / 20 trading
    days later vs the S&P 500 over the same days."""
    with db_cursor(dict_cursor=True) as (conn, cur):
        if not _table_exists(cur, "focus_picks"):
            return {"day": None, "picks": [], "record": None, "history": []}
        cur.execute("SELECT MAX(day) AS d FROM focus_picks")
        day = cur.fetchone()["d"]
        if _table_exists(cur, "econ_snapshots"):           # v105b: a newer scan with no pick = an empty list, not the older picks
            cur.execute("SELECT payload FROM econ_snapshots WHERE skey = 'focus-scan'")
            row = cur.fetchone()
            scanned = date.fromisoformat(json.loads(row["payload"])["day"]) if row else None
            if scanned and (day is None or scanned > day):
                day = scanned
        picks = []
        if day:
            cur.execute("""SELECT ticker, rank, rs_rating, trend_stage, atr_pct, pattern_type, trigger_text_he,
                                  trigger_text_en, entry_price, sector FROM focus_picks WHERE day = %s ORDER BY rank""", (day,))
            picks = [dict(r) for r in cur.fetchall()]
        cur.execute("""SELECT day, ticker, rs_rating, pattern_type, entry_price, ret_10d, ret_20d, spy_10d, spy_20d
                       FROM focus_picks WHERE ret_10d IS NOT NULL OR ret_20d IS NOT NULL ORDER BY day DESC, rank""")
        hist = [dict(r) for r in cur.fetchall()]

    def summary(h):
        rows = [r for r in hist if r[f"ret_{h}d"] is not None]
        if not rows:
            return {"n": 0}
        rets = [float(r[f"ret_{h}d"]) for r in rows]
        spy = [float(r[f"spy_{h}d"]) for r in rows if r[f"spy_{h}d"] is not None]
        return {"n": len(rows), "win_rate": round(sum(1 for v in rets if v > 0) / len(rets) * 100, 1),
                "avg": round(sum(rets) / len(rets), 2), "spy_avg": round(sum(spy) / len(spy), 2) if spy else None,
                "beat_spy": round(sum(1 for r in rows if r[f"spy_{h}d"] is not None
                                      and float(r[f"ret_{h}d"]) > float(r[f"spy_{h}d"])) / len(rows) * 100, 1)}

    for r in hist:
        r["day"] = r["day"].isoformat()
    return {"day": day.isoformat() if day else None, "picks": picks,
            "record": {"d10": summary(10), "d20": summary(20)}, "history": hist[:40]}


@app.get("/api/pattern-stats")
@_cached_answer(max_keys=2)
def get_pattern_stats():
    """Win rate and average forward return per pattern type, from independent
    signals only (same ticker+pattern counted once per holding period) and with
    NaN returns excluded — see the backtest note above for why both matter.
    Patterns with fewer than 5 independent 10d signals are left out."""
    with db_cursor(dict_cursor=True) as (conn, cur):
        cur.execute(
            """
            SELECT ticker, timestamp, pattern_type, forward_return_10d, forward_return_20d
            FROM scanned_stocks
            WHERE pattern_type IS NOT NULL
              AND (forward_return_10d IS NOT NULL OR forward_return_20d IS NOT NULL) AND timestamp >= %s
            ORDER BY timestamp ASC
            """, (STATS_SINCE,)
        )
        raw = cur.fetchall()

    spy_closes = _spy_closes() if raw else None
    stats = {}
    for horizon, col in ((10, "forward_return_10d"), (20, "forward_return_20d")):
        rows = [{"ticker": r["ticker"], "pattern_type": r["pattern_type"], "timestamp": r["timestamp"], "fwd_return": r[col]}
                for r in raw if r[col] is not None]
        per = {}
        for r in _independent_signals(rows, horizon):
            spy, _ = spy_context(_scan_day(r["timestamp"]), horizon, spy_closes)
            per.setdefault(r["pattern_type"], []).append({"ret": r["fwd_return"], "spy": spy})
        for ptype, items in per.items():
            stats.setdefault(ptype, {"pattern_type": ptype})[horizon] = items

    out = []
    for ptype, d in stats.items():
        i10, i20 = d.get(10, []), d.get(20, [])
        r10, r20 = [x["ret"] for x in i10], [x["ret"] for x in i20]
        if len(r10) < 5:
            continue
        v10, v20 = vs_spy_summary(i10), vs_spy_summary(i20)
        out.append({
            "pattern_type": ptype,
            "n": len(r10), "n_20d": len(r20),
            "win_rate_10d": round(100 * sum(1 for x in r10 if x > 0) / len(r10), 1),
            "avg_return_10d": round(sum(r10) / len(r10), 2),
            "win_rate_20d": round(100 * sum(1 for x in r20 if x > 0) / len(r20), 1) if r20 else None,
            "avg_return_20d": round(sum(r20) / len(r20), 2) if r20 else None,
            # v81: against the S&P 500 over the same days
            "vs_spy_10d": v10["vs_spy_avg"], "beat_spy_10d": v10["beat_spy"],
            "vs_spy_20d": v20["vs_spy_avg"], "beat_spy_20d": v20["beat_spy"],
        })
    out.sort(key=lambda x: x["win_rate_10d"], reverse=True)
    return out


# ------------------------------------------------------------------
# Article preview (v12): what the news drawer shows beyond the headline.
#
# Many of our feeds (the Google News search feeds especially) deliver only a
# headline, so the drawer used to repeat it. This endpoint fetches the article
# page on demand and returns a SHORT excerpt — the publisher's own meta
# description plus the first lines of the text — with the source and a link,
# like a link preview. It is not full-article scraping: the excerpt is capped,
# attributed, and the drawer always links to the original.
#
# Safety: only http(s); every hop (including redirects) must resolve to a
# PUBLIC address (no localhost / private ranges / cloud metadata — SSRF);
# 6s timeout, 600 KB cap, HTML only. Google News redirect links need
# JavaScript to resolve, so they are reported as unavailable instead of fetched.
# ------------------------------------------------------------------
import ipaddress
import socket
from html.parser import HTMLParser
from urllib.parse import urlparse, urljoin

_preview_cache: dict = {}
_PREVIEW_TTL_SEC = 6 * 3600
_PREVIEW_CACHE_MAX = 300
_PREVIEW_MAX_BYTES = 600_000
_PREVIEW_UA = "Mozilla/5.0 (compatible; SwingDeskLinkPreview/1.0)"


def _host_is_public(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return False
    return bool(infos)


class _ArticleExtractor(HTMLParser):
    _SKIP = {"script", "style", "nav", "footer", "aside", "header", "form", "noscript", "svg", "figure"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.title = ""
        self.paragraphs = []
        self._skip_depth = 0
        self._in_p = False
        self._buf = []
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and a.get("content"):
                self.meta.setdefault(key, a["content"].strip())
        elif tag == "title":
            self._in_title = True
        elif tag in self._SKIP:
            self._skip_depth += 1
        elif tag == "p" and self._skip_depth == 0:
            self._in_p, self._buf = True, []

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag in self._SKIP and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag == "p" and self._in_p:
            text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
            self._in_p = False
            if len(text) >= 80 and len(self.paragraphs) < 6:
                self.paragraphs.append(text)

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif self._in_p and self._skip_depth == 0:
            self._buf.append(data)


def _fetch_article_html(url: str):
    """Manual redirect loop so each hop can be checked against the SSRF rules."""
    for _ in range(4):
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or not _host_is_public(parsed.hostname):
            raise ValueError("blocked url")
        r = requests.get(url, headers={"User-Agent": _PREVIEW_UA, "Accept": "text/html,application/xhtml+xml"},
                         timeout=(4, 6), stream=True, allow_redirects=False)
        if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
            url = urljoin(url, r.headers.get("Location", ""))
            r.close()
            continue
        r.raise_for_status()
        if "html" not in (r.headers.get("Content-Type", "").lower()):
            r.close()
            raise ValueError("not html")
        chunks, size = [], 0
        for chunk in r.iter_content(65536):
            chunks.append(chunk)
            size += len(chunk)
            if size >= _PREVIEW_MAX_BYTES:
                break
        r.close()
        enc = r.encoding or "utf-8"
        return url, b"".join(chunks).decode(enc, errors="replace")
    raise ValueError("too many redirects")


def _clip(text: str, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "…"


@app.get("/api/article-preview")
def article_preview(url: str = Query(..., max_length=2000), lang: str = Query(default="en", pattern="^(en|he)$")):
    """Short, attributed excerpt of a news article for the drawer. Never raises:
    returns {"available": false, "reason": ...} when the page cannot be previewed."""
    key = (url, lang)
    hit = _preview_cache.get(key)
    if hit and time.time() - hit[0] < _PREVIEW_TTL_SEC:
        return hit[1]
    # v18 security: only articles that are in OUR news table. Before this, anyone could make the server download any
    # public URL (an open fetch proxy; the DNS check before the request also cannot stop DNS-rebinding tricks).
    row = None
    try:
        with db_cursor() as (conn, cur):
            cur.execute("SELECT id, source_url, article_url FROM macro_news WHERE source_url = %s OR article_url = %s LIMIT 1",
                        (url, url))
            row = cur.fetchone()
    except Exception as e:
        print(f"[warn] article-preview: news lookup failed: {type(e).__name__}")
    if not row:
        return {"available": False, "reason": "unknown_url"}
    target = url
    if is_google_news(url):
        # v18d: a Google News link only opens through JavaScript — use the publisher's URL behind it (saved by the
        # news pipeline, or decoded now and saved for the next reader). See news_links.py.
        target = row[2] or decode_google_news_url(url)
        if not target:
            return {"available": False, "reason": "aggregator"}
        try:
            with db_cursor() as (conn, cur):
                cur.execute("UPDATE macro_news SET article_url = %s WHERE id = %s AND article_url IS NULL",
                            (target, row[0]))
                conn.commit()
        except Exception as e:
            print(f"[warn] article-preview: could not save the decoded link: {type(e).__name__}")
    try:
        final_url, html_text = _fetch_article_html(target)
        ex = _ArticleExtractor()
        ex.feed(html_text)
        desc = ex.meta.get("og:description") or ex.meta.get("twitter:description") or ex.meta.get("description") or ""
        title = ex.meta.get("og:title") or ex.title.strip()
        paras = [p for p in ex.paragraphs if p[:60] not in desc]
        body = _clip(" ".join(paras[:3]), 700)
        desc = _clip(desc, 400)
        if not desc and not body:
            result = {"available": False, "reason": "no_text"}
        else:
            translated = False
            if lang == "he":
                desc_t = _translate_headline_free(desc) if desc else ""
                body_t = _translate_headline_free(body[:450]) if body else ""
                # v19c: "translated" only when the text really changed — it used to say true with the English text
                # (both translators failing from Render), and the site then showed English as "auto-translated".
                translated = (desc_t != desc) or (body_t != body[:450])
            else:
                desc_t, body_t = desc, body
            result = {
                "available": True,
                "title": _clip(title, 200),
                "site": ex.meta.get("og:site_name") or (urlparse(final_url).hostname or "").replace("www.", ""),
                "published": ex.meta.get("article:published_time") or ex.meta.get("og:updated_time") or "",
                "description": desc_t, "body": body_t,
                "translated": translated, "url": final_url,
            }
            if lang == "he" and not translated:
                return result     # not cached: the next reader gets a fresh try at the translation
    except Exception as e:
        # (v19c: this line used an undefined name `host`, so any failed page turned into a server error)
        print(f"[info] article preview failed for {urlparse(target).hostname}: {type(e).__name__}: {e}")
        result = {"available": False, "reason": "fetch_failed"}
    if len(_preview_cache) >= _PREVIEW_CACHE_MAX:
        _preview_cache.clear()
    _preview_cache[key] = (time.time(), result)
    return result


# ------------------------------------------------------------------
# KEY NEWS (v18d, owner 27.10.2026): the red strip at the top of the home page. Before, any headline with one loose
# word ("sanctions", "attack", "rate hike") was "Critical" and the strip showed the newest 3-5 of them, so it changed
# every half hour and showed things like a utility's "rate hike proposal" or an airline overhaul "amid sanctions".
# Now a story is key news only when it is one of a short list of market-moving EVENT TYPES (central-bank decisions,
# the big US data releases, a war/attack hitting oil or markets, trade wars, a big index move, systemic risk), at
# least 3 different outlets — one of them a major outlet — covered it (or it is the official Fed/BLS release), and
# it is not a listicle. One card per event, ranked by event weight and coverage (not by arrival time), from the last
# 48 hours — so an event stays on the strip until it is old or something more important arrives.
# The rules are pure Python on the stored headlines, so they apply to old rows too (no re-classification run).
# ------------------------------------------------------------------
_KEY_MAJOR_OUTLETS = ("reuters", "bloomberg", "cnbc", "wall street journal", "wsj", "associated press", "ap news",
                      "financial times", "marketwatch", "yahoo finance", "barron", "new york times", "axios",
                      "fox business", "the economist", "federal reserve", "bls")
_KEY_OFFICIAL = ("federal reserve", "bls")
_KEY_NON_US = re.compile(r"\b(uk|u\.k\.|britain|british|euro ?zone|europe|european|china|chinese|japan|japanese|"
                         r"canada|canadian|australia|australian|germany|german|india|indian|france|french|turkey|"
                         r"brazil|mexico|korea|swiss|israel|israeli|russia|russian|county|denver|"
                         r"new zealand|sweden|swedish|norway|spain|spanish|italy|italian|ireland|irish|scotland|"
                         r"south africa|argentina|nigeria|pakistan|philippines|indonesia|egypt|kenya|vietnam|"
                         r"singapore|tokyo|ontario|quebec|loblaw)\b", re.I)
# v19: "inflation report/data" alone also matched company and foreign reports ("Loblaw October food inflation
# report" was shown as the key CPI event) — that weaker wording now needs a US / market word next to it.
_KEY_US_MARKET = r"\b(u\.s\.|us|america|american|fed|treasur\w*|wall street|stocks?|markets?|s&p|nasdaq|dow)\b"
_KEY_JUNK = re.compile(r"^\s*\d+\s|^\s*(watch|commentary|opinion|column)\b|\b(stocks? to (buy|watch|own)|should you|is it time|smart buy|buy now|"
                       r"dividend stocks?|what to expect|things to watch|how to|here'?s|according to analysts|"
                       r"this strategist|strategist says|cpi card group|cpi aero\w*|"  # v37, v73: companies, not the inflation report
                       # v41: a personal-finance story copied by 7 sites was the key "market" event (10.11.2026)
                       r"social security|retirement|retirees?|401\(?k\)?|roth ira|nest egg|"
                       # v43: "Nasdaq AI chip stocks have crashed 50%+! Is this a golden buying opportunity?" (10.11.2026)
                       r"buying opportunity|time to buy)\b|\?\s*$", re.I)
# v37: a data release that is still to come is not the event ("Dollar edges up as oil prices bounce, payrolls eyed", 5.11.2026)
_KEY_PREVIEW = re.compile(r"\b(eyed|on tap|in focus|looms?|awaits?|ahead|before|week ahead|due)\b", re.I)
_KEY_RATE_WORDS = r"\b(rates?|decision|meeting|hikes?|hiked|hiking|cuts?|holds?|pause[sd]?|minutes|statement|chair)\b"
_KEY_GEO_REGIONS = (("mideast", r"\b(iran|iranian|tehran|khamenei|israel|houthis?|gaza|lebanon|hezbollah|saudi|yemen|hormuz|red sea|middle east|mideast)\b"),
                    ("russia", r"\b(russia|russian|ukraine|ukrainian|kremlin)\b"),
                    ("china", r"\b(china|chinese|taiwan|beijing)\b"))
# (event key, weight, regex that must match, second regex that must ALSO match or None, US-only data release?)
_KEY_EVENT_RULES = [
    ("fed", 10, r"\b(fed|federal reserve|fomc|powell|warsh)\b", _KEY_RATE_WORDS, False),
    # v37: was weight 6, so the worst day since April 2025 ranked behind a Fed speaker and the ECB
    ("market", 9, r"\b(plunge[sd]?|crash(es|ed)?|sell-?off|tumble[sd]?|rout|record high|worst day|best day)\b",
     r"\b(s&p 500|s&p|dow|nasdaq|wall street)\b", False),
    ("cpi", 9, r"\b(cpi|consumer price index|consumer prices)\b", None, True),
    ("cpi", 9, r"\binflation (report|data|reading)\b", _KEY_US_MARKET, True),
    ("jobs", 9, r"\b(nonfarm|non-farm|payrolls?|jobs report|unemployment rate|employment report)\b", None, True),
    ("pce", 8, r"\b(pce|personal consumption expenditures?)\b", None, True),
    ("systemic", 8, r"\b(bank (collapse|failure|run)|debt ceiling|government shutdown|credit downgrade|sovereign default)\b", None, False),
    ("ppi", 7, r"\b(ppi|producer prices?|producer price index)\b", None, True),
    ("gdp", 7, r"\b(gdp|gross domestic product)\b", None, True),
    # v37: "markets" only, not "market": "Stray Drones Spawn a Growing Area of the Insurance Market" was a key event
    ("geo", 7, r"\b(war|attacks?|strikes?|missiles?|drones?|invasion|escalat\w*|ceasefire|blockade)\b",
     r"\b(oil|crude|brent|wti|markets|stocks|shipping|strait|energy)\b", False),
    ("cb-other", 6, r"\b(ecb|european central bank|bank of england|bank of japan|boj|bank of canada|pboc|snb)\b",
     _KEY_RATE_WORDS, False),
    ("retail", 6, r"\bretail sales\b", None, True),
    ("trade", 6, r"\b(tariffs?|trade war|trade deal)\b", None, False),
    ("opec", 6, r"\bopec\+?", None, False),
    ("claims", 5, r"\b(jobless claims|initial claims)\b", None, True),
]
_KEY_WINDOW_H = 48
_KEY_MAX = 5
_key_cache = {"until": 0.0, "events": None, "rows": {}, "last_id": 0}
_key_lock = threading.Lock()


def _key_event_of(title: str) -> Optional[tuple]:
    """(event key, weight, where in the title the event is named) of a headline, or None. The first matching rule
    wins (rules are ordered by weight)."""
    if not title or _KEY_JUNK.search(title):
        return None
    for key, weight, must, also, us_only in _KEY_EVENT_RULES:
        hit = re.search(must, title, re.I)
        if not hit or (also and not re.search(also, title, re.I)):
            continue
        if us_only and (_KEY_NON_US.search(title) or _KEY_PREVIEW.search(title)):
            continue
        if key == "geo":
            key = next((f"geo-{name}" for name, rx in _KEY_GEO_REGIONS if re.search(rx, title, re.I)), "geo-other")
        return key, weight, hit.start()
    return None


def _outlet_rank(name: str) -> int:
    n = (name or "").lower()
    return next((k for k, o in enumerate(_KEY_MAJOR_OUTLETS) if o in n), len(_KEY_MAJOR_OUTLETS))


def _key_events(rows: list, now: Optional[dt] = None, max_events: int = _KEY_MAX) -> list:
    """rows = macro_news rows (dicts). Returns the qualifying events, most important first:
    [{"key", "score", "outlets", "outlet_names", "ids", "row" (the headline shown)}]."""
    now = now or dt.now(timezone.utc)
    groups: dict = {}
    for r in rows:
        ev = _key_event_of(r.get("summary_en") or "")
        if ev:
            groups.setdefault(ev[:2], []).append(dict(r, _pos=ev[2]))
    events = []
    for (key, weight), items in groups.items():
        names = {}
        for r in items:
            n = (r.get("source_name") or "").strip()
            if n:
                names.setdefault(outlet_key(n), n)
        def is_official(r):
            return (r.get("source_name") or "").lower() in _KEY_OFFICIAL   # the Fed / BLS feeds themselves
        major = [r for r in items if _outlet_rank(r.get("source_name")) < len(_KEY_MAJOR_OUTLETS)]
        if not any(is_official(r) for r in items) and (len(names) < 3 or not major):
            continue
        # the headline shown: the official release if there is one; else a major outlet's headline that is ABOUT the
        # event (named in its first ~40 characters — not "Futures edge higher ... Fed kicks off meeting"), the more
        # established outlet first, then the newest
        rep = sorted(major, key=lambda r: (not is_official(r), r["_pos"] > 40, _outlet_rank(r.get("source_name")),
                                           -r["timestamp"].timestamp()))[0]
        rep = {k: v for k, v in rep.items() if k != "_pos"}
        latest = max(r["timestamp"] for r in items)
        age_h = max(0.0, (now - latest).total_seconds() / 3600)
        events.append({"key": key, "score": weight * 10 + min(len(names), 10) * 2 - age_h * 0.25,
                       "outlets": len(names), "outlet_names": sorted(names.values(), key=_outlet_rank)[:4],
                       "ids": [r["id"] for r in items], "row": rep})
    events.sort(key=lambda e: e["score"], reverse=True)
    return events[:max_events]


def _key_merge(cache: dict, rows: list, now: dt) -> None:
    """Adds newly read headlines to the copy in memory. Only those that name a key event are kept, only for _KEY_WINDOW_H."""
    for r in rows:
        cache["last_id"] = max(cache["last_id"], r["id"])
        r = _tidy_news_row(r)
        if _key_event_of(r.get("summary_en") or ""):
            cache["rows"][r["id"]] = r
    cutoff = now - timedelta(hours=_KEY_WINDOW_H)
    for i in [i for i, r in cache["rows"].items() if r["timestamp"] <= cutoff]:
        del cache["rows"][i]


def _recent_key_events() -> list:
    """Key events of the last _KEY_WINDOW_H hours, kept until the next refresh mark (the strip is polled by every visitor).
    v35: Neon's free plan also limits data sent out of the database to 5 GB a month, and 4.14 GB were gone by 4.11. This
    read every column of ~3,700 rows (77 news items an hour, 48 hours): ~3.5 MB per refresh, ~170 MB a day with the site open
    (the rest of the month allows ~33 MB a day). Now four columns of the rows added since the last refresh, then the full
    rows of the few headlines shown. When the database cannot answer, the last events are served."""
    if _key_cache["events"] is not None and time.time() < _key_cache["until"]:
        return _key_cache["events"]
    with _key_lock:
        if _key_cache["events"] is not None and time.time() < _key_cache["until"]:
            return _key_cache["events"]
        try:
            with db_cursor(dict_cursor=True) as (conn, cur):
                cur.execute("""SELECT id, summary_en, source_name, timestamp FROM macro_news
                               WHERE id > %s AND timestamp > NOW() - make_interval(hours => %s)""",
                            (_key_cache["last_id"], _KEY_WINDOW_H))
                _key_merge(_key_cache, cur.fetchall(), dt.now(timezone.utc))
                events = _key_events(list(_key_cache["rows"].values()))
                if events:
                    cur.execute("SELECT * FROM macro_news WHERE id = ANY(%s)", ([e["row"]["id"] for e in events],))
                    full = {r["id"]: _tidy_news_row(r) for r in cur.fetchall()}
                    for e in events:
                        e["row"] = full.get(e["row"]["id"], e["row"])
        except Exception as e:  # noqa: BLE001
            if _key_cache["events"] is None:
                raise
            print(f"[warn] key events: {type(e).__name__} — serving the last good answer")
            return _key_cache["events"]
        _key_cache.update(until=_next_refresh_mark(), events=events)
        return events


@app.get("/api/key-news")
def get_key_news():
    """The home page's key-news strip: one headline per major event (see the KEY NEWS note above)."""
    out = []
    for e in _recent_key_events():
        row = dict(e["row"])
        row["impact_level"] = "Critical"
        row.update(key_event=e["key"], outlets=e["outlets"], outlet_names=e["outlet_names"])
        out.append(row)
    return out


# v19 (live feed 27.10.2026): the feed showed "Best Momentum Stocks to Buy", "SMCI earnings expected to grow: should
# you buy?", "3 Stocks ... to Bet on Right Away" — buy/sell promotion on a site whose content must stay factual — and the
# same story 2-3 times ("Wall Street drifts as Broadcom..." from 3 outlets, one with "| National News | 2news.com").
# v28: the rules moved to news_links.py (shared with the news pipeline) and grew: video/Q&A items, meaningless short
# titles, far-away domestic news (is_unwanted_headline).


def _tidy_news_row(r) -> dict:
    """v28: a macro_news row as it should be shown — rows saved before the pipeline fix still had HTML codes in the
    Hebrew ("בארה&quot;ב", from MyMemory) and outlet taglines ("... - Euronext Markets: Real-time Stock Market Data | live",
    "The Daily News | Texas' Oldest Newspaper")."""
    r = dict(r)
    for k in ("summary_he", "body_he"):
        if r.get(k):
            r[k] = fix_he(r[k])          # v67: also the fixes added after the row was saved ("שמן מפרסם" -> "הנפט מפרסם")
    # v77c: a Hebrew title of which the translator dropped most ("ברוקס מזהיר") is shown in English rather than as a wrong headline
    if r.get("summary_he") and cut_short(r.get("summary_en") or "", r["summary_he"]):
        r["summary_he"] = r.get("summary_en")
    raw = (r.get("source_name") or "").strip()
    if raw:
        r["source_name"] = clean_publisher(raw)
        for k in ("summary_en", "summary_he"):
            if r.get(k):
                r[k] = strip_outlet_suffix(r[k], raw)
    return r


def _feed_key(title: str) -> str:
    """Comparison key of a headline: without the " | Section | Site" / " - Outlet" tail, letters and digits only."""
    t = re.split(r"\s+[|–—-]\s+", title or "")[0]
    return re.sub(r"[^a-z0-9]+", "", t.lower())


def _feed_clean(rows, seen: set, promo_only: bool = False) -> list:
    """rows without unwanted headlines (promo_only: just the buy/sell promotion — for one stock's own news, where
    e.g. Infosys headlines all name India) and without repeats of a headline already in `seen` (updated)."""
    out = []
    for r in rows:
        title = r.get("summary_en") or ""
        if PROMO_RE.search(title) if promo_only else is_unwanted_headline(title):
            continue
        # v56: rows saved before v51 still came from advice outlets (Motley Fool showed under "more sources" 16.11)
        if is_advice_outlet(r.get("source_name") or r.get("publisher") or ""):
            continue
        k = _feed_key(title)
        if len(k) < 12:            # too short to say two headlines are the same story
            k = ""
        if k and k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


STORY_MAX_SOURCES = 6


def _fold_stories(rows: list, now: Optional[dt] = None) -> list:
    """v47: rows = tidied macro_news rows, newest first. One row per STORY (news_links.story_groups): the headline of the
    most established outlet (the newest one among equals), with the other outlets' headlines under "more_sources" — one
    per outlet. Stories come out newest first, by their newest headline. Nothing is dropped from the database: the
    key-events strip and the daily summary count how many outlets reported a story."""
    now = now or dt.now(timezone.utc)
    hours = [(now - r["timestamp"]).total_seconds() / 3600 for r in rows]
    out = []
    for group in story_groups([r.get("summary_en") or "" for r in rows], hours):
        members = [rows[i] for i in group]
        lead = min(members, key=lambda r: (_outlet_rank(r.get("source_name")), -r["timestamp"].timestamp()))
        story = dict(lead)
        named, more = {outlet_key(lead.get("source_name") or "")}, []
        for m in members:
            name = (m.get("source_name") or "").strip()
            if m is lead or not name or outlet_key(name) in named:
                continue
            named.add(outlet_key(name))
            more.append({"id": m["id"], "source_name": name, "summary_en": m.get("summary_en"),
                         "summary_he": m.get("summary_he"), "url": m.get("article_url") or m.get("source_url"),
                         "timestamp": m["timestamp"]})
        more.sort(key=lambda m: _outlet_rank(m["source_name"]))
        story.update(more_sources=more[:STORY_MAX_SOURCES], story_ids=[m["id"] for m in members],
                     story_ts=max(m["timestamp"] for m in members))
        out.append(story)
    out.sort(key=lambda s: s["story_ts"], reverse=True)
    return out


_news_rows = {"at": 0.0, "rows": {}}     # id -> full macro_news row


def _news_rows_by_id(cur, ids: list) -> list:
    """v36: the full rows, in the order of `ids`. A refresh asks the database only for what is not in memory yet: ~1 KB a row, and
    most of the list is the same as half an hour ago. Read fresh every STOCKS_REREAD_SEC: links and translations are added to rows later."""
    if time.time() - _news_rows["at"] > STOCKS_REREAD_SEC:
        _news_rows.update(at=time.time(), rows={})
    rows = _news_rows["rows"]
    missing = [i for i in ids if i not in rows]
    if missing:
        cur.execute("SELECT * FROM macro_news WHERE id = ANY(%s)", (missing,))
        for r in cur.fetchall():
            rows[r["id"]] = dict(r)
    return [rows[i] for i in ids if i in rows]


NEWS_LIMITS = (25, 50, 100)               # v50: as for /api/stocks


@app.get("/api/macro-news")
def get_macro_news_endpoint(limit: int = Query(default=25, ge=1, le=100)):
    return get_macro_news(min(c for c in NEWS_LIMITS if c >= limit))[:limit]


@_cached_answer(max_keys=12)
def get_macro_news(limit: int = 25):
    with db_cursor(dict_cursor=True) as (conn, cur):
        # Critical-impact stories (Fed rate decisions, wars, etc.) stay relevant
        # for days, not just until the next batch of routine updates rolls in
        # 30 minutes later. Reserve a slice of the response for recent Critical
        # items specifically, so they don't get pushed out purely by the volume
        # of newer but less important "High" items — those keep rotating
        # normally with the per-category diversity cap below.
        critical_slots = max(3, limit // 5)
        cur.execute(
            """
            SELECT id FROM macro_news
            WHERE impact_level = 'Critical'
              AND timestamp > NOW() - INTERVAL '72 hours'
            ORDER BY timestamp DESC
            LIMIT %s
            """,
            (critical_slots,),
        )
        critical_rows = cur.fetchall()
        critical_ids = [r["id"] for r in critical_rows] or [0]  # guard against an empty array in the NOT IN below

        remaining = max(limit - len(critical_rows), 5)
        per_category_cap = max(3, remaining // 5)
        # v47: the same story from several outlets becomes ONE line (_fold_stories), so three times as many headlines are
        # looked at to fill the list. Rows are read by id and kept in memory (_news_rows_by_id): what is read from the
        # database is the headlines that ARRIVED since the last refresh, as before — not the size of this pool.
        pool = remaining * 3
        # v34: only the last two weeks are ranked — the window function used to go through the whole table on every call
        cur.execute(
            """
            SELECT id FROM (
                SELECT id, timestamp, ROW_NUMBER() OVER (PARTITION BY category_tag ORDER BY timestamp DESC) AS rn
                FROM macro_news
                WHERE id != ALL(%s) AND timestamp > NOW() - INTERVAL '14 days'
            ) ranked
            WHERE rn <= %s
            ORDER BY timestamp DESC
            LIMIT %s
            """,
            (critical_ids, per_category_cap * 3, pool),
        )
        other_ids = [r["id"] for r in cur.fetchall()]
        critical_rows = _news_rows_by_id(cur, [r["id"] for r in critical_rows])
        other_rows = _news_rows_by_id(cur, other_ids)

    seen: set = set()
    critical_rows = _feed_clean([_tidy_news_row(r) for r in critical_rows], seen)
    other_rows = _feed_clean([_tidy_news_row(r) for r in other_rows], seen)
    reserved = {r["id"] for r in critical_rows}
    combined = list(critical_rows) + list(other_rows)
    combined.sort(key=lambda r: r["timestamp"], reverse=True)
    try:
        key_ids = {i for e in _recent_key_events() for i in e["ids"]}
    except Exception as e:
        key_ids = None
        print(f"[warn] macro-news: key events unavailable: {type(e).__name__}: {e}")
    out, per_tag = [], {}
    for story in _fold_stories(combined):
        # v78: a story at the bottom of the daily summary's score is not shown here (part of a KEY event always is)
        if key_ids is not None and not key_ids.intersection(story["story_ids"]) and home_score(
                story.get("summary_en") or "", story.get("source_name") or "", story.get("category_tag") or "",
                1 + len(story.get("more_sources") or [])) < HOME_MIN_SCORE:      # outlets, as in the summary
            continue
        if not reserved.intersection(story["story_ids"]):       # the reserved slice is not counted against its category
            tag = story.get("category_tag")
            # v80v: a strong market / US-economy story has twice the share (Reuters and Axios on the market were left out
            # on 1.12.2026 behind four "market" headlines while a Prada rename got in)
            cap = per_category_cap * 2 if home_strong(story.get("summary_en") or "", story.get("source_name") or "",
                                                      tag or "", 1 + len(story.get("more_sources") or [])) else per_category_cap
            if per_tag.get(tag, 0) >= cap:
                continue
            per_tag[tag] = per_tag.get(tag, 0) + 1
        out.append(story)
        if len(out) >= limit:
            break
    # v18d: "Critical" on the site = part of a KEY event (see KEY NEWS above), not the old loose keyword label
    if key_ids is not None:
        for r in out:
            r["impact_level"] = "Critical" if key_ids.intersection(r["story_ids"]) else "High"
    for r in out:
        r.pop("story_ids", None)
        r.pop("story_ts", None)
    return out


NEWS_SEARCH_DAYS, NEWS_SEARCH_LIMIT = 7, 60      # what the site's search box asks for


@app.get("/api/macro-news/search")
def search_macro_news_endpoint(q: str = Query(default="", max_length=100)):
    # v50: `days` (up to 30) and `limit` (up to 200) were the caller's choice: one request read 203 KB from the database.
    # Nothing is deleted or hidden: the search still looks at every stored headline of the last 7 days and returns the 60
    # newest that match, which is what the site always asked for. Upper/lower case and spaces around = the same search.
    return search_macro_news(" ".join(q.lower().split()))


@_cached_answer(ttl_sec=300, max_keys=64)
def search_macro_news(q: str = "", days: int = NEWS_SEARCH_DAYS, limit: int = NEWS_SEARCH_LIMIT):
    """Full search across macro_news, independent of the diversity/rotation
    algorithm the main feed (/api/macro-news) uses. That endpoint only ever
    returns ~25 recent items so the feed stays fresh and balanced across
    categories — great for browsing, but it means a search box wired to it
    can only ever search the last half hour or so of news, which is why
    older-but-relevant stories seemed to "disappear". This endpoint instead
    queries the full macro_news table directly over a wider window (default
    7 days), so search actually has something to find."""
    query = q.strip()
    with db_cursor(dict_cursor=True) as (conn, cur):
        if not query:
            cur.execute(
                """
                SELECT * FROM macro_news
                WHERE timestamp > NOW() - make_interval(days => %s)
                ORDER BY timestamp DESC
                LIMIT %s
                """,
                (days, limit),
            )
        else:
            like_pattern = f"%{query}%"
            cur.execute(
                """
                SELECT * FROM macro_news
                WHERE timestamp > NOW() - make_interval(days => %s)
                  AND (
                    summary_he ILIKE %s OR
                    summary_en ILIKE %s OR
                    category_tag ILIKE %s OR
                    hook_he ILIKE %s
                  )
                ORDER BY timestamp DESC
                LIMIT %s
                """,
                (days, like_pattern, like_pattern, like_pattern, like_pattern, limit),
            )
        rows = cur.fetchall()
    return [_tidy_news_row(r) for r in rows]


@app.get("/api/ping")
def ping():
    """Cheapest possible answer — no database. Used by the server's own keep-alive.
    v97: `version` = the commit Render is running (RENDER_GIT_COMMIT, set by Render itself). deploy-check.yml compares it with
    the commit that was just uploaded, so a deploy that failed quietly (16.12: "Timed Out") turns into a red run and an e-mail."""
    return {"ok": True, "version": os.environ.get("RENDER_GIT_COMMIT") or None}


@app.get("/api/scheduler/status")
@_cached_answer(ttl_sec=60, max_keys=1)
def scheduler_status():
    """When each workflow fires next (ET), what the scheduler started recently, and whether it is on. No secrets."""
    out = scheduler.status(get_conn)
    for r in out.get("recent_runs") or []:        # v50: a database error's text names the database's host
        if "error" in r:
            r["error"] = str(r["error"]).split(":", 1)[0]
    return out


@app.get("/api/data-health")
@_cached_answer(ttl_sec=60, max_keys=1)
def get_data_health():
    """v32: the latest report of data_health.py (is the data fresh, does it add up) + the last 14 days' status.
    Read at the start of a work session; the site does not use it. No secrets."""
    with db_cursor(dict_cursor=True) as (conn, cur):
        if not _table_exists(cur, "data_health"):
            return {"available": False}
        cur.execute("SELECT day, checked_at, status, results FROM data_health ORDER BY day DESC LIMIT 14")
        rows = cur.fetchall()
    if not rows:
        return {"available": False}
    return {"available": True, "day": rows[0]["day"].isoformat(), "checked_at": rows[0]["checked_at"].isoformat(),
            # v50: today's reads for visitors against the daily limit (this server process, since its last restart)
            "public_db_today_mb": round(_public_db_mb_today(), 2), "public_db_budget_mb": PUBLIC_DB_BUDGET_MB,
            "personal_db_today_mb": round(_personal_db_mb_today(), 2), "personal_db_budget_mb": PERSONAL_DB_BUDGET_MB,
            # v62: what this server saw today (memory, no database) — not part of `status`, which is the morning report's
            "live": {"stock_news": {**stock_news_health(), "translate": translate_health()},
                      "visits": visits.LOG.state(),
                      "speed": speed_health(),           # v87: slow requests today
                      "breaking": breaking_health()},    # v90: market-moving news — the loop, its feeds, what was sent
            "status": rows[0]["status"], "results": rows[0]["results"],
            "recent": [{"day": r["day"].isoformat(), "status": r["status"]} for r in rows]}


@app.get("/api/health")
def health():
    """v50: no database. It ran a query on every call, uncached: anyone asking once every few minutes kept the database
    awake all month (180 compute-hours on a plan of 100). Nothing of ours reads it; the state of the data is /api/data-health."""
    return {"status": "ok"}


_headline_translation_cache: dict = {}
_HEADLINE_CACHE_MAX = 500  # small personal-use cache; simple cap so it never grows unbounded


# v108 (24.12.2026, SNOW: headlines found in 1.3 s, translated in 20.2 s): a service that did not answer was asked again for
# every headline, 5 s each time. Now it is left alone for a while after TRANSLATE_FAILS_TO_PAUSE failures in a row.
TRANSLATE_PAUSE_SEC = 10 * 60
TRANSLATE_FAILS_TO_PAUSE = 2
_translate_state: dict = {}     # {service: {"ok", "failed", "row" (failures in a row), "until", "last_error"}}, since the server started
_translate_lock = threading.Lock()


def _translate_gtx(src: str) -> Optional[str]:
    resp = requests.get("https://translate.googleapis.com/translate_a/single",
                        params={"client": "gtx", "sl": "en", "tl": "he", "dt": "t", "q": src},
                        headers={"User-Agent": "Mozilla/5.0"}, timeout=3)
    resp.raise_for_status()
    return "".join(part[0] for part in resp.json()[0] if part[0]) or None


def _translate_dict(src: str) -> Optional[str]:
    """v19c: a second Google endpoint (the one the Chrome extension uses) — the article previews stayed in English because
    the gtx endpoint AND MyMemory failed from Render's address."""
    resp = requests.get("https://clients5.google.com/translate_a/t",
                        params={"client": "dict-chrome-ex", "sl": "en", "tl": "he", "q": src},
                        headers={"User-Agent": "Mozilla/5.0"}, timeout=3)
    resp.raise_for_status()
    data = resp.json()
    first = data[0] if isinstance(data, list) and data else None
    if isinstance(first, list):          # some answers are [["text", "lang"]]
        first = first[0] if first else None
    return first if isinstance(first, str) and first.strip() else None


def _translate_mymemory(src: str) -> Optional[str]:
    resp = requests.get("https://api.mymemory.translated.net/get", params={"q": src, "langpair": "en|he"},
                        headers={"User-Agent": "Mozilla/5.0"}, timeout=5)
    resp.raise_for_status()
    data = resp.json()
    if data.get("responseStatus") not in (200, "200"):
        raise ValueError(f"status {data.get('responseStatus')}")       # e.g. the daily quota is used up
    return (data.get("responseData") or {}).get("translatedText") or None


def _translate_vercel(src: str) -> Optional[str]:
    """v113 (28.12.2026: Google and MyMemory answered 429 to every request from this server's address): the same question
    through our own function on Vercel (api/translate.js), which also keeps each answer for 30 days."""
    resp = requests.get(f"{push_alerts.SITE}/api/translate", params={"q": src[:700]}, headers={"User-Agent": "swing-desk-server"}, timeout=9)
    resp.raise_for_status()
    return resp.json().get("he") or None


# v113b: Vercel first. Google asked directly refused this server all day, and every 10 minutes a visitor waited for the retry.
_TRANSLATORS = (("vercel", _translate_vercel), ("google gtx", _translate_gtx), ("google dict", _translate_dict),
                ("mymemory", _translate_mymemory))
TRANSLATE_BATCH_MAX = 12        # = MAX_TEXTS in api/translate.js


def _translate_batch(texts: list) -> dict:
    """v113b (28.12.2026: 8 headlines took 4-14 s, one alone 0.6 s): opening 8 secure connections at once is what this server's
    0.1 CPU is slow at. All the headlines of a page in one request. {text: Hebrew}; what is missing is asked one by one."""
    want = [t for t in texts if t not in _headline_translation_cache][:TRANSLATE_BATCH_MAX]
    if len(want) < 2 or (_translate_state.get("vercel") or {}).get("until", 0.0) > time.time():
        return {}
    try:
        resp = requests.get(f"{push_alerts.SITE}/api/translate", params=[("q", prep_en(t)[:700]) for t in want],
                            headers={"User-Agent": "swing-desk-server"}, timeout=12)
        resp.raise_for_status()
        items = resp.json().get("items") or []
        got = {t: fix_he(he) for t, he in zip(want, items) if he} if len(items) == len(want) else {}
        _translate_note("vercel", None if got else "empty answer")
    except Exception as e:  # noqa: BLE001
        code = getattr(getattr(e, "response", None), "status_code", None)
        _translate_note("vercel", f"HTTP {code}" if code else type(e).__name__)
        return {}
    if len(_headline_translation_cache) + len(got) >= _HEADLINE_CACHE_MAX:
        _headline_translation_cache.clear()
    _headline_translation_cache.update(got)
    return got


def _translate_note(name: str, error: Optional[str]) -> None:
    with _translate_lock:
        s = _translate_state.setdefault(name, {"ok": 0, "failed": 0, "row": 0, "until": 0.0, "last_error": None})
        if error is None:
            s.update(ok=s["ok"] + 1, row=0, until=0.0)
        else:
            s.update(failed=s["failed"] + 1, row=s["row"] + 1, last_error=error[:120])
            if s["row"] >= TRANSLATE_FAILS_TO_PAUSE:
                s["until"] = time.time() + TRANSLATE_PAUSE_SEC


def translate_health() -> dict:
    """`live.stock_news.translate` in /api/data-health: which translation service answers from this server."""
    now = time.time()
    with _translate_lock:
        out = {name: {"ok": s["ok"], "failed": s["failed"], "paused": s["until"] > now, "last_error": s["last_error"]}
               for name, s in _translate_state.items()}
    # v112b: nothing said so while every service refused the server, and Hebrew visitors got English headlines
    down = len(out) == len(_TRANSLATORS) and all(s["paused"] for s in out.values())
    return {**out, "status": "warn" if down else "ok"}


def _translate_headline_free(text: str) -> str:
    """Free on-demand translation (no OpenAI cost, the owner's preference) for texts that are not translated ahead, like the
    headlines of one stock. The services are tried in order; when none answers the English is returned, not cached."""
    if text in _headline_translation_cache:
        return _headline_translation_cache[text]
    translated = None
    src = prep_en(text)   # v18: idioms rewritten first, known bad renderings fixed after (translation_fixes.py)
    until = lambda name: (_translate_state.get(name) or {}).get("until", 0.0)      # noqa: E731
    if all(until(name) > time.time() for name, _ask in _TRANSLATORS):      # all paused: one try, the one that is back first
        services = [min(_TRANSLATORS, key=lambda s: until(s[0]))]
    else:
        services = _TRANSLATORS
    for name, ask in services:
        if len(services) > 1 and until(name) > time.time():     # read again here: another headline may have paused it just now
            continue
        try:
            translated = ask(src)
            _translate_note(name, None if translated else "empty answer")
        except Exception as e:  # noqa: BLE001
            print(f"[warn] headline translation ({name}) failed: {type(e).__name__}: {e}")
            code = getattr(getattr(e, "response", None), "status_code", None)
            _translate_note(name, f"HTTP {code}" if code else type(e).__name__)     # not the message: it holds the whole address
        if translated:
            break
    if not translated:
        return text   # fall back to English rather than showing nothing — and NOT cached, so the next request retries
    result = fix_he(translated)
    if len(_headline_translation_cache) >= _HEADLINE_CACHE_MAX:
        _headline_translation_cache.clear()  # simple reset instead of LRU bookkeeping for this scale
    _headline_translation_cache[text] = result
    return result

@app.get("/api/stock-news/{ticker}")
def stock_news(ticker: str, limit: int = 6, lang: str = Query(default="en", pattern="^(en|he)$")):
    """Recent headlines for a specific ticker (yfinance, else Yahoo/Google News RSS — see _stock_news_raw).
    These are live, per-request titles — not pre-translated
    at scan time like the macro news feed — so when lang=he each title is
    run through the same free (no OpenAI cost) translation providers used
    by pipeline_b_news_aggregator.py, with a small in-memory cache since
    the same headline gets requested repeatedly while it's current."""
    ticker = _canon_ticker(ticker)
    limit = max(1, min(limit, 12))
    t0 = time.time()
    raw = _stock_news_raw(ticker)[:limit]
    t1 = time.time()
    titles = [it["title"] for it in raw]
    if lang == "he":
        # v87: the headlines were translated one after another — 8 web calls in a row, ~10 s for a stock nobody opened
        # lately (measured on CASY 9.12.2026). Now side by side; a headline already translated comes from memory.
        unique = list(dict.fromkeys(titles))
        got = _translate_batch(unique)                     # v113b: all of them in one request
        rest = [t for t in unique if t not in got]
        if len(rest) > 1 and any(t not in _headline_translation_cache for t in rest):
            with ThreadPoolExecutor(max_workers=min(len(rest), STOCK_NEWS_TRANSLATE_PARALLEL)) as ex:
                got.update(zip(rest, ex.map(_translate_headline_free, rest)))
        else:
            got.update({t: _translate_headline_free(t) for t in rest})
        titles = [got[t] for t in titles]
    _news_slowest(ticker, t1 - t0, time.time() - t1)
    return [{**it, "title": shown, "title_en": it["title"]}      # v59: the site searches the English one
            for it, shown in zip(raw, titles)]


STOCK_NEWS_TRANSLATE_PARALLEL = 8      # v108: the page asks for 8 headlines, 6 at a time meant waiting twice


# v28 (owner 3.11.2026: "every company I open has no news"): yf.Ticker().news failed from Render for EVERY ticker
# (502 "שגיאה בשליפת חדשות" — Yahoo blocks Render's address, like .info), so the news tab was always empty.
# Sources since v28c: Google News search by company name, topped up by yfinance / Yahoo's RSS feed (see below).
# Cached 15 minutes per ticker; a failing yfinance is skipped for 15 minutes.
_STOCK_NEWS_CACHE: dict = {}
_STOCK_NEWS_TTL = 15 * 60
_yf_news_blocked_until = 0.0

# v62: how Google News answered the stock-news searches today (this server process, ET day) — /api/data-health shows
# it as `live.stock_news`, so a block (Google's "We're sorry" / 429) is seen at the start of a work session, not by chance.
# Memory only, no database; it starts again from zero when Render restarts, like public_db_today_mb.
STOCK_NEWS_BLOCK_MIN_FAILS = 3          # fewer failures than this = a passing hiccup
STOCK_NEWS_BLOCK_SHARE = 0.5            # ... and at least this share of today's searches failed
_stock_news_stats: dict = {}
_ET_NEWS = ZoneInfo("America/New_York")


def _news_stat(ok: bool, error: Optional[str] = None) -> None:
    day = dt.now(_ET_NEWS).date().isoformat()
    s = _stock_news_stats
    if s.get("day") != day:
        s.clear()
        s.update({"day": day, "ok": 0, "failed": 0, "last_error": None, "last_error_at": None})
    if ok:
        s["ok"] += 1
    else:
        s["failed"] += 1
        s["last_error"] = (error or "")[:120]
        s["last_error_at"] = dt.now(timezone.utc).isoformat(timespec="seconds")


def _news_slowest(ticker: str, find: float, translate: float) -> None:
    """v106: 23.12.2026, one answer took 18.5 s and nothing said where: the slowest answer of the day, split into finding the
    headlines and translating them (`live.stock_news.slowest` in /api/data-health)."""
    if _stock_news_stats and find + translate > sum((_stock_news_stats.get("slowest") or {}).get(k, 0) for k in ("find_sec", "translate_sec")):
        _stock_news_stats["slowest"] = {"ticker": ticker, "find_sec": round(find, 1), "translate_sec": round(translate, 1)}


def stock_news_health(stats: Optional[dict] = None) -> dict:
    """{'status': ok|warn|info, ...today's counts}. warn = Google News refused at least STOCK_NEWS_BLOCK_MIN_FAILS of
    today's searches and at least half of them: the stock pages then show only Yahoo's few headlines, or none."""
    s = dict(_stock_news_stats if stats is None else stats)
    ok, failed = s.get("ok", 0), s.get("failed", 0)
    if not ok and not failed:
        return {**s, "status": "info", "detail": "no stock-news search since the server started today"}
    blocked = failed >= STOCK_NEWS_BLOCK_MIN_FAILS and failed >= STOCK_NEWS_BLOCK_SHARE * (ok + failed)
    return {**s, "status": "warn" if blocked else "ok",
            "detail": (f"Google News refused {failed} of {ok + failed} stock-news searches today"
                       if blocked else f"{ok} of {ok + failed} Google News searches answered")}


def _rss_items(url: str, google: bool = False) -> list:
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    out = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        publisher = (item.findtext("source") or "").strip() or None
        if google and publisher and title.endswith(" - " + publisher):
            title = title[: -len(" - " + publisher)].strip()    # Google appends " - Outlet" to every title
        # v59: Google's <source url="https://www.fool.com"> = the outlet's site. A Google News link opens Google's own page,
        # which some phone networks get as "We're sorry... automated queries" (owner 16.11.2026) — the site then
        # searches the headline on the outlet's site instead.
        src = item.find("source")
        site = ""
        if google and src is not None:
            try:
                site = (urlparse(src.get("url") or "").hostname or "").lower().removeprefix("www.")
            except Exception:  # noqa: BLE001
                site = ""
        if title and link:
            out.append({"title": title, "link": link, "publisher": publisher or ("Yahoo Finance" if not google else None),
                        "published": (item.findtext("pubDate") or "").strip() or None, "site": site or None})

    def when(it):                   # Google's search feed is ordered by relevance, not date
        try:
            return parsedate_to_datetime(it["published"]).timestamp()
        except Exception:
            return 0.0
    out.sort(key=when, reverse=True)
    return out


# v28c (owner 3.11.2026: "NVDA's articles are not about it"): Yahoo's RSS feed for a ticker is mostly general market
# stories (NVDA: 3 of 19 named Nvidia — the rest were Coca-Cola dividends, SpaceX, Intel; AAPL 1/19, BAC 0/19). A Google
# News search by the COMPANY NAME was 90-100% on topic (NVDA 94/100, AAPL 100/100, KO 90/100, GOOGL 98/100). So: Google
# News by name first, every source filtered to headlines that name the company or the ticker, Yahoo only tops it up.
_NEWS_NAME_NOISE_RE = re.compile(
    r"\([^)]*\)|\.com\b|[,.]|^\s*the\b|\b(inc|incorporated|corp|corporation|co|company|companies|plc|ltd|limited|holdings?|group|"
    r"n\.?v|s\.?a|ag|se|lp|llc|class [a-c]|common stock|ordinary shares|american depositary shares|"
    r"technologies|technology|platforms)\b", re.I)
_NEWS_GENERIC_WORDS = {"advanced", "american", "applied", "first", "general", "united", "international", "global",
                       "national", "bank", "new", "southern", "western", "eastern", "northern", "digital", "energy",
                       "public", "royal", "capital", "consolidated", "texas", "the", "west", "best", "home", "data"}
_NEWS_ALIASES = {"GOOGL": ["Google"], "GOOG": ["Google"], "META": ["Facebook", "Instagram"], "BRK-B": ["Berkshire"],
                 "BRK-A": ["Berkshire"], "BAC": ["BofA"]}
# quote pages that Google News lists as articles: "JPMorgan Chase & Co. (JPM) Stock Price, News, Quote & History",
# "JPM Stock Price and Chart — NYSE:JPM", and its title placeholder "META_TITLE_QUOTE"
_NEWS_QUOTE_PAGE_RE = re.compile(r"stock price,? (news|and chart|quote)|quote & history|price and chart|META_TITLE", re.I)


def _news_company_name(ticker: str, hint: Optional[str] = None) -> Optional[str]:
    """The company's name without "Inc."/"Corporation"/"(Class A)": S&P 500 list first (never waits for its download),
    then a name the caller already has (v61: the movers list's), then names the scanner saved for other stocks."""
    name = ((_sp500_map_nowait() or {}).get(ticker) or {}).get("name") or hint
    if not name:
        try:
            with db_cursor() as (conn, cur):
                cur.execute("""SELECT name FROM (
                                   SELECT company_name AS name FROM earnings_calendar WHERE ticker = %s AND company_name <> ''
                                   UNION ALL SELECT name FROM stock_leaders WHERE ticker = %s AND name <> '') n LIMIT 1""",
                            (ticker, ticker))
                row = cur.fetchone()
                name = row[0] if row else None
        except Exception as e:
            print(f"[warn] stock-news: company name lookup failed for {ticker}: {type(e).__name__}: {e}")
    if not name:
        return None
    short = re.sub(r"\s+", " ", _NEWS_NAME_NOISE_RE.sub(" ", name)).strip(" -&")
    return short if len(short) >= 2 else None


def _news_relevance_re(ticker: str, name: Optional[str]):
    """A headline is about the stock when it names the ticker (exact capitals, 2+ letters), the company (or its first
    distinctive word: "Palantir", "JPMorgan") or a well-known alias (Alphabet -> Google)."""
    base = ticker.split("-")[0]
    terms = list(_NEWS_ALIASES.get(ticker, []))
    if name:
        terms.append(name)
        first = name.split()[0]
        if len(name.split()) > 1 and len(first) >= 4 and first.lower() not in _NEWS_GENERIC_WORDS:
            terms.append(first)
    elif len(base) >= 4:
        terms.append(base)                       # "Oklo" for OKLO when no name is known
    parts = [r"(?<![A-Za-z$])\$?" + re.escape(base) + r"(?![A-Za-z])"] if len(base) >= 2 else []
    parts += [r"(?i:\b" + re.escape(t) + r"\b)" for t in terms]
    return re.compile("|".join(parts)) if parts else None


def _news_ts(published) -> float:
    """Seconds since 1970 for any of the date forms the sources give (epoch, ISO, RSS); 0 when unknown."""
    from email.utils import parsedate_to_datetime
    if isinstance(published, (int, float)):
        return float(published)
    s = str(published or "")
    for parse in (lambda v: dt.fromisoformat(v.replace("Z", "+00:00")), parsedate_to_datetime):
        try:
            d = parse(s)
            return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
        except Exception:
            continue
    return 0.0


def _stock_news_raw(ticker: str, name_hint: Optional[str] = None) -> list:
    """English headlines about one stock (title, link, publisher, published), newest first — only headlines that name
    the company or ticker, promo listicles and repeats removed. [] when every source failed."""
    global _yf_news_blocked_until
    hit = _STOCK_NEWS_CACHE.get(ticker)
    if hit and time.time() - hit[0] < _STOCK_NEWS_TTL:
        return hit[1]

    name = _news_company_name(ticker, name_hint)
    about = _news_relevance_re(ticker, name)

    def clean(items):
        items = [it for it in items if (about is None or about.search(it["title"]))
                 and not _NEWS_QUOTE_PAGE_RE.search(it["title"]) and not is_foreign_language(it["title"])]
        rows = _feed_clean([{**it, "summary_en": it["title"]} for it in items], set(), promo_only=True)
        return [{**{k: r[k] for k in ("title", "link", "publisher", "published")}, "site": r.get("site")} for r in rows]

    from urllib.parse import quote
    google_q = (f'"{name}" stock when:7d' if name else f'"{ticker.split("-")[0]}" stock when:14d')
    result = []
    try:
        result = clean(_rss_items(f"https://news.google.com/rss/search?q={quote(google_q)}&hl=en-US&gl=US&ceid=US:en",
                                  google=True))
        _news_stat(True)
    except Exception as e:
        _news_stat(False, f"{type(e).__name__}: {e}")
        print(f"[warn] stock-news Google News failed for {ticker}: {type(e).__name__}: {e}")

    items = []
    if len(result) < 8 and time.time() >= _yf_news_blocked_until:
        try:
            for it in yf.Ticker(ticker).news or []:
                content = it.get("content", it)  # newer yfinance versions nest under "content"
                title = content.get("title") or it.get("title")
                link = (content.get("canonicalUrl") or {}).get("url") or it.get("link")
                publisher = (content.get("provider") or {}).get("displayName") or it.get("publisher")
                published = content.get("pubDate") or it.get("providerPublishTime")
                if title and link:
                    items.append({"title": title, "link": link, "publisher": publisher, "published": published})
        except Exception as e:
            _yf_news_blocked_until = time.time() + _STOCK_NEWS_TTL
            print(f"[warn] stock-news yfinance failed ({type(e).__name__}: {e}) — using RSS for 15 minutes")
    if len(result) + len(clean(items)) < 8:
        try:
            items += _rss_items(f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={quote(ticker)}&region=US&lang=en-US")
        except Exception as e:
            print(f"[warn] stock-news Yahoo RSS failed for {ticker}: {type(e).__name__}: {e}")
    if items:                       # top up from Yahoo, same story once (_feed_clean compares the headline text)
        seen_links = {r["link"] for r in result}
        result = clean(result + [it for it in items if it["link"] not in seen_links])
    result.sort(key=lambda r: _news_ts(r["published"]), reverse=True)

    if result:                      # an empty answer is not cached, so the next request tries again
        if len(_STOCK_NEWS_CACHE) >= 300:
            _STOCK_NEWS_CACHE.clear()
        _STOCK_NEWS_CACHE[ticker] = (time.time(), result)
    return result



# ------------------------------------------------------------------
# Free-text stock search: works for ANY ticker, not just the ones the
# nightly scanner flagged. Pulls live data directly from Yahoo Finance
# on demand - no OpenAI call here, so it's instant and free to run.
# ------------------------------------------------------------------

# Two different naming conventions map to the same 11 SPDR sector ETFs:
# - The GICS official names used by our primary CSV source (get_sp500_info_map)
#   — e.g. "Information Technology", "Health Care", "Financials".
# - yfinance's .info sector field, used only as a fallback for tickers not
#   in the S&P 500 CSV — e.g. "Technology", "Healthcare", "Financial Services".
# Both conventions are merged into one dict so a sector name from either
# source resolves to the right ETF. (A previous version of this dict only
# had the yfinance-style names, so every CSV-sourced sector name failed to
# match at all — that was the sector/peer comparison bug.)
YF_SECTOR_TO_ETF = {
    # GICS official names (CSV / primary source)
    "Information Technology": "XLK",
    "Health Care": "XLV",
    "Financials": "XLF",
    "Consumer Discretionary": "XLY",
    "Consumer Staples": "XLP",
    "Energy": "XLE",
    "Industrials": "XLI",
    "Materials": "XLB",
    "Real Estate": "XLRE",
    "Communication Services": "XLC",
    "Utilities": "XLU",
    # yfinance .info naming (fallback path, non-S&P-500 tickers)
    "Technology": "XLK",
    "Financial Services": "XLF",
    "Healthcare": "XLV",
    "Consumer Cyclical": "XLY",
    "Consumer Defensive": "XLP",
    "Basic Materials": "XLB",
}

# GICS Sub-Industry -> a more targeted ETF than the broad sector SPDR above
# (e.g. semiconductors specifically vs. "Information Technology" broadly).
# Covers the sub-industries that actually show up often in a US large/mid
# cap swing-scanning universe — not exhaustive, and unmapped sub-industries
# simply fall back to the sector-level ETF (still shown, just less precise).
YF_SUB_INDUSTRY_TO_ETF = {
    "Semiconductors": "SOXX",
    "Semiconductor Materials & Equipment": "SOXX",
    "Application Software": "IGV",
    "Systems Software": "IGV",
    "Interactive Media & Services": "XLC",
    "Biotechnology": "IBB",
    "Pharmaceuticals": "XPH",
    "Health Care Equipment": "IHI",
    "Managed Health Care": "IHF",
    "Banks": "KBE",
    "Diversified Banks": "KBE",
    "Regional Banks": "KRE",
    "Homebuilding": "ITB",
    "Oil & Gas Exploration & Production": "XOP",
    "Oil & Gas Equipment & Services": "XES",
    "Passenger Airlines": "JETS",
    "Aerospace & Defense": "ITA",
    "Metals & Mining": "XME",
    "Steel": "SLX",
    "Homefurnishing Retail": "XRT",
    "Broadline Retail": "XRT",
    "Apparel Retail": "XRT",
    "Restaurants": "XRT",
    "Asset Management & Custody Banks": "KBWI",
    "Life & Health Insurance": "KIE",
    "Property & Casualty Insurance": "KIE",
    "Investment Banking & Brokerage": "IAI",
    "Automobile Manufacturers": "CARZ",
    "Homeowners' Insurance": "KIE",
}


# Ticker -> {sector, name}, sourced from the same plain-CSV S&P 500 list the
# scanner already uses (see pipeline_a_scanner.py's fetch_sp500_tickers —
# same reasoning applies: no HTML-parsing dependency, and critically, no
# reliance on yfinance's .info, which this deployment's cloud IP gets
# rate-limited/blocked on far more often than a plain CSV download.
# Cached for a day since sector/constituent changes are rare.
_sp500_info_cache = {"data": {}, "ts": 0}
SP500_INFO_CACHE_TTL = 86400  # 24 hours


def get_sp500_info_map() -> dict:
    now = time.time()
    if _sp500_info_cache["data"] and (now - _sp500_info_cache["ts"]) < SP500_INFO_CACHE_TTL:
        return _sp500_info_cache["data"]
    try:
        resp = requests.get(
            "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/master/data/constituents.csv",
            timeout=15,
        )
        resp.raise_for_status()
        table = pd.read_csv(io.StringIO(resp.text))
        sector_col = "GICS Sector" if "GICS Sector" in table.columns else "Sector"
        sub_industry_col = "GICS Sub-Industry" if "GICS Sub-Industry" in table.columns else None
        name_col = "Security" if "Security" in table.columns else "Name"
        mapping = {}
        for _, row in table.iterrows():
            symbol = str(row["Symbol"]).strip().replace(".", "-")
            mapping[symbol] = {
                "sector": str(row[sector_col]).strip() if pd.notna(row.get(sector_col)) else None,
                "sub_industry": str(row[sub_industry_col]).strip() if sub_industry_col and pd.notna(row.get(sub_industry_col)) else None,
                "name": str(row[name_col]).strip() if pd.notna(row.get(name_col)) else None,
            }
        _sp500_info_cache["data"] = mapping
        _sp500_info_cache["ts"] = now
        return mapping
    except Exception as e:
        print(f"[warn] failed to fetch S&P 500 sector/name list: {e}")
        return _sp500_info_cache["data"]  # serve last-good if we have it, else empty


def _sp500_map_nowait() -> dict:
    """The S&P 500 map without ever making a request wait for (or retry) the download: /api/stocks is polled by every
    visitor every 20 seconds. A missing/stale map is refreshed in a background thread, at most one at a time."""
    c = _sp500_info_cache
    if (not c["data"] or time.time() - c["ts"] > SP500_INFO_CACHE_TTL) and not c.get("loading") \
            and time.time() - c.get("tried", 0) > 600:
        c["loading"], c["tried"] = True, time.time()

        def run():
            try:
                get_sp500_info_map()
            finally:
                c["loading"] = False
        threading.Thread(target=run, daemon=True).start()
    return c["data"]


# v59 (owner 16.11.2026): a small "S&P 500" / "Nasdaq-100" tag on the stock page. The same two public lists the scanner
# uses (pipeline_a_scanner.fetch_sp500_tickers / fetch_nasdaq100_tickers), kept in memory for a day — no database. The
# site asks once and keeps the answer in the browser for a day.
NASDAQ100_URL = "https://yfiua.github.io/index-constituents/constituents-nasdaq100.csv"
_index_members_cache = {"data": None, "ts": 0.0, "tried": 0.0}


def _fetch_nasdaq100() -> list:
    import csv
    resp = requests.get(NASDAQ100_URL, timeout=15)
    resp.raise_for_status()
    rows = list(csv.reader(io.StringIO(resp.text)))
    if not rows:
        return []
    col = rows[0].index("Symbol") if "Symbol" in rows[0] else 0
    return sorted({r[col].strip().replace(".", "-") for r in rows[1:] if len(r) > col and r[col].strip()})


@app.get("/api/index-members")
def get_index_members():
    c = _index_members_cache
    if c["data"] and time.time() - c["ts"] < SP500_INFO_CACHE_TTL:
        return c["data"]
    if c["data"] and time.time() - c["tried"] < 600:      # a failing source is asked again after 10 minutes, not per visitor
        return c["data"]
    c["tried"] = time.time()
    sp = sorted(get_sp500_info_map().keys())
    try:
        ndx = _fetch_nasdaq100()
    except Exception as e:  # noqa: BLE001
        print(f"[warn] index-members: Nasdaq-100 list failed: {type(e).__name__}: {e}")
        ndx = (c["data"] or {}).get("nasdaq100") or []
    if len(sp) < 400 or len(ndx) < 90:          # a cut list would tag real members as "not in the index"
        return c["data"] or {"available": False}
    c["data"], c["ts"] = {"available": True, "sp500": sp, "nasdaq100": ndx}, time.time()
    return c["data"]


# Yahoo's sector names -> the GICS names of the S&P 500 list (Energy, Industrials, Utilities... are the same in both)
_SECTOR_NORM = {"Technology": "Information Technology", "Financial Services": "Financials", "Healthcare": "Health Care",
                "Consumer Cyclical": "Consumer Discretionary", "Consumer Defensive": "Consumer Staples",
                "Basic Materials": "Materials"}


def _norm_sector(s):
    s = (s or "").strip()
    return _SECTOR_NORM.get(s, s) or None


SECTOR_RETURN_TTL = 30 * 60
_sector_return_cache: dict = {}


def ytd_start(index) -> int:
    """v115: where a year-to-date line starts: the last bar BEFORE the year of the newest bar (31.12's close), like every
    broker shows it. It started at the year's first close, so on the first session of a year there was one bar and nothing
    to compare: 0% for every sector, and "not enough data" in the comparison of stocks. Before that first session the line
    is still the old year's."""
    years = pd.DatetimeIndex(index).year
    return max(int((years < years[-1]).sum()) - 1, 0) if len(years) else 0


def _period_closes(tk, period: str) -> pd.Series:
    """Daily closes of a sector tab's period, the first one = the base. As-traded prices, like the rest of the site (v115:
    these two boxes still had dividend-adjusted ones)."""
    if period == "YTD":
        start = f"{(dt.now(_EM_NY) - timedelta(days=10)).year - 1}-12-10"
        hist = tk.history(start=start, interval="1d", auto_adjust=False)
    else:
        hist = tk.history(period=SECTOR_PERIOD_MAP[period], interval="1d", auto_adjust=False)
    if hist is None or hist.empty:
        return pd.Series(dtype=float)
    closes = fix_unadjusted_splits(hist)["Close"].dropna()
    return closes.iloc[ytd_start(closes.index):] if period == "YTD" else closes


def _own_hist(future, ticker: str):
    try:
        closes = future.result(timeout=30)
    except Exception:
        raise HTTPException(status_code=502, detail="שגיאה בשליפת הנתונים")
    if closes is None or closes.empty:
        raise HTTPException(status_code=404, detail=f"הטיקר {ticker} לא נמצא")
    return closes


@app.get("/api/sector-comparison/{ticker}")
@_cached_answer(ttl_sec=600, max_keys=128)
def get_sector_comparison(ticker: str, period: str = Query(default="1Y", pattern="^(1M|3M|YTD|1Y)$")):
    """How has this stock performed vs. the SPDR ETF for its own sector,
    over a selectable window (same 1M/3M/YTD/1Y choices as the home page's
    sector view). Also compares against a small sample of same-GICS-
    sub-industry peers (a narrower, more specific grouping than the 11
    broad SPDR sectors — e.g. 'Semiconductors' rather than just
    'Technology') since there's no free ETF for most sub-industries to
    compare against directly."""
    ticker = _canon_ticker(ticker)
    tk = yf.Ticker(ticker)
    # v99c (stock page 20.12: 6.8 s): the stock's own prices are asked together with the ETFs and peers below, not first
    own_pool = ThreadPoolExecutor(max_workers=1)
    own_future = own_pool.submit(_period_closes, tk, period)
    own_pool.shutdown(wait=False)

    sp500_map = get_sp500_info_map()
    if ticker not in sp500_map:
        _own_hist(own_future, ticker)              # not an S&P 500 name: make sure it exists before any other work
    own_info = sp500_map.get(ticker) or {}
    sector_name = own_info.get("sector")
    sub_industry = own_info.get("sub_industry")
    # Only fall back to .info if the CSV didn't have this ticker at all
    # (i.e. it's not in the S&P 500) — .info is unreliable from this
    # deployment, so it's a last resort, not a first choice.
    if not sector_name:
        sector_name = _get_info_with_retry(tk, ticker, "sector-comparison").get("sector")

    etf_ticker = YF_SECTOR_TO_ETF.get(sector_name)
    # A sub-industry-specific ETF (e.g. SOXX for Semiconductors, IGV for
    # software) is a much closer comparison than the broad 11-sector SPDR
    # alone — "how did this stock do vs. its actual niche" rather than
    # just "vs. tech broadly". YF_SUB_INDUSTRY_TO_ETF already existed in
    # this file but was never actually wired into this endpoint.
    sub_industry_etf_ticker = YF_SUB_INDUSTRY_TO_ETF.get(sub_industry) if sub_industry else None

    peer_tickers = []
    if sub_industry:
        peer_tickers = [
            sym for sym, meta in sp500_map.items()
            if meta.get("sub_industry") == sub_industry and sym != ticker
        ][:4]

    # ETF + up to 4 peers used to be fetched one at a time (up to 5
    # sequential yfinance .history() round trips after the stock's own
    # call) — slow enough on a cold Render/Neon wake-up to blow past the
    # frontend's timeout and vanish silently. Fetching them concurrently
    # cuts that to roughly the time of the single slowest call.
    def _fetch_return(sym: str):
        # v99c: an ETF's / a peer's return is the same for every stock of the sector — kept SECTOR_RETURN_TTL
        hit = _sector_return_cache.get((sym, period))
        if hit and time.time() - hit[0] < SECTOR_RETURN_TTL:
            return hit[1]
        try:
            closes = _period_closes(yf.Ticker(sym), period)
            if closes.empty:
                return None
            value = round((float(closes.iloc[-1]) / float(closes.iloc[0]) - 1) * 100, 2)
            if len(_sector_return_cache) > 2000:
                _sector_return_cache.clear()
            _sector_return_cache[(sym, period)] = (time.time(), value)
            return value
        except Exception as e:
            print(f"[warn] sector-comparison: fetch failed for {sym}: {e}")
            return None

    def _fetch_pe_and_cap(sym: str):
        # Uses the same SEC-based fundamentals as /api/fundamentals
        # (cached, so repeat views are instant) instead of yfinance's
        # often-blocked .info — this was the actual reason peer P/E and
        # market cap kept showing "—" even after the main ticker's own
        # numbers were fixed.
        # v18 memory guard: only the stock itself gets a full SEC build here (shared with /api/fundamentals). Peers use
        # an already-cached result, else the scanner's stock_estimates row (trailing P/E + market cap from Yahoo, saved
        # twice a day) — 4 extra SEC builds per page view were what pushed Render past 512 MB.
        try:
            if sym == ticker:
                fund = _get_fundamentals_cached(sym)
                return {"pe_ratio": fund.get("trailing_pe"), "market_cap": fund.get("market_cap")}
            stored = _fund_peek(sym)      # v21: memory or the stored copy (the nightly job covers S&P 500)
            if stored:
                return {"pe_ratio": stored.get("trailing_pe"), "market_cap": stored.get("market_cap")}
            with db_cursor(dict_cursor=True) as (conn, cur):
                cur.execute("SELECT to_regclass('stock_estimates') IS NOT NULL AS ok")
                if not cur.fetchone()["ok"]:
                    return {"pe_ratio": None, "market_cap": None}
                cur.execute("SELECT trailing_pe, market_cap FROM stock_estimates WHERE ticker = %s", (sym,))
                row = cur.fetchone()
            if not row:
                return {"pe_ratio": None, "market_cap": None}
            return {"pe_ratio": round(float(row["trailing_pe"]), 1) if row["trailing_pe"] else None,
                    "market_cap": float(row["market_cap"]) if row["market_cap"] else None}
        except Exception as e:
            print(f"[warn] sector-comparison: valuation failed for {sym}: {e}")
            return {"pe_ratio": None, "market_cap": None}

    etf_return = None
    sub_industry_etf_return = None
    peers = []
    own_valuation = {"pe_ratio": None, "market_cap": None}
    with ThreadPoolExecutor(max_workers=8) as pool:
        etf_future = pool.submit(_fetch_return, etf_ticker) if etf_ticker else None
        sub_etf_future = pool.submit(_fetch_return, sub_industry_etf_ticker) if sub_industry_etf_ticker else None
        own_val_future = pool.submit(_fetch_pe_and_cap, ticker)
        peer_futures = {
            pool.submit(_fetch_return, sym): (sym, pool.submit(_fetch_pe_and_cap, sym))
            for sym in peer_tickers
        }
        if etf_future:
            etf_return = etf_future.result()
        if sub_etf_future:
            sub_industry_etf_return = sub_etf_future.result()
        own_valuation = own_val_future.result()
        for fut, (sym, val_future) in peer_futures.items():
            peer_return = fut.result()
            val = val_future.result()
            if peer_return is not None:
                peers.append({
                    "ticker": sym,
                    "name": (sp500_map.get(sym) or {}).get("name"),
                    "return": peer_return,
                    "pe_ratio": val.get("pe_ratio"),
                    "market_cap": val.get("market_cap"),
                })

    own_closes = _own_hist(own_future, ticker)
    stock_return = round((float(own_closes.iloc[-1]) / float(own_closes.iloc[0]) - 1) * 100, 2)

    # Where does this stock's own trailing P/E rank among the peer group
    # (cheapest to most expensive)? Skipped for a peer group of 0-1 (no
    # meaningful ranking) or when the stock's own P/E isn't available.
    valuation_rank = None
    if own_valuation.get("pe_ratio") and len(peers) >= 2:
        peer_pes = [p["pe_ratio"] for p in peers if p.get("pe_ratio")]
        if peer_pes:
            all_pes = sorted(peer_pes + [own_valuation["pe_ratio"]])
            rank = all_pes.index(own_valuation["pe_ratio"]) + 1  # 1 = cheapest
            valuation_rank = {"rank": rank, "of": len(all_pes)}

    return {
        "ticker": ticker,
        "period": period,
        "sector": sector_name,
        "sector_etf": etf_ticker,
        "sub_industry": sub_industry,
        "sub_industry_etf": sub_industry_etf_ticker,
        "stock_return": stock_return,
        "sector_return": etf_return,
        "sub_industry_return": sub_industry_etf_return,
        "sub_industry_peers": peers,
        "own_pe_ratio": own_valuation.get("pe_ratio"),
        "own_market_cap": own_valuation.get("market_cap"),
        "valuation_rank": valuation_rank,  # {rank, of} - 1 = cheapest P/E in the peer group
    }


@app.get("/api/signal-history/{ticker}")
@_cached_answer(ttl_sec=600, max_keys=256)
def get_signal_history(ticker: str, limit: int = Query(default=20, ge=1, le=100)):
    """Every past scan signal for one specific ticker — the pattern that
    fired, when, and (once resolved) how it played out. Powers the
    'has this stock done this before?' section of the stock deep-dive page."""
    ticker = _canon_ticker(ticker)
    # v28: one row per day and pattern (the latest scan of that day) — several scans a day listed AAPL's
    # "trendline support" three times for 29.10
    with db_cursor(dict_cursor=True) as (conn, cur):
        cur.execute(
            """
            SELECT * FROM (
                SELECT DISTINCT ON (timestamp::date, pattern_type)
                       ticker, timestamp, pattern_type, swing_score, rs_rating,
                       entry_price, forward_return_10d, forward_return_20d
                FROM scanned_stocks
                WHERE ticker = %s AND pattern_type IS NOT NULL
                ORDER BY timestamp::date, pattern_type, timestamp DESC
            ) per_day
            ORDER BY timestamp DESC
            LIMIT %s
            """,
            (ticker, limit),
        )
        rows = cur.fetchall()
    return [
        {
            "date": r["timestamp"].strftime("%Y-%m-%d"),
            "pattern_type": r["pattern_type"],
            "swing_score": r["swing_score"],
            "rs_rating": r["rs_rating"],
            "entry_price": r["entry_price"],
            "return_10d": r["forward_return_10d"],
            "return_20d": r["forward_return_20d"],
        }
        for r in rows
    ]


def _get_info_with_retry(tk, ticker: str, context: str) -> dict:
    """yfinance's .info fails often from this deployment (see notes
    throughout this file) — but not always for the same reason. Some
    failures are a hard block, but some are just a transient rate-limit
    blip, which a single short retry clears up. This isn't a fix for the
    underlying reliability problem, just cheap insurance against the
    failures that would have succeeded on the very next attempt.

    v18 circuit breaker: measured on 26.10.2026, .info was blocked for EVERY ticker from Render, so each stock page
    paid two failed attempts + 1.2s sleep (lookup AND fundamentals). After a double failure .info is skipped for
    _INFO_BREAKER_SEC; everything that uses it already has a fallback (CSV name/sector, SEC market cap / P/E)."""
    global _info_blocked_until
    if time.time() < _info_blocked_until:
        return {}
    for attempt in (1, 2):
        try:
            info = tk.info
            if info:
                _info_blocked_until = 0.0
                return info
        except Exception as e:
            print(f"[warn] {context}: .info attempt {attempt} failed for {ticker}: {e}")
        if attempt == 1:
            time.sleep(1.2)
    _info_blocked_until = time.time() + _INFO_BREAKER_SEC
    print(f"[info] yfinance .info unavailable — skipping it for {_INFO_BREAKER_SEC // 60} minutes")
    return {}


_INFO_BREAKER_SEC = 15 * 60
_info_blocked_until = 0.0


_sec_description_cache = {}  # ticker -> (timestamp, description_or_None)
SEC_DESCRIPTION_CACHE_TTL = 86400  # 24h — this barely changes


def _wikipedia_summary(company_name: str) -> Optional[str]:
    """A real 2-4 sentence business description, free and keyless, for
    when yfinance's .info-only longBusinessSummary is blocked (the usual
    case from this deployment's IP). Resolves the likely Wikipedia page
    via opensearch first since ticker-derived company names rarely match
    the exact page title (e.g. SEC's "Apple Inc." vs the page
    "Apple_Inc."), then pulls the REST summary extract."""
    try:
        search_resp = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={"action": "opensearch", "search": company_name, "limit": 1, "namespace": 0, "format": "json"},
            headers=SEC_HEADERS, timeout=8,
        )
        search_resp.raise_for_status()
        results = search_resp.json()
        titles = results[1] if len(results) > 1 else []
        if not titles:
            return None
        title = titles[0]
        summary_resp = requests.get(
            f"https://en.wikipedia.org/api/rest_v1/page/summary/{requests.utils.quote(title)}",
            headers=SEC_HEADERS, timeout=8,
        )
        summary_resp.raise_for_status()
        extract = summary_resp.json().get("extract")
        # Wikipedia's opensearch can match a same-named but unrelated
        # page (a person, a place) for an obscure ticker — a disambig
        # stub or clearly-off-topic result isn't worth showing.
        if extract and len(extract) > 40:
            return extract
        return None
    except Exception as e:
        print(f"[info] Wikipedia fallback description unavailable for '{company_name}' (non-fatal): {e}")
        return None


def _sec_fallback_description(ticker: str) -> Optional[str]:
    """yfinance's longBusinessSummary comes only from .info, which this
    deployment's IP gets blocked from more often than not. Try Wikipedia
    first for a real business summary; fall back to SEC's minimal (but
    always-available, sourced) name + SIC industry classification if
    Wikipedia doesn't have a good match."""
    cached = _sec_description_cache.get(ticker)
    if cached and (time.time() - cached[0]) < SEC_DESCRIPTION_CACHE_TTL:
        return cached[1]
    try:
        cik10 = _get_cik_map().get(ticker)
        if not cik10:
            return None
        resp = requests.get(f"https://data.sec.gov/submissions/CIK{cik10}.json", headers=SEC_HEADERS, timeout=10)
        resp.raise_for_status()
        j = resp.json()
        name = j.get("name")
        sic_desc = j.get("sicDescription")

        desc = _wikipedia_summary(name) if name else None
        if not desc and name and sic_desc:
            desc = f"{name} — SEC industry classification: {sic_desc}."

        _sec_description_cache[ticker] = (time.time(), desc)
        return desc
    except Exception as e:
        print(f"[info] SEC fallback description unavailable for {ticker} (non-fatal): {e}")
        return None


def _find_swing_points(values, mode="low", span=2):
    """Same local-extremum logic as pipeline_a_scanner.py's
    find_swing_points (duplicated rather than imported — api_server.py
    deliberately doesn't depend on that module, see note above the
    earnings-calendar endpoint): a bar strictly higher/lower than each
    of its `span` neighbors on both sides."""
    out = []
    for i in range(span, len(values) - span):
        if mode == "high":
            if all(values[i] > values[i-k] for k in range(1, span+1)) and \
               all(values[i] > values[i+k] for k in range(1, span+1)):
                out.append((i, float(values[i])))
        else:
            if all(values[i] < values[i-k] for k in range(1, span+1)) and \
               all(values[i] < values[i+k] for k in range(1, span+1)):
                out.append((i, float(values[i])))
    return out


def _tested_times_he(n) -> str:
    """'נבחנה N פעמים בעבר' with correct Hebrew for one touch ("נבחנה 1 פעמים" read wrong)."""
    if n == 1:
        return "נבחנה פעם אחת בעבר"
    return f"נבחנה {n if n else 'כמה'} פעמים בעבר"


def _ago_he(days) -> str:
    """When a breakout happened, counted in trading sessions (v27). None/0 = the latest close."""
    if not days:
        return "בסגירה האחרונה"
    return "לפני יום מסחר אחד" if days == 1 else f"לפני {days} ימי מסחר"


def _ago_en(days) -> str:
    if not days:
        return "on the latest close"
    return "1 trading day ago" if days == 1 else f"{days} trading days ago"


def _fmt_date(ts) -> str:
    return pd.Timestamp(ts).strftime("%Y-%m-%d")


# ------------------------------------------------------------------
# Deep-dive "current technical setup" — an on-demand, single-ticker
# version of the scanner's pattern detectors (see the 15 detect_*
# functions in pipeline_a_scanner.py), reimplemented standalone here
# rather than imported (see the note above the earnings-calendar
# endpoint on why api_server.py doesn't depend on that module).
#
# The key difference from the scanner: the scanner only fires ON THE
# DAY a pattern actually triggers (binary yes/no, for that day's alert
# feed). This is for a person looking at ONE stock right now and asking
# "is a setup approaching" — so these also recognize a pattern that's
# still forming and report how far price is from the trigger, not just
# whether it already crossed. Each detector below returns None (not a
# candidate) or a dict with: pattern id, stage ("approaching" or
# "triggered"/"holding"), the key price level, distance_pct (how far,
# in %, from that level right now), an optional measured-move target
# (only for patterns where that's a standard, well-defined technique —
# cup & handle, triangles, flags), and `lines` — the raw coordinates
# needed to actually draw the level/trendline/pattern on a chart.
# ------------------------------------------------------------------


# ------------------------------------------------------------------
# Cup & Handle — how the cup is found (v10)
# ------------------------------------------------------------------
# The old version took the "left rim" as the highest close of the first third
# of a 65-bar window and the "right rim" as the highest close of the later
# part, requiring only right >= 0.95 * left — with NO upper bound. In a strong
# rally that made the right rim simply today's high, so a tiny old dip became
# "the cup" and a stock that had already doubled was reported as breaking out
# at its latest high (and the target was an old small depth added to it).
#
# Now a cup has to look like one: rim -> decline of 12-35% -> recovery back to
# within 5% of the SAME rim, the bottom roughly mid-way (not a V at either
# edge), 20-110 bars long. The breakout line is the LEFT rim (the real
# resistance the cup is trying to clear). The scanner only flags a FRESH
# breakout: first close above the rim within the last _CUP_FRESH_BARS bars and
# not more than _CUP_MAX_EXTENSION above it.
# Twin of find_cup() in pipeline_a_scanner.py — change both together.
_CUP_SEARCH_BARS = 130
_CUP_MIN_BARS = 20
_CUP_MAX_BARS = 110
_CUP_MIN_DEPTH = 0.12
_CUP_MAX_DEPTH = 0.35
_CUP_RIM_TOL = 0.05
_CUP_FRESH_BARS = 5
_CUP_MAX_EXTENSION = 0.08


def _find_cup(closes) -> Optional[dict]:
    """Best cup ending at the last bar, or None. `closes` = 1-D numpy array."""
    n = len(closes)
    if n < _CUP_MIN_BARS + 10:
        return None
    best = None
    for iL in range(4, n - _CUP_MIN_BARS):
        pL = float(closes[iL])
        # left rim must be a real local high (highest close within +-4 bars)
        if pL < closes[max(0, iL - 4):iL + 5].max():
            continue
        # walk right: drop >= MIN_DEPTH, then recover to within RIM_TOL of pL
        low, iB, dropped, iR = pL, iL, False, None
        for k in range(iL + 1, min(n, iL + _CUP_MAX_BARS + 1)):
            c = float(closes[k])
            if c > pL * 1.02 and not dropped:
                break                        # a higher high came first: pL is not the rim
            if c < low:
                low, iB = c, k
            if (pL - low) / pL >= _CUP_MIN_DEPTH:
                dropped = True
            if dropped and c >= pL * (1 - _CUP_RIM_TOL):
                iR = k
                break
        if iR is None:
            continue
        depth = (pL - low) / pL
        span = iR - iL
        if depth > _CUP_MAX_DEPTH or span < _CUP_MIN_BARS:
            continue
        if not (0.2 * span <= iB - iL <= 0.8 * span):
            continue                         # bottom jammed against one edge = V / ramp, not a cup
        # rounded bottom: a V spends ~20% of its bars in the lowest fifth of the depth,
        # a real U/saucer spends well over a quarter of them there
        cup_seg = closes[iL:iR + 1]
        if float((cup_seg <= low + (pL - low) * 0.2).mean()) < 0.28:
            continue
        # first close ABOVE the rim after the recovery = the breakout
        iX = None
        for k in range(iR, n):
            if closes[k] > pL:
                iX = k
                break
        today = float(closes[-1])
        if iX is None:
            # not broken out yet: only interesting while still within the rim tolerance
            if today < pL * (1 - _CUP_RIM_TOL):
                continue
        else:
            if today <= pL:
                continue                      # broke out then fell back under the rim
        cand = {"iL": iL, "pL": pL, "iB": iB, "pB": float(low), "iR": iR, "iX": iX,
                "depth": depth, "today": today,
                "days_since_breakout": None if iX is None else n - 1 - iX,
                "extension": today / pL - 1}
        # prefer the cup whose recovery is most recent; tie -> longer cup
        if best is None or (iR, span) > (best["iR"], best["iR"] - best["iL"]):
            best = cand
    if best is None:
        return None
    # handle: after the right-side recovery, a short shallow pullback before the breakout
    iR, iX = best["iR"], best["iX"]
    end = iX if iX is not None else n - 1
    handle = False
    if end - iR >= 5:
        seg = closes[iR:end + 1]
        peak = float(seg.max())
        pullback = (peak - float(seg.min())) / peak
        handle = (end - iR) <= 25 and 0.02 <= pullback <= best["depth"] * 0.5
    best["handle"] = bool(handle)
    return best


def _cup_lines(window: pd.DataFrame, cup: dict) -> list:
    """Cup outline = the smoothed real closes from the left rim to the right-side
    recovery (so it hugs the price instead of a 3-point V), plus the rim line."""
    dates = window.index
    closes = window["Close"].values
    iL, iR = cup["iL"], cup["iR"]
    sm = pd.Series(closes).rolling(5, center=True, min_periods=1).mean().values
    step = max(1, (iR - iL) // 22)
    idxs = list(range(iL, iR + 1, step))
    if idxs[-1] != iR:
        idxs.append(iR)
    pts = [[_fmt_date(dates[i]), round(float(sm[i]), 2)] for i in idxs]
    pts[0][1] = round(cup["pL"], 2)
    return [
        {"type": "curve", "label_he": "כוס", "label_en": "Cup", "points": pts},
        {"type": "horizontal", "label_he": "שפת הכוס (קו פריצה)", "label_en": "Cup rim (breakout line)",
         "price": round(cup["pL"], 2), "from": _fmt_date(dates[iL]), "to": _fmt_date(dates[-1])},
    ]


def _cup_result(window: pd.DataFrame, cup: dict, stage: str) -> dict:
    rim, today = cup["pL"], cup["today"]
    depth_abs = rim - cup["pB"]
    target = rim + depth_abs
    ref = max(today, rim)                         # upside is measured from where price is NOW
    return {
        "pattern": "cup_and_handle",
        "stage": stage,
        "key_level": round(rim, 2),
        "distance_pct": round((rim - today) / today * 100, 2),
        "target_price": round(target, 2),
        "target_pct": round((target - ref) / ref * 100, 1),
        "cup_depth_pct": round(cup["depth"] * 100, 1),
        "handle": cup["handle"],
        "days_since_breakout": cup["days_since_breakout"],
        "extension_pct": round(cup["extension"] * 100, 1),
        "lines": _cup_lines(window, cup),
    }


def _scanner_rule_cup(hist: pd.DataFrame) -> Optional[dict]:
    window = hist.tail(_CUP_SEARCH_BARS)
    if len(window) < 65:
        return None
    cup = _find_cup(window["Close"].values)
    if not cup or cup["iX"] is None:
        return None
    if cup["days_since_breakout"] > _CUP_FRESH_BARS or cup["extension"] > _CUP_MAX_EXTENSION:
        return None
    return _cup_result(window, cup, "triggered")


def _setup_cup_and_handle(hist: pd.DataFrame) -> Optional[dict]:
    scan_rule = _scanner_rule_cup(hist)  # scanner parity: see SCANNER PARITY note
    if scan_rule:
        return scan_rule
    window = hist.tail(_CUP_SEARCH_BARS)
    if len(window) < 65:
        return None
    cup = _find_cup(window["Close"].values)
    if not cup:
        return None
    if cup["iX"] is None:
        return _cup_result(window, cup, "approaching")   # recovered to within 5% of the rim, not through it yet
    # Broke out EARLIER (not a fresh scanner-grade breakout): still worth showing, honestly
    # labelled, while it is recent and the measured-move target has not been reached yet.
    if cup["days_since_breakout"] <= 40 and cup["today"] < cup["pL"] + (cup["pL"] - cup["pB"]):
        return _cup_result(window, cup, "triggered")
    return None


def _setup_ascending_triangle(hist: pd.DataFrame) -> Optional[dict]:
    scan_rule = _scanner_rule_asc_triangle(hist)  # scanner parity: see SCANNER PARITY note
    if scan_rule:
        return scan_rule
    lookback = 100
    if len(hist) < lookback:
        return None
    window = hist.tail(lookback)
    dates = window.index
    highs = window["High"].values
    lows = window["Low"].values

    swing_highs = _find_swing_points(highs, mode="high")
    swing_lows = _find_swing_points(lows, mode="low")
    if len(swing_highs) < 2 or len(swing_lows) < 2:
        return None

    high_vals = [v for _, v in swing_highs]
    flat_top = float(np.mean(high_vals))
    if (max(high_vals) - min(high_vals)) / flat_top > 0.03:
        return None  # highs aren't actually flat -> not this pattern

    # Rising support side: connect the FIRST and LAST swing low directly
    # (two real touched points) rather than a least-squares fit through
    # all of them — a regression line can drift and end up not actually
    # passing through any real low, which looks arbitrary on the chart.
    first_idx, first_val = swing_lows[0]
    last_idx, last_val = swing_lows[-1]
    if last_idx == first_idx or last_val <= first_val:
        return None  # lows must be rising -> squeezing toward the flat top
    slope = (last_val - first_val) / (last_idx - first_idx)
    intercept = first_val - slope * first_idx
    # every OTHER swing low must sit on/above this line — otherwise it's
    # not a real rising floor, just two connected points with a dip
    # between them that breaks the "squeeze" story.
    for i, v in swing_lows[1:-1]:
        line_val = slope * i + intercept
        if line_val > 0 and (line_val - v) / line_val > 0.02:
            return None

    today_close = float(window["Close"].iloc[-1])
    breakout_level = flat_top
    distance_pct = (breakout_level - today_close) / today_close * 100
    if distance_pct > 12:
        return None

    triangle_height = flat_top - first_val
    target_price = breakout_level + triangle_height
    stage = "triggered" if today_close >= breakout_level * 1.005 else "approaching"

    today_idx = len(window) - 1
    return {
        "pattern": "ascending_triangle",
        "stage": stage,
        "key_level": round(breakout_level, 2),
        "distance_pct": round(distance_pct, 2),
        "target_price": round(target_price, 2),
        "target_pct": round((target_price - breakout_level) / breakout_level * 100, 1),
        "lines": [
            {"type": "horizontal", "label_he": "התנגדות אופקית", "label_en": "Flat resistance",
             "price": round(flat_top, 2),
             "from": _fmt_date(dates[swing_highs[0][0]]), "to": _fmt_date(dates[-1])},
            {"type": "trend", "label_he": "תמיכה עולה", "label_en": "Rising support",
             "points": [
                 [_fmt_date(dates[first_idx]), round(float(first_val), 2)],
                 [_fmt_date(dates[-1]), round(float(slope * today_idx + intercept), 2)],
             ]},
        ],
    }


def _setup_ascending_trendline_support(hist: pd.DataFrame) -> Optional[dict]:
    scan_rule = _scanner_rule_asc_trendline(hist)  # scanner parity: see SCANNER PARITY note
    if scan_rule:
        return scan_rule
    # Not a scanner-grade bounce right now: still show a VALID rising support
    # line if price is within 3% below it or up to 10% above it.
    window = hist.tail(_TL_SEARCH_DAYS)
    fit = _fit_trendline(window, "support", lambda f: -3.0 <= f["dist_pct"] <= 10.0)
    if not fit:
        return None
    d = fit["dist_pct"]
    return {
        "pattern": "ascending_trendline_support",
        "stage": "holding" if d >= 0 else "approaching",
        "key_level": round(fit["value_today"], 2),
        "distance_pct": round(d, 2),
        "target_price": None,
        "target_pct": None,
        "touches": len(fit["touches"]),
        "lines": [_trendline_line_dict(fit, window, "קו תמיכה עולה", "Rising support line")],
    }


_TL_BREAK_MAX_AGE = 10     # stock page only: a falling line broken up to this many sessions ago is still shown


def _setup_descending_trendline_breakout(hist: pd.DataFrame) -> Optional[dict]:
    scan_rule = _scanner_rule_desc_trendline_breakout(hist)  # scanner parity: see SCANNER PARITY note
    if scan_rule:
        scan_rule["days_since_breakout"] = 0
        return scan_rule
    window = hist.tail(_TL_SEARCH_DAYS)
    # v55 (owner, AVGO 13.11.2026: "it broke the line of falling highs and is testing it as support" — the page showed
    # nothing, because one day after a breakout the line no longer passed "no high above it"): a line that was valid
    # until a close broke it 1-10 sessions ago, with every close since then still above it.
    closes, lows = window["Close"].values, window["Low"].values
    n = len(closes)
    for age in range(1, _TL_BREAK_MAX_AGE + 1):
        b = n - 1 - age                                   # the bar that broke out

        def held(f, b=b):
            def lv(k):
                return f["first_val"] + f["slope"] * (k - f["first_idx"])
            return (closes[b] > lv(b) and closes[b - 1] <= lv(b - 1)
                    and all(closes[k] >= lv(k) * 0.985 for k in range(b + 1, n)) and closes[-1] > lv(n - 1))
        fit = _fit_trendline(window, "resistance", held, free_bars=age + 1)
        if not fit:
            continue
        retest = any(lows[k] <= (fit["first_val"] + fit["slope"] * (k - fit["first_idx"])) * 1.015 for k in range(b + 1, n))
        return {
            "pattern": "descending_trendline_breakout",
            "stage": "triggered",
            "days_since_breakout": age,
            "retest": bool(retest),
            "key_level": round(fit["value_today"], 2),
            "distance_pct": round((fit["value_today"] - fit["close"]) / fit["close"] * 100, 2),
            "target_price": None,
            "target_pct": None,
            "touches": len(fit["touches"]),
            "lines": [_trendline_line_dict(fit, window, "קו התנגדות יורד (נפרץ)", "Descending resistance line (broken)")],
        }
    # Not a breakout: show a VALID falling resistance line if
    # price is up to 12% below it (approaching) or up to 5% above it.
    fit = _fit_trendline(
        window, "resistance",
        lambda f: -5.0 <= (f["value_today"] - f["close"]) / f["close"] * 100 <= 12.0,
    )
    if not fit:
        return None
    d = (fit["value_today"] - fit["close"]) / fit["close"] * 100
    return {
        "pattern": "descending_trendline_breakout",
        "stage": "triggered" if fit["close"] > fit["value_today"] else "approaching",
        "key_level": round(fit["value_today"], 2),
        "distance_pct": round(d, 2),
        "target_price": None,
        "target_pct": None,
        "touches": len(fit["touches"]),
        "lines": [_trendline_line_dict(fit, window, "קו התנגדות יורד", "Descending resistance line")],
    }


def _setup_horizontal_resistance_breakout(hist: pd.DataFrame) -> Optional[dict]:
    lookback = 150
    if len(hist) < lookback:
        return None
    window = hist.tail(lookback)
    dates = window.index
    highs = window["High"].values

    swing_highs = _find_swing_points(highs, mode="high")
    if not swing_highs:
        return None

    pts = sorted(swing_highs, key=lambda p: p[1])
    clusters = []
    current = [pts[0]]
    for p in pts[1:]:
        avg = sum(v for _, v in current) / len(current)
        if abs(p[1] - avg) / avg <= 0.02:
            current.append(p)
        else:
            clusters.append(current)
            current = [p]
    clusters.append(current)
    # (level, touches, bar of the LAST touch, bar of the FIRST touch)
    levels = [(sum(v for _, v in c) / len(c), len(c), max(i for i, _ in c), min(i for i, _ in c)) for c in clusters]

    closes = window["Close"].values
    today_close = float(closes[-1])

    # Already-broken levels — the EXACT same rule the scanner uses (see
    # detect_horizontal_resistance_breakout in pipeline_a_scanner.py):
    # today's close clears the level by at least 1%. Among those, the
    # HIGHEST one is the most recent/relevant ceiling that was cleared.
    # Matching this exactly (rather than "closest to today's price",
    # which could pick an unrelated nearby level) is what keeps this
    # endpoint's answer consistent with what the daily scan already
    # showed for the same stock.
    MIN_BREAKOUT_PCT = 0.01
    MIN_LEVEL_TOUCHES = 2   # v18: twin of the scanner's MIN_LEVEL_TOUCHES — one lone wick is not a level (ANET)
    MAX_BREAKOUT_AGE = 20   # display only: a break older than ~a month is history, not a breakout (scanner: today only)
    levels = [lv for lv in levels if lv[1] >= MIN_LEVEL_TOUCHES]
    broken = [lv for lv in levels if lv[0] > 0 and today_close >= lv[0] * (1 + MIN_BREAKOUT_PCT)]
    fresh = False
    if broken:
        level, touches, last_touch, anchor_idx = max(broken, key=lambda x: x[0])
        # v18c twin of the scanner's freshness rule (ANET): the breakout is the FIRST close that cleared the level
        # after its last touch. ANET cleared $171 in early July, ran to $217 and fell back — that is not a breakout.
        first_break = next(k for k in range(last_touch + 1, len(closes))
                           if closes[k] >= level * (1 + MIN_BREAKOUT_PCT))
        fresh = len(closes) - 1 - first_break <= MAX_BREAKOUT_AGE
    if fresh:
        stage = "triggered"
        distance_pct = (level - today_close) / today_close * 100
    else:
        # Nothing broken yet — report the nearest level still overhead,
        # so a stock that's approaching (but hasn't yet cleared) a level
        # shows up too. The scanner itself only ever fires on the actual
        # breakout day, so it has no equivalent to this "approaching" case.
        overhead = [lv for lv in levels if lv[0] > today_close]
        if not overhead:
            return None
        level, touches, _, anchor_idx = min(overhead, key=lambda x: x[0])
        distance_pct = (level - today_close) / today_close * 100
        if distance_pct > 12:
            return None
        stage = "approaching"

    # anchor_idx = the level's first touch: the line starts on that wick (_snap_horizontal_lines)
    return {
        "pattern": "horizontal_resistance_breakout",
        "stage": stage,
        # v55: the closes crossed this level again and again since its first touch — it is listed after every other
        # structure (AVGO's $341 "breakout" was the headline over the trendline break the owner was looking at)
        "choppy": _crossings(closes[anchor_idx:], level * 0.99, level * 1.01) > touches + 1,
        "key_level": round(level, 2),
        "distance_pct": round(distance_pct, 2),
        "target_price": None,
        "target_pct": None,
        "touches": touches,
        "lines": [
            {"type": "horizontal",
             "label_he": "התנגדות → הפכה לתמיכה" if stage == "triggered" else "התנגדות אופקית",
             "label_en": "Resistance → now support" if stage == "triggered" else "Horizontal resistance",
             "price": round(level, 2),
             "from": _fmt_date(dates[anchor_idx]), "to": _fmt_date(dates[-1])},
        ],
    }


_MA150_RECLAIM_MAX_DAYS = 10   # v27: a reclaim of the 150 MA is shown while it is at most this many closes old


def _setup_ma150_support(hist: pd.DataFrame) -> Optional[dict]:
    scan_rule = _scanner_rule_ma150_breakout(hist) or _scanner_rule_ma150_bounce(hist)  # scanner parity
    if scan_rule:
        return scan_rule
    if len(hist) < 170:
        return None
    closes = hist["Close"]
    dates = hist.index
    sma150 = closes.rolling(150).mean()
    if sma150.isna().iloc[-21:].any():
        return None

    # v27 (owner, LEN 30.10.2026): a reclaim of the MA a few sessions ago that has held since — every close from the
    # cross to today above it, after at least 5 closes below — is still "back above the 150", whatever the MA's slope
    # (the explanation says when the MA itself is still falling). The scanner only flags the first two days.
    above = (closes > sma150).values
    streak = 0
    while streak < len(above) and above[-1 - streak]:
        streak += 1
    if 1 <= streak <= _MA150_RECLAIM_MAX_DAYS and not above[-1 - streak - 4:-streak].any():
        if (float(closes.iloc[-1]) / float(sma150.iloc[-1]) - 1) <= 0.08:
            return _ma150_reclaim_result(hist, sma150, streak - 1)

    slope = float(sma150.iloc[-1] - sma150.iloc[-20])
    if slope <= 0:
        return None  # MA itself isn't rising -> not a genuine uptrend to "respect"

    ma_today = float(sma150.iloc[-1])
    if ma_today <= 0:
        return None
    today_close = float(closes.iloc[-1])
    distance_pct = (today_close - ma_today) / ma_today * 100
    if abs(distance_pct) > 6:
        return None

    stage = "holding" if today_close >= ma_today else "approaching"
    tail = hist.tail(60)
    ma_tail = closes.rolling(150).mean().tail(60)
    return {
        "pattern": "ma150_support",
        "stage": stage,
        "ma_rising": True,
        "key_level": round(ma_today, 2),
        "distance_pct": round(distance_pct, 2),
        "target_price": None,
        "target_pct": None,
        "lines": [
            {"type": "trend", "label_he": "ממוצע נע 150 יום", "label_en": "150-day moving average",
             "points": [
                 [_fmt_date(tail.index[0]), round(float(ma_tail.iloc[0]), 2)],
                 [_fmt_date(tail.index[-1]), round(ma_today, 2)],
             ]},
        ],
    }


def _ma150_context(hist: pd.DataFrame) -> Optional[dict]:
    """v27 (owner, LEN 30.10.2026: "the analysis isn't linked to the 150 MA"): where the price stands against the
    150-day MA, shown on EVERY stock page whatever pattern is found — the MA's value, distance, slope, and how long
    price has been on this side of it (with the cross, when it is recent) — plus the MA's daily values for the
    analysis chart, drawn in var(--ma150). Display only: the scanner has no twin of it."""
    closes = hist["Close"]
    sma = closes.rolling(150).mean()
    if len(hist) < 170 or sma.iloc[-20:].isna().any():
        return None
    ma = float(sma.iloc[-1])
    close = float(closes.iloc[-1])
    if ma <= 0:
        return None
    above = close > ma
    side = (closes > sma).values
    valid = sma.notna().values
    last = len(closes) - 1
    streak = 0                     # closes in a row on today's side of the MA, today included
    while streak <= last and valid[last - streak] and bool(side[last - streak]) == above:
        streak += 1
    prior = 0                      # closes in a row on the OTHER side, just before that
    while streak + prior <= last and valid[last - streak - prior] and bool(side[last - streak - prior]) != above:
        prior += 1
    rising = float(sma.iloc[-1] - sma.iloc[-20]) > 0
    dist = (close - ma) / ma * 100
    d = abs(round(dist, 1))

    he = f"ממוצע 150 יום: ${ma:.2f} — המחיר {d}% {'מעליו' if above else 'מתחתיו'}"
    en = f"150-day MA: ${ma:.2f} — price is {d}% {'above' if above else 'below'} it"
    if streak <= _MA150_RECLAIM_MAX_DAYS and prior >= 5:
        he += (f". {'חצה מעליו' if above else 'ירד מתחתיו'} {_ago_he(streak - 1)}, "
               f"אחרי {prior} ימי מסחר {'מתחתיו' if above else 'מעליו'}")
        en += (f". It crossed {'above' if above else 'below'} it {_ago_en(streak - 1)}, "
               f"after {prior} trading days {'below' if above else 'above'} it")
    else:
        he += f", {streak} ימי מסחר ברציפות"
        en += f", {streak} trading days in a row"
    he += ". הממוצע עצמו " + ("עולה." if rising else "יורד.")
    en += ". The average itself is " + ("rising." if rising else "falling.")
    if d <= 2:
        he += " המחיר צמוד לממוצע — רמה שסוחרים רבים עוקבים אחריה."
        en += " Price is right at the average — a level many traders watch."

    tail = sma.tail(_TL_SEARCH_DAYS + 10).dropna()
    return {
        "value": round(ma, 2), "dist_pct": round(dist, 2), "above": above, "rising": rising,
        "streak": streak, "prior_streak": prior, "text_he": he, "text_en": en,
        "line": {"type": "ma", "label_he": "ממוצע נע 150 יום", "label_en": "150-day moving average",
                 "points": [[_fmt_date(i), round(float(v), 2)] for i, v in tail.items()]},
    }


def _crossings(closes, lo: float, hi: float) -> int:
    """How many times the closes moved from one side of the band lo..hi to the other. A level the price keeps slicing
    through is not support or resistance (v55, owner on AVGO: lines drawn through the middle of months of chop)."""
    side = np.where(closes > hi, 1, np.where(closes < lo, -1, 0))
    side = side[side != 0]
    return int((side[1:] != side[:-1]).sum()) if len(side) > 1 else 0


_LEVEL_TEST_BARS = 10      # stock page only: "tested recently" = a low reached the level in the last 10 sessions


def _recently_tested_support(hist: pd.DataFrame) -> Optional[dict]:
    """v55 (owner, ZS and AVGO 13.11.2026). Two things the page did not see:
    - ZS: the May/August highs at $191 (resistance), broken in September, and price back ON that level now — old
      resistance tested as support. The support rule looked at swing LOWS only.
    - AVGO: the 30 March low ($289.96) touched again on 5-6 November and a sharp bounce from it; price was already
      far above, and the March low was older than the 150-bar window.
    A level = 2+ swing highs/lows within 2% of each other (all older than the test), over the charted period. It
    counts when a low reached it (within 1.5%) in the last _LEVEL_TEST_BARS sessions, no close since then fell under
    it, price had been above it before, and the closes did not keep crossing it (_crossings). The line sits on a real
    wick: the first high for a level that was resistance, the lowest low otherwise. Display only — no scanner twin."""
    window = hist.tail(_TL_SEARCH_DAYS)
    n = len(window)
    if n < 60:
        return None
    highs, lows, closes = window["High"].values, window["Low"].values, window["Close"].values
    cut = n - _LEVEL_TEST_BARS
    piv = [(i, v, "H") for i, v in _find_swing_points(highs, mode="high") if i < cut] + \
          [(i, v, "L") for i, v in _find_swing_points(lows, mode="low") if i < cut]
    if len(piv) < 2:
        return None
    piv.sort(key=lambda p: p[1])
    clusters, current = [], [piv[0]]
    for p in piv[1:]:
        avg = sum(x[1] for x in current) / len(current)
        if abs(p[1] - avg) / avg <= 0.02:
            current.append(p)
        else:
            clusters.append(current)
            current = [p]
    clusters.append(current)
    close = float(closes[-1])
    best = None
    for c in clusters:
        if len(c) < 2:
            continue
        first = min(c, key=lambda p: p[0])
        flipped = first[2] == "H"                     # it was resistance first
        anchor = first if flipped else min(c, key=lambda p: p[1])
        level = float(anchor[1])
        if level <= 0 or close <= level:
            continue
        tests = [k for k in range(cut, n) if lows[k] <= level * 1.015]
        if not tests:
            continue
        if (closes[tests[0]:] < level * 0.99).any():  # a close under it = the level gave way
            continue
        before = closes[max(0, tests[0] - 10):tests[0]]
        if len(before) < 5 or float((before > level).mean()) < _LEVEL_MIN_PRIOR_ABOVE:
            continue
        if _crossings(closes[first[0]:], level * 0.99, level * 1.01) > len(c):
            continue
        score = (tests[-1], len(c))
        if best is None or score > best[0]:
            best = (score, level, anchor, flipped, len(c), tests[-1])
    if not best:
        return None
    _, level, anchor, flipped, touches, last_test = best
    dates = window.index
    line = {"type": "horizontal",
            "label_he": "התנגדות שהפכה לתמיכה" if flipped else "תמיכה אופקית",
            "label_en": "Old resistance, now support" if flipped else "Horizontal support",
            "price": round(level, 2), "from": _fmt_date(dates[anchor[0]]), "to": _fmt_date(dates[-1])}
    if not flipped:
        line["wick"] = "low"
    return {
        "pattern": "horizontal_support_bounce",
        "stage": "holding",
        "key_level": round(level, 2),
        "distance_pct": round((close - level) / level * 100, 2),
        "target_price": None,
        "target_pct": None,
        "touches": touches,
        "days_since_test": n - 1 - last_test,
        "role_reversal": flipped,
        "lines": [line],
    }


def _setup_horizontal_support_bounce(hist: pd.DataFrame) -> Optional[dict]:
    scan_rule = _scanner_rule_level_bounce(hist)  # scanner parity: see SCANNER PARITY note
    if scan_rule:
        return scan_rule
    tested = _recently_tested_support(hist)
    if tested and tested["distance_pct"] <= 10:
        return tested
    return _horizontal_support_nearby(hist) or tested


def _horizontal_support_nearby(hist: pd.DataFrame) -> Optional[dict]:
    """Mirror of _setup_horizontal_resistance_breakout: the SAME horizontal
    level tested 2+ times, but from below as support, with price currently
    bouncing off (or just dipping under) it — the "AMZN/AVGO" pattern from
    the scanner's own detect_horizontal_level_bounce."""
    lookback = 150
    if len(hist) < lookback:
        return None
    window = hist.tail(lookback)
    dates = window.index
    lows = window["Low"].values

    swing_lows = _find_swing_points(lows, mode="low")
    if len(swing_lows) < 2:
        return None

    vals = sorted(v for _, v in swing_lows)
    clusters = []
    current = [vals[0]]
    for v in vals[1:]:
        avg = sum(current) / len(current)
        if abs(v - avg) / avg <= 0.02:
            current.append(v)
        else:
            clusters.append(current)
            current = [v]
    clusters.append(current)
    levels = [(sum(c) / len(c), len(c)) for c in clusters if len(c) >= 2]
    if not levels:
        return None

    today_close = float(window["Close"].iloc[-1])
    candidates = [(lvl, touches) for lvl, touches in levels if lvl > 0]
    if not candidates:
        return None
    level, touches = min(candidates, key=lambda x: abs(x[0] - today_close))
    distance_pct = (today_close - level) / level * 100
    if distance_pct < -5 or distance_pct > 10:
        return None
    # v27 (LEN): price above a level it was mostly BELOW for the last 10 closes came up through it — that is not
    # support holding (the resistance-breakout / MA detectors describe that move), same rule as the scanner's bounce
    if distance_pct >= 0 and float((window["Close"].values[-11:-1] > level).mean()) < _LEVEL_MIN_PRIOR_ABOVE:
        return None

    stage = "holding" if distance_pct >= 0 else "approaching"
    anchor_idx = next(i for i, v in swing_lows if abs(v - level) / level <= 0.02)
    return {
        "pattern": "horizontal_support_bounce",
        "stage": stage,
        "key_level": round(level, 2),
        "distance_pct": round(distance_pct, 2),
        "target_price": None,
        "target_pct": None,
        "touches": touches,
        "lines": [
            {"type": "horizontal", "label_he": "תמיכה אופקית", "label_en": "Horizontal support", "wick": "low",
             "price": round(level, 2),
             "from": _fmt_date(dates[anchor_idx]), "to": _fmt_date(dates[-1])},
        ],
    }


def _setup_52w_high_breakout(hist: pd.DataFrame) -> Optional[dict]:
    if len(hist) < 252:
        return None
    dates = hist.index
    prior_highs = hist["High"].iloc[-252:-1]
    week52_high = float(prior_highs.max())
    if week52_high <= 0:
        return None
    today_close = float(hist["Close"].iloc[-1])
    distance_pct = (week52_high - today_close) / today_close * 100
    # Scanner parity: any close above the prior 52w high is a breakout the
    # scanner flags, no matter how far above it already is. Only the
    # "approaching" side is capped (8% below).
    if today_close <= week52_high and distance_pct > 8:
        return None
    stage = "triggered" if today_close > week52_high else "approaching"
    anchor_pos = int(prior_highs.values.argmax())
    anchor_date = prior_highs.index[anchor_pos]
    return {
        "pattern": "week52_high_breakout",
        "stage": stage,
        "key_level": round(week52_high, 2),
        "distance_pct": round(distance_pct, 2),
        "target_price": None,
        "target_pct": None,
        "lines": [
            {"type": "horizontal", "label_he": "שיא 52 שבועות", "label_en": "52-week high",
             "price": round(week52_high, 2),
             "from": _fmt_date(anchor_date), "to": _fmt_date(dates[-1])},
        ],
    }


def _bull_flag_breakout_bar(scan, pole_end: int) -> Optional[int]:
    """Twin of bull_flag_breakout_bar in the scanner: the first close >= every close since the pole top, at least
    4 bars after it; None if none yet."""
    for k in range(pole_end + 4, len(scan)):
        if scan[k] >= scan[pole_end:k].max():
            return k
    return None


def _setup_bull_flag(hist: pd.DataFrame) -> Optional[dict]:
    if len(hist) < 60:
        return None
    window = hist.tail(80)
    dates = window.index
    closes = window["Close"].values
    n = len(closes)
    scan_start = max(0, n - 50)
    scan = closes[scan_start:]

    best_pole_pct, best_pole_end_rel, best_pole_len = 0.0, -1, 0
    for i in range(5, len(scan) - 5):
        for pole_len in [5, 7, 10, 12, 15]:
            if i - pole_len < 0:
                continue
            pct = (scan[i] - scan[i - pole_len]) / scan[i - pole_len] * 100
            if pct > best_pole_pct:
                best_pole_pct, best_pole_end_rel, best_pole_len = pct, i, pole_len
    if best_pole_pct < 8.0 or best_pole_end_rel < 0:
        return None

    pole_start_rel = best_pole_end_rel - best_pole_len
    pole_top = scan[best_pole_end_rel]
    if len(scan) - best_pole_end_rel < 5:
        return None
    # v27 (LOW/LEN/KIM): the flag ends at its FIRST breakout close (twin of the scanner's bull_flag_breakout_bar). The
    # level used to include today's close, so it moved up every day and a two-day-old breakout read as today's.
    brk = _bull_flag_breakout_bar(scan, best_pole_end_rel)
    flag_end = brk if brk is not None else len(scan) - 1          # the flag = pole top .. day before the breakout
    flag_section = scan[best_pole_end_rel:flag_end]
    flag_low = float(scan[best_pole_end_rel:flag_end + 1].min())   # scanner: min incl. the breakout bar
    pullback_pct = (pole_top - flag_low) / pole_top * 100
    if pullback_pct > best_pole_pct * 0.5:
        return None  # pullback too deep to still be a tight flag

    today_close = float(closes[-1])
    breakout_level = float(flag_section.max())
    distance_pct = (breakout_level - today_close) / today_close * 100
    if distance_pct > 10:
        return None
    days_since_breakout = None
    if brk is not None and today_close >= breakout_level:
        stage = "triggered"
        days_since_breakout = len(scan) - 1 - brk
        if days_since_breakout > 10:
            return None
    else:
        stage = "approaching"
    target_price = breakout_level + (pole_top - scan[pole_start_rel])

    pole_start_idx = scan_start + pole_start_rel
    pole_end_idx = scan_start + best_pole_end_rel
    flag_high_idx = scan_start + best_pole_end_rel + int(np.argmax(flag_section))

    return {
        "pattern": "bull_flag",
        "stage": stage,
        "key_level": round(breakout_level, 2),
        "distance_pct": round(distance_pct, 2),
        "days_since_breakout": days_since_breakout,
        "target_price": round(target_price, 2),
        "target_pct": round((target_price - breakout_level) / breakout_level * 100, 1),
        "lines": [
            {"type": "trend", "label_he": "תורן העלייה", "label_en": "Flagpole",
             "points": [
                 [_fmt_date(dates[pole_start_idx]), round(float(scan[pole_start_rel]), 2)],
                 [_fmt_date(dates[pole_end_idx]), round(float(pole_top), 2)],
             ]},
            {"type": "horizontal", "label_he": "קו פריצת הדגל", "label_en": "Flag breakout level",
             "price": round(breakout_level, 2),
             "from": _fmt_date(dates[flag_high_idx]), "to": _fmt_date(dates[-1])},
        ],
    }


def _setup_golden_cross(hist: pd.DataFrame) -> Optional[dict]:
    if len(hist) < 210:
        return None
    closes = hist["Close"]
    sma50 = closes.rolling(50).mean()
    sma200 = closes.rolling(200).mean()
    if sma50.isna().iloc[-6:].any() or sma200.isna().iloc[-6:].any():
        return None

    diff_today = float(sma50.iloc[-1] - sma200.iloc[-1])
    diff_5ago = float(sma50.iloc[-6] - sma200.iloc[-6])
    sma200_today = float(sma200.iloc[-1])
    if sma200_today <= 0:
        return None
    gap_pct = diff_today / sma200_today * 100

    # Scanner parity: the scanner counts a cross if the 50/200 diff was <= 0
    # on ANY of the 3 bars before today (handles MAs that wiggle around
    # each other), not only 5 bars ago.
    scan_cross = diff_today > 0 and any(
        float(sma50.iloc[-2 - k] - sma200.iloc[-2 - k]) <= 0 for k in range(3)
    )
    if diff_today > 0 and (diff_5ago <= 0 or scan_cross):
        stage = "triggered"
    elif diff_today <= 0 and (diff_today - diff_5ago) > 0 and gap_pct > -3:
        stage = "approaching"  # 50-day still below, but the gap is closing
    else:
        return None

    tail = hist.tail(60)
    sma50_tail = closes.rolling(50).mean().tail(60)
    sma200_tail = closes.rolling(200).mean().tail(60)
    return {
        "pattern": "golden_cross",
        "stage": stage,
        "key_level": round(sma200_today, 2),
        "distance_pct": round(gap_pct, 2),
        "target_price": None,
        "target_pct": None,
        "lines": [
            {"type": "trend", "label_he": "ממוצע נע 50 יום", "label_en": "50-day MA",
             "points": [
                 [_fmt_date(tail.index[0]), round(float(sma50_tail.iloc[0]), 2)],
                 [_fmt_date(tail.index[-1]), round(float(sma50.iloc[-1]), 2)],
             ]},
            {"type": "trend", "label_he": "ממוצע נע 200 יום", "label_en": "200-day MA",
             "points": [
                 [_fmt_date(tail.index[0]), round(float(sma200_tail.iloc[0]), 2)],
                 [_fmt_date(tail.index[-1]), round(sma200_today, 2)],
             ]},
        ],
    }


def _setup_double_bottom(hist: pd.DataFrame) -> Optional[dict]:
    if len(hist) < 60:
        return None
    window = hist.tail(60)
    dates = window.index
    lows = window["Low"].values
    closes = window["Close"].values
    n = len(lows)

    swing_idx, swing_val = [], []
    for i in range(3, n - 3):
        if lows[i] < lows[i-1] and lows[i] < lows[i-2] and lows[i] < lows[i+1] and lows[i] < lows[i+2]:
            swing_idx.append(i)
            swing_val.append(float(lows[i]))
    if len(swing_idx) < 2:
        return None

    pairs = sorted(zip(swing_idx, swing_val), key=lambda p: p[1])
    first_idx, first_low = pairs[0]
    second = next(((i, v) for i, v in pairs[1:] if abs(i - first_idx) >= 8), None)
    if second is None:
        return None
    second_idx, second_low = second
    lo_idx, hi_idx = sorted([first_idx, second_idx])
    lo_low, hi_low = (first_low, second_low) if first_idx < second_idx else (second_low, first_low)
    if abs(lo_low - hi_low) / max(lo_low, hi_low) > 0.03:
        return None  # bottoms must be roughly equal depth

    neckline = float(closes[lo_idx:hi_idx+1].max())
    bottom_price = float(min(lo_low, hi_low))
    # v55: measured from the FIRST bottom, as the scanner does (the lower of the two was used here — on AVGO, 5.10.2026,
    # the page announced a breakout the scanner had not flagged; found when AVGO joined the twin test)
    if lo_low <= 0 or (neckline - lo_low) / lo_low < 0.08:
        return None

    today_close = float(closes[-1])
    distance_pct = (neckline - today_close) / today_close * 100
    if distance_pct > 10:
        return None
    target_price = neckline + (neckline - bottom_price)
    stage = "triggered" if today_close > neckline else "approaching"
    # v27 twin of the scanner's freshness rule (IFF): the breakout is the FIRST close above the neckline after the second
    # bottom — the scanner fires only when that is today; here a break up to 20 sessions old is shown with its age.
    days_since_breakout = None
    if stage == "triggered":
        first_break = next(k for k in range(hi_idx + 1, n) if closes[k] > neckline)
        days_since_breakout = n - 1 - first_break
        if days_since_breakout > 20:
            return None
    neckline_idx = lo_idx + int(np.argmax(closes[lo_idx:hi_idx+1]))

    return {
        "pattern": "double_bottom",
        "stage": stage,
        "key_level": round(neckline, 2),
        "distance_pct": round(distance_pct, 2),
        "days_since_breakout": days_since_breakout,
        "target_price": round(target_price, 2),
        "target_pct": round((target_price - neckline) / neckline * 100, 1),
        "lines": [
            {"type": "curve", "label_he": "תחתית כפולה (W)", "label_en": "Double bottom (W)", "points": [
                [_fmt_date(dates[lo_idx]), round(lo_low, 2)],
                [_fmt_date(dates[neckline_idx]), round(neckline, 2)],
                [_fmt_date(dates[hi_idx]), round(hi_low, 2)],
            ]},
            {"type": "horizontal", "label_he": "קו הצוואר", "label_en": "Neckline",
             "price": round(neckline, 2),
             "from": _fmt_date(dates[neckline_idx]), "to": _fmt_date(dates[-1])},
        ],
    }


def _rsi(closes: pd.Series, period: int = 14) -> pd.Series:
    delta = closes.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1/period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1/period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))
    return rsi.fillna(50)


def _setup_rsi_oversold_bounce(hist: pd.DataFrame) -> Optional[dict]:
    """No natural price level to draw here — RSI is an oscillator, not a
    chart level — so this one returns with an empty `lines` list; the
    frontend just shows the price sparkline with no overlay for it, plus
    the RSI value in the explanation."""
    if len(hist) < 30:
        return None
    rsi = _rsi(hist["Close"])
    recent = rsi.tail(11)
    was_oversold = bool((recent.iloc[:-1] < 30).any())
    rsi_today = float(rsi.iloc[-1])
    today_close = float(hist["Close"].iloc[-1])
    yesterday_close = float(hist["Close"].iloc[-2])

    if was_oversold and rsi_today > 30 and today_close > yesterday_close:
        stage = "triggered"
    elif was_oversold and rsi_today <= 30:
        stage = "approaching"  # still under 30, hasn't reclaimed it yet
    else:
        return None

    return {
        "pattern": "rsi_oversold_bounce",
        "stage": stage,
        "key_level": 30.0,
        "distance_pct": round(rsi_today - 30, 2),
        "target_price": None,
        "target_pct": None,
        "rsi": round(rsi_today, 1),
        "lines": [],
    }


def _setup_momentum_surge(hist: pd.DataFrame) -> Optional[dict]:
    """Also no chart level — a 5-day % move + volume surge isn't a price
    trigger to approach, it's already-happened-or-not. Only ever
    "triggered", never "approaching"."""
    if len(hist) < 25:
        return None
    close_5d_ago = float(hist["Close"].iloc[-6])
    close_today = float(hist["Close"].iloc[-1])
    pct_change = (close_today - close_5d_ago) / close_5d_ago * 100
    avg_vol = hist["Volume"].iloc[-21:-1].mean()
    recent_vol = hist["Volume"].iloc[-5:].mean()
    vol_surge = ((recent_vol - avg_vol) / avg_vol) * 100 if avg_vol > 0 else 0
    if pct_change < 5.0 or vol_surge < 15.0:
        return None
    return {
        "pattern": "momentum_surge",
        "stage": "triggered",
        "key_level": round(close_today, 2),
        "distance_pct": 0.0,
        "target_price": None,
        "target_pct": None,
        "pct_change_5d": round(pct_change, 1),
        "vol_surge_pct": round(vol_surge, 1),
        "lines": [],
    }


# ------------------------------------------------------------------
# SCANNER PARITY  (why this block exists)
# ------------------------------------------------------------------
# The daily scanner (pipeline_a_scanner.py) and this file keep separate
# copies of the pattern detectors. For four patterns the copies had
# drifted apart (a 60-day regression trendline in the scanner vs a 150-day
# two-point line here, etc.), so a stock the scanner flagged could show a
# DIFFERENT pattern in Deep Dive (KDP: scan = rising trendline bounce,
# Deep Dive = double bottom).
#
# Each _scanner_rule_* below is a line-for-line copy of the scanner's own
# trigger rule. The matching _setup_* function calls it FIRST, so whenever
# the scanner would fire on today's data, Deep Dive shows that same
# pattern at the same level. If you change one of these detectors in
# pipeline_a_scanner.py, change its twin here too.
# ------------------------------------------------------------------

# Twin of fit_trendline() and its constants in pipeline_a_scanner.py — see the
# "Trendlines — how a line is chosen" note there. Change both together.
_TL_SEARCH_DAYS = 250   # v18: was 150 — a MAXIMUM lookback; the line itself is chosen by touches/fit (KO: Jan->Oct)
_TL_TOLERANCE = 0.005   # v18: was 0.015 — twin of TRENDLINE_TOLERANCE in the scanner (see the note there)
_TL_TOUCH_TOL = 0.01
_TL_MIN_SPAN_BARS = 15
_TL_MIN_TOUCHES = 3
_TL_WICK_BARS = 3       # v55: twin of TRENDLINE_WICK_BARS — see the note there (AVGO 12.11.2026)


def _fit_trendline(window: pd.DataFrame, kind: str, accept=None, free_bars: int = 1) -> Optional[dict]:
    support = (kind == "support")
    vals = window["Low"].values if support else window["High"].values
    all_closes = window["Close"].values
    n = len(vals)
    if n < 40:
        return None
    pts = _find_swing_points(vals, mode="low" if support else "high")
    if not support:
        pts = [p for p in pts if p[0] < n - free_bars]
    if len(pts) < 2:
        return None
    close = float(window["Close"].iloc[-1])
    prev_close = float(window["Close"].iloc[-2])
    best = None
    for a in range(len(pts) - 1):
        i1, v1 = pts[a]
        for b in range(a + 1, len(pts)):
            i2, v2 = pts[b]
            if i2 - i1 < _TL_MIN_SPAN_BARS:
                continue
            slope = (v2 - v1) / (i2 - i1)
            if (support and slope <= 0) or (not support and slope >= 0):
                continue
            x = np.arange(i1, n)
            line = v1 + slope * (x - i1)
            if (line <= 0).any():
                continue
            seg = vals[i1:]
            if support:
                viol = float(((line - seg) / line).max())
            else:
                end = n - free_bars - i1
                body = max(1, end - _TL_WICK_BARS)
                viol = float(((seg[:body] - line[:body]) / line[:body]).max())
                if end > body:
                    viol = max(viol, float(((all_closes[i1 + body:i1 + end] - line[body:end]) / line[body:end]).max()))
            if viol > _TL_TOLERANCE:
                continue
            touches = [(i, v) for (i, v) in pts if i >= i1
                       and abs(v - (v1 + slope * (i - i1))) / (v1 + slope * (i - i1)) <= _TL_TOUCH_TOL]
            if len(touches) < _TL_MIN_TOUCHES:
                continue
            value_today = float(v1 + slope * (n - 1 - i1))
            prev_value = float(v1 + slope * (n - 2 - i1))
            fit = {
                "first_idx": i1, "first_val": float(v1), "slope": float(slope),
                "touches": touches, "value_today": value_today, "prev_value": prev_value,
                "close": close, "prev_close": prev_close,
                "dist_pct": (close - value_today) / value_today * 100,
                "recent_low": float(window["Low"].iloc[-3:].min()),
            }
            if accept is not None and not accept(fit):
                continue
            score = (len(touches), i2 - i1, i2)
            if best is None or score > best["score"]:
                fit["score"] = score
                best = fit
    return best


_MAJOR_TL_MIN_TOUCHES = 4      # the lowest low + at least 3 more touches
_MAJOR_TL_TOUCH_TOL = 0.012


def _major_support_trendline(window: pd.DataFrame) -> Optional[dict]:
    """The chart's main rising trendline, drawn for CONTEXT (v18, asked for by the owner on NOW): it starts at the
    LOWEST low of the charted period, rises gently, and touches at least 3 more swing lows; no candle may cut below it
    by more than _TL_TOLERANCE. Among valid lines: most touches, then the gentlest slope. Unlike the pattern detectors
    it is shown even when price is far above it (NOW: from 10 Apr $81.24, touching 23 Apr, 14 May, 25 Jun, 23 Jul).
    Display only — the scanner has no twin of it."""
    lows = window["Low"].values
    n = len(lows)
    if n < 60:
        return None
    i0 = int(np.argmin(lows))
    v0 = float(lows[i0])
    if n - 1 - i0 < 30:             # the low is too recent for a rising line
        return None
    pts = [(i, v) for i, v in _find_swing_points(lows, mode="low") if i > i0]
    best = None
    for j, vj in pts:
        if j - i0 < _TL_MIN_SPAN_BARS:
            continue
        slope = (vj - v0) / (j - i0)
        if slope <= 0:
            continue
        line = v0 + slope * (np.arange(i0, n) - i0)
        if float(((line - lows[i0:]) / line).max()) > _TL_TOLERANCE:
            continue
        touches = [(i0, v0)] + [(i, v) for i, v in pts
                                if abs(v - (v0 + slope * (i - i0))) / (v0 + slope * (i - i0)) <= _MAJOR_TL_TOUCH_TOL]
        if len(touches) < _MAJOR_TL_MIN_TOUCHES:
            continue
        score = (len(touches), -slope)
        if best is None or score > best[0]:
            best = (score, slope, touches)
    if not best:
        return None
    _, slope, touches = best
    value_today = v0 + slope * (n - 1 - i0)
    if float(window["Close"].iloc[-1]) < value_today * 0.97:   # clearly broken — no longer a support line
        return None
    dates = window.index
    return {
        "type": "trend", "style": "context",
        "label_he": "קו מגמה ראשי (מהשפל הנמוך)", "label_en": "Main trendline (from the lowest low)",
        "points": [[_fmt_date(dates[i0]), round(v0, 2)], [_fmt_date(dates[-1]), round(float(value_today), 2)]],
        "touches": [[_fmt_date(dates[i]), round(float(v), 2)] for i, v in touches],
    }


_ZONE_MAX_WIDTH = 0.008     # a zone is at most 0.8% tall
_ZONE_MIN_TOUCHES = 3
_ZONE_MAX_DIST = 0.12       # only zones within 12% of the price


def _sr_zones(window: pd.DataFrame) -> list:
    """Support / resistance ZONES for the Deep Dive chart (v18, the owner draws them as rectangles in TradingView):
    swing highs AND swing lows are pooled — a level that was resistance (highs) and later support (lows) counts once
    with all its touches — and grouped into clusters no taller than _ZONE_MAX_WIDTH with at least _ZONE_MIN_TOUCHES
    pivots. Returned: the strongest zone below the price (support) and the strongest above it (resistance) —
    most touches, then a zone that has both highs and lows (role reversal), then the nearer one.
    Checked on KO 26.10.2026: 85.13-85.68, 5 touches (Jul 7 & 17 highs, Aug 4 & 12 and Oct 5 lows) = the owner's zone.
    Display only — the scanner does not use it."""
    highs, lows = window["High"].values, window["Low"].values
    close = float(window["Close"].iloc[-1])
    piv = [(i, v, "H") for i, v in _find_swing_points(highs, mode="high")] + \
          [(i, v, "L") for i, v in _find_swing_points(lows, mode="low")]
    piv.sort(key=lambda p: p[1])
    zones = []
    for s in range(len(piv)):
        grp = [p for p in piv[s:] if (p[1] - piv[s][1]) / piv[s][1] <= _ZONE_MAX_WIDTH]
        if len(grp) < _ZONE_MIN_TOUCHES:
            continue
        lo, hi = piv[s][1], max(p[1] for p in grp)
        mid = (lo + hi) / 2
        if abs(mid - close) / close > _ZONE_MAX_DIST:
            continue
        hs = [p[0] for p in grp if p[2] == "H"]
        ls = [p[0] for p in grp if p[2] == "L"]
        kind = "support" if mid < close else "resistance"
        # v55 (owner, AVGO 13.11.2026: two rectangles through the middle of nine months of sideways trading): a zone
        # the closes crossed more times than it was touched is not a level. KO's 85.13-85.68 was crossed once, ZS's
        # 190.47-191.25 once; AVGO's 339.99-342.33 nine times.
        if _crossings(window["Close"].values[min(p[0] for p in grp):], lo, hi) > len(grp):
            continue
        # role reversal: swing highs under today's price were resistance and are support now (ZS: three highs at $191,
        # then the breakout), and swing lows above it the other way round
        flipped = bool(hs) if kind == "support" else bool(ls)
        zones.append({"lo": lo, "hi": hi, "n": len(grp), "both": flipped,
                      "first": min(p[0] for p in grp), "kind": kind, "dist": abs(mid - close) / close})
    out = []
    for kind in ("support", "resistance"):
        cands = sorted((z for z in zones if z["kind"] == kind), key=lambda z: (-z["n"], not z["both"], z["dist"]))
        if not cands:
            continue
        z = cands[0]
        dates = window.index
        sup = kind == "support"
        out.append({
            "type": "zone", "kind": kind, "lo": round(float(z["lo"]), 2), "hi": round(float(z["hi"]), 2),
            "from": _fmt_date(dates[z["first"]]), "to": _fmt_date(dates[-1]), "touches": z["n"],
            "label_he": ("אזור תמיכה" if sup else "אזור התנגדות")
                        + ((" (התנגדות שהפכה לתמיכה)" if sup else " (תמיכה שהפכה להתנגדות)") if z["both"] else ""),
            "label_en": ("Support zone" if sup else "Resistance zone")
                        + ((" (old resistance, now support)" if sup else " (old support, now resistance)") if z["both"] else ""),
        })
    return out


# ------------------------------------------------------------------
# v100 (owner, 21.12.2026 — TXN, SNOW, MRK next to his own TradingView drawings). What the stock-page chart draws.
# Display only: the scanner has no twin of anything below.
#  - TXN: the ~$298 level (swing highs 297.59 / 298.75 / 301.00 / 297.61 on 21.7, 6.10, 19.11, 3.12; closed over it on
#    18.12) was missing: TXN moves ~3.5% a day, so its tests are ~1.2% apart, zones were at most 0.8% tall, and the
#    level failed "crossed more often than touched" (9 crossings, 5 touches). _key_levels: zones as tall as the stock's
#    daily moves (_level_band), up to 2 per side, at most _LEVEL_MAX_CROSS crossings per touch. (Tried first and
#    dropped: counting every session that reached a level as a test — on a stock this volatile every level qualified.)
#  - SNOW: the June-1 high ($284.99) with the July highs ($279.19-279.49) and the 4.12 low is one 2% zone. The falling
#    highs 12.10 -> 10.12 had only two touches; _falling_highs_line draws such a line while it is unbroken.
#  - MRK: the rising line from the Nov 2025 low ($82.01 -> 111.57 -> 131.36 -> 133.81) is ~280 sessions long, longer
#    than the 250-session search; _long_trendline looks back _LONG_TL_BARS. Its falling line from the $156.92 top was
#    found but never drawn: the page drew the headline + one more pattern. _chart_marks now picks what is drawn by
#    importance, drops far / sliced / undercut levels (TXN's $255.18; $285.58, 19 crossings) and duplicates.
# ------------------------------------------------------------------
_LEVEL_MIN_TESTS = 3
_LEVEL_MAX_DIST = 0.12       # like _ZONE_MAX_DIST
# crossed by the closes at most this many times per touch. Measured 21.12.2026: TXN ~$298 = 9 crossings / 5 touches
# (the owner's line), SNOW $279-285 = 7 / 4 (his line); TXN $285.58 = 19 / 6 (he called it wrong). AVGO's $339-343
# (9 / 6) passes too, but there the breakout line at $341.10 is drawn and keeps the place (_chart_marks).
_LEVEL_MAX_CROSS = 2
_LONG_TL_BARS = 300          # the long-trendline search (the chart widens to show it, up to _LONG_TL_BARS + 10 bars)
_LONG_TL_MIN_SPAN = 120      # first to last touch, sessions
_LONG_TL_TOL = 0.01          # no low (high) may cut the line by more than this
_LONG_TL_TOUCH_TOL = 0.012
_LONG_TL_MIN_TOUCHES = 4
_FALLING_HIGHS_SPAN = 10     # a "high" for the two-point line = the highest high 10 sessions either side
_CHART_MAX_MARKS = 5         # structures on the chart besides the 150-day MA
_CHART_MAX_DIST = 0.12       # nothing further than this from the price is drawn (the headline pattern always is)
_CHART_SAME_LEVEL = 0.025    # two levels (or two lines of the same direction, today) this close = one place on the chart


def _level_band(window: pd.DataFrame) -> float:
    """How tall a level may be (top / bottom - 1), from how far the stock moves in a day: half the median (high-low)/close
    of the last 60 sessions, between _ZONE_MAX_WIDTH (0.8%) and 2.5%. A quiet stock (KO, ~1.3% a day) keeps 0.8%; TXN
    (~3.5% a day) ~1.75% — its highs at $297.59, 297.61, 298.75 and 301 are one level; SNOW (~5%) ~2.3%: the June-1 high
    at $284.99, the July highs at $279.19-279.49 and the 4.12 low at $279.25 are one level."""
    w = window.tail(60)
    rng = float(np.median((w["High"].values - w["Low"].values) / w["Close"].values))
    return min(max(0.5 * rng, _ZONE_MAX_WIDTH), 0.025)


def _band_touches(pivots: list, lo: float, hi: float, start: int = 0) -> int:
    """Swing highs/lows (strict, 2 bars each side — the chart's turning points) inside lo..hi from bar `start` on."""
    return sum(1 for i, v, _ in pivots if i >= start and lo <= v <= hi)


def _pivots(window: pd.DataFrame) -> list:
    return sorted([(i, v, "H") for i, v in _find_swing_points(window["High"].values, mode="high")] +
                  [(i, v, "L") for i, v in _find_swing_points(window["Low"].values, mode="low")])


def _key_levels(window: pd.DataFrame) -> list:
    """Support / resistance zones like _sr_zones, but as tall as the stock's daily moves (_level_band) and up to two on
    each side of the price: >= _LEVEL_MIN_TESTS swing highs/lows inside the band, within _LEVEL_MAX_DIST of the price,
    not crossed by the closes more often than touched (the v55 AVGO rule). Among overlapping zones, the most touched.
    TXN 18.12.2026: $297.59-301.00 (the owner's ~$298 line, closed over on 18.12); SNOW: $279.19-284.99 from 1 June."""
    n = len(window)
    if n < 60:
        return []
    closes = window["Close"].values.astype(float)
    close = float(closes[-1])
    band = _level_band(window)
    piv = _pivots(window)
    by_price = sorted(piv, key=lambda p: p[1])
    found = []
    for s in range(len(by_price)):
        base = by_price[s][1]
        grp = [p for p in by_price[s:] if p[1] <= base * (1 + band)]
        if len(grp) < _LEVEL_MIN_TESTS:
            continue
        lo, hi = base, max(p[1] for p in grp)
        mid = (lo + hi) / 2
        if abs(mid / close - 1) > _LEVEL_MAX_DIST:
            continue
        first = min(p[0] for p in grp)
        cross = _crossings(closes[first:], lo, hi)
        if cross > _LEVEL_MAX_CROSS * len(grp):
            continue
        found.append({"lo": lo, "hi": hi, "n": len(grp), "first": first, "cross": cross, "dist": abs(mid / close - 1),
                      "H": any(p[2] == "H" for p in grp), "L": any(p[2] == "L" for p in grp)})
    found.sort(key=lambda f: (-f["n"], f["cross"], f["dist"]))
    kept = []
    for f in found:
        if any(f["lo"] <= k["hi"] and k["lo"] <= f["hi"] for k in kept):
            continue
        side = (f["lo"] + f["hi"]) / 2 > close
        if sum(1 for k in kept if ((k["lo"] + k["hi"]) / 2 > close) == side) >= 2:
            continue
        kept.append(f)
    dates = window.index
    out = []
    for f in kept:
        if close > f["hi"]:
            he, en = ("אזור תמיכה (התנגדות שהפכה לתמיכה)", "Support zone (old resistance, now support)") if f["H"] \
                else ("אזור תמיכה", "Support zone")
        elif close < f["lo"]:
            he, en = ("אזור התנגדות (תמיכה שהפכה להתנגדות)", "Resistance zone (old support, now resistance)") if f["L"] \
                else ("אזור התנגדות", "Resistance zone")
        else:
            he, en = "אזור שהמחיר בודק עכשיו", "Zone the price is testing now"
        out.append({"type": "zone", "kind": "support" if close > f["hi"] else "resistance",
                    "lo": round(float(f["lo"]), 2), "hi": round(float(f["hi"]), 2), "from": _fmt_date(dates[f["first"]]),
                    "to": _fmt_date(dates[-1]), "touches": f["n"], "label_he": he, "label_en": en})
    return out

def _long_trendline(hist: pd.DataFrame, kind: str) -> Optional[dict]:
    """A trendline over up to _LONG_TL_BARS sessions (MRK 18.12.2026: from the $82.01 low of 4.11.2025 through
    $111.57, $131.36 and $133.81 — the owner's line). No low (for a falling line: high) cuts it by more than
    _LONG_TL_TOL, so it is unbroken today; >= _LONG_TL_MIN_TOUCHES swing points within _LONG_TL_TOUCH_TOL, spread over at
    least _LONG_TL_MIN_SPAN sessions; within _CHART_MAX_DIST of the price. Most touches, then the longest."""
    window = hist.tail(_LONG_TL_BARS)
    support = kind == "support"
    vals = (window["Low"] if support else window["High"]).values.astype(float)
    n = len(vals)
    if n < 200:
        return None
    close = float(window["Close"].iloc[-1])
    pts = _find_swing_points(vals, mode="low" if support else "high")
    best = None
    for a in range(len(pts) - 1):
        i1, v1 = pts[a]
        if n - 1 - i1 < _LONG_TL_MIN_SPAN:
            break
        for b in range(a + 1, len(pts)):
            i2, v2 = pts[b]
            if i2 - i1 < _TL_MIN_SPAN_BARS:
                continue
            slope = (v2 - v1) / (i2 - i1)
            if (support and slope <= 0) or (not support and slope >= 0):
                continue
            line = v1 + slope * (np.arange(i1, n) - i1)
            if (line <= 0).any():
                continue
            seg = vals[i1:]
            viol = float(((line - seg) / line).max() if support else ((seg - line) / line).max())
            if viol > _LONG_TL_TOL:
                continue
            today = float(line[-1])
            if abs(close / today - 1) > _CHART_MAX_DIST:
                continue
            touches = [(i, v) for i, v in pts if i >= i1 and abs(v - (v1 + slope * (i - i1))) / (v1 + slope * (i - i1)) <= _LONG_TL_TOUCH_TOL]
            span = touches[-1][0] - touches[0][0] if touches else 0
            if len(touches) < _LONG_TL_MIN_TOUCHES or span < _LONG_TL_MIN_SPAN:
                continue
            score = (len(touches), span)
            if best is None or score > best[0]:
                best = (score, i1, v1, today, touches)
    if not best:
        return None
    _, i1, v1, today, touches = best
    dates = window.index
    return {
        "type": "trend", "style": "context",
        "label_he": "קו מגמה ארוך (עולה)" if support else "קו מגמה ארוך (יורד)",
        "label_en": "Long rising trendline" if support else "Long falling trendline",
        "points": [[_fmt_date(dates[i1]), round(float(v1), 2)], [_fmt_date(dates[-1]), round(today, 2)]],
        "touches": [[_fmt_date(dates[i]), round(float(v), 2)] for i, v in touches],
    }


def _falling_highs_line(window: pd.DataFrame) -> Optional[dict]:
    """Falling highs the price has not broken yet, from two highs only (SNOW 18.12.2026: $370.55 on 12.10 -> $310.24 on
    10.12, ~$301.6 today; the owner draws it, the 3-touch rule of _fit_trendline did not). A "high" is the highest high
    _FALLING_HIGHS_SPAN sessions either side. The second is the latest such high; the first is the HIGHEST earlier one
    that leaves no high between them over the line (by more than _TL_TOLERANCE), at least _TL_MIN_SPAN_BARS sessions
    before it. After the second high no close went over the line, nor a high except in the last _TL_WICK_BARS sessions.
    Today's value is over the close and within _CHART_MAX_DIST of it."""
    highs = window["High"].values.astype(float)
    closes = window["Close"].values.astype(float)
    n = len(highs)
    if n < 60:
        return None
    s = _FALLING_HIGHS_SPAN
    major = [i for i in range(n - 3) if highs[i] >= highs[max(0, i - s):i + s + 1].max()]
    if len(major) < 2:
        return None
    i2 = major[-1]
    v2 = highs[i2]
    best = None
    for i1 in major[:-1]:
        v1 = highs[i1]
        if i2 - i1 < _TL_MIN_SPAN_BARS or v1 <= v2 * 1.02:
            continue
        slope = (v2 - v1) / (i2 - i1)
        line = v1 + slope * (np.arange(i1, n) - i1)
        body = max(1, n - i1 - _TL_WICK_BARS)
        if float(((highs[i1:i1 + body] - line[:body]) / line[:body]).max()) > _TL_TOLERANCE:
            continue
        if (closes[i2:] > line[i2 - i1:]).any():
            continue
        if best is None or v1 > best[1]:
            best = (i1, v1, slope)
    if not best:
        return None
    i1, v1, slope = best
    today = float(v1 + slope * (n - 1 - i1))
    close = float(closes[-1])
    if not (close < today <= close * (1 + _CHART_MAX_DIST)):
        return None
    dates = window.index
    touches = [(i, v) for i, v in _find_swing_points(highs, mode="high")
               if i >= i1 and abs(v - (v1 + slope * (i - i1))) / (v1 + slope * (i - i1)) <= _TL_TOUCH_TOL]
    if not any(i == i1 for i, _ in touches):
        touches.insert(0, (i1, v1))
    if not any(i == i2 for i, _ in touches):
        touches.append((i2, v2))
    touches.sort()
    return {
        "type": "trend", "style": "context",
        "label_he": "שיאים יורדים (עוד לא נפרץ)", "label_en": "Falling highs (not broken yet)",
        "points": [[_fmt_date(dates[i1]), round(float(v1), 2)], [_fmt_date(dates[-1]), round(today, 2)]],
        "touches": [[_fmt_date(dates[i]), round(float(v), 2)] for i, v in touches],
    }


def _mark_ref(ln: dict) -> Optional[float]:
    """Where a drawn line is today: a level's price, a zone's middle, a straight line's last point."""
    if ln.get("type") == "horizontal" and ln.get("price"):
        return float(ln["price"])
    if ln.get("type") == "zone":
        return (float(ln["lo"]) + float(ln["hi"])) / 2
    if ln.get("type") == "trend" and ln.get("points"):
        return float(ln["points"][-1][1])
    return None


def _chart_marks(candidates: list, extra_lines: list, hist: pd.DataFrame) -> list:
    """The structures the stock-page chart draws, most important first (the legend numbers follow this order); the
    150-day MA is drawn besides. The headline pattern always comes first. Then, from the other patterns (active, or
    within _CHART_MAX_DIST), the context lines, the zones and the key levels: nothing further than _CHART_MAX_DIST from
    the price, no horizontal line the closes crossed more than _LEVEL_MAX_CROSS times per touch (TXN $285.58: 19 / 6), one
    structure per place (_CHART_SAME_LEVEL; a zone and a level are one kind, a rising and a falling line two, and two
    lines of one direction that start months apart are two). A plain support the lows already cut through is dropped.
    Order: within 1.5% of the price, then within 5%, then the rest; inside each, the most touched / longest. At most
    _CHART_MAX_MARKS, the best of each kind first (see `slot`)."""
    window = hist.tail(_TL_SEARCH_DAYS)
    closes = window["Close"].values.astype(float)
    close = float(closes[-1])
    half = _level_band(window) / 2
    piv = _pivots(window)
    pos = {_fmt_date(d): k for k, d in enumerate(window.index)}

    def kind_of(ln):
        if ln.get("type") in ("horizontal", "zone"):
            return "level"
        if ln.get("type") == "trend" and len(ln.get("points") or []) >= 2:
            return "up" if ln["points"][-1][1] > ln["points"][0][1] else "down"
        return "other"

    def strength(ln):
        if ln.get("type") == "zone":
            return float(ln.get("touches") or 0)
        if ln.get("type") == "horizontal":
            p = float(ln["price"])
            return float(_band_touches(piv, p * (1 - half), p * (1 + half)))
        if ln.get("type") == "trend":
            tch = ln.get("touches") or []
            span = (pos.get(tch[-1][0], 0) - pos.get(tch[0][0], 0)) if len(tch) >= 2 else 0
            first = (ln.get("points") or [[None]])[0][0]
            if first not in pos:              # a long line that starts before this window
                span = max(span, _TL_SEARCH_DAYS)
            return len(tch) + span / 100.0
        return 0.0

    def sliced(ln):
        """A horizontal line through the middle of a sideways stretch: the v55 AVGO rule (crossed more often than touched),
        in a band as tall as the stock's daily moves."""
        if ln.get("type") != "horizontal":
            return False
        p = float(ln["price"])
        lo, hi = p * (1 - half), p * (1 + half)
        touched = [i for i, v, _ in piv if lo <= v <= hi]
        k = touched[0] if touched else pos.get(ln.get("from"), 0)
        return _crossings(closes[k:], lo, hi) > _LEVEL_MAX_CROSS * max(len(touched), 1)

    lows = window["Low"].values.astype(float)

    def pierced(c, ln):
        """A plain support (not old resistance) that the lows already cut through by more than a level's height since
        it formed (TXN $255.18: 248.13 on 3.9, 244.81 on 25.11.2026 — the owner: "line 1 is wrong"). AVGO's $289.96 was
        never undercut and stays."""
        if ln.get("type") != "horizontal" or ln.get("wick") != "low" or c.get("role_reversal"):
            return False
        k = pos.get(ln.get("from"))
        return k is not None and float(lows[k + 1:].min(initial=np.inf)) < float(ln["price"]) * (1 - 2 * half)

    # a group: (rank, lines, ref, kind, strength). rank 0 = the headline, 1 = a support the price came back to in the last
    # _LEVEL_TEST_BARS sessions (AVGO 13.11.2026: the March low, 16% under the price, tested 5 days before — the owner
    # wanted it on the chart however far it is), 2 = the rest
    groups = []
    if candidates:
        head = candidates[0]
        if head.get("lines"):
            one = len(head["lines"]) == 1
            ref = (_mark_ref(head["lines"][0]) if one else None) or head.get("key_level") or close
            groups.append((0, list(head["lines"]), float(ref), kind_of(head["lines"][0]) if one else "pattern", 99.0))
        for c in candidates[1:]:
            if not c.get("lines"):
                continue
            if not (c.get("stage") in ("triggered", "holding") or abs(c.get("distance_pct") or 0) <= _CHART_MAX_DIST * 100):
                continue
            recent = c.get("days_since_test") is not None and c["days_since_test"] <= _LEVEL_TEST_BARS
            if len(c["lines"]) == 1:
                ln = c["lines"][0]
                ref = _mark_ref(ln)
                if ref is None or pierced(c, ln) or (not recent and sliced(ln)):
                    continue
                # + 0.5: a pattern's own line keeps its place against a zone of the same strength (AVGO $341.10)
                groups.append((1 if recent else 2, [ln], ref, kind_of(ln), strength(ln) + 0.5))
            elif c.get("key_level"):
                groups.append((1 if recent else 2, list(c["lines"]), float(c["key_level"]), "pattern", 3.0))
    for ln in extra_lines:
        ref = _mark_ref(ln)
        if ref is not None:
            groups.append((2, [ln], ref, kind_of(ln), strength(ln)))

    head_groups = sorted((g for g in groups if g[0] < 2), key=lambda g: g[0])
    def near(g):           # where the price is now (TXN: the ~$298 zone) comes first, then within 5%, then the rest
        d = abs(g[2] / close - 1)
        return 0 if d <= 0.015 else 1 if d <= 0.05 else 2

    rest = sorted((g for g in groups if g[0] == 2 and abs(g[2] / close - 1) <= _CHART_MAX_DIST),
                  key=lambda g: (near(g), -g[4], abs(g[2] / close - 1)))

    hpos = {_fmt_date(d): k for k, d in enumerate(hist.index)}

    def start(g):
        ln = g[1][0]
        return hpos.get(ln.get("from") or (ln.get("points") or [[None]])[0][0], 0)

    def same_place(g, k):
        if abs(g[2] / k[2] - 1) > _CHART_SAME_LEVEL or "other" in (g[3], k[3]):
            return False
        if g[3] in ("up", "down") and g[3] == k[3]:
            # two lines end in the same place but start months apart = two structures (MRK: the 13-month line from the
            # $82.01 low and the line from 4 August, 1.8% under it today — the owner wants the long one)
            return abs(start(g) - start(k)) <= 40
        return g[3] == k[3] or {g[3], k[3]} == {"pattern", "level"}

    def slot(g):
        return g[3] + (("-above" if g[2] > close else "-below") if g[3] == "level" else "")

    # two passes: first the best of each kind (a level under the price, one over it, a rising line, a falling line), then
    # the strongest of what is left — MRK: the falling line from the $156.92 top was crowded out by horizontal zones
    ordered = head_groups + rest
    kept, slots = [], set()
    for second in (False, True):
        for g in ordered:
            if len(kept) >= _CHART_MAX_MARKS:
                break
            if any(g is k for k in kept) or (g[0] and not second and slot(g) in slots):
                continue
            if g[0] and any(same_place(g, k) for k in kept):
                continue
            kept.append(g)
            slots.add(slot(g))
    kept.sort(key=lambda g: next(i for i, o in enumerate(ordered) if o is g))
    return [ln for g in kept for ln in g[1]]


def _snap_horizontal_lines(candidates: list, hist: pd.DataFrame) -> None:
    """Display-only (v18, owner's request): a horizontal level that is the AVERAGE of several highs/lows (the
    resistance/support cluster rules, shared with the scanner) does not sit on any one wick, so on the chart the line
    floated next to the candle it came from. Each horizontal line is moved onto a real wick: the FIRST bar in its span
    whose high or low is within 0.4% of the level, else the closest wick within 1%. The line then starts at that bar and
    shows that price; the candidate's key level follows when it was the same number. Detection is not affected."""
    idx = {_fmt_date(d): k for k, d in enumerate(hist.index)}
    highs, lows = hist["High"].values, hist["Low"].values
    close = float(hist["Close"].iloc[-1])
    for c in candidates:
        for ln in c.get("lines") or []:
            if ln.get("type") != "horizontal" or not ln.get("price"):
                continue
            k1, k2 = idx.get(ln.get("from")), idx.get(ln.get("to"))
            if k1 is None or k2 is None:
                continue
            p = float(ln["price"])
            # v27 (LEN bull flag: level $86.94 drawn at the $88.11 wick top, above the close — the breakout looked like
            # it had not happened): a level the price has broken is never moved onto a wick above today's close
            ceiling = close if c.get("stage") == "triggered" and ln.get("wick") != "low" and p <= close else None
            ends_ok = (lambda v: ceiling is None or v <= ceiling)
            # v18c (owner, KO): the TOP of the wick for a resistance-type line (resistance, neckline, rim, 52-week
            # high...), the BOTTOM for a support line ("wick": "low"). v18b took whichever end was nearer the average —
            # KO's 89.65 landed on the low of 29 Jul ($88.64) instead of its high ($90.92).
            ends = lows if ln.get("wick") == "low" else highs
            # v18b (owner, KO): the line belongs on the wick it STARTS from — the first touch of the level (the end-of-July
            # high, not a later bar that happens to sit near the average). So the start bar's own high/low wins when it
            # is within 2% (the cluster tolerance); the search below is only the fallback.
            own = float(ends[k1])
            if abs(own - p) / p <= 0.02 and ends_ok(own):
                new_p = round(own, 2)
                if abs(float(c.get("key_level") or 0) - p) < 0.011:
                    c["key_level"] = new_p
                ln["price"] = new_p
                continue
            best = None   # (bar, value, rel. distance)
            for k in range(k1, k2 + 1):
                v = float(ends[k])
                if not ends_ok(v):
                    continue
                dist = abs(v - p) / p
                if dist <= 0.004:
                    best = (k, v, dist)
                    break
                if dist <= 0.01 and (best is None or dist < best[2]):
                    best = (k, v, dist)
            if not best:
                continue
            new_p = round(best[1], 2)
            if abs(float(c.get("key_level") or 0) - p) < 0.011:
                c["key_level"] = new_p
            ln["price"] = new_p
            ln["from"] = _fmt_date(hist.index[best[0]])


def _trendline_line_dict(fit: dict, window: pd.DataFrame, label_he: str, label_en: str) -> dict:
    dates = window.index
    return {
        "type": "trend", "label_he": label_he, "label_en": label_en,
        "points": [
            [_fmt_date(dates[fit["first_idx"]]), round(fit["first_val"], 2)],
            [_fmt_date(dates[-1]), round(fit["value_today"], 2)],
        ],
        # the real wick lows/highs the line touches — the chart marks them with dots
        "touches": [[_fmt_date(dates[i]), round(float(v), 2)] for i, v in fit["touches"]],
    }


_BOUNCE_MIN_CLOSE_POS = 0.4     # v65 twin of BOUNCE_MIN_CLOSE_POS: a bounce closes off the day's low (17.11: 118 bounces)


def _closed_off_the_low(hist: pd.DataFrame) -> bool:
    """Twin of the scanner's closed_off_the_low: today's close at least _BOUNCE_MIN_CLOSE_POS up the day's range."""
    try:
        high, low, close = (float(hist[c].iloc[-1]) for c in ("High", "Low", "Close"))
    except Exception:  # noqa: BLE001
        return True
    if not high > low:
        return True
    return (close - low) / (high - low) >= _BOUNCE_MIN_CLOSE_POS


def _scanner_rule_asc_trendline(hist: pd.DataFrame) -> Optional[dict]:
    if not _closed_off_the_low(hist):                        # v65
        return None
    window = hist.tail(_TL_SEARCH_DAYS)
    fit = _fit_trendline(
        window, "support",
        lambda f: 0 <= f["dist_pct"] <= 3.0 and f["recent_low"] <= f["value_today"] * 1.015,
    )
    if not fit:
        return None
    return {
        "pattern": "ascending_trendline_support",
        "stage": "holding",
        "key_level": round(fit["value_today"], 2),
        "distance_pct": round(fit["dist_pct"], 2),
        "target_price": None,
        "target_pct": None,
        "touches": len(fit["touches"]),
        "lines": [_trendline_line_dict(fit, window, "קו תמיכה עולה", "Rising support line")],
    }


def _scanner_rule_asc_triangle(hist: pd.DataFrame) -> Optional[dict]:
    if len(hist) < 45:
        return None
    window = hist.tail(45)
    dates = window.index
    highs = window["High"].values
    lows = window["Low"].values
    closes = window["Close"].values
    swing_highs = _find_swing_points(highs, mode="high")
    if len(swing_highs) < 3:
        return None
    top3 = sorted(swing_highs, key=lambda x: x[1])[-3:]
    top3_vals = [v for _, v in top3]
    resistance = float(np.mean(top3_vals))
    if (max(top3_vals) - min(top3_vals)) / resistance > 0.02:
        return None
    swing_lows = _find_swing_points(lows, mode="low")
    if len(swing_lows) < 2 or swing_lows[-1][1] <= swing_lows[-2][1]:
        return None
    close = float(closes[-1])
    if not close > resistance:
        return None
    if len(closes) >= 2 and float(closes[-2]) > resistance:
        return None  # stale breakout from an earlier day
    (i1, v1), (i2, v2) = swing_lows[-2], swing_lows[-1]
    today_idx = len(window) - 1
    slope = (v2 - v1) / (i2 - i1) if i2 != i1 else 0.0
    support_today = v2 + slope * (today_idx - i2)
    height = resistance - swing_lows[0][1]
    target = resistance + height if height > 0 else None
    return {
        "pattern": "ascending_triangle",
        "stage": "triggered",
        "key_level": round(resistance, 2),
        "distance_pct": round((resistance - close) / close * 100, 2),
        "target_price": round(target, 2) if target else None,
        "target_pct": round((target - resistance) / resistance * 100, 1) if target else None,
        "lines": [
            {"type": "horizontal", "label_he": "התנגדות אופקית", "label_en": "Flat resistance",
             "price": round(resistance, 2),
             "from": _fmt_date(dates[min(i for i, _ in top3)]), "to": _fmt_date(dates[-1])},
            {"type": "trend", "label_he": "תמיכה עולה", "label_en": "Rising support",
             "points": [
                 [_fmt_date(dates[i1]), round(float(v1), 2)],
                 [_fmt_date(dates[-1]), round(float(support_today), 2)],
             ]},
        ],
    }


def _scanner_rule_desc_trendline_breakout(hist: pd.DataFrame) -> Optional[dict]:
    window = hist.tail(_TL_SEARCH_DAYS)
    fit = _fit_trendline(
        window, "resistance",
        lambda f: f["close"] > f["value_today"] and f["prev_close"] <= f["prev_value"],
    )
    if not fit:
        return None
    return {
        "pattern": "descending_trendline_breakout",
        "stage": "triggered",
        "key_level": round(fit["value_today"], 2),
        "distance_pct": round((fit["value_today"] - fit["close"]) / fit["close"] * 100, 2),
        "target_price": None,
        "target_pct": None,
        "touches": len(fit["touches"]),
        "lines": [_trendline_line_dict(fit, window, "קו התנגדות יורד", "Descending resistance line")],
    }


def _scanner_rule_ma150_breakout(hist: pd.DataFrame) -> Optional[dict]:
    """Twin of detect_ma150_breakout: crossed above the 150 MA today, or (v27) crossed yesterday and closed above it
    again today. The scanner's volume gate is not applied here (it never was)."""
    if len(hist) < 170:
        return None
    closes = hist["Close"]
    sma150 = closes.rolling(150).mean()
    if sma150.isna().iloc[-20:].any():
        return None
    ma_today = float(sma150.iloc[-1])
    ma_yesterday = float(sma150.iloc[-2])
    close = float(closes.iloc[-1])
    prev_close = float(closes.iloc[-2])
    if ma_today <= 0 or ma_yesterday <= 0:
        return None
    if prev_close <= ma_yesterday and close > ma_today:
        days = 0
    elif float(closes.iloc[-3]) <= float(sma150.iloc[-3]) and prev_close > ma_yesterday and close > ma_today:
        days = 1
    else:
        return None
    return _ma150_reclaim_result(hist, sma150, days)


def _ma150_reclaim_result(hist: pd.DataFrame, sma150: pd.Series, days_since_cross: int) -> dict:
    ma_today = float(sma150.iloc[-1])
    close = float(hist["Close"].iloc[-1])
    tail = hist.tail(60)
    ma_tail = sma150.tail(60)
    return {
        "pattern": "ma150_support",
        "stage": "triggered",
        "breakout": True,
        "days_since_cross": days_since_cross,
        "ma_rising": float(sma150.iloc[-1] - sma150.iloc[-20]) > 0,
        "key_level": round(ma_today, 2),
        "distance_pct": round((close - ma_today) / ma_today * 100, 2),
        "target_price": None,
        "target_pct": None,
        "lines": [
            {"type": "trend", "label_he": "ממוצע נע 150 יום", "label_en": "150-day moving average",
             "points": [
                 [_fmt_date(tail.index[0]), round(float(ma_tail.iloc[0]), 2)],
                 [_fmt_date(tail.index[-1]), round(ma_today, 2)],
             ]},
        ],
    }


def _scanner_rule_ma150_bounce(hist: pd.DataFrame) -> Optional[dict]:
    """Twin of detect_ma150_support_bounce: today's LOW within 3% of a rising
    150 MA, close back above it, and >=70% of the prior 10 closes above it. v65: closed off the day's low."""
    if len(hist) < 170 or not _closed_off_the_low(hist):
        return None
    closes = hist["Close"]
    sma150 = closes.rolling(150).mean()
    if sma150.isna().iloc[-21:].any():
        return None
    if float(sma150.iloc[-1] - sma150.iloc[-20]) <= 0:
        return None
    ma_today = float(sma150.iloc[-1])
    if ma_today <= 0:
        return None
    today_low = float(hist["Low"].iloc[-1])
    close = float(closes.iloc[-1])
    if abs(today_low - ma_today) / ma_today > 0.03:
        return None
    if close <= ma_today:
        return None
    prior_above = (closes.iloc[-11:-1] > sma150.iloc[-11:-1]).mean()
    if prior_above < 0.7:
        return None
    tail = hist.tail(60)
    ma_tail = sma150.tail(60)
    return {
        "pattern": "ma150_support",
        "stage": "holding",
        "ma_rising": True,
        "key_level": round(ma_today, 2),
        "distance_pct": round((close - ma_today) / ma_today * 100, 2),
        "target_price": None,
        "target_pct": None,
        "lines": [
            {"type": "trend", "label_he": "ממוצע נע 150 יום", "label_en": "150-day moving average",
             "points": [
                 [_fmt_date(tail.index[0]), round(float(ma_tail.iloc[0]), 2)],
                 [_fmt_date(tail.index[-1]), round(ma_today, 2)],
             ]},
        ],
    }


_LEVEL_MIN_PRIOR_ABOVE = 0.6   # v27 twin of MIN_PRIOR_ABOVE_PCT in detect_horizontal_level_bounce (LEN came from below)


_FLIP_TEST_BARS = 10       # twins of FLIP_TEST_BARS / FLIP_MAX_PIERCE in the scanner
_FLIP_MAX_PIERCE = 0.03


def _scanner_rule_flipped_level(hist: pd.DataFrame) -> Optional[dict]:
    """Twin of flipped_level_bounce (v55b): old resistance — 2+ swing highs within 2%, all older than 10 bars, priced at
    the first of them — tested from above today: low between 3% under and 1.5% over it, close above it, 6 of the 10
    closes before today above it, and not crossed by the closes more times than it was touched. v65: closed off the low."""
    if not _closed_off_the_low(hist):
        return None
    window = hist.tail(_TL_SEARCH_DAYS)
    n = len(window)
    if n < 60:
        return None
    closes = window["Close"].values
    pts = sorted((p for p in _find_swing_points(window["High"].values, mode="high") if p[0] < n - _FLIP_TEST_BARS),
                 key=lambda p: p[1])
    if len(pts) < 2:
        return None
    clusters, current = [], [pts[0]]
    for p in pts[1:]:
        avg = sum(v for _, v in current) / len(current)
        if abs(p[1] - avg) / avg <= 0.02:
            current.append(p)
        else:
            clusters.append(current)
            current = [p]
    clusters.append(current)
    today_low = float(window["Low"].iloc[-1])
    close = float(closes[-1])
    prior_closes = closes[-11:-1]
    best = None
    for c in clusters:
        if len(c) < 2:
            continue
        first_idx, level = min(c, key=lambda p: p[0])
        if level <= 0 or close <= level:
            continue
        if not (level * (1 - _FLIP_MAX_PIERCE) <= today_low <= level * 1.015):
            continue
        if float((prior_closes > level).mean()) < _LEVEL_MIN_PRIOR_ABOVE:
            continue
        if _crossings(closes[first_idx:], level * 0.99, level * 1.01) > len(c):
            continue
        dist = abs(today_low - level) / level
        if best is None or dist < best[0]:
            best = (dist, level, len(c), first_idx)
    if not best:
        return None
    _, level, touches, first_idx = best
    dates = window.index
    return {
        "pattern": "horizontal_support_bounce",
        "stage": "holding",
        "key_level": round(level, 2),
        "distance_pct": round((close - level) / level * 100, 2),
        "target_price": None,
        "target_pct": None,
        "touches": touches,
        "days_since_test": 0,
        "role_reversal": True,
        "lines": [
            {"type": "horizontal", "label_he": "התנגדות שהפכה לתמיכה", "label_en": "Old resistance, now support",
             "price": round(level, 2),
             "from": _fmt_date(dates[first_idx]), "to": _fmt_date(dates[-1])},
        ],
    }


def _scanner_rule_level_bounce(hist: pd.DataFrame) -> Optional[dict]:
    """Twin of detect_horizontal_level_bounce: a level touched 2+ times
    (swing lows within 2%), today's LOW within 1.5% of it, close back above,
    and >= 60% of the 10 closes before today above it (a pullback from above). v65: closed off the day's low."""
    if not _closed_off_the_low(hist):
        return None
    window = hist.tail(150)
    if len(window) < 30:
        return None
    dates = window.index
    swing_lows = _find_swing_points(window["Low"].values, mode="low")
    if len(swing_lows) < 2:
        return _scanner_rule_flipped_level(hist)
    vals = sorted(v for _, v in swing_lows)
    clusters, current = [], [vals[0]]
    for v in vals[1:]:
        avg = sum(current) / len(current)
        if abs(v - avg) / avg <= 0.02:
            current.append(v)
        else:
            clusters.append(current)
            current = [v]
    clusters.append(current)
    levels = [(sum(c) / len(c), len(c)) for c in clusters if len(c) >= 2]
    if not levels:
        return _scanner_rule_flipped_level(hist)
    today_low = float(window["Low"].iloc[-1])
    close = float(window["Close"].iloc[-1])
    prior_closes = window["Close"].values[-11:-1]
    best = None
    for level, touches in levels:
        if level <= 0:
            continue
        dist = abs(today_low - level) / level
        if dist <= 0.015 and close > level and float((prior_closes > level).mean()) >= _LEVEL_MIN_PRIOR_ABOVE \
                and (best is None or dist < best[2]):
            best = (level, touches, dist)
    if not best:
        return _scanner_rule_flipped_level(hist)
    level, touches, _ = best
    anchor_idx = next(i for i, v in swing_lows if abs(v - level) / level <= 0.02)
    return {
        "pattern": "horizontal_support_bounce",
        "stage": "holding",
        "key_level": round(level, 2),
        "distance_pct": round((close - level) / level * 100, 2),
        "target_price": None,
        "target_pct": None,
        "touches": touches,
        "lines": [
            {"type": "horizontal", "label_he": "תמיכה אופקית", "label_en": "Horizontal support", "wick": "low",
             "price": round(level, 2),
             "from": _fmt_date(dates[anchor_idx]), "to": _fmt_date(dates[-1])},
        ],
    }


_SETUP_DETECTORS = [
    _setup_cup_and_handle,
    _setup_double_bottom,
    _setup_52w_high_breakout,
    _setup_bull_flag,
    _setup_ascending_triangle,
    _setup_golden_cross,
    _setup_ascending_trendline_support,
    _setup_descending_trendline_breakout,
    _setup_horizontal_resistance_breakout,
    _setup_horizontal_support_bounce,
    _setup_ma150_support,
    _setup_rsi_oversold_bounce,
    _setup_momentum_surge,
]

_SETUP_EXPLANATIONS = {
    "week52_high_breakout": {
        "he": lambda d: (
            (f"המניה פרצה את השיא של 52 השבועות האחרונים (${d['key_level']}) — סימן חיובי חזק, "
             f"כי אין מעליה יותר \"תקרה\" של מוכרים משנה שעברה." if d['stage']=='triggered'
             else f"המניה מתקרבת לשיא של 52 השבועות האחרונים (${d['key_level']}), כ-{abs(d['distance_pct'])}% מתחתיו.")
            + " אין כאן יעד מספרי סטנדרטי — פריצת שיא כזו, מעצם הגדרתה, פותחת \"שטח פנוי\" שאין בו התנגדות היסטורית. לא המלצת השקעה."
        ),
        "en": lambda d: (
            (f"The stock broke above its 52-week high (${d['key_level']}) — a strong signal, since there's no "
             f"leftover selling pressure from the past year sitting above it." if d['stage']=='triggered'
             else f"The stock is approaching its 52-week high (${d['key_level']}), about {abs(d['distance_pct'])}% below it.")
            + " There's no standard numeric target here — a breakout like this opens \"clear air\" with no historical resistance above it, by definition. Not investment advice."
        ),
    },
    "bull_flag": {
        "he": lambda d: (
            f"נראה דגל שורי: תורן עלייה חד ואז התכנסות צרה (\"הדגל\"). "
            + (f"המניה פרצה את גבול הדגל ב-${d['key_level']} " + _ago_he(d.get('days_since_breakout')) + "." if d['stage']=='triggered'
               else f"קו פריצת הדגל נמצא ב-${d['key_level']}, כ-{abs(d['distance_pct'])}% מעל המחיר הנוכחי.")
            + (f" יעד מדידת-גובה קלאסי (אורך התורן שוב, מעל הפריצה) הוא סביב ${d['target_price']} (כ-{d['target_pct']}%). ניתוח טכני היסטורי בלבד, לא המלצה." if d.get('target_price') else "")
        ),
        "en": lambda d: (
            f"This looks like a bull flag: a sharp rally (the pole), then a tight consolidation (the flag). "
            + (f"Price broke above the flag's boundary at ${d['key_level']} " + _ago_en(d.get('days_since_breakout')) + "." if d['stage']=='triggered'
               else f"The flag's breakout level is ${d['key_level']}, about {abs(d['distance_pct'])}% above the current price.")
            + (f" A classic measured-move target (the pole's length again, above the breakout) sits around ${d['target_price']} (about {d['target_pct']}%). Historical technical analysis only, not a recommendation." if d.get('target_price') else "")
        ),
    },
    "golden_cross": {
        "he": lambda d: (
            (f"התרחש \"צלב זהב\" — הממוצע הנע ל-50 יום חצה מעל הממוצע ל-200 יום, סימן קלאסי לשינוי מגמה ארוך-טווח לחיובי."
             if d['stage']=='triggered'
             else f"הממוצע ל-50 יום מתקרב לחצות מעל הממוצע ל-200 יום (${d['key_level']}) — הפער מצטמצם.")
            + " זו קריאת מגמה ארוכת-טווח, לא המלצה לפעולה מיידית."
        ),
        "en": lambda d: (
            (f"A \"golden cross\" just occurred — the 50-day moving average crossed above the 200-day, a classic long-term trend-change signal."
             if d['stage']=='triggered'
             else f"The 50-day moving average is approaching a cross above the 200-day (${d['key_level']}) — the gap is closing.")
            + " This is a long-term trend read, not an immediate action signal."
        ),
    },
    "double_bottom": {
        "he": lambda d: (
            f"נראית תבנית תחתית כפולה (\"W\") — שני שפלים דומים בגובהם עם פסגה (\"קו הצוואר\") ביניהם ב-${d['key_level']}. "
            + ("המניה פרצה מעל קו הצוואר " + _ago_he(d.get('days_since_breakout')) + "." if d['stage']=='triggered' else f"המחיר כ-{abs(d['distance_pct'])}% מתחת לקו הצוואר.")
            + (f" יעד מדידת-גובה קלאסי (עומק התבנית מעל הפריצה) הוא סביב ${d['target_price']} (כ-{d['target_pct']}%). ניתוח טכני היסטורי בלבד, לא המלצה." if d.get('target_price') else "")
        ),
        "en": lambda d: (
            f"This looks like a double bottom (\"W\") pattern — two similarly-deep lows with a peak (the \"neckline\") between them at ${d['key_level']}. "
            + ("Price broke above the neckline " + _ago_en(d.get('days_since_breakout')) + "." if d['stage']=='triggered' else f"Price is about {abs(d['distance_pct'])}% below the neckline.")
            + (f" A classic measured-move target (the pattern's depth above the breakout) sits around ${d['target_price']} (about {d['target_pct']}%). Historical technical analysis only, not a recommendation." if d.get('target_price') else "")
        ),
    },
    "rsi_oversold_bounce": {
        "he": lambda d: (
            f"ה-RSI(14) ירד מתחת ל-30 (אזור \"מכירת יתר\") בימים האחרונים — כרגע {d['rsi']}. "
            + ("המניה כבר חצתה בחזרה מעל 30 עם עלייה במחיר — סימן מוקדם אפשרי להיפוך." if d['stage']=='triggered'
               else "עדיין מתחת ל-30 — לא חזרה עדיין.")
            + " זהו אינדיקטור מומנטום, אין כאן רמת מחיר או יעד — לא המלצה לפעולה בפני עצמו."
        ),
        "en": lambda d: (
            f"RSI(14) dipped below 30 (\"oversold\") in the last few days — currently {d['rsi']}. "
            + ("It has already crossed back above 30 with price ticking up — a possible early reversal signal." if d['stage']=='triggered'
               else "Still below 30 — hasn't reclaimed it yet.")
            + " This is a momentum indicator — there's no price level or target here, and it's not a standalone action signal."
        ),
    },
    "momentum_surge": {
        "he": lambda d: (
            f"עלייה חדה של {d['pct_change_5d']}% ב-5 ימי המסחר האחרונים, יחד עם עלייה של {d['vol_surge_pct']}% בווליום ביחס לממוצע — "
            f"שילוב שמעיד על עניין ותנופה אמיתיים, לא רק תנודה. אין כאן רמת מחיר או יעד — זו קריאת מומנטום, לא תבנית גרפית."
        ),
        "en": lambda d: (
            f"A sharp {d['pct_change_5d']}% move over the last 5 trading days, alongside a {d['vol_surge_pct']}% jump in volume vs. average — "
            f"a combination that suggests real interest and momentum, not just noise. There's no price level or target here — this is a momentum read, not a chart pattern."
        ),
    },
    "cup_and_handle": {
        "he": lambda d: (
            f"המניה בנתה תבנית \"כוס\" — ירידה של כ-{d['cup_depth_pct']}% מהשיא, ואז התאוששות חזרה אל אותו שיא (\"שפת הכוס\" ב-${d['key_level']}). "
            + ((f"המחיר פרץ את השפה לפני {d['days_since_breakout']} ימי מסחר, והוא כעת {d['extension_pct']}% מעליה"
                + (" — כלומר זו כבר לא פריצה טרייה, והמחיר התרחק מנקודת הפריצה. " if d['days_since_breakout'] > 5 or d['extension_pct'] > 8 else ". "))
               if d['stage']=='triggered' and d.get('days_since_breakout') is not None
               else f"המחיר עדיין מתחת לשפה ב-{abs(d['distance_pct'])}% בערך — הפריצה עוד לא קרתה. ")
            + ("נראה גם איחוד קצר (ידית) לפני הפריצה. " if d.get('handle') else "")
            + (f"יעד קלאסי (מדידת גובה הכוס מעל השפה) הוא סביב ${d['target_price']} — עוד כ-{d['target_pct']}% מהמחיר הנוכחי, "
               f"אם וכאשר התבנית מתממשת. זה ניתוח טכני היסטורי בלבד, לא המלצת השקעה וללא הבטחה." if d.get('target_price') else "")
        ),
        "en": lambda d: (
            f"The stock built a \"cup\" — a roughly {d['cup_depth_pct']}% drop from a high, then a recovery back to that same high (the \"rim\" at ${d['key_level']}). "
            + ((f"Price cleared the rim {d['days_since_breakout']} trading days ago and is now {d['extension_pct']}% above it"
                + (" — so this is no longer a fresh breakout; price has moved away from the breakout point. " if d['days_since_breakout'] > 5 or d['extension_pct'] > 8 else ". "))
               if d['stage']=='triggered' and d.get('days_since_breakout') is not None
               else f"Price is still about {abs(d['distance_pct'])}% below the rim — the breakout hasn't happened yet. ")
            + ("A short tight consolidation (the handle) formed before the breakout. " if d.get('handle') else "")
            + (f"A classic measured-move target (the cup's depth projected above the rim) sits around ${d['target_price']} — about {d['target_pct']}% above the current price, "
               f"if and when the pattern plays out. This is historical technical analysis only, not investment advice or a guarantee." if d.get('target_price') else "")
        ),
    },
    "ascending_triangle": {
        "he": lambda d: (
            f"נראה משולש עולה: התנגדות אופקית שטוחה סביב ${d['key_level']} מול תמיכה עולה מתחתיה — טווח המסחר מצטמצם. "
            + (f"המניה כבר פרצה את ${d['key_level']}." if d['stage']=='triggered' else f"המחיר כרגע כ-{abs(d['distance_pct'])}% מתחת לקו ההתנגדות.")
            + (f" יעד מדידת-גובה קלאסי לתבנית הזו הוא סביב ${d['target_price']} (כ-{d['target_pct']}% מעל הפריצה) — שוב, ניתוח טכני היסטורי בלבד, לא המלצה." if d.get('target_price') else "")
        ),
        "en": lambda d: (
            f"This looks like an ascending triangle: a flat horizontal resistance around ${d['key_level']} against rising support beneath it — the range is squeezing. "
            + (f"Price has already broken above ${d['key_level']}." if d['stage']=='triggered' else f"Price is currently about {abs(d['distance_pct'])}% below the resistance line.")
            + (f" A classic measured-move target for this pattern sits around ${d['target_price']} (about {d['target_pct']}% above the breakout) — again, historical technical analysis only, not a recommendation." if d.get('target_price') else "")
        ),
    },
    "ascending_trendline_support": {
        "he": lambda d: (
            f"המניה במגמת עלייה ומתמודדת כרגע עם קו תמיכה עולה (שעובר דרך שפלים קודמים) סביב ${d['key_level']}. "
            + (f"המחיר כרגע כ-{d['distance_pct']}% מעל הקו — נראה כמו ריבאונד תקין ממנו." if d['stage']=='holding'
               else f"המחיר ירד קלות מתחת לקו (כ-{abs(d['distance_pct'])}%) — שווה לעקוב אם זה יחזיק או יישבר.")
            + " זה מבנה טכני, לא המלצה לפעולה."
        ),
        "en": lambda d: (
            f"The stock is in an uptrend and is currently testing a rising support line (drawn through prior swing lows) around ${d['key_level']}. "
            + (f"Price is currently about {d['distance_pct']}% above the line — looks like a normal bounce off it." if d['stage']=='holding'
               else f"Price has dipped slightly below the line (about {abs(d['distance_pct'])}%) — worth watching whether it holds or breaks.")
            + " This is a structural read, not a trade signal."
        ),
    },
    "descending_trendline_breakout": {
        "he": lambda d: (
            f"קו התנגדות יורד (דרך שיאים יורדים) עומד כרגע סביב ${d['key_level']}. "
            + ((f"המחיר פרץ מעליו {_ago_he(d.get('days_since_breakout'))}"
                + (" ומאז ירד לבדוק אותו מלמעלה ונסגר מעליו — קו שהיה התנגדות ונבחן עכשיו כתמיכה." if d.get('retest')
                   else f" וכרגע הוא כ-{abs(d['distance_pct'])}% מעליו.")) if d['stage']=='triggered'
               else f"המחיר כ-{abs(d['distance_pct'])}% מתחת לקו — התקרבות אפשרית לפריצה.")
            + " אין כאן יעד מדידת-גובה סטנדרטי — רק מבנה טכני, לא המלצה."
        ),
        "en": lambda d: (
            f"A descending resistance line (through lower highs) currently sits around ${d['key_level']}. "
            + ((f"Price broke above it {_ago_en(d.get('days_since_breakout'))}"
                + (" and has since come back down to test it from above, closing over it — a line that was resistance, now being tested as support." if d.get('retest')
                   else f" and is now about {abs(d['distance_pct'])}% above it.")) if d['stage']=='triggered'
               else f"Price is about {abs(d['distance_pct'])}% below the line — a possible approach toward a breakout.")
            + " There's no standard measured-move target for this one — just a structural read, not a recommendation."
        ),
    },
    "horizontal_resistance_breakout": {
        "he": lambda d: (
            f"רמת התנגדות אופקית ({_tested_times_he(d.get('touches'))}) נמצאת סביב ${d['key_level']}. "
            + ((f"המחיר כבר פרץ מעליה"
                + ("." if d.get('retest_days') is None else
                   (", וביום המסחר האחרון" if not d['retest_days'] else f", ו{_ago_he(d['retest_days'])}")
                   + " ירד לבדוק אותה מלמעלה ונסגר מעליה — התנגדות שנבחנת עכשיו כתמיכה.")) if d['stage']=='triggered'
               else f"המחיר כרגע כ-{abs(d['distance_pct'])}% מתחתיה.")
            + " ניתוח מבני בלבד, לא המלצת השקעה."
        ),
        "en": lambda d: (
            f"A horizontal resistance level (tested {d.get('touches','a few')} times before) sits around ${d['key_level']}. "
            + ((f"Price has already broken above it"
                + ("." if d.get('retest_days') is None else
                   (", and in the latest session" if not d['retest_days'] else f", and {_ago_en(d['retest_days'])}")
                   + " it came back down to test it from above and closed over it — resistance now being tested as support.")) if d['stage']=='triggered'
               else f"Price is currently about {abs(d['distance_pct'])}% below it.")
            + " Structural read only, not investment advice."
        ),
    },
    "horizontal_support_bounce": {
        "he": lambda d: (
            (f"הרמה סביב ${d['key_level']} הייתה התנגדות ({_tested_times_he(d.get('touches'))}), המחיר פרץ מעליה, ועכשיו היא נבחנת כתמיכה. "
             if d.get('role_reversal') else
             f"רמת תמיכה אופקית ({_tested_times_he(d.get('touches'))}) נמצאת סביב ${d['key_level']}. ")
            + ((("המחיר ירד אליה ביום המסחר האחרון" if not d['days_since_test'] else f"המחיר ירד אליה {_ago_he(d['days_since_test'])}")
                + f" ונסגר מעליה; כרגע הוא כ-{abs(d['distance_pct'])}% מעליה.") if d.get('days_since_test') is not None
               else f"המחיר מחזיק מעליה כרגע — נראה כמו ריבאונד תקין." if d['stage']=='holding'
               else f"המחיר ירד קלות מתחתיה (כ-{abs(d['distance_pct'])}%) — שווה לעקוב אם היא תחזיק.")
            + " ניתוח מבני בלבד, לא המלצת השקעה."
        ),
        "en": lambda d: (
            (f"The level around ${d['key_level']} was resistance (tested {d.get('touches','a few')} times), price broke above it, and it is now being tested as support. "
             if d.get('role_reversal') else
             f"A horizontal support level (tested {d.get('touches','a few')} times before) sits around ${d['key_level']}. ")
            + ((("Price came down to it in the latest session" if not d['days_since_test'] else f"Price came down to it {_ago_en(d['days_since_test'])}")
                + f" and closed above it; it is now about {abs(d['distance_pct'])}% above.") if d.get('days_since_test') is not None
               else f"Price is currently holding above it — looks like a normal bounce." if d['stage']=='holding'
               else f"Price has dipped slightly below it (about {abs(d['distance_pct'])}%) — worth watching whether it holds.")
            + " Structural read only, not investment advice."
        ),
    },
    "ma150_support": {
        "he": lambda d: (
            ((f"המחיר חצה בסגירה האחרונה מעל הממוצע הנע ל-150 יום (סביב ${d['key_level']}) אחרי שהיה מתחתיו — סימן אפשרי להתאוששות."
              if not d.get('days_since_cross') else
              f"המחיר חזר מעל הממוצע הנע ל-150 יום (סביב ${d['key_level']}) "
              + ("לפני יום מסחר אחד" if d['days_since_cross'] == 1 else f"לפני {d['days_since_cross']} ימי מסחר")
              + f" ונשאר מעליו מאז (כרגע {abs(d['distance_pct'])}% מעליו) — סימן אפשרי להתאוששות.")
             + (" הממוצע עצמו עולה." if d.get('ma_rising') else
                " שימו לב: הממוצע עצמו עדיין יורד — המגמה הארוכה עוד לא התהפכה, זה סימן מוקדם בלבד.")
             if d.get('breakout') else
             f"הממוצע הנע ל-150 יום (עולה, כלומר מגמה כללית חיובית) נמצא סביב ${d['key_level']}, והמחיר בודק אותו כרגע. "
             + ("המחיר סוגר מעל הממוצע — התנהגות של ריבאונד." if d['stage']=='holding' else "המחיר כרגע מתחת לממוצע — שווה לעקוב אם הוא יחזיר את זה."))
            + " רמה טכנית נפוצה, לא המלצה לפעולה."
        ),
        "en": lambda d: (
            ((f"Price crossed back above the 150-day moving average (around ${d['key_level']}) on the latest close after trading below it — a possible early recovery signal."
              if not d.get('days_since_cross') else
              f"Price got back above the 150-day moving average (around ${d['key_level']}) "
              + ("1 trading day ago" if d['days_since_cross'] == 1 else f"{d['days_since_cross']} trading days ago")
              + f" and has stayed above it since (now {abs(d['distance_pct'])}% above) — a possible early recovery signal.")
             + (" The average itself is rising." if d.get('ma_rising') else
                " Note: the average itself is still falling — the long-term trend hasn't turned yet, so this is an early sign only.")
             if d.get('breakout') else
             f"The 150-day moving average (rising, so the broader trend is up) sits around ${d['key_level']}, and price is testing it right now. "
             + ("Price is closing above the average — a normal bounce-type behavior." if d['stage']=='holding' else "Price is currently below the average — worth watching whether it reclaims it."))
            + " A widely-watched technical level, not a trade signal."
        ),
    },
}


_SCANNER_PATTERN_TO_SETUP_ID = {
    "cup_handle": "cup_and_handle",
    "cup_no_handle": "cup_and_handle",
    "double_bottom": "double_bottom",
    "52w_high": "week52_high_breakout",
    "horizontal_resistance_breakout": "horizontal_resistance_breakout",
    "golden_cross": "golden_cross",
    "ma150_breakout": "ma150_support",
    "bull_flag": "bull_flag",
    "ascending_triangle": "ascending_triangle",
    "ascending_trendline": "ascending_trendline_support",
    "ma150_support_bounce": "ma150_support",
    "horizontal_level_bounce": "horizontal_support_bounce",
    "momentum_surge": "momentum_surge",
    "rsi_bounce": "rsi_oversold_bounce",
    "descending_trendline_breakout": "descending_trendline_breakout",
    # "macd_cross" deliberately has no equivalent here — MACD crossovers
    # were explicitly excluded from this endpoint at the user's request.
}


_SETUP_PRIORITY = {
    "cup_and_handle": 1,
    "double_bottom": 2,
    "week52_high_breakout": 3,
    "horizontal_resistance_breakout": 4,
    "golden_cross": 5,
    "ma150_support": 6,
    "bull_flag": 7,
    "ascending_triangle": 8,
    "ascending_trendline_support": 9,
    "horizontal_support_bounce": 10,
    "momentum_surge": 11,
    "rsi_oversold_bounce": 12,
    "descending_trendline_breakout": 13,
}


# v27: these detectors compute distance_pct as (level - price) / price, so a stock 3% ABOVE a broken level showed
# "Distance -3%" on the site. They are flipped once, here, to the site-wide meaning: price vs. the level (+ = above).
# The explanations only use abs() of it, and the detectors' own filters run before the flip.
_LEVEL_MINUS_PRICE_PATTERNS = {
    "cup_and_handle", "ascending_triangle", "descending_trendline_breakout", "horizontal_resistance_breakout",
    "week52_high_breakout", "bull_flag", "double_bottom",
}


def _explain_setup(c: dict) -> None:
    explain = _SETUP_EXPLANATIONS[c["pattern"]]
    c["explanation_he"] = explain["he"](c)
    c["explanation_en"] = explain["en"](c)


def _compute_setup_candidates(hist: pd.DataFrame, ticker: str) -> list:
    """Shared by /api/technical-setup/{ticker} and the watchlist-wide scan
    below: runs every detector, attaches bilingual explanations, and sorts
    by the SAME priority the scanner's own elif-chain uses (see the note
    on _SETUP_PRIORITY's use further down) so both endpoints always agree
    on which pattern is "the" one worth mentioning for a given stock."""
    candidates = []
    for fn in _SETUP_DETECTORS:
        try:
            result = fn(hist)
        except Exception as e:
            print(f"[warn] technical-setup: {fn.__name__} failed for {ticker}: {e}")
            result = None
        if result:
            if result["pattern"] in _LEVEL_MINUS_PRICE_PATTERNS:
                result["distance_pct"] = -result["distance_pct"]
            candidates.append(result)

    # v55: the same level found twice — as a resistance that was broken and as "old resistance, now tested as support"
    # (KO 29.10.2026, $90.92) — is one structure: the breakout keeps the line and says that it was tested from above
    rb = next((c for c in candidates if c["pattern"] == "horizontal_resistance_breakout" and c["stage"] == "triggered"), None)
    sb = next((c for c in candidates if c["pattern"] == "horizontal_support_bounce" and c.get("role_reversal")), None)
    if rb and sb and abs(sb["key_level"] / rb["key_level"] - 1) <= 0.02:
        rb["retest_days"] = sb["days_since_test"]
        candidates.remove(sb)
    for c in candidates:
        _explain_setup(c)

    def sort_key(c):
        if c["pattern"] == "descending_trendline_breakout" and c["stage"] == "triggered" \
                and (c.get("days_since_breakout") or 0) <= _CUP_FRESH_BARS:
            return (0, 3.5)       # v55: a months-long line of falling highs broken this week is the headline (AVGO)
        already = 0 if c["stage"] in ("triggered", "holding") else 1
        if already == 0:
            # a cup that broke out weeks ago is shown for context but must not outrank fresh signals
            stale = c.get("days_since_breakout") is not None and (
                c["days_since_breakout"] > _CUP_FRESH_BARS or c.get("extension_pct", 0) > _CUP_MAX_EXTENSION * 100)
            # v55: a support level the price already left more than 10% behind comes after what is happening now
            far = c.get("days_since_test") is not None and c["distance_pct"] > 10
            return (0, _SETUP_PRIORITY.get(c["pattern"], 99) + (50 if stale or c.get("choppy") else 0) + (5 if far else 0))
        return (1, round(abs(c["distance_pct"]), 1), _SETUP_PRIORITY.get(c["pattern"], 99))
    candidates.sort(key=sort_key)
    return candidates


def _latest_scan_signal(ticker: str) -> Optional[dict]:
    """The most recent scanner row for this ticker, if it is <= 5 days old."""
    try:
        with db_cursor() as (conn, cur):
            cur.execute(
                "SELECT pattern_type, timestamp, trigger_text_he, trigger_text_en "
                "FROM scanned_stocks WHERE ticker=%s ORDER BY timestamp DESC LIMIT 1",
                (ticker,),
            )
            row = cur.fetchone()
    except Exception as e:
        print(f"[warn] technical-setup: couldn't read scanner signal for {ticker}: {e}")
        return None
    if not row or not row[0] or not row[1]:
        return None
    age_days = (dt.now(timezone.utc) - row[1].replace(tzinfo=timezone.utc)).days
    if age_days > 5:
        return None
    return {"pattern_type": row[0], "age_days": age_days, "trigger_text_he": row[2], "trigger_text_en": row[3]}


@app.get("/api/technical-setup/{ticker}")
@_cached_answer(ttl_sec=300, max_keys=128)
def get_technical_setup(ticker: str):
    ticker = _canon_ticker(ticker)
    # 2y, same as the scanner's own fetch, so both run the detectors on
    # identical history (1y used to be one more source of disagreement).
    try:
        hist = fix_unadjusted_splits(yf.Ticker(ticker).history(period="2y", interval="1d", auto_adjust=False))   # actual prices, like TradingView (v18); v65 splits
    except Exception:
        raise HTTPException(status_code=502, detail="שגיאה בשליפת נתוני המניה")
    if hist.empty or len(hist) < 65:
        raise HTTPException(status_code=404, detail=f"אין מספיק היסטוריה עבור {ticker}")

    # v107: the price of a stock that is being bought for cash sits under the offer until the deal closes, so "support" and
    # "breakout" say nothing about it. The same rule the scan uses to leave it out (v103).
    if price_pinned_by_deal(hist):
        return {"ticker": ticker, "has_setup": False, "price_pinned": True, "scan_match": False, "scan_signal": None,
                "current_price": round(float(hist["Close"].iloc[-1]), 2), "candidates": [], "price_series": [],
                "context_lines": [], "zones": [], "chart_marks": [], "ma150": None}

    candidates = _compute_setup_candidates(hist, ticker)
    scan_signal = _latest_scan_signal(ticker)

    # If the scanner flagged this ticker recently, that pattern is the
    # headline here. The four drifting detectors now share the scanner's
    # exact rule (see SCANNER PARITY), so it is normally found; when it is
    # NOT (price moved since the scan, or MACD which Deep Dive skips) we
    # say so explicitly instead of silently showing a different pattern.
    scan_match = False
    if scan_signal:
        matched_setup_id = _SCANNER_PATTERN_TO_SETUP_ID.get(scan_signal["pattern_type"])
        if matched_setup_id:
            for i, c in enumerate(candidates):
                if c["pattern"] == matched_setup_id:
                    c["matches_scan"] = True
                    if i != 0:
                        candidates.insert(0, candidates.pop(i))
                    scan_match = True
                    break
        scan_signal["reproduced"] = scan_match

    ma150 = None
    try:
        ma150 = _ma150_context(hist)
    except Exception as e:
        print(f"[warn] technical-setup {ticker}: ma150 context failed: {type(e).__name__}: {e}")

    # v55 (owner, ZS 13.11.2026): with no pattern found the answer used to stop here — no chart and no zones, although
    # the support zone the price was sitting on had been found. The chart, the zones and the main trendline are now
    # returned for every stock; has_setup only says whether a pattern is named.
    tail_hist = hist.tail(160)
    price_series = [
        [_fmt_date(idx), round(float(o), 2), round(float(h), 2), round(float(l), 2), round(float(c), 2)]
        for idx, o, h, l, c in zip(tail_hist.index, tail_hist["Open"], tail_hist["High"], tail_hist["Low"], tail_hist["Close"])
    ]

    context_lines = []
    try:
        _snap_horizontal_lines(candidates, hist)
        # v27 (LEN): snapping can move the key level onto a wick (84.77 -> 84.27) — the text is rebuilt so it shows the
        # same number as the "key level" box and the chart legend
        for c in candidates:
            _explain_setup(c)
    except Exception as e:
        print(f"[warn] technical-setup {ticker}: snapping horizontal lines failed: {type(e).__name__}: {e}")
    if ma150:
        for c in candidates:
            if c["pattern"] == "ma150_support":
                c["lines"] = []          # the full 150-MA curve (ma150["line"]) is drawn instead of a 2-point line
            elif c["pattern"] not in ("golden_cross", "rsi_oversold_bounce", "momentum_surge") and c.get("key_level") \
                    and abs(float(c["key_level"]) / ma150["value"] - 1) <= 0.015:
                # v27 (owner, LEN): the level and the 150 MA in the same place — say so
                c["explanation_he"] += (f" הרמה הזו כמעט זהה לממוצע הנע ל-150 יום (${ma150['value']}) — "
                                        f"שתי רמות שסוחרים רבים עוקבים אחריהן נמצאות באותו מקום.")
                c["explanation_en"] += (f" This level nearly coincides with the 150-day moving average (${ma150['value']}) — "
                                        f"two widely-watched levels in the same place.")
    try:
        # v18: the main trendline only when no detected pattern already draws a trendline (KO: the rising-support
        # pattern already shows the Jan->Oct line, a second "main" line from another low was clutter)
        has_trendline = any(c.get("pattern") in ("ascending_trendline_support", "descending_trendline_breakout") for c in candidates)
        major = None if has_trendline else _major_support_trendline(hist.tail(_TL_SEARCH_DAYS))
        if major:
            context_lines.append(major)
    except Exception as e:
        print(f"[warn] technical-setup {ticker}: main trendline failed: {type(e).__name__}: {e}")
    zones = []
    try:
        zones = _sr_zones(hist.tail(_TL_SEARCH_DAYS))
        # a pattern's horizontal line within 2.5% of a zone is the same area on the chart (v18b, owner: ANET's 175.20 line
        # next to the 179.10-179.80 zone only added noise) — the rectangle replaces it
        for c in candidates:
            kept = []
            for ln in c.get("lines", []):
                z = next((z for z in zones if ln.get("type") == "horizontal" and ln.get("price")
                          and z["lo"] * 0.975 <= float(ln["price"]) <= z["hi"] * 1.025), None)
                if not z:
                    kept.append(ln)
                    continue
                # v19: the explanation still named only the line's price ("support around $86.07") while the chart
                # showed the 85.13-85.68 rectangle instead — say which zone on the chart the level belongs to
                if c.get("pattern") in ("horizontal_support_bounce", "horizontal_resistance_breakout") \
                        and not c.get("zone_note") and c.get("explanation_he"):
                    c["zone_note"] = True
                    # the range inside LRI..PDI isolates: in right-to-left text "$85.13–$85.68" showed reversed
                    c["explanation_he"] += (f" בגרף הרמה מסומנת כחלק מ{z['label_he']} "
                                            f"⁦${z['lo']}–${z['hi']}⁩ ({z['touches']} נגיעות).")
                    c["explanation_en"] += f" On the chart this level is part of the {z['label_en'].lower()} ${z['lo']}–${z['hi']} ({z['touches']} touches)."
            c["lines"] = kept
    except Exception as e:
        print(f"[warn] technical-setup {ticker}: S/R zones failed: {type(e).__name__}: {e}")

    # v100: what the chart draws, most important first (_chart_marks); the frontend draws chart_marks + the 150-day MA
    extra = list(context_lines) + list(zones)
    try:
        for kind in ("support", "resistance"):
            ln = _long_trendline(hist, kind)
            if ln:
                extra.append(ln)
        fh = _falling_highs_line(hist.tail(_TL_SEARCH_DAYS))
        if fh:
            extra.append(fh)
        extra += _key_levels(hist.tail(_TL_SEARCH_DAYS))
    except Exception as e:
        print(f"[warn] technical-setup {ticker}: key levels / long lines failed: {type(e).__name__}: {e}")
    try:
        chart_marks = _chart_marks(candidates, extra, hist)
    except Exception as e:
        print(f"[warn] technical-setup {ticker}: choosing the chart's lines failed: {type(e).__name__}: {e}")
        chart_marks = None

    # The chart covers 160 bars, or more (up to _LONG_TL_BARS + 10) when a drawn line starts earlier — a line whose
    # start is off the chart used to be silently dropped by the frontend.
    if chart_marks is not None:
        starts = [ln.get("from") or (ln.get("points") or [[None]])[0][0] for ln in chart_marks]
    else:
        starts = [ln.get("from") or (ln.get("points") or [[None]])[0][0]
                  for c in candidates for ln in c.get("lines", [])] + [ln["points"][0][0] for ln in context_lines] \
                 + [z["from"] for z in zones]
    pos = {_fmt_date(d): k for k, d in enumerate(hist.index)}
    first = min((pos[s] for s in starts if s in pos), default=len(hist) - 152)
    n_bars = min(max(160, len(hist) - first + 8), _LONG_TL_BARS + 10)
    if n_bars != 160:
        tail_hist = hist.tail(n_bars)
        price_series = [
            [_fmt_date(idx), round(float(o), 2), round(float(h), 2), round(float(l), 2), round(float(c), 2)]
            for idx, o, h, l, c in zip(tail_hist.index, tail_hist["Open"], tail_hist["High"], tail_hist["Low"], tail_hist["Close"])
        ]

    return {
        "ticker": ticker,
        "has_setup": bool(candidates),
        "scan_match": scan_match,
        "scan_signal": scan_signal,
        "current_price": round(float(hist["Close"].iloc[-1]), 2),
        "candidates": candidates,
        "price_series": price_series,
        "context_lines": context_lines,
        "zones": zones,
        "chart_marks": chart_marks,
        "ma150": ma150,
    }


# ------------------------------------------------------------------
# Watchlist-wide "what's approaching" scan — the same detectors as
# /api/technical-setup above, run across every ticker on the watchlist
# at once, so the person doesn't have to open each stock's deep-dive one
# by one just to see which of theirs is actually near something right
# now. Deliberately lighter than the single-ticker endpoint: no OHLC
# schematic data (a list view, not a chart) and no scanner-match
# re-prioritization (that's for the deep-dive's single "this is the one
# you're looking at" framing; a list just needs each stock's honest top
# candidate). Only returns tickers that actually have a candidate — a
# stock with nothing going on simply doesn't show up in the list.
# ------------------------------------------------------------------

def _fetch_one_watchlist_setup(ticker: str) -> Optional[dict]:
    try:
        hist = fix_unadjusted_splits(yf.Ticker(ticker).history(period="2y", interval="1d", auto_adjust=False))   # actual prices, like TradingView (v18); v65 splits
    except Exception as e:
        print(f"[warn] watchlist-setups: history fetch failed for {ticker}: {e}")
        return None
    if hist is None or hist.empty or len(hist) < 65 or price_pinned_by_deal(hist):
        return None
    candidates = _compute_setup_candidates(hist, ticker)
    if not candidates:
        return None
    top = candidates[0]
    return {
        "ticker": ticker,
        "current_price": round(float(hist["Close"].iloc[-1]), 2),
        "pattern": top["pattern"],
        "stage": top["stage"],
        "key_level": top["key_level"],
        "distance_pct": top["distance_pct"],
        "target_price": top.get("target_price"),
        "target_pct": top.get("target_pct"),
        "explanation_he": top["explanation_he"],
        "explanation_en": top["explanation_en"],
    }


@app.get("/api/watchlist-setups")
def get_watchlist_setups(user_id: int = Depends(current_user_id)):
    return _per_user_answer("watchlist-setups", user_id, lambda: _build_watchlist_setups(user_id))   # v64


def _build_watchlist_setups(user_id: int):
    with db_cursor(dict_cursor=True) as (conn, cur):
        cur.execute("SELECT ticker FROM watchlist WHERE user_id = %s ORDER BY added_at DESC", (user_id,))
        tickers = [r["ticker"] for r in cur.fetchall()]

    if not tickers:
        return {"results": []}

    results = []
    # Each ticker needs its own yfinance history call — run them in
    # parallel (bounded) rather than one at a time, since a watchlist of
    # even 15-20 names run sequentially would make this endpoint feel
    # broken on Render's free tier.
    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = {executor.submit(_fetch_one_watchlist_setup, t): t for t in tickers}
        for future in futures:
            try:
                r = future.result(timeout=25)
                if r:
                    results.append(r)
            except Exception as e:
                print(f"[warn] watchlist-setups: {futures[future]} failed or timed out: {e}")

    def sort_key(r):
        already = 0 if r["stage"] in ("triggered", "holding") else 1
        return (already, round(abs(r["distance_pct"]), 1), _SETUP_PRIORITY.get(r["pattern"], 99))
    results.sort(key=sort_key)

    return {"results": results}


LOOKUP_DESCRIPTION_WAIT_SEC = 0.4      # v79: after the prices are in; a cached description is there at once


def _lookup_history(ticker: str):
    """(a year of daily bars, last error). Two attempts: Yahoo sometimes answers a valid ticker (ADRs especially) with an EMPTY
    frame when it is throttling us; only a repeated empty answer with no error counts as a real 404."""
    tk = yf.Ticker(ticker)
    hist, last_err = None, None
    for attempt in range(2):
        try:
            # actual prices, like TradingView (v18). v34: a full year — this also gives the 52-week range
            hist = fix_unadjusted_splits(tk.history(period="1y", interval="1d", auto_adjust=False))   # v65
            if hist is not None and not hist.empty:
                break
        except Exception as e:  # noqa: BLE001
            last_err = e
        if attempt == 0:
            time.sleep(0.8)
    return hist, last_err


def _fund_peek_safe(ticker: str) -> Optional[dict]:
    try:
        return _fund_peek(ticker)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] lookup {ticker}: stored fundamentals not read: {type(e).__name__}: {e}")
        return None


# v79 (owner: type a ticker anywhere, like TradingView): the site's own list of stocks, with names, for instant suggestions
# in the browser (which keeps it a day). One database read per 12 hours (~860 short rows of the scanner's universe).
_TICKER_LIST = {"data": None, "ts": 0.0, "tried": 0.0}
TICKER_LIST_TTL = 12 * 3600


def _known_names() -> dict:
    """ticker -> name from the list above, only if it is already in memory (never reads the database itself)."""
    return (_TICKER_LIST["data"] or {}).get("_names") or {}


def _ticker_list() -> dict:
    c = _TICKER_LIST
    now = time.time()
    if c["data"] and now - c["ts"] < TICKER_LIST_TTL:
        return c["data"]
    if now - c["tried"] < 600:                 # a failed / cut answer is asked again after 10 minutes, not per visitor
        return c["data"] or {"available": False, "tickers": []}
    c["tried"] = now
    rows = []
    try:
        with db_cursor() as (conn, cur):
            cur.execute("""SELECT u.ticker, l.name FROM universe_movers u LEFT JOIN stock_leaders l ON l.ticker = u.ticker
                           WHERE u.timestamp > NOW() - INTERVAL '14 days'
                           ORDER BY COALESCE(l.market_cap, u.market_cap) DESC NULLS LAST LIMIT 3000""")
            rows = cur.fetchall()
    except Exception as e:  # noqa: BLE001
        print(f"[warn] ticker-list: {type(e).__name__}: {e}")
    sp = _sp500_map_nowait() or {}
    names, order = {}, []
    for t, name in rows:
        if t and _TICKER_OK_RE.match(t) and t not in names:
            names[t] = (name or (sp.get(t) or {}).get("name") or "").strip()
            order.append(t)
    for t, info in sp.items():
        if t not in names:
            names[t] = ((info or {}).get("name") or "").strip()
            order.append(t)
    if len(order) < 400:                       # a cut list would hide real stocks from the suggestions
        return c["data"] or {"available": False, "tickers": []}
    c["data"], c["ts"] = {"available": True, "tickers": [[t, names[t]] for t in order], "_names": names}, now
    return c["data"]


@app.get("/api/ticker-list")
def get_ticker_list():
    data = _ticker_list()
    return {k: v for k, v in data.items() if not k.startswith("_")}


def _nyse_holidays(year: int) -> set:
    """The days the US stock market is closed by its regular rules (not one-off closures)."""
    def nth(month, weekday, n):
        d = date(year, month, 1)
        return d + timedelta(days=(weekday - d.weekday()) % 7 + 7 * (n - 1))

    def observed(d):
        return d - timedelta(days=1) if d.weekday() == 5 else d + timedelta(days=1) if d.weekday() == 6 else d
    a, b, c = year % 19, year // 100, year % 100                       # Easter (the Gregorian computus), for Good Friday
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    k = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * k) // 451
    month = (h + k - 7 * m + 114) // 31
    day = (h + k - 7 * m + 114) % 31 + 1
    last_may = date(year, 5, 31)
    out = {nth(1, 0, 3), nth(2, 0, 3), date(year, month, day) - timedelta(days=2), last_may - timedelta(days=last_may.weekday()),
           observed(date(year, 6, 19)), observed(date(year, 7, 4)), nth(9, 0, 1), nth(11, 3, 4), observed(date(year, 12, 25))}
    new_year = date(year, 1, 1)                                        # on a Saturday it is not moved back into December
    if new_year.weekday() != 5:
        out.add(observed(new_year))
    return out


def _trading_days_until(today: date, day: date) -> int:
    """Trading days after today, up to and including `day`: tomorrow = 1, today = 0."""
    n, d = 0, today
    while d < day:
        d += timedelta(days=1)
        if d.weekday() < 5 and d not in _nyse_holidays(d.year):
            n += 1
    return n


def _next_report(ticker: str) -> Optional[dict]:
    """v35e: for the stock page. earnings_calendar (Nasdaq, only the coming week) first; further ahead stock_estimates, Yahoo's
    date from the full scan, often its own estimate. A report that already has results does not count. Under 200 bytes from the
    database, on a page that reads it anyway. Never stops the quote.
    v36: {"date": None} = the company reports, but Yahoo still lists the report it just gave (half of 126 stocks on 6.11);
    None = nothing known (an ETF, or the database is down)."""
    from zoneinfo import ZoneInfo
    today = dt.now(ZoneInfo("America/New_York")).date()
    try:
        with db_cursor(dict_cursor=True) as (conn, cur):
            cur.execute("""SELECT report_date, session FROM earnings_calendar
                           WHERE ticker = %s AND report_date >= %s AND eps_actual IS NULL AND revenue_actual IS NULL
                           ORDER BY report_date LIMIT 1""", (ticker, today))
            r = cur.fetchone()
            when, session, estimate = (r["report_date"], r["session"], False) if r else (None, None, False)
            if not when:
                cur.execute("""SELECT next_report, next_report_est FROM stock_estimates
                               WHERE ticker = %s AND next_report IS NOT NULL AND updated_at > NOW() - INTERVAL '10 days'""", (ticker,))
                r = cur.fetchone()
                if r and r["next_report"] < today:
                    return {"date": None}
                if r:
                    when, estimate = r["next_report"], bool(r["next_report_est"])
    except Exception as e:  # noqa: BLE001
        print(f"[warn] next report {ticker}: {type(e).__name__}: {e}")
        return None
    if not when:
        return None
    return {"date": when.isoformat(), "session": session, "estimate": estimate, "trading_days": _trading_days_until(today, when)}


@app.get("/api/lookup/{ticker}")
@_cached_answer(ttl_sec=60, max_keys=256)
def lookup_stock(ticker: str):
    ticker = _canon_ticker(ticker)

    # .history() is the reliable call from this deployment — Yahoo Finance
    # appears to rate-limit or block .info more aggressively from cloud
    # hosting IPs (Render/Railway/etc.) than from a home connection, which
    # was already worked around elsewhere in this codebase (see
    # save_universe_movers_fallback's docstring). So: get price/volume from
    # .history() first since that's dependable, and treat .info as optional
    # enrichment — if it fails, the endpoint still returns real price data
    # instead of a blanket 404/502 for every ticker.
    # Two attempts: Yahoo sometimes answers a perfectly valid ticker (ADRs
    # especially) with an EMPTY frame when it is throttling us, which used
    # to be reported as "ticker not found". Only a repeated empty answer
    # with no error counts as a real 404; an exception is a 502 ("try again").
    # v79 (owner, 26.11.2026: "it takes a while"): a first visit took 5.2 s (ORCL). The parts ran one after another: the year
    # of prices, two tries at .info (blocked from Render, CLAUDE.md §3) with a 1.2 s pause every 15 minutes, two database
    # reads and up to 2.5 s for a description. Now .info is not asked here at all, and the prices, the two reads and the
    # description start together; the description is waited for only a moment (it is kept for the next visit).
    pool = ThreadPoolExecutor(max_workers=4)
    run = lambda fn, *a: pool.submit(contextvars.copy_context().run, fn, *a)     # each thread keeps the request's db_meter source
    try:
        f_hist = run(_lookup_history, ticker)
        f_next = run(_next_report, ticker)
        f_fund = run(_fund_peek_safe, ticker)
        f_desc = run(_sec_fallback_description, ticker)
        f_sp = run(get_sp500_info_map)          # in memory for a day; a cold server downloads it meanwhile
        hist, last_err = f_hist.result()
        if hist is None or hist.empty:
            if last_err is not None:
                print(f"[warn] lookup {ticker}: history failed twice: {last_err}")
                raise HTTPException(status_code=502, detail="שגיאה בשליפת הנתונים, נסה שוב")
            raise HTTPException(status_code=404, detail=f"הטיקר {ticker} לא נמצא")
        next_report = f_next.result()
        fund_data = f_fund.result()
        try:
            sp_map = f_sp.result() or {}
        except Exception:  # noqa: BLE001
            sp_map = {}
        try:
            description = f_desc.result(timeout=LOOKUP_DESCRIPTION_WAIT_SEC)
        except Exception:  # noqa: BLE001 — still running (kept in its cache when it ends) or failed
            description = None
    finally:
        pool.shutdown(wait=False)

    price = float(hist["Close"].iloc[-1])
    prev_close = float(hist["Close"].iloc[-2]) if len(hist) > 1 else price
    change_pct = round(((price - prev_close) / prev_close) * 100, 2) if prev_close else 0.0
    info = {}        # v79: .info is not asked here any more (always blocked from Render); the keys below stay for the site

    # Name/sector from the S&P 500 list; other names from the site's own stock list (v79, /api/ticker-list)
    csv_info = sp_map.get(ticker) or {}

    market_cap = info.get("marketCap")
    pe_ratio = info.get("trailingPE")
    # The SEC-based numbers /api/fundamentals already computed for this ticker, if they are in memory or stored
    # (read-only — this endpoint never starts a fundamentals build).
    if fund_data:
        fund_data = fundlib.rescale_to_price(fund_data, price)
        market_cap = fund_data.get("market_cap")
        pe_ratio = fund_data.get("trailing_pe")

    return {
        "ticker": ticker,
        "next_report": next_report,
        "name": csv_info.get("name") or _known_names().get(ticker) or ticker,
        "price": round(float(price), 2),
        "change_pct": change_pct,
        "market_cap": market_cap,
        "avg_volume_20d": round(float(hist["Volume"].tail(20).mean()), 0) if len(hist) >= 20 else None,
        # v61 (owner): the stock's normal daily range, ATR(14) of the completed sessions — the stock page's cube
        "atr_pct": _atr_pct_before_today(hist, dt.now(_EM_NY).date()),
        # v34: with .info blocked this was the highest/lowest CLOSE of the last SIX months, shown as the 52-week range on
        # every stock page (INTC: "low" $59.29, really $32.89). Now the intraday high/low of the full year, like Yahoo's.
        "week52_high": info.get("fiftyTwoWeekHigh") or round(float(hist["High"].max()), 2),
        "week52_low": info.get("fiftyTwoWeekLow") or round(float(hist["Low"].min()), 2),
        "description": description,
        "sub_industry": csv_info.get("sub_industry"),
        "exchange": info.get("exchange"),
        "sector": info.get("sector") or csv_info.get("sector"),
        "industry": info.get("industry"),  # sub-sector — no reliable non-.info source, best-effort only
        "pe_ratio": pe_ratio,
        "business_summary": info.get("longBusinessSummary"),  # best-effort; blank when .info is blocked
    }


# ------------------------------------------------------------------
# Price comparison chart (2-3 tickers, % change since the start of the
# chosen period). Used by the "compare with another stock" panel.
# ------------------------------------------------------------------
_price_compare_cache: dict = {}
PRICE_COMPARE_CACHE_TTL_SEC = 300
_PRICE_COMPARE_DAYS = {"1M": 31, "3M": 92, "6M": 183, "1Y": 366}


def _fetch_close_series(ticker: str) -> Optional[pd.Series]:
    try:
        hist = fix_unadjusted_splits(yf.Ticker(ticker).history(period="2y", interval="1d", auto_adjust=False))   # actual prices, like TradingView (v18); v65 splits
    except Exception as e:
        print(f"[warn] price-compare: history failed for {ticker}: {e}")
        return None
    if hist is None or hist.empty:
        return None
    closes = hist["Close"].copy()
    closes.index = pd.to_datetime(closes.index).tz_localize(None).normalize()
    return closes[~closes.index.duplicated(keep="last")]


# ------------------------------------------------------------------
# Ticker / company-name search for the "compare with another stock" picker.
# Two sources, merged: (1) our own scanned universe (S&P 500 + Nasdaq 100 + extras,
# prefix match on the symbol) and (2) Yahoo's symbol search, which also finds a
# company by NAME and any other US-listed stock or ETF. Either source may fail
# (Yahoo throttles cloud IPs) — the endpoint then just returns what the other found.
# ------------------------------------------------------------------
_TS_CACHE = {}
_TS_TTL = 3600
_US_EXCHANGES = {"NMS", "NYQ", "NGM", "NCM", "ASE", "PCX", "BTS", "NAS", "NYS", "NASDAQ", "NYSE", "AMEX", "ARCA", "BATS"}


def _yahoo_symbol_search(q: str):
    quotes = []
    try:
        quotes = list(getattr(yf.Search(q, max_results=10, news_count=0), "quotes", None) or [])
    except Exception as e:
        print(f"[warn] yf.Search failed for {q!r}: {type(e).__name__}: {e}")
    if not quotes:
        try:
            r = requests.get(
                "https://query2.finance.yahoo.com/v1/finance/search",
                params={"q": q, "quotesCount": 10, "newsCount": 0, "listsCount": 0},
                headers={"User-Agent": "Mozilla/5.0"}, timeout=5,
            )
            if r.status_code == 200:
                quotes = r.json().get("quotes") or []
        except Exception as e:
            print(f"[warn] Yahoo search request failed for {q!r}: {type(e).__name__}: {e}")
    out = []
    for it in quotes:
        sym = (it.get("symbol") or "").upper()
        if not sym or "." in sym or it.get("quoteType") not in ("EQUITY", "ETF"):
            continue
        exch = (it.get("exchange") or "").upper()
        if exch and exch not in _US_EXCHANGES:
            continue
        out.append({"symbol": sym, "name": it.get("shortname") or it.get("longname") or "", "exchange": exch})
    return out


@app.get("/api/ticker-search")
def ticker_search(q: str = Query(..., min_length=1, max_length=40)):
    q = q.strip()
    key = q.lower()
    hit = _TS_CACHE.get(key)
    if hit and time.time() - hit[0] < _TS_TTL:
        return hit[1]

    results, seen = [], set()
    sym_q = re.sub(r"[^A-Za-z0-9.\-]", "", q).upper()
    if sym_q:
        try:
            with db_cursor(dict_cursor=True) as (conn, cur):
                cur.execute("SELECT ticker FROM universe_movers WHERE ticker ILIKE %s ORDER BY ticker LIMIT 8",
                            (_canon_ticker(sym_q) + "%",))
                for r in cur.fetchall():
                    if r["ticker"] not in seen:
                        seen.add(r["ticker"])
                        results.append({"symbol": r["ticker"], "name": "", "exchange": "", "source": "universe"})
        except Exception as e:
            print(f"[warn] ticker-search universe lookup failed: {type(e).__name__}: {e}")

    for r in _yahoo_symbol_search(q):
        if r["symbol"] in seen:
            # keep our row but borrow Yahoo's company name
            for existing in results:
                if existing["symbol"] == r["symbol"] and not existing["name"]:
                    existing["name"] = r["name"]
            continue
        seen.add(r["symbol"])
        results.append({**r, "source": "yahoo"})

    payload = {"query": q, "results": results[:12]}
    if len(_TS_CACHE) > 500:
        _TS_CACHE.clear()
    if results:                       # don't cache an empty answer: it may just be a throttled Yahoo
        _TS_CACHE[key] = (time.time(), payload)
    return payload


@app.get("/api/price-compare")
def price_compare(
    tickers: str = Query(..., min_length=1, max_length=60),
    period: str = Query(default="6M", pattern="^(1M|3M|6M|YTD|1Y)$"),
):
    tks: List[str] = []
    for raw in tickers.split(","):
        t = _canon_ticker(raw)
        if t and _TICKER_OK_RE.match(t) and t not in tks:
            tks.append(t)
    tks = tks[:3]
    if not tks:
        raise HTTPException(status_code=400, detail="לא התקבלו טיקרים")

    cache_key = (tuple(tks), period)
    cached = _price_compare_cache.get(cache_key)
    if cached and (time.time() - cached[0]) < PRICE_COMPARE_CACHE_TTL_SEC:
        return cached[1]

    with ThreadPoolExecutor(max_workers=3) as ex:
        results = list(ex.map(_fetch_close_series, tks))
    frames = {t: r for t, r in zip(tks, results) if r is not None and len(r) > 1}
    if not frames:
        raise HTTPException(status_code=404, detail="לא נמצאו נתוני מחיר")

    df = pd.concat(frames, axis=1).sort_index().ffill()
    today = pd.Timestamp.now().normalize()
    cutoff = df.index[ytd_start(df.index)] if period == "YTD" else today - pd.Timedelta(days=_PRICE_COMPARE_DAYS[period])   # v115
    df = df[df.index >= cutoff].dropna(how="all")
    if len(df) < 2:
        raise HTTPException(status_code=404, detail="אין מספיק נתונים לתקופה שנבחרה")

    series = []
    for t in df.columns:
        col = df[t]
        first = col.dropna()
        if first.empty or float(first.iloc[0]) == 0:
            continue
        base = float(first.iloc[0])
        series.append({
            "ticker": t,
            "values": [None if pd.isna(v) else round((float(v) / base - 1) * 100, 2) for v in col.values],
        })
    payload = {"period": period, "dates": [d.strftime("%Y-%m-%d") for d in df.index], "series": series}
    if len(_price_compare_cache) >= 200:     # v34: this cache had no limit (any three symbols = a new entry)
        _price_compare_cache.clear()
    _price_compare_cache[cache_key] = (time.time(), payload)
    return payload


# ------------------------------------------------------------------
# Personal watchlist — a plain list of tickers each signed-in user chose
# to track, independent of whatever the scanner happens to flag that day.
# Per-user (watchlist.user_id); every endpoint requires a login.
# ------------------------------------------------------------------

def _compute_atr_pct(hist: pd.DataFrame, period: int = 14) -> Optional[float]:
    """Same ATR math as the scanner, duplicated here (rather than imported)
    so api_server.py doesn't depend on pipeline_a_scanner.py's module — the
    two are deployed/run independently."""
    if len(hist) < period + 1:
        return None
    high, low, close = hist["High"], hist["Low"], hist["Close"]
    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / period, adjust=False).mean()
    atr_val = float(atr.iloc[-1])
    price = float(close.iloc[-1])
    if price <= 0:
        return None
    return round(atr_val / price * 100, 2)


def _watchlist_row(t: str) -> dict:
    """Price/change/ATR all come from .history() — the call proven reliable from this deployment. The name: the S&P 500
    list when it has the stock, else .info behind its circuit breaker (v34: .info is blocked from Render, and calling it
    directly cost a slow failure per stock, one stock after the other)."""
    row = {"ticker": t, "name": t, "price": None, "change_pct": None, "atr_pct": None}
    try:
        tk = yf.Ticker(t)
        hist = fix_unadjusted_splits(tk.history(period="1mo", interval="1d", auto_adjust=False))   # actual prices; v65 splits
        closes = hist["Close"].dropna()
        if len(closes) >= 2:
            price = float(closes.iloc[-1])
            prev = float(closes.iloc[-2])
            row["price"] = round(price, 2)
            row["change_pct"] = round((price / prev - 1) * 100, 2)
        atr_pct = _compute_atr_pct(hist)
        if atr_pct is not None:
            row["atr_pct"] = atr_pct
        name = (_sp500_map_nowait().get(t) or {}).get("name")
        if not name:
            info = _get_info_with_retry(tk, t, "watchlist")
            name = info.get("longName") or info.get("shortName")
        if name:
            row["name"] = name
    except Exception as e:
        print(f"[warn] watchlist history fetch failed for {t}: {e}")
    return row


# v64 (security review 18.11.2026): one watchlist answer = up to 200 Yahoo downloads, 4-6 at a time, and nothing stopped
# one account from asking again and again, or many times at once: hundreds of threads on a 512 MB server (it fell over on
# 26.10) and a reason for Yahoo to block Render. Now each person's answer is built once at a time (a second request
# waits for it and gets the same answer), kept PER_USER_TTL_SEC, and at most _WATCH_BUILDS builds run on the server at once.
# Adding or removing a stock forgets the kept answer (_forget_user_answers), so the list on the screen is never behind.
PER_USER_TTL_SEC = 60
_WATCH_BUILDS = threading.BoundedSemaphore(2)
_USER_MAX_WAITING = 3                   # requests of one person for one answer at the same time (the site sends 1-2)
_user_answers: dict = {}                # (name, user id) -> (expires, answer)
_user_locks: dict = {}
_user_guard = threading.Lock()


def _per_user_answer(name: str, user_id: int, build):
    key = (name, user_id)
    hit = _user_answers.get(key)
    if hit and time.time() < hit[0]:
        return hit[1]
    with _user_guard:
        lock, waiting = _user_locks.setdefault(key, [threading.Lock(), 0])
        if waiting >= _USER_MAX_WAITING:          # each waiting request holds one of the server's threads
            raise HTTPException(status_code=429, detail="already loading — try again in a moment")
        _user_locks[key][1] += 1
    try:
        if not lock.acquire(timeout=60):
            raise HTTPException(status_code=503, detail="still loading — try again in a moment")
        try:
            hit = _user_answers.get(key)
            if hit and time.time() < hit[0]:
                return hit[1]
            with _WATCH_BUILDS:
                value = build()
            with _user_guard:
                if len(_user_answers) > 2000:
                    _user_answers.clear()
                _user_answers[key] = (time.time() + PER_USER_TTL_SEC, value)
            return value
        finally:
            lock.release()
    finally:
        with _user_guard:
            _user_locks[key][1] -= 1


def _forget_user_answers(user_id: int) -> None:
    with _user_guard:
        for key in [k for k in _user_answers if k[1] == user_id]:
            _user_answers.pop(key, None)


@app.get("/api/watchlist")
def get_watchlist(user_id: int = Depends(current_user_id)):
    return _per_user_answer("watchlist", user_id, lambda: _build_watchlist(user_id))


def _build_watchlist(user_id: int):
    with db_cursor(dict_cursor=True) as (conn, cur):
        cur.execute("SELECT ticker FROM watchlist WHERE user_id = %s ORDER BY added_at DESC", (user_id,))
        tickers = [r["ticker"] for r in cur.fetchall()]

    if not tickers:
        return []
    with ThreadPoolExecutor(max_workers=4) as pool:      # v34: in parallel (20 stocks took about a minute one by one)
        return list(pool.map(_watchlist_row, tickers))


class WatchlistTicker(BaseModel):
    ticker: str = Field(max_length=12)


@app.post("/api/watchlist")
def add_to_watchlist(body: WatchlistTicker, user_id: int = Depends(current_user_id)):
    ticker = _canon_ticker(body.ticker)
    if not ticker or not re.fullmatch(r"[A-Z0-9][A-Z0-9.\-^=]{0,10}", ticker):
        raise HTTPException(status_code=400, detail="invalid ticker")
    with db_cursor() as (conn, cur):
        cur.execute("SELECT COUNT(*) FROM watchlist WHERE user_id = %s", (user_id,))
        if cur.fetchone()[0] >= 200:
            raise HTTPException(status_code=400, detail="watchlist is limited to 200 tickers")
        cur.execute(
            "INSERT INTO watchlist (user_id, ticker) VALUES (%s, %s) ON CONFLICT (user_id, ticker) DO NOTHING",
            (user_id, ticker),
        )
        conn.commit()
    _forget_user_answers(user_id)
    return {"ticker": ticker, "added": True}


@app.delete("/api/watchlist/{ticker}")
def remove_from_watchlist(ticker: str, user_id: int = Depends(current_user_id)):
    ticker = _canon_ticker(ticker)
    with db_cursor() as (conn, cur):
        cur.execute("DELETE FROM watchlist WHERE ticker = %s AND user_id = %s", (ticker, user_id))
        conn.commit()
    _forget_user_answers(user_id)
    return {"ticker": ticker, "removed": True}


# ------------------------------------------------------------------
# v24: MY PORTFOLIO + TRADE JOURNAL — the signed-in person's own trades. One row per trade: open (closed_on NULL) =
# a position in the portfolio, closed = a journal entry. The statistics (win rate, R, profit factor...) are computed
# in the browser from these rows; the server only stores them and gives current prices for the open tickers.
# ------------------------------------------------------------------
MAX_TRADES_PER_USER = 2000
_TICKER_RE = r"[A-Z0-9][A-Z0-9.\-^=]{0,10}"


class TradeIn(BaseModel):
    ticker: str = Field(max_length=12)
    side: str = Field(default="long", pattern="^(long|short)$")
    opened_on: date
    entry_price: float = Field(gt=0, lt=10_000_000)
    shares: float = Field(gt=0, lt=1_000_000_000)
    stop: Optional[float] = Field(default=None, gt=0, lt=10_000_000)
    target: Optional[float] = Field(default=None, gt=0, lt=10_000_000)
    setup: Optional[str] = Field(default=None, max_length=60)
    note: Optional[str] = Field(default=None, max_length=2000)
    closed_on: Optional[date] = None
    exit_price: Optional[float] = Field(default=None, gt=0, lt=10_000_000)
    fees: float = Field(default=0, ge=0, lt=10_000_000)


def _trade_row(r) -> dict:
    d = dict(r)
    for k in ("opened_on", "closed_on"):
        d[k] = d[k].isoformat() if d.get(k) else None
    for k in ("created_at", "updated_at"):
        d.pop(k, None)
    return d


def _trade_values(body: TradeIn):
    ticker = _canon_ticker(body.ticker)
    if not ticker or not re.fullmatch(_TICKER_RE, ticker):
        raise HTTPException(status_code=400, detail="invalid ticker")
    if (body.closed_on is None) != (body.exit_price is None):
        raise HTTPException(status_code=400, detail="a closed trade needs both an exit date and an exit price")
    if body.closed_on and body.closed_on < body.opened_on:
        raise HTTPException(status_code=400, detail="the exit date is before the entry date")
    clean = lambda s: (s or "").strip() or None
    return (ticker, body.side, body.opened_on, body.entry_price, body.shares, body.stop, body.target,
            clean(body.setup), clean(body.note), body.closed_on, body.exit_price, body.fees)


@app.get("/api/trades")
def list_trades(user_id: int = Depends(current_user_id)):
    """All of the user's trades + the next earnings date of every open ticker (from earnings_calendar)."""
    with db_cursor(dict_cursor=True) as (conn, cur):
        cur.execute("""SELECT id, ticker, side, opened_on, entry_price, shares, stop, target, setup, note,
                              closed_on, exit_price, fees FROM trades WHERE user_id = %s
                       ORDER BY COALESCE(closed_on, opened_on) DESC, id DESC""", (user_id,))
        trades = [_trade_row(r) for r in cur.fetchall()]
        open_tk = sorted({t["ticker"] for t in trades if not t["closed_on"]})
        earnings = {}
        if open_tk and _table_exists(cur, "earnings_calendar"):
            cur.execute("""SELECT DISTINCT ON (ticker) ticker, report_date, session FROM earnings_calendar
                           WHERE ticker = ANY(%s) AND report_date >= CURRENT_DATE ORDER BY ticker, report_date""",
                        (open_tk,))
            earnings = {r["ticker"]: {"date": r["report_date"].isoformat(), "session": r["session"]} for r in cur.fetchall()}
    return {"trades": trades, "earnings": earnings}


@app.post("/api/trades")
def add_trade(body: TradeIn, user_id: int = Depends(current_user_id)):
    vals = _trade_values(body)
    with db_cursor() as (conn, cur):
        cur.execute("SELECT COUNT(*) FROM trades WHERE user_id = %s", (user_id,))
        if cur.fetchone()[0] >= MAX_TRADES_PER_USER:
            raise HTTPException(status_code=400, detail=f"up to {MAX_TRADES_PER_USER} trades")
        cur.execute("""INSERT INTO trades (user_id, ticker, side, opened_on, entry_price, shares, stop, target, setup,
                                           note, closed_on, exit_price, fees)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""", (user_id, *vals))
        new_id = cur.fetchone()[0]
        conn.commit()
    return {"id": new_id}


@app.put("/api/trades/{trade_id}")
def update_trade(trade_id: int, body: TradeIn, user_id: int = Depends(current_user_id)):
    """Replaces the whole trade (edit, close it, or re-open it by sending no exit)."""
    vals = _trade_values(body)
    with db_cursor() as (conn, cur):
        cur.execute("""UPDATE trades SET ticker=%s, side=%s, opened_on=%s, entry_price=%s, shares=%s, stop=%s, target=%s,
                              setup=%s, note=%s, closed_on=%s, exit_price=%s, fees=%s, updated_at=NOW()
                       WHERE id = %s AND user_id = %s""", (*vals, trade_id, user_id))
        found = cur.rowcount == 1
        conn.commit()
    if not found:
        raise HTTPException(status_code=404, detail="trade not found")
    return {"id": trade_id}


@app.delete("/api/trades/{trade_id}")
def delete_trade(trade_id: int, user_id: int = Depends(current_user_id)):
    with db_cursor() as (conn, cur):
        cur.execute("DELETE FROM trades WHERE id = %s AND user_id = %s", (trade_id, user_id))
        conn.commit()
    return {"deleted": True}


_QUOTE_TTL_SEC = 120
_quote_cache: dict = {}            # ticker -> (timestamp, {price, prev_close, day})
# v89 (security review 10.12.2026): /api/quotes and /api/earnings-moves are public and take up to 60 symbols each. The limit
# per address (40 a minute) does not stop many addresses at once, and ~40 downloads of 60 stocks in parallel can use up
# Render's 512 MB. At most this many of these downloads run together, for all visitors; the rest wait a little, then get
# what is already in memory (the site shows the price as missing and asks again on its next refresh).
_YF_PUBLIC_GATE = threading.BoundedSemaphore(3)
_YF_GATE_WAIT_SEC = 15


@app.get("/api/quotes")
def get_quotes(tickers: str = Query(..., min_length=1, max_length=800)):
    """Last price + previous close for up to 60 tickers, one batched daily-history download (works from Render,
    unlike .info). As-traded prices (auto_adjust=False), like the rest of the site. Cached 2 minutes per ticker."""
    tks = []
    for raw in tickers.split(","):
        t = _canon_ticker(raw)
        if t and re.fullmatch(_TICKER_RE, t) and t not in tks:
            tks.append(t)
    tks = tks[:60]
    now = time.time()
    out = {t: _quote_cache[t][1] for t in tks if t in _quote_cache and now - _quote_cache[t][0] < _QUOTE_TTL_SEC}
    missing = [t for t in tks if t not in out]

    def fetch(symbols, threads):
        df = yf.download(symbols, period="7d", interval="1d", group_by="column", auto_adjust=False,
                         threads=threads, progress=False)
        close = df["Close"] if df is not None and not df.empty else None
        if close is not None and isinstance(close, pd.Series):   # a single ticker can come back as one column
            close = close.to_frame(symbols[0])
        for t in symbols:
            if close is None or t not in close.columns:
                continue
            s = pd.to_numeric(close[t], errors="coerce").dropna()
            if s.empty:
                continue
            q = {"price": round(float(s.iloc[-1]), 4),
                 "prev_close": round(float(s.iloc[-2]), 4) if len(s) >= 2 else None,
                 "day": pd.Timestamp(s.index[-1]).strftime("%Y-%m-%d")}
            _quote_cache[t] = (now, q)
            out[t] = q

    if missing and _YF_PUBLIC_GATE.acquire(timeout=_YF_GATE_WAIT_SEC):
        try:
            fetch(missing, True)
            # v34: threads=True can lose a random stock ("database is locked", the same fix as the scanner's _yf_frames)
            lost = [t for t in missing if t not in out]
            if lost and len(lost) <= 20:
                fetch(lost, False)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] /api/quotes download failed for {len(missing)} ticker(s): {type(e).__name__}: {e}")
        finally:
            _YF_PUBLIC_GATE.release()
        if len(_quote_cache) > 2000:
            _quote_cache.clear()
    return {"quotes": out}


# ------------------------------------------------------------------
# v40: the stock's reaction to an earnings report WHILE it happens (owner, 9.11.2026: "the evening reports should show the
# move too"). The calendar used the daily bars, which already hold today's unfinished session: a morning report showed the
# move so far as if the day were over, and an evening report showed nothing until the next day traded (the after-hours
# move was not asked for at all). Now each move says what it is:
#   closed   the first session that could react has closed: its change vs the close before the report (+ since then)
#   live     that session is trading now: the latest regular price
#   post/pre it has not opened yet: the latest after-hours / pre-market price (thin trading — the site says so)
# Every price vs the last regular close BEFORE the report reached the market. No database; Yahoo chart data only
# (.history/.download work from Render), cached 2 minutes per stock whoever asks.
# ------------------------------------------------------------------
_EM_TTL_SEC = 120
_em_cache: dict = {}                 # ticker -> (timestamp, (daily closes, intraday closes by NY time), intraday asked)
_EM_OPEN, _EM_CLOSE = 9 * 60 + 30, 16 * 60
_EM_SETTLE_MIN = 5                   # the day's bar counts as final this long after the bell
_EM_NY = ZoneInfo("America/New_York")


_EM_INTRADAY_DAYS = 4      # v87: a report older than this has its reaction day closed — the daily bars are enough


def _em_frames(tickers: List[str], intraday: bool = True) -> dict:
    """v87: intraday=False skips the 15-minute download (the slower half) when every asked report is old enough."""
    now = time.time()
    out = {t: _em_cache[t][1] for t in tickers
           if t in _em_cache and now - _em_cache[t][0] < _EM_TTL_SEC and (_em_cache[t][2] or not intraday)}
    missing = [t for t in tickers if t not in out]

    def closes(df, symbols):
        c = df["Close"] if df is not None and not df.empty else None
        if c is not None and isinstance(c, pd.Series):
            c = c.to_frame(symbols[0])
        return c

    def fetch(symbols, threads):
        daily = closes(yf.download(symbols, period="1mo", interval="1d", group_by="column", auto_adjust=False,
                                   threads=threads, progress=False), symbols)
        intra = closes(yf.download(symbols, period="5d", interval="15m", prepost=True, group_by="column",
                                   auto_adjust=False, threads=threads, progress=False), symbols) if intraday else None
        for t in symbols:
            if daily is None or t not in daily.columns:
                continue
            d = pd.to_numeric(daily[t], errors="coerce").dropna()
            d.index = [pd.Timestamp(x).date() for x in d.index]
            i = pd.Series(dtype=float)
            if intra is not None and t in intra.columns:
                i = pd.to_numeric(intra[t], errors="coerce").dropna()
                idx = pd.DatetimeIndex(i.index)
                i.index = idx.tz_convert(_EM_NY) if idx.tz is not None else idx.tz_localize("UTC").tz_convert(_EM_NY)
            if len(d):
                out[t] = (d, i)
                _em_cache[t] = (now, (d, i), intraday)

    if missing and _YF_PUBLIC_GATE.acquire(timeout=_YF_GATE_WAIT_SEC):
        try:
            fetch(missing, True)
            lost = [t for t in missing if t not in out]      # threads=True can lose a random stock (see /api/quotes)
            if lost and len(lost) <= 20:
                fetch(lost, False)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] /api/earnings-moves download failed for {len(missing)} ticker(s): {type(e).__name__}: {e}")
        finally:
            _YF_PUBLIC_GATE.release()
        if len(_em_cache) > 1000:
            _em_cache.clear()
    return out


def _em_pct(a, b):
    return round((float(a) / float(b) - 1) * 100, 2) if a is not None and b else None


def _earnings_move(daily: pd.Series, intra: pd.Series, report_date: date, session: str, now_et) -> Optional[dict]:
    """The reaction of one stock to one report (see the block above), or None while there is nothing to show yet.
    daily: regular closes by date (today's bar may be unfinished); intra: 15-minute closes incl. pre/after-hours, by NY time.
    A report of unknown time is treated as before the open, like the calendar always did."""
    today = now_et.date()
    mins = now_et.hour * 60 + now_et.minute
    done = [d for d in daily.index if d < today or (d == today and mins >= _EM_CLOSE + _EM_SETTLE_MIN)]
    amc = session == "amc"
    if amc and report_date not in done and report_date >= today:
        return None                                   # an evening report of today, before the close: not out yet
    base_days = [d for d in done if (d <= report_date if amc else d < report_date)]
    if not base_days or report_date > today:
        return None
    base_day = base_days[-1]
    base = float(daily[base_day])
    out = {"base_day": base_day.isoformat(), "base_close": round(base, 4)}
    after = [d for d in done if d > base_day]
    if after:
        rd = after[0]
        out.update(state="closed", day=rd.isoformat(), pct=_em_pct(daily[rd], base))
        if after[-1] > rd:
            out.update(since_day=after[-1].isoformat(), since_pct=_em_pct(daily[after[-1]], base))
        return out
    if intra is None or intra.empty:
        return None
    t_min = intra.index.hour * 60 + intra.index.minute
    regular_today = intra[(intra.index.date == today) & (t_min >= _EM_OPEN) & (t_min < _EM_CLOSE)]
    if len(regular_today) and _EM_OPEN <= mins < _EM_CLOSE + _EM_SETTLE_MIN:
        out.update(state="live", day=today.isoformat(), pct=_em_pct(regular_today.iloc[-1], base),
                   price=round(float(regular_today.iloc[-1]), 4), as_of=int(regular_today.index[-1].timestamp()))
        return out
    base_end = pd.Timestamp(dt.combine(base_day, dt.min.time()), tz=_EM_NY) + pd.Timedelta(minutes=_EM_CLOSE)
    ext = intra[intra.index >= base_end]
    ext = ext[~((ext.index.hour * 60 + ext.index.minute >= _EM_OPEN) & (ext.index.hour * 60 + ext.index.minute < _EM_CLOSE))]
    if ext.empty:
        return None
    last_t = ext.index[-1]
    out.update(state="post" if last_t.hour * 60 + last_t.minute >= _EM_CLOSE else "pre",
               pct=_em_pct(ext.iloc[-1], base), price=round(float(ext.iloc[-1]), 4), as_of=int(last_t.timestamp()))
    return out


@app.get("/api/earnings-moves")
def earnings_moves(items: str = Query(..., min_length=1, max_length=1500)):
    """items = "TICKER:YYYY-MM-DD:session,..." (up to 60). Returns {"moves": {"TICKER|date": move + "mkt_pct"}}, where
    mkt_pct is the S&P 500 (SPY) over the same stretch — not given for after-hours / pre-market prices."""
    req = []
    for raw in items.split(",")[:60]:
        parts = raw.split(":")
        if len(parts) != 3:
            continue
        t = _canon_ticker(parts[0])
        try:
            d = date.fromisoformat(parts[1])
        except ValueError:
            continue
        if t and re.fullmatch(_TICKER_RE, t):
            req.append((t, d, parts[2] if parts[2] in ("bmo", "amc") else "unknown"))
    if not req:
        return {"moves": {}}
    now_et = dt.now(_EM_NY)
    recent = any(d >= now_et.date() - timedelta(days=_EM_INTRADAY_DAYS) for _, d, _ in req)
    frames = _em_frames(sorted({t for t, _, _ in req} | {"SPY"}), intraday=recent)
    spy = frames.get("SPY")
    moves = {}
    for t, d, s in req:
        if t not in frames:
            continue
        m = _earnings_move(frames[t][0], frames[t][1], d, s, now_et)
        if not m:
            continue
        if spy and m["state"] in ("closed", "live"):
            ms = _earnings_move(spy[0], spy[1], d, s, now_et)
            if ms and ms["state"] == m["state"]:
                m["mkt_pct"] = ms["pct"]
        moves[f"{t}|{d.isoformat()}"] = m
    return {"moves": moves}


# ------------------------------------------------------------------
# ALERTS (v19): push notifications per device + price alerts. See push_alerts.py for how messages are sent.
# Render env: VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY (without them /api/push/config says enabled=false and the site
# hides the "turn on" button — nothing else changes).
# ------------------------------------------------------------------
@app.get("/api/push/config")
def push_config():
    return {"enabled": push_alerts.ready() and bool(push_alerts.VAPID_PUBLIC_KEY),
            "public_key": push_alerts.VAPID_PUBLIC_KEY}


class PushSubscription(BaseModel):
    endpoint: str = Field(max_length=1000)
    p256dh: str = Field(max_length=200)
    auth: str = Field(max_length=100)
    lang: str = Field(default="he", max_length=5)
    watch_signals: bool = True


@app.post("/api/push/subscribe")
def push_subscribe(body: PushSubscription, user_id: int = Depends(current_user_id)):
    if not push_alerts.endpoint_ok(body.endpoint):
        raise HTTPException(status_code=400, detail="unsupported push service")
    lang = "en" if body.lang == "en" else "he"
    with db_cursor() as (conn, cur):
        cur.execute("SELECT COUNT(*) FROM push_subscriptions WHERE user_id = %s AND endpoint <> %s", (user_id, body.endpoint))
        if cur.fetchone()[0] >= push_alerts.MAX_SUBS_PER_USER:
            cur.execute("""DELETE FROM push_subscriptions WHERE id = (SELECT id FROM push_subscriptions
                           WHERE user_id = %s ORDER BY COALESCE(last_ok, created_at) LIMIT 1)""", (user_id,))
        # the same browser re-subscribing (or a device passed to another account) -> one row, owned by this user
        # v20e: a new device takes the account's economic-events choice (watch_macro is set per account in the panel)
        cur.execute("""INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth, lang, watch_signals, watch_macro,
                                                       watch_insider, watch_morning, watch_morning_list, watch_breaking)
                       VALUES (%s, %s, %s, %s, %s, %s,
                               COALESCE((SELECT BOOL_OR(watch_macro) FROM push_subscriptions WHERE user_id = %s), FALSE),
                               COALESCE((SELECT BOOL_OR(watch_insider) FROM push_subscriptions WHERE user_id = %s), TRUE),
                               COALESCE((SELECT BOOL_OR(watch_morning) FROM push_subscriptions WHERE user_id = %s), FALSE),
                               (SELECT BOOL_OR(watch_morning_list) FROM push_subscriptions WHERE user_id = %s),
                               COALESCE((SELECT BOOL_OR(COALESCE(watch_breaking, TRUE)) FROM push_subscriptions WHERE user_id = %s), TRUE))
                       ON CONFLICT (endpoint) DO UPDATE SET user_id = EXCLUDED.user_id, p256dh = EXCLUDED.p256dh,
                         auth = EXCLUDED.auth, lang = EXCLUDED.lang, watch_signals = EXCLUDED.watch_signals, fails = 0""",
                    (user_id, body.endpoint, body.p256dh, body.auth, lang, body.watch_signals, user_id, user_id, user_id,
                     user_id, user_id))
        conn.commit()
    return {"subscribed": True}


class PushEndpoint(BaseModel):
    endpoint: str = Field(max_length=1000)


class PushLang(BaseModel):
    endpoint: str = Field(max_length=1000)
    lang: str = Field(pattern="^(en|he)$")


@app.post("/api/push/lang")
def push_lang(body: PushLang, user_id: int = Depends(current_user_id)):
    """v112: the language of this device's notifications follows the site's. It was saved only when they were turned on, so
    a phone that turned them on in English stayed in English."""
    with db_cursor() as (conn, cur):
        cur.execute("UPDATE push_subscriptions SET lang = %s WHERE endpoint = %s AND user_id = %s", (body.lang, body.endpoint, user_id))
        n = cur.rowcount
        conn.commit()
    return {"updated": n}


@app.post("/api/push/unsubscribe")
def push_unsubscribe(body: PushEndpoint, user_id: int = Depends(current_user_id)):
    with db_cursor() as (conn, cur):
        cur.execute("DELETE FROM push_subscriptions WHERE endpoint = %s AND user_id = %s", (body.endpoint, user_id))
        conn.commit()
    return {"subscribed": False}


_push_test_at: dict = {}


@app.post("/api/push/test")
def push_test(user_id: int = Depends(current_user_id)):
    if not push_alerts.ready():
        raise HTTPException(status_code=503, detail="alerts are not configured on the server")
    if time.time() - _push_test_at.get(user_id, 0) < 30:
        raise HTTPException(status_code=429, detail="wait a few seconds")
    _push_test_at[user_id] = time.time()

    def payload(lang):
        return ({"title": "Swing Desk", "body": "Notifications are on for this device.", "url": "/", "tag": "test"}
                if lang == "en" else
                {"title": "Swing Desk", "body": "ההתראות פועלות במכשיר הזה.", "url": "/", "tag": "test"})
    with db_cursor() as (conn, cur):
        sent = push_alerts.send_to_user(cur, user_id, payload, kind=push_alerts.KIND_HE["test"])
        conn.commit()
    return {"sent": sent}


@app.get("/api/alerts")
def list_alerts(user_id: int = Depends(current_user_id)):
    """The user's price alerts (open ones, and those that fired in the last 14 days) + this account's alert settings."""
    with db_cursor(dict_cursor=True) as (conn, cur):
        cur.execute("""SELECT id, ticker, direction, price, created_at, triggered_at, triggered_price,
                              line_kind, anchor_date, slope, zone_lo, zone_hi, label_he, label_en, ma_days FROM price_alerts
                       WHERE user_id = %s AND (triggered_at IS NULL OR triggered_at > NOW() - INTERVAL '14 days')
                       ORDER BY triggered_at IS NOT NULL, created_at DESC""", (user_id,))
        alerts = [dict(r) for r in cur.fetchall()]
        cur.execute("""SELECT COUNT(*) AS n, BOOL_OR(watch_signals) AS sig, BOOL_OR(watch_macro) AS mac,
                              BOOL_OR(COALESCE(watch_insider, TRUE)) AS ins, BOOL_OR(watch_morning) AS mor,
                              BOOL_OR(COALESCE(watch_morning_list, watch_morning)) AS mlist,
                              BOOL_OR(COALESCE(watch_breaking, TRUE)) AS brk
                       FROM push_subscriptions WHERE user_id = %s""", (user_id,))
        s = cur.fetchone()
    return {"alerts": alerts, "devices": s["n"] or 0, "watch_signals": bool(s["sig"]) if s["n"] else True,
            "watch_macro": bool(s["mac"]), "watch_insider": bool(s["ins"]) if s["n"] else True,
            "watch_morning": bool(s["mor"]), "watch_morning_list": bool(s["mlist"]),
            "watch_breaking": bool(s["brk"]) if s["n"] else True}


class PriceAlertIn(BaseModel):
    ticker: str = Field(max_length=12)
    direction: str = Field(pattern="^(above|below|touch)$")   # v27: touch = trades at the level (the default)
    price: float = Field(gt=0, lt=10_000_000)
    # v60: a line of the stock page's chart (push_alerts.py, "an alert on a line"). kind: level = a horizontal line
    # (a price with the line's name), trend = price on anchor_date + slope per session, zone = zone_lo..zone_hi.
    kind: Optional[str] = Field(default=None, pattern="^(level|trend|zone|ma)$")
    ma_days: Optional[int] = Field(default=None, ge=2, le=400)      # v60b: a moving average (50 / 150 / 200)
    anchor_date: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    slope: Optional[float] = Field(default=None, gt=-1_000_000, lt=1_000_000)
    zone_lo: Optional[float] = Field(default=None, gt=0, lt=10_000_000)
    zone_hi: Optional[float] = Field(default=None, gt=0, lt=10_000_000)
    label_he: Optional[str] = Field(default=None, max_length=80)
    label_en: Optional[str] = Field(default=None, max_length=80)


def _line_alert_fields(body: PriceAlertIn) -> tuple:
    """v60: the extra columns of a line alert, checked: (line_kind, anchor_date, slope, zone_lo, zone_hi, label_he,
    label_en, ma_days). A plain price alert = all None."""
    if not body.kind:
        return (None,) * 8
    clean = lambda s: (re.sub(r"[\x00-\x1f<>]", "", s).strip()[:80] or None) if s else None   # noqa: E731
    he, en = clean(body.label_he), clean(body.label_en)
    if body.kind == "level":
        return (None, None, None, None, None, he, en, None)
    if body.kind == "ma":
        if body.ma_days not in push_alerts.MA_DAYS:
            raise HTTPException(status_code=400, detail="moving averages: 50, 150 or 200 days")
        return ("ma", None, None, None, None, he, en, body.ma_days)
    if body.kind == "zone":
        if body.zone_lo is None or body.zone_hi is None or body.zone_lo >= body.zone_hi:
            raise HTTPException(status_code=400, detail="a zone needs its bottom and top")
        return ("zone", None, None, round(body.zone_lo, 4), round(body.zone_hi, 4), he, en, None)
    try:
        anchor = date.fromisoformat(body.anchor_date or "")
    except ValueError:
        raise HTTPException(status_code=400, detail="a trend line needs its date")
    today = dt.now(timezone.utc).date()
    if body.slope is None or abs(body.slope) > body.price * 0.2 or not (today - timedelta(days=400) <= anchor <= today + timedelta(days=1)):
        raise HTTPException(status_code=400, detail="invalid trend line")
    return ("trend", anchor, round(body.slope, 6), None, None, he, en, None)


@app.post("/api/alerts")
def add_alert(body: PriceAlertIn, user_id: int = Depends(current_user_id)):
    ticker = _canon_ticker(body.ticker)
    if not ticker or not re.fullmatch(r"[A-Z0-9][A-Z0-9.\-^=]{0,10}", ticker):
        raise HTTPException(status_code=400, detail="invalid ticker")
    line = _line_alert_fields(body)
    with db_cursor() as (conn, cur):
        cur.execute("SELECT COUNT(*) FROM price_alerts WHERE user_id = %s AND triggered_at IS NULL", (user_id,))
        if cur.fetchone()[0] >= push_alerts.MAX_ALERTS_PER_USER:
            raise HTTPException(status_code=400, detail=f"up to {push_alerts.MAX_ALERTS_PER_USER} open alerts")
        cur.execute("""INSERT INTO price_alerts (user_id, ticker, direction, price, line_kind, anchor_date, slope,
                                                 zone_lo, zone_hi, label_he, label_en, ma_days)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                    (user_id, ticker, body.direction, round(body.price, 4), *line))
        new_id = cur.fetchone()[0]
        conn.commit()
    return {"id": new_id, "ticker": ticker}


@app.delete("/api/alerts/{alert_id}")
def delete_alert(alert_id: int, user_id: int = Depends(current_user_id)):
    with db_cursor() as (conn, cur):
        cur.execute("DELETE FROM price_alerts WHERE id = %s AND user_id = %s", (alert_id, user_id))
        conn.commit()
    return {"deleted": True}


class AlertSettings(BaseModel):
    watch_signals: Optional[bool] = None
    watch_macro: Optional[bool] = None     # v20e: reminders before major economic releases
    watch_insider: Optional[bool] = None   # v22b: insider buys/sales of watchlist stocks
    watch_morning: Optional[bool] = None   # v23: morning brief before the US open
    watch_morning_list: Optional[bool] = None   # v84: "your stocks this morning", its own message
    watch_breaking: Optional[bool] = None   # v90: market-moving news


@app.post("/api/alerts/settings")
def alert_settings(body: AlertSettings, user_id: int = Depends(current_user_id)):
    with db_cursor() as (conn, cur):
        if body.watch_morning is not None:
            # the watchlist message keeps following the brief until it is set on its own (NULL = follows watch_morning)
            cur.execute("""UPDATE push_subscriptions SET watch_morning_list = watch_morning
                           WHERE user_id = %s AND watch_morning_list IS NULL""", (user_id,))
            cur.execute("UPDATE push_subscriptions SET watch_morning = %s WHERE user_id = %s", (body.watch_morning, user_id))
        if body.watch_morning_list is not None:
            cur.execute("UPDATE push_subscriptions SET watch_morning_list = %s WHERE user_id = %s",
                        (body.watch_morning_list, user_id))
        if body.watch_signals is not None:
            cur.execute("UPDATE push_subscriptions SET watch_signals = %s WHERE user_id = %s", (body.watch_signals, user_id))
        if body.watch_macro is not None:
            cur.execute("UPDATE push_subscriptions SET watch_macro = %s WHERE user_id = %s", (body.watch_macro, user_id))
        if body.watch_insider is not None:
            cur.execute("UPDATE push_subscriptions SET watch_insider = %s WHERE user_id = %s", (body.watch_insider, user_id))
        if body.watch_breaking is not None:
            cur.execute("UPDATE push_subscriptions SET watch_breaking = %s WHERE user_id = %s", (body.watch_breaking, user_id))
        conn.commit()
    return {"watch_signals": body.watch_signals, "watch_macro": body.watch_macro, "watch_insider": body.watch_insider,
            "watch_morning": body.watch_morning, "watch_morning_list": body.watch_morning_list,
            "watch_breaking": body.watch_breaking}


# v20e: ~40 minutes before a major US economic release, a reminder to everyone who turned that on. Runs inside the
# server (it already keeps itself awake and holds the calendar in memory); the shared calendar cache is used, and
# push_log makes it send once per release time even with two instances during a deploy.
MACRO_ALERT_CHECK_SEC = 300


# v34 (Neon, 4.11.2026): these two checks run every 5 minutes, day and night. They used econ_calendar.build_calendar, whose
# copy goes stale after 90 seconds — so each check started a rebuild that read and wrote the database. Neon sleeps only
# after 5 quiet minutes, so the database NEVER slept (0.25 CU x 24 h = 6 compute-hours a day; 180 a month on a free plan
# of 100). Release times are fixed in advance, so the alert thread now uses the copy in memory, up to 6 hours old.
def _macro_alert_check():
    if not push_alerts.ready():
        return
    events = (econ_calendar.cached_calendar(get_conn) or {}).get("events") or []
    now = dt.now(timezone.utc)             # (datetime is imported as `dt` in this file)
    slots = {}
    for e in events:
        if e.get("impact") != "high" or e.get("estimated") or e.get("actual") is not None:
            continue
        try:
            when = dt.fromisoformat(str(e.get("datetime_utc", "")).replace("Z", "+00:00"))
        except ValueError:
            continue
        mins = (when - now).total_seconds() / 60
        if 0 < mins <= push_alerts.MACRO_ALERT_MINUTES:
            slots.setdefault(when, []).append(e)
    for when, evs in slots.items():
        conn = get_conn()
        try:
            push_alerts.notify_macro_events(conn, when, evs)
        finally:
            conn.close()


MORNING_BRIEF_WINDOW_ET = (8 * 60, 9 * 60 + 25)    # from 08:00 ET; a server that woke up late still sends until 09:25
_morning_brief_done = None                         # the ET date the brief went out (v34: one database visit a day)


_futures_contract_cache = {}        # {"ES=F": (time, "ESH27.CME")}


def _futures_closes(symbol: str):
    """v102: daily closes of the contract `symbol` (ES=F, GC=F...) shows now. The bars of ES=F itself join two contracts when
    one expires: 21.12.2026 "+3.2%" instead of +0.3%. None = not known, and then no number is shown. The contract is kept an hour."""
    hit = _futures_contract_cache.get(symbol)
    contract = hit[1] if hit and time.time() - hit[0] < 3600 else None
    if not contract:
        t = yf.Ticker(symbol)
        t.history(period="5d", interval="1d", auto_adjust=False)
        name = (t.history_metadata or {}).get("shortName")
        contract = futures_contract(symbol, name)
        if not contract:
            print(f"[warn] {symbol}: the contract is not known from the name {name!r}")
            return None
        _futures_contract_cache[symbol] = (time.time(), contract)
    hist = yf.Ticker(contract).history(period="7d", interval="1d", auto_adjust=False)
    return hist["Close"].dropna() if hist is not None and not hist.empty else None


def _brief_moves(tickers: list) -> dict:
    """v80h: {ticker: % of the latest price (pre-market included) vs the last regular close before today}. Two batched chart
    downloads (work from Render); a stock with no trade today is left out. Also the index futures (ES=F, NQ=F)."""
    if not tickers:
        return {}
    today = dt.now(_EM_NY).date()

    def frame(df, col="Close"):
        c = df[col] if df is not None and not df.empty else None
        if c is not None and isinstance(c, pd.Series):
            c = c.to_frame(tickers[0])
        return c

    daily = frame(yf.download(tickers, period="7d", interval="1d", auto_adjust=False, group_by="column", threads=True, progress=False))
    intra = frame(yf.download(tickers, period="2d", interval="5m", prepost=True, auto_adjust=False, group_by="column",
                              threads=True, progress=False))
    out = {}
    for t in tickers:
        if daily is None or intra is None or t not in daily.columns or t not in intra.columns:
            continue
        d = pd.to_numeric(daily[t], errors="coerce").dropna()
        if t in FUTURES_ROOTS:
            try:
                d = _futures_closes(t)
            except Exception as e:  # noqa: BLE001 — without its own contract no number is told
                print(f"[warn] {t}: {type(e).__name__}: {e}")
                d = None
            if d is None:
                continue
        d = d[[pd.Timestamp(i).date() < today for i in d.index]]
        s = pd.to_numeric(intra[t], errors="coerce").dropna()
        if d.empty or s.empty:
            continue
        last_at = pd.Timestamp(s.index[-1])
        last_at = last_at.tz_convert(_EM_NY) if last_at.tzinfo else last_at.tz_localize("UTC").tz_convert(_EM_NY)
        if last_at.date() != today:                    # no trade yet today (or a holiday): no move to tell
            continue
        prev = float(d.iloc[-1])
        if prev:
            out[t] = round((float(s.iloc[-1]) / prev - 1) * 100, 2)
    return out


def _morning_brief_shared(todays: list) -> dict:
    """v80h: what the morning brief tells everyone — the index futures, the main release's past release days, a market
    theme that changed state, a stock jumping on Reddit. Each part on its own: a failure leaves only that part out."""
    shared = {}
    try:
        f = _brief_moves(["ES=F", "NQ=F"])
        shared["futures"] = {"es": f.get("ES=F"), "nq": f.get("NQ=F")}
    except Exception as e:  # noqa: BLE001
        print(f"[warn] morning brief futures: {type(e).__name__}: {e}")
    if todays:
        kind = econ_calendar.HISTORY_KIND.get(todays[0].get("type") or "")
        if kind:
            try:
                todays[0]["hist"] = (event_history().get("kinds") or {}).get(kind)
            except Exception as e:  # noqa: BLE001
                print(f"[warn] morning brief event history: {type(e).__name__}: {e}")
    try:
        th = get_themes()
        if th.get("available"):
            loud = {"hot", "heating", "cooling"}
            shared["theme_changes"] = [{"he": t["he"], "en": t["en"], "from": t["label_prev"], "to": t["label"]}
                                       for t in th.get("themes") or []
                                       if t.get("label_prev") and t["label_prev"] != t["label"] and (t["label"] in loud or t["label_prev"] in loud)]
            talked = th.get("talked") or []
            if talked:
                shared["talked"] = {"ticker": talked[0]["ticker"], "ratio": talked[0]["ratio"]}
    except Exception as e:  # noqa: BLE001
        print(f"[warn] morning brief themes: {type(e).__name__}: {e}")
    return shared


# a sentence ends at . ! ? before a capital (or Hebrew) letter — not after "a.m.", "U.S.", "Inc." (the test caught "10:00 a.m.")
_SENTENCE_RE = re.compile(r"(?<!a\.m\.)(?<!p\.m\.)(?<!U\.S\.)(?<!U\.K\.)(?<!Inc\.)(?<!Corp\.)(?<!vs\.)(?<!St\.)(?<=[.!?])\s+"
                          r"(?=[A-Zא-ת\"'])")


def _morning_story(conn, day) -> dict:
    """v80h: the first sentence of today's daily summary that is not about the futures (the brief gives their numbers
    itself) — the summary is written before the open from the night's news (ai_digest.py, checked there)."""
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT payload FROM ai_daily_digests WHERE day = %s", (day,))
            row = cur.fetchone()
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print(f"[warn] morning brief story: {type(e).__name__}: {e}")
        return {}
    if not row or not row[0]:
        return {}
    p = json.loads(row[0])
    return {"story_en": morning_sentence(p.get("overview_en"), MORNING_SKIP_EN),
            "story_he": morning_sentence(p.get("overview_he"), MORNING_SKIP_HE)}


# v98 (owner 17.12.2026): the brief said "jobless claims will be published at 8:30" from the summary AND, two lines lower,
# "initial claims 15:30" from the calendar — the same release twice, in two wordings. The release line is the brief's own
# (with its history), so the summary's sentence about what is due today is skipped, like the one about the futures.
MORNING_SKIP_EN = (r"\bfutures\b|\b(?:is|are) (?:due|scheduled|expected|set) (?:at|out|for|later|to be)|\bdue (?:at|out|later)\b|"
                   r"\bwill be (?:released|published|out)\b")
MORNING_SKIP_HE = r"חוזים|החוזים|יתפרס[םמ]|צפוי(?:ה|ים|ות)? להתפרסם|יפורס[םמ]|מתוכננ"


def morning_sentence(text: Optional[str], skip: str, max_len: int = 150) -> Optional[str]:
    for s in _SENTENCE_RE.split(str(text or "").strip()):
        s = s.strip()
        if s and not re.search(skip, s, re.I) and len(s) <= max_len:
            return s
    return None


def _morning_brief_check():
    """v23: the morning brief (push_alerts.notify_morning_brief) on weekdays from 08:00 ET. push_log keeps it to once
    per user per day, so checking every 5 minutes inside the window is safe."""
    global _morning_brief_done
    if not push_alerts.ready():
        return
    from zoneinfo import ZoneInfo
    now_et = dt.now(ZoneInfo("America/New_York"))
    mins = now_et.hour * 60 + now_et.minute
    if now_et.weekday() >= 5 or not (MORNING_BRIEF_WINDOW_ET[0] <= mins <= MORNING_BRIEF_WINDOW_ET[1]):
        return
    if now_et.date() in _nyse_holidays(now_et.year):      # v73: no brief on a day with no trading, as on a weekend
        return
    if _morning_brief_done == now_et.date():
        return
    today = now_et.date().isoformat()
    todays = []
    for e in (econ_calendar.cached_calendar(get_conn) or {}).get("events") or []:
        if e.get("impact") not in ("high", "medium") or e.get("date_et") != today:
            continue
        try:
            when = dt.fromisoformat(str(e.get("datetime_utc", "")).replace("Z", "+00:00"))
        except ValueError:
            continue
        todays.append({"name_he": e.get("name_he"), "name_en": e.get("name_en"), "impact": e.get("impact"), "when": when,
                       "type": e.get("type")})
    todays.sort(key=lambda x: (x["impact"] != "high", x["when"]))
    shared = _morning_brief_shared(todays)
    conn = get_conn()
    try:
        shared.update(_morning_story(conn, now_et.date()))
        push_alerts.notify_morning_brief(conn, now_et.date(), todays, shared, _brief_moves)
    finally:
        conn.close()
    if not push_alerts.last_unsent:        # v46: a temporary failure for someone = try again in 5 minutes (until 09:25)
        _morning_brief_done = now_et.date()


def _macro_alert_loop():
    db_meter.set_source("server alerts")   # v50: its own name in the count, and outside the visitors' daily limit (get_conn)
    time.sleep(60)                         # let the server finish booting and the calendar warm up
    while True:
        try:
            _macro_alert_check()
        except Exception as e:  # noqa: BLE001 — a failed check must never stop the loop
            print(f"[macro alerts] check failed: {type(e).__name__}: {e}")
        try:
            _morning_brief_check()
        except Exception as e:  # noqa: BLE001
            print(f"[morning brief] check failed: {type(e).__name__}: {e}")
        try:
            if visits.LOG.due():              # v70: only in minutes when the news job has the database awake
                visits.LOG.flush(get_conn)
        except Exception as e:  # noqa: BLE001
            print(f"[visits] write failed: {type(e).__name__}: {e}")
        time.sleep(MACRO_ALERT_CHECK_SEC)


threading.Thread(target=_macro_alert_loop, daemon=True).start()


# ------------------------------------------------------------------
# v90 (owner 10.12.2026): market-moving news — the rules and the study are in breaking_news.py. This loop reads the fast
# feeds and SEC's current filings every few minutes, keeps everything in memory, and opens the database ONLY to send an
# alert (push_log / push_sent). What it saw today = live.breaking in /api/data-health.
# Load: ~10 feed requests + 3 SEC requests every 3 minutes = ~6,200 small requests a day from Render (no quota there);
# Yahoo 5-minute bars only for an event that already has 2 major outlets (a few a day); Neon ≈ 0.
BREAKING_CHECK_SEC = 180
BREAKING_SEC_MAX_AGE_H = 6          # an SEC filing older than this (a server that was down) is not announced
_BRK_LOCK = threading.Lock()
_BRK = {"det": breaking_news.Detector(), "last_sent": {}, "sent_day": None, "sent_today": [], "checks": 0,
        "feeds": {}, "sec": {}, "sec_seen": {}, "cik": {}, "cik_day": None, "candidates": [], "skipped": [],
        "last_check": None, "error": None, "sent_loaded": False, "untranslated": None,
        "pending": [], "lost": None, "sec_tries": {},                                              # v115
        "move": {"checked_at": None, "moves": None, "sent_day": None, "fails": 0, "error": None}}   # v92
_brk_move_cache: dict = {}


def _brk_get(url: str, timeout: int = 10, sec: bool = False) -> Optional[str]:
    try:
        r = requests.get(url, timeout=timeout, headers=SEC_HEADERS if sec else {"User-Agent": "Mozilla/5.0 (SwingDesk news check)"})
        if r.status_code != 200:
            return None
        return r.text
    except Exception:  # noqa: BLE001 — one feed down is normal; the count shows it
        return None


def _brk_move(symbols: list, since) -> Optional[dict]:
    """{symbol: % from the last 5-minute close at or before `since` (minus 5 minutes) to the latest} — futures and
    pre/after-hours included. None = Yahoo did not answer. Cached 2 minutes per (symbols, since)."""
    key = (tuple(symbols), since.replace(second=0, microsecond=0))
    hit = _brk_move_cache.get(key)
    if hit and time.time() - hit[0] < 120:
        return hit[1]
    try:
        df = yf.download(symbols, period="5d", interval="5m", prepost=True, auto_adjust=False, group_by="column",
                         threads=False, progress=False)
    except Exception as e:  # noqa: BLE001
        print(f"[breaking] prices: {type(e).__name__}: {e}")
        return None
    if df is None or df.empty:
        return None
    close = df["Close"]
    if isinstance(close, pd.Series):
        close = close.to_frame(symbols[0])
    base_at = pd.Timestamp(since - timedelta(minutes=5))
    out = {}
    for s in symbols:
        if s not in close.columns:
            continue
        c = pd.to_numeric(close[s], errors="coerce").dropna()
        if c.empty:
            continue
        idx = c.index.tz_convert("UTC") if c.index.tz is not None else c.index.tz_localize("UTC")
        c.index = idx
        before = c[c.index <= base_at]
        if before.empty or c.index[-1] <= base_at:
            continue                     # no price before the news, or none since: unknown, not zero
        out[s] = round((float(c.iloc[-1]) / float(before.iloc[-1]) - 1) * 100, 2)
    if len(_brk_move_cache) > 200:
        _brk_move_cache.clear()
    _brk_move_cache[key] = (time.time(), out)
    return out


def _brk_reaction(group: dict):
    """(move in %, its text) since the event's first headline: the market (S&P 500 / Nasdaq-100 and their futures, the
    biggest), or a giant company's stock against SPY. (None, None) = unknown."""
    since, now = group["first"], dt.now(timezone.utc)
    if group.get("ongoing"):                 # v117: a story of many hours: the last hour, on a 5-minute mark (one download for all of them)
        ny = now.astimezone(_EM_NY)
        if ny.weekday() == 5 or (ny.weekday() == 6 and ny.hour < 18) or (ny.weekday() == 4 and ny.hour >= 20):
            return None, None                # nothing trades: no reason to ask Yahoo every 3 minutes all weekend
        since = now - timedelta(minutes=breaking_news.ONGOING_MOVE_MIN + now.minute % 5)
    elif now - since > timedelta(hours=breaking_news.WINDOW_H, minutes=5):
        return None, None
    tk = group.get("ticker")
    if tk:
        m = _brk_move([tk, "SPY"], since)
        if not m or tk not in m:
            return None, None
        rel = round(m[tk] - (m.get("SPY") or 0), 2)
        return rel, (tk, m[tk])
    m = _brk_move(["SPY", "QQQ", "ES=F", "NQ=F"], since)
    if not m:
        return None, None
    name, v = max(m.items(), key=lambda kv: abs(kv[1]))
    shown = {"SPY": "S&P 500", "ES=F": "S&P 500 futures", "QQQ": "Nasdaq-100", "NQ=F": "Nasdaq-100 futures"}[name]
    return v, (shown, v)


def _brk_pct(v: float) -> str:
    return f"{'+' if v >= 0 else '−'}{abs(v):.1f}%"


BRK_TRANSLATE_PAUSES = (0, 5, 15, 30)       # seconds before each round of asking all the services


def _brk_translate(text_en: str) -> str:
    """v112 (owner 28.12.2026: an alert came in English): the headline in Hebrew. The site's translation asks once, and leaves
    a service that failed alone for 10 minutes; an alert is sent once and cannot be corrected, so here every service is asked
    again, for up to a minute. "" when none answered."""
    is_he = lambda s: bool(re.search(r"[א-ת]", s or ""))      # noqa: E731
    got = _translate_headline_free(text_en)
    if is_he(got):
        return got
    for pause in BRK_TRANSLATE_PAUSES:
        time.sleep(pause)
        for name, ask in _TRANSLATORS:
            try:
                got = fix_he(ask(prep_en(text_en)) or "")
            except Exception as e:  # noqa: BLE001
                print(f"[breaking] translation ({name}) failed: {type(e).__name__}")
                continue
            if is_he(got):
                return got
    return ""


def _brk_load_sent(now) -> bool:
    """v112: which events were already alerted, from breaking_alerts. It was kept in memory only, so after every upload of the
    site an ongoing story counted as new. Read once after a start, and only when an alert is about to go out (the database
    is opened then anyway). False = not read: the alert waits for the next check."""
    if _BRK.get("sent_loaded"):
        return True
    try:
        conn = get_conn()
        try:
            cur = conn.cursor()
            push_alerts.ensure_tables(cur)
            cur.execute("SELECT key, ticker, MAX(sent_at) FROM breaking_alerts WHERE sent_at >= %s GROUP BY key, ticker",
                        (now - timedelta(days=breaking_news.REPEAT_DAYS),))
            for key, ticker, at in cur.fetchall():
                gk = breaking_news.group_key(key, ticker)
                _BRK["last_sent"][gk] = max(at, _BRK["last_sent"].get(gk, at))
            conn.commit()
            cur.close()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        print(f"[breaking] earlier alerts not read: {type(e).__name__}: {e}")
        return False
    _BRK["sent_loaded"] = True
    return True


def _brk_send(ref: str, key: str, ticker: Optional[str], text_en: str, outlets: list, move, titles: list = None) -> int:
    """Translates the headline, builds the two texts, sends once per user (push_log ref)."""
    text_he = _brk_translate(text_en) if text_en else ""
    if text_en and not text_he:
        _BRK["untranslated"] = {"at": dt.now(timezone.utc).isoformat()[:16], "text": text_en[:160]}
    lab_he, lab_en = breaking_news.label(key, "he"), breaking_news.label(key, "en")
    src = ", ".join(outlets[:3])
    url = f"/stock/{ticker}" if ticker else "/"

    def payload(lang):
        en = lang == "en"
        title = ("Market-moving news · " if en else "חדשות שמזיזות שוק · ") + (f"{ticker} · " if ticker else "") + (lab_en if en else lab_he)
        lines = [(text_en if en or not text_en else (text_he or breaking_news.fallback_he(key, ticker)))[:260]]
        if src:
            lines.append(src)
        if move:
            lines.append(f"{move[0]} {_brk_pct(move[1])} " + ("since the news" if en else "מאז הידיעה"))
        return {"title": title[:120], "body": "\n".join(lines)[:480], "url": url, "tag": "brk"}

    conn = get_conn()
    try:
        n = push_alerts.notify_breaking(conn, ref, payload)
        # v91: kept once per alert, for "(market-moving)" in the daily summary (only when push is set up, like the sending)
        if push_alerts.ready():
            push_alerts.record_breaking(conn, ref, key, ticker, titles or [text_en], n)
        return n
    finally:
        conn.close()


def _brk_note(kind: str, row: dict) -> None:
    lst = _BRK[kind]
    lst.append(row)
    del lst[:-30]


def _brk_cik_map() -> dict:
    """SEC CIK -> ticker for the giant companies (SEC's list, read once a day)."""
    today = dt.now(timezone.utc).date()
    if _BRK["cik"] and _BRK["cik_day"] == today:
        return _BRK["cik"]
    txt = _brk_get("https://www.sec.gov/files/company_tickers.json", timeout=20, sec=True)
    if txt:
        try:
            want = {t.replace("-", ".") if t.startswith("BRK") else t: t for t in breaking_news.MEGA}
            m = {}
            for row in json.loads(txt).values():
                t = str(row.get("ticker") or "").upper()
                if t in want or t.replace(".", "-") in breaking_news.MEGA:
                    m[int(row["cik_str"])] = want.get(t, t.replace(".", "-"))
            if m:
                _BRK["cik"], _BRK["cik_day"] = m, today
        except Exception as e:  # noqa: BLE001
            print(f"[breaking] SEC tickers: {type(e).__name__}: {e}")
    return _BRK["cik"]


def _brk_sec_text(index_url: str) -> str:
    """The main document of a filing, from its index page."""
    page = _brk_get(index_url, sec=True)
    if not page:
        return ""
    m = re.search(r'href="(/Archives/edgar/data/[^"]+?\.htm)"', page, re.I)
    if not m:
        return ""
    return _brk_get("https://www.sec.gov" + m.group(1).replace("/ix?doc=", ""), timeout=20, sec=True) or ""


def _brk_check_sec(now) -> list:
    """[(ref, key, ticker, text, outlets, move)] of a giant company's official filing to announce."""
    out = []
    ciks = _brk_cik_map()
    if not ciks:
        return out
    seen = _BRK["sec_seen"]
    for u in breaking_news.SEC_FEEDS:
        txt = _brk_get(u, sec=True)
        _BRK["sec"][u.split("type=")[1].split("&")[0]] = bool(txt)
        for f in breaking_news.parse_sec_atom(txt or ""):
            tk = ciks.get(f["cik"])
            acc = re.search(r"(\d{10}-\d{2}-\d{6})", f["link"] or "")
            if not tk or not acc or acc.group(1) in seen:
                continue
            seen[acc.group(1)] = now
            if not f["updated"] or now - f["updated"] > timedelta(hours=BREAKING_SEC_MAX_AGE_H):
                continue
            ev = breaking_news.sec_event(f)
            if not ev:
                continue
            text = ""
            if ev == "check_502":
                filing = _brk_sec_text(f["link"])
                if not filing and _BRK["sec_tries"].get(acc.group(1), 0) < 5:
                    # v115: SEC did not answer = not read, which is not "not the CEO": read again at the next check
                    _BRK["sec_tries"][acc.group(1)] = _BRK["sec_tries"].get(acc.group(1), 0) + 1
                    del seen[acc.group(1)]
                    continue
                text = breaking_news.sec_ceo_change(filing)
                if not text:
                    _brk_note("skipped", {"at": now.isoformat()[:16], "what": f"{tk} 8-K 5.02 (not the CEO)"})
                    continue
                ev = "sec_ceo"
            else:
                text = {"sec_late": f"{tk} told the SEC its {f['form'][3:]} report will be late (Form {f['form']})"}.get(
                    ev, f"{tk}: 8-K item {', '.join(f['items'])}")
            out.append((f"brk:sec:{acc.group(1)}", ev, tk, text, ["SEC"], None, [text]))
    for a in [a for a, t in seen.items() if now - t > timedelta(days=3)]:
        del seen[a]
        _BRK["sec_tries"].pop(a, None)
    return out


def _market_session_now(ny) -> bool:
    """v92: the regular session of the US market, on a trading day (an early-close day counts until 16:05 too: the index
    simply stops moving)."""
    if ny.weekday() >= 5 or ny.date() in _nyse_holidays(ny.year):
        return False
    minutes = ny.hour * 60 + ny.minute
    return 9 * 60 + 30 <= minutes <= 16 * 60 + 5


def _brk_prev_session(day):
    """The trading day before `day`."""
    d = day - timedelta(days=1)
    while d.weekday() >= 5 or d in _nyse_holidays(d.year):
        d -= timedelta(days=1)
    return d


def _brk_index_moves(today) -> Optional[dict]:
    """v92: {symbol: % against the previous close} of the S&P 500 and the Nasdaq Composite, from Yahoo's daily bars (today's
    bar exists during the session). A symbol whose last bar is not today's is left out. None = Yahoo did not answer."""
    syms = list(breaking_news.MOVE_LIMITS)
    try:
        df = yf.download(syms, period="5d", interval="1d", auto_adjust=False, group_by="column", threads=False, progress=False)
    except Exception as e:  # noqa: BLE001
        print(f"[breaking] index prices: {type(e).__name__}: {e}")
        return None
    if df is None or df.empty:
        return None
    close = df["Close"]
    if isinstance(close, pd.Series):
        close = close.to_frame(syms[0])
    out = {}
    for s in syms:
        if s not in close.columns:
            continue
        c = pd.to_numeric(close[s], errors="coerce").dropna()
        # v93: 16.12.2026, Yahoo sent the day before without its close: the move would be counted from two days back
        if len(c) < 2 or c.index[-1].date() != today or c.index[-2].date() != _brk_prev_session(today):
            continue
        out[s] = round((float(c.iloc[-1]) / float(c.iloc[-2]) - 1) * 100, 2)
    return out


def _brk_move_since(today):
    """v98: the previous session's close (16:00 New York time), in UTC — where the move of an unusual-move alert starts."""
    prev = _brk_prev_session(today)
    return dt(prev.year, prev.month, prev.day, 16, 0, tzinfo=_EM_NY).astimezone(timezone.utc)


def _brk_send_market_move(ref: str, sym: str, moves: dict) -> int:
    """v92: the alert of an unusual market move — the indices and the latest important headlines (not "the reason")."""
    down = moves[sym] < 0
    since = _brk_move_since(dt.now(_EM_NY).date())
    conn = get_conn()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        try:
            # v98: since the previous close (the move is counted from there; 17.12 it was already +2% in the futures)
            cur.execute("""SELECT summary_en, summary_he, source_name, category_tag FROM macro_news
                           WHERE timestamp >= %s ORDER BY timestamp DESC LIMIT 200""", (since,))
            rows = [_tidy_news_row(r) for r in cur.fetchall()]
        except Exception as e:  # noqa: BLE001 — the move alone is still worth sending
            conn.rollback()
            print(f"[breaking] market move headlines: {type(e).__name__}: {e}")
            rows = []
        finally:
            cur.close()
        heads = breaking_news.pick_move_headlines(rows, down=down)

        def payload(lang):
            en = lang == "en"
            # v98: not "Market-moving news ·" — the owner read it as "these headlines moved the market"
            title = (("Unusual market move · down" if down else "Unusual market move · up") if en
                     else ("תנועה חריגה בשוק · ירידה" if down else "תנועה חריגה בשוק · עלייה"))
            lines = [breaking_news.market_move_line(moves, "en" if en else "he")]
            if heads:
                lines.append("In the market news since the last close:" if en else "בחדשות על השוק מאז הסגירה הקודמת:")
                for h in heads:
                    lines.append("• " + ((h.get("summary_en") if en else (h.get("summary_he") or h.get("summary_en"))) or "")[:150])
            return {"title": title[:120], "body": "\n".join(lines)[:480], "url": "/market", "tag": "brk"}

        n = push_alerts.notify_breaking(conn, ref, payload)
        # kept like the other alerts, without headlines: the summary marks "(market-moving)" only an event's own story
        push_alerts.record_breaking(conn, ref, "market_move", None, [], n)
        return n
    finally:
        conn.close()


def _brk_check_market_move(now) -> None:
    """v92: once a New York day, when an index crossed its limit (breaking_news.MOVE_LIMITS) during the session."""
    ny = now.astimezone(_EM_NY)
    mv = _BRK["move"]
    if not _market_session_now(ny) or mv.get("sent_day") == ny.date().isoformat():
        return
    moves = _brk_index_moves(ny.date())
    mv["checked_at"], mv["moves"] = now.isoformat()[:16], moves
    if not moves:                                     # no answer, or (v93) no index with both of its closes
        mv["fails"] = mv.get("fails", 0) + 1
        return
    mv["fails"], mv["error"] = 0, None
    sym = breaking_news.market_move_hit(moves)
    if not sym:
        return
    mv["sent_day"] = ny.date().isoformat()            # queued once a day; _brk_deliver tries again if the sending fails
    ref = f"brk:market_move:{ny.date().isoformat()}"
    _brk_queue(now, ref, breaking_news.market_move_line(moves, "en"), lambda: _brk_send_market_move(ref, sym, moves), limited=False)


# v115 (review 29.12.2026): an alert was marked as sent BEFORE it was sent, and nothing brought it again. One failed database
# connection or one bad minute at the push service lost the alert, and every other alert of that check with it, and the error
# left live.breaking three minutes later. Now it waits here and is tried at every check; push_log keeps a person who already
# got it from getting it twice.
BREAKING_RETRY_MIN = 45


def _brk_queue(now, ref: str, text: str, send, limited: bool = True) -> None:
    """limited = counts against DAILY_MAX (an unusual market move does not: it is one a day by itself)."""
    _BRK["pending"].append({"ref": ref, "text": text or "", "send": send, "limited": limited, "since": now, "tries": 0, "row": None})


def _brk_deliver(now) -> None:
    waiting, _BRK["pending"] = _BRK["pending"], []
    for p in waiting:
        if p["limited"] and not p["row"] and len(_BRK["sent_today"]) >= breaking_news.DAILY_MAX:
            _brk_note("skipped", {"at": now.isoformat()[:16], "what": f"{p['ref']} (daily limit {breaking_news.DAILY_MAX})"})
            continue
        p["tries"] += 1
        push_alerts.last_unsent, n, error = 0, 0, None
        try:
            n = p["send"]() or 0
            if push_alerts.last_unsent:
                error = "the push service did not take it"
        except Exception as e:  # noqa: BLE001 — one alert failing must not stop the others
            error = f"{type(e).__name__}: {str(e)[:120]}"
        if p["row"]:
            p["row"]["delivered"] += n
        elif n or not error:
            p["row"] = {"at": now.isoformat()[:16], "ref": p["ref"], "text": p["text"][:160], "delivered": n}
            _BRK["sent_today"].append(p["row"])
        print(f"[breaking] {p['ref']}: {p['text'][:120]!r} -> {n} device(s)" + (f"; try {p['tries']} failed: {error}" if error else ""))
        if not error:
            continue
        if now - p["since"] < timedelta(minutes=BREAKING_RETRY_MIN):
            _BRK["pending"].append(p)
        else:
            _BRK["lost"] = {"at": now.isoformat()[:16], "ref": p["ref"], "error": error}
            _brk_note("skipped", {"at": now.isoformat()[:16], "what": f"{p['ref']} (not delivered: {error})"})


def _breaking_check():
    if not push_alerts.ready():
        return
    now = dt.now(timezone.utc)
    ny_day = dt.now(_EM_NY).date()
    if _BRK["sent_day"] != ny_day:
        _BRK["sent_day"], _BRK["sent_today"] = ny_day, []
    items = []
    for name, (outlet, url) in zip(breaking_news.feed_names(), breaking_news.FEEDS):
        txt = _brk_get(url)
        # failures in a row, one count per address (v114): two addresses shared the count of their outlet, so one that never
        # answered was reset by the other and was never reported
        _BRK["feeds"][name] = 0 if txt else _BRK["feeds"].get(name, 0) + 1
        if txt:
            items += [i for i in breaking_news.parse_rss(txt, outlet) if i["published"]]
    _BRK["det"].add(items, now)

    def queue(ref, key, tk, text, outlets, shown, titles):
        _brk_queue(now, ref, text, lambda: _brk_send(ref, key, tk, text, outlets, shown, titles))
    for found in _brk_check_sec(now):
        queue(*found)
    cands = []
    for gk, g in list(_BRK["det"].groups.items()):
        g = breaking_news.latest_of(g, now)
        if not g or sum(g["outlets"].values()) < breaking_news.MIN_MAJOR:
            continue
        # v117: tier A needs no market move, so the same story still in the news the next morning was sent a second time
        quiet_h = 24 if g["tier"] == "A" else breaking_news.WINDOW_H

        def sent_state(gk=gk, quiet_h=quiet_h):
            last = _BRK["last_sent"].get(gk)
            return (bool(last and now - last < timedelta(hours=quiet_h)),
                    bool(last and now - last < timedelta(days=breaking_news.REPEAT_DAYS)))
        just_sent, repeat = sent_state()
        if just_sent:
            continue                               # this story already went out
        move, shown = (None, None) if g["tier"] == "A" else _brk_reaction(g)
        ok, why = breaking_news.decide(g["tier"], g["outlets"], move, g["ticker"], repeat, bool(g.get("ongoing")))
        if ok and not _BRK.get("sent_loaded"):     # v112: before the first alert since the start, what was sent before it
            if _brk_load_sent(now):
                just_sent, repeat = sent_state()
                if just_sent:
                    continue
                ok, why = breaking_news.decide(g["tier"], g["outlets"], move, g["ticker"], repeat, bool(g.get("ongoing")))
            else:
                ok, why = False, why + " (waiting: earlier alerts not read)"
        h = breaking_news.headline_of(g)
        # v91: the major outlets first (the list showed the first 6 by the alphabet: "4 major outlets" with none of them shown)
        cands.append({"event": gk, "send": ok, "why": why, "outlets": sorted(g["outlets"], key=lambda o: (not g["outlets"][o], o))[:6],
                      "title": h["title"][:160], "first": g["first"].isoformat()[:16]})
        if ok:
            _BRK["last_sent"][gk] = now
            queue(f"brk:{gk}:{ny_day.isoformat()}", g["key"], g["ticker"], h["title"],
                  sorted(g["outlets"], key=lambda o: not g["outlets"][o]), shown,
                  list(dict.fromkeys(i["title"] for i in g["items"]))[:15])
    _BRK["candidates"] = cands[-12:]
    try:
        _brk_check_market_move(now)                    # v92: outside the 4-a-day limit (one a day by itself)
    except Exception as e:  # noqa: BLE001
        _BRK["move"]["error"] = f"{type(e).__name__}: {str(e)[:160]}"
        print(f"[breaking] market move check failed: {_BRK['move']['error']}")
    _brk_deliver(now)


def breaking_health() -> dict:
    """live.breaking: is the loop running, did the feeds answer, what came close today and what was sent."""
    with _BRK_LOCK:
        b = {k: _BRK[k] for k in ("last_check", "checks", "feeds", "sec", "candidates", "sent_today", "skipped", "error", "move", "untranslated", "lost")}
        b["pending"] = [{k: p[k] for k in ("ref", "tries", "since")} for p in _BRK["pending"]]
    b = json.loads(json.dumps(b, default=str))
    day_ago = (dt.now(timezone.utc) - timedelta(hours=24)).isoformat()[:16]
    for k in ("untranslated", "lost"):                         # v115: a warning for a day, not until the next restart
        if b[k] and b[k]["at"] < day_ago:
            b[k] = None
    stuck = [p["ref"] for p in b["pending"] if p["tries"] >= 2]
    dead = [n for n, fails in (b["feeds"] or {}).items() if fails >= 10]
    late = not b["last_check"] or dt.now(timezone.utc) - dt.fromisoformat(b["last_check"]) > timedelta(minutes=15)
    mv = b.get("move") or {}
    move_dead = (mv.get("fails") or 0) >= 10                   # v92: Yahoo's index prices not answering for 30 min of session
    # v114: a Google News search carries most of the outlets, so one of them silent for 10 checks (~30 minutes) is a warning by itself
    google_dead = any(n.startswith("Google News") for n in dead)
    b["status"] = "warn" if (late and push_alerts.ready()) or google_dead or len(dead) > len(breaking_news.FEEDS) // 2 or b["error"] \
        or move_dead or mv.get("error") or b["untranslated"] or b["lost"] or stuck else "ok"
    b["detail"] = (f"{len(b['sent_today'])} sent today, {len(b['candidates'])} candidate(s)"
                   + (f"; market move last checked {mv['checked_at']}: {mv.get('moves')}" if mv.get("checked_at") else "")
                   + (f"; feeds not answering: {', '.join(dead)}" if dead else "") + ("; no check in 15 min" if late else "")
                   + ("; index prices not answering" if move_dead else "") + (f"; market move error {mv['error']}" if mv.get("error") else "")
                   + (f"; an alert went out without its headline, no translation: {b['untranslated']}" if b["untranslated"] else "")
                   + (f"; still trying to send: {', '.join(stuck)}" if stuck else "")
                   + (f"; an alert was NOT delivered: {b['lost']}" if b["lost"] else ""))
    return b


def _breaking_loop():
    db_meter.set_source("server breaking news")      # only when an alert is sent; outside the visitors' daily limit
    time.sleep(90)
    while True:
        try:
            with _BRK_LOCK:
                _BRK["checks"] += 1
            _breaking_check()
            with _BRK_LOCK:
                _BRK["last_check"], _BRK["error"] = dt.now(timezone.utc).isoformat(), None
        except Exception as e:  # noqa: BLE001 — a failed check must never stop the loop
            _BRK["error"] = f"{type(e).__name__}: {str(e)[:160]}"
            print(f"[breaking] check failed: {_BRK['error']}")
        time.sleep(BREAKING_CHECK_SEC)


threading.Thread(target=_breaking_loop, daemon=True).start()


# ------------------------------------------------------------------
# Market-wide movers: genuine "biggest movers in the US market today",
# NOT limited to the ~90 tickers our own scanner tracks. Uses yfinance's
# built-in wrapper around Yahoo Finance's public predefined screeners
# (day_gainers / day_losers) — still free, no paid data provider, but
# covers the whole market instead of just our tracked universe.
#
# Cached in-process for a couple of minutes so a burst of dashboard
# polls doesn't hammer Yahoo's screener endpoint or trip rate limits.
# ------------------------------------------------------------------

MOVERS_CACHE_TTL_SEC = 180
_movers_cache = {"data": None, "ts": 0.0}


def _parse_screen_quotes(screen_result: Optional[dict]) -> List[dict]:
    if not screen_result:
        return []
    quotes = screen_result.get("quotes", []) or []
    out = []
    for q in quotes:
        pct = q.get("regularMarketChangePercent")
        price = q.get("regularMarketPrice")
        if pct is None or price is None:
            continue
        out.append({
            "ticker": q.get("symbol"),
            "name": q.get("shortName") or q.get("longName") or q.get("symbol"),
            "price": round(float(price), 2),
            "change_pct": round(float(pct), 2),
            "volume": q.get("regularMarketVolume"),
        })
    return out


def _fetch_market_movers(limit: int = 50) -> List[dict]:
    """Pulls Yahoo's 'day_gainers' and 'day_losers' predefined screeners
    (whole US market, not our tracked universe) and merges them, ranked
    by the size of the move. Requires a reasonably recent yfinance
    version (screen() was added in 0.2.40+)."""
    gainers = losers = None
    try:
        gainers = yf.screen("day_gainers", count=limit)
    except Exception as e:
        print(f"[warn] day_gainers screen failed: {e}")
    try:
        losers = yf.screen("day_losers", count=limit)
    except Exception as e:
        print(f"[warn] day_losers screen failed: {e}")

    # v20f (owner: "before the open — the pre-market moves; after the open — simply who moves most"): while Yahoo
    # says the US market is in its pre-market session, the list is the biggest PRE-MARKET moves instead (the regular
    # day_gainers/losers at that hour are still yesterday's session).
    state = None
    for res in (gainers, losers):
        for q in ((res or {}).get("quotes") or [])[:1]:
            state = state or q.get("marketState")
    if state == "PRE":
        pre = _fetch_premarket_movers(limit, (gainers, losers))
        if len(pre) >= MOVERS_MIN_QUALITY:
            return pre

    combined = _parse_screen_quotes(gainers) + _parse_screen_quotes(losers)
    combined.sort(key=lambda x: abs(x["change_pct"]), reverse=True)
    return combined[:limit]


PREMARKET_MIN_MCAP = 2e9          # pre-market trading is thin: small caps jump on a handful of shares
PREMARKET_MAX_AGE_SEC = 6 * 3600  # a pre-market quote older than this belongs to an earlier session


def _fetch_premarket_movers(limit: int, already: tuple) -> List[dict]:
    """Biggest pre-market moves (vs yesterday's close) among the stocks in Yahoo's predefined screeners — the 250 most
    active plus yesterday's gainers/losers (already fetched), ~500 names incl. the ones that reported overnight.
    Checked 29.10.2026 05:50 ET: 217 of 250 most-active quotes carried pre-market data (FTNT -25%, GOOGL -10%)."""
    quotes = {}
    sources = list(already)
    try:
        sources.append(yf.screen("most_actives", count=250))
    except Exception as e:
        print(f"[warn] most_actives screen failed: {e}")
    for res in sources:
        for q in (res or {}).get("quotes") or []:
            sym = q.get("symbol")
            if sym and sym not in quotes:
                quotes[sym] = q
    now = time.time()
    out = []
    for sym, q in quotes.items():
        pct, price, when = q.get("preMarketChangePercent"), q.get("preMarketPrice"), q.get("preMarketTime")
        if pct is None or price is None or (q.get("marketCap") or 0) < PREMARKET_MIN_MCAP:
            continue
        if when and now - float(when) > PREMARKET_MAX_AGE_SEC:
            continue
        out.append({
            "ticker": sym,
            "name": q.get("shortName") or q.get("longName") or sym,
            "price": round(float(price), 2),
            "change_pct": round(float(pct), 2),
            "volume": None,
            "session": "pre",
        })
    out.sort(key=lambda x: abs(x["change_pct"]), reverse=True)
    return out[:limit]


MOVERS_MIN_QUALITY = 5  # a fetch returning fewer than this is treated as a degraded/
                        # partial Yahoo response (e.g. one screener got throttled)
                        # rather than a genuine "only 1 mover today" result
# v31d: universe_movers keeps one row per ticker forever, so a stock that left the lists / stopped trading stayed with its
# last figure as if it were today's (EQR from August). A row older than this next to the newest row is not served.
# Measured from the newest row, not from now: weekends are fine, and a stopped scanner leaves old data, not an empty map.
# 4 days: the stocks outside the indexes are refreshed only by the full scan (Friday -> Tuesday after a holiday).
MOVERS_MAX_AGE_DAYS = 4


def _fetch_fallback_movers_from_db(limit: int) -> List[dict]:
    """Reliable fallback: movers computed by the scanner itself (our own
    ~90-ticker universe) using .history(), the endpoint proven to work
    from this deployment. Narrower coverage than the whole-market
    screener, but it actually returns data when Yahoo blocks/throttles
    the screener endpoint (which uses a different, stricter code path)."""
    try:
        with db_cursor(dict_cursor=True) as (conn, cur):
            cur.execute(
                """
                SELECT ticker, change_pct, close_price
                FROM universe_movers
                WHERE change_pct IS NOT NULL
                  AND timestamp >= (SELECT MAX(timestamp) FROM universe_movers) - make_interval(days => %s)
                ORDER BY ABS(change_pct) DESC
                LIMIT %s
                """,
                (MOVERS_MAX_AGE_DAYS, limit),
            )
            rows = cur.fetchall()
        return [{"ticker": r["ticker"], "change_pct": float(r["change_pct"]),
                  "price": float(r["close_price"]) if r["close_price"] is not None else None,
                  "name": ""} for r in rows]
    except Exception as e:
        print(f"[warn] universe_movers DB fallback failed: {e}")
        return []


# ---- v61 (owner, 17.11.2026): "why is the stock moving?" + "is it a lot FOR THIS STOCK?" ----
# For the movers list as it is now (the list's own copy, no new screener call): each stock's ATR (14 days, completed
# sessions only) and today's move in ATRs — a 6% move is ordinary for a stock that moves 5% a day and rare for one that
# moves 1%. For the biggest moves (from MOVE_NEWS_MIN_PCT, at most MOVE_NEWS_MAX stocks) the newest headline of the last
# MOVE_NEWS_MAX_AGE_H hours that names the company (the stock page's own news source). Shown as "in the news", never as
# the cause: the headline is a fact, the link between them is not. No database. Rebuilt every 30 minutes at most
# (3 hours outside the trading day): ~8 Google News searches per rebuild.
MOVE_NEWS_MIN_PCT = 4.0
MOVE_NEWS_MAX = 8
# v61b (first live answer, 17.11.2026: "Stock Price Prediction: Bearish structure persists", "Form 4 ... Director",
# "Why Is Natera Stock Up Nearly 41% Since May?", "schedules Q3 results for December 1"): a headline is shown only when
# it speaks of a move or of an event that moves a stock, and is none of the kinds that never explain today's move.
# Nothing that fits = nothing shown.
MOVE_NEWS_WORDS_RE = re.compile(
    r"\b(jump|jumps|jumped|surge|surges|surged|soar|soars|soared|plunge|plunges|plunged|sink|sinks|sank|tumble|tumbles|"
    r"tumbled|slide|slides|slid|slump|slumps|slumped|drop|drops|dropped|fall|falls|fell|rally|rallies|rallied|climb|"
    r"climbs|climbed|spike|spikes|spiked|rocket|rockets|skyrocket\w*|tank|tanks|tanked|crater\w*|plummet\w*|sell-?off|"
    r"earnings|results|revenue|profit|loss|guidance|outlook|forecast|beat|beats|miss|misses|upgrade[sd]?|downgrade[sd]?|"
    r"price target|deal|acqui\w+|merger|buyout|takeover|FDA|approval|trial|contract|offering|lawsuit|probe|"
    r"investigation|recall|bankrupt\w*|layoffs?|CEO|tariffs?)\b", re.I)
MOVE_NEWS_JUNK_RE = re.compile(
    # v66 (19.11.2026, live: SLS -23% next to "Is SELLAS ... Fully Valued As REGAL Trial Success Lifts Expectations?"):
    # valuation pieces never explain a move. "valued at $4.5bn" (a deal) is kept.
    r"price prediction|stock prediction|forecast \d{4}|\bform 4\b|\b13[dfg]\b|gf score|\b(under|over)valued\b|"
    r"\b(fully|fairly) valued\b|\bvaluation (check|after|following|update)\b|\bassessing\b.*\bvaluation\b|"
    r"\bsince (january|february|march|april|may|june|july|august|september|october|november|december|\d{4})\b|"
    r"\bschedules?\b|to report|will report|to announce|conference call|webcast|presented|to present|annual meeting|"
    r"dividend|technical analysis|should you buy|is it time|stocks? to (buy|watch)", re.I)


def move_headline_ok(title: str) -> bool:
    return bool(title) and bool(MOVE_NEWS_WORDS_RE.search(title)) and not MOVE_NEWS_JUNK_RE.search(title)
MOVE_NEWS_MAX_AGE_H = 30
MOVE_REASONS_TTL = 30 * 60
_move_reasons_cache = {"ts": 0.0, "data": None, "key": None}
_move_reasons_lock = threading.Lock()


def _atr_pct_before_today(hist: pd.DataFrame, today) -> Optional[float]:
    """ATR % of the sessions before `today` (a running session is not a normal day yet)."""
    if hist is None or hist.empty:
        return None
    h = hist[[d.date() < today for d in hist.index]] if len(hist) else hist
    return _compute_atr_pct(h.dropna(subset=["High", "Low", "Close"]))


def move_size_word(ratio: Optional[float]) -> Optional[str]:
    """normal (< 1.5 ATR), large (1.5-3), rare (3+)."""
    if ratio is None:
        return None
    return "normal" if ratio < 1.5 else "large" if ratio < 3 else "rare"


def _build_move_reasons(movers: list) -> dict:
    today = dt.now(_EM_NY).date()
    tickers = [m["ticker"] for m in movers if m.get("ticker") and m.get("change_pct") is not None][:20]
    out = {t: {"atr_pct": None, "ratio": None, "size": None, "news": None} for t in tickers}
    if not tickers:
        return out
    try:
        df = yf.download(tickers, period="3mo", interval="1d", group_by="ticker", auto_adjust=False,
                         progress=False, threads=False)
        for m in movers:
            t = m.get("ticker")
            if t not in out:
                continue
            try:
                h = df[t] if isinstance(df.columns, pd.MultiIndex) else df
            except KeyError:
                continue
            atr = _atr_pct_before_today(h, today)
            if atr:
                ratio = round(abs(float(m["change_pct"])) / atr, 1)
                out[t].update(atr_pct=atr, ratio=ratio, size=move_size_word(ratio))
    except Exception as e:  # noqa: BLE001
        print(f"[warn] move-reasons: ATR download failed: {type(e).__name__}: {e}")

    # v61b: only a move that is big FOR THIS STOCK (1.5 ATR and more) gets a headline — a usual move needs none, and
    # it saves Google searches
    big = [m for m in movers if m.get("ticker") in out and abs(float(m.get("change_pct") or 0)) >= MOVE_NEWS_MIN_PCT
           and out[m["ticker"]]["size"] in ("large", "rare")][:MOVE_NEWS_MAX]
    cutoff = time.time() - MOVE_NEWS_MAX_AGE_H * 3600

    def headline(m):
        try:
            for it in _stock_news_raw(m["ticker"], name_hint=m.get("name")):
                if _news_ts(it.get("published")) >= cutoff and move_headline_ok(it.get("title", "")):
                    return m["ticker"], it
        except Exception as e:  # noqa: BLE001
            print(f"[warn] move-reasons: news for {m['ticker']}: {type(e).__name__}: {e}")
        return m["ticker"], None

    with ThreadPoolExecutor(max_workers=4) as ex:
        for t, it in ex.map(headline, big):
            if it:
                he = _translate_headline_free(it["title"])
                out[t]["news"] = {"title_en": it["title"], "title_he": he if he and he != it["title"] else None,
                                  "publisher": it.get("publisher"), "link": it.get("link"), "site": it.get("site"),
                                  "published": it.get("published")}
    return out


def _move_reasons_ttl() -> int:
    now = dt.now(_EM_NY)
    trading = now.weekday() < 5 and 4 <= now.hour < 20        # pre-market to after-hours
    return MOVE_REASONS_TTL if trading else 3 * 3600


@app.get("/api/move-reasons")
def move_reasons():
    """v61: ATR context + a recent headline for the stocks of the movers list (see _build_move_reasons)."""
    movers = _movers_cache.get("data") or []
    key = tuple((m.get("ticker"), m.get("session")) for m in movers[:20])
    c = _move_reasons_cache
    if c["data"] is not None and time.time() - c["ts"] < _move_reasons_ttl() and (c["key"] == key or not movers):
        return c["data"]
    if not movers:
        return {"items": {}, "as_of": None}
    if c["data"] is not None and time.time() - c["ts"] < MOVE_REASONS_STALE_MAX:
        # v99 (live.speed 20.12: a visitor waited 12.7 s for the rebuild): the copy we have is served at once and the
        # new one is built in the background — one at a time, at most one per 5 minutes when the list changed
        have = c["data"]                           # taken before the thread starts: a fast rebuild must not race the answer
        if time.time() - max(c["ts"], _move_reasons_bg["tried"]) >= 5 * 60 and not _move_reasons_bg["on"]:
            _move_reasons_bg.update(on=True, tried=time.time())
            ctx = contextvars.copy_context()
            threading.Thread(target=lambda: ctx.run(_move_reasons_rebuild, movers, key), daemon=True).start()
        return have
    with _move_reasons_lock:                       # nothing to serve yet (first visitor after a restart): wait
        if c["data"] is not None and c["key"] == key and time.time() - c["ts"] < _move_reasons_ttl():
            return c["data"]
        data = {"items": _build_move_reasons(movers), "as_of": dt.now(timezone.utc).isoformat()}
        c.update(ts=time.time(), data=data, key=key)
        return data


MOVE_REASONS_STALE_MAX = 6 * 3600
_move_reasons_bg = {"on": False, "tried": 0.0}


def _move_reasons_rebuild(movers, key):
    try:
        with _move_reasons_lock:
            data = {"items": _build_move_reasons(movers), "as_of": dt.now(timezone.utc).isoformat()}
            _move_reasons_cache.update(ts=time.time(), data=data, key=key)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] move-reasons: background rebuild failed: {type(e).__name__}: {e}")
    finally:
        _move_reasons_bg["on"] = False


@app.get("/api/market-movers")
@_cached_answer(ttl_sec=MOVERS_CACHE_TTL_SEC, max_keys=8)      # v34: also one Yahoo fetch at a time when the copy runs out
def market_movers(limit: int = Query(default=15, ge=1, le=50)):
    now = time.time()
    if _movers_cache["data"] is not None and (now - _movers_cache["ts"]) < MOVERS_CACHE_TTL_SEC:
        return _movers_cache["data"][:limit]

    executor = ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(_fetch_market_movers, 50)
        result = future.result(timeout=15)

        if result and len(result) >= MOVERS_MIN_QUALITY:
            _movers_cache["data"] = result
            _movers_cache["ts"] = now
            return result[:limit]

        # Degraded/partial result (Yahoo screener likely throttled) — don't let
        # it clobber a previously-good cache; keep serving the last solid list
        # if we have one.
        if result:
            print(f"[warn] market-movers: got only {len(result)} results (< {MOVERS_MIN_QUALITY}), "
                  f"treating as degraded and falling back")
        else:
            print("[warn] market-movers: whole-market screener returned nothing at all "
                  "(Yahoo likely blocking/throttling this endpoint from this IP) — falling back")

        if _movers_cache["data"] is not None:
            return _movers_cache["data"][:limit]

        # No cache to fall back on either — try our own universe as a last resort
        # before giving up, so the strip isn't empty just because the whole-market
        # screener is unavailable.
        fallback = _fetch_fallback_movers_from_db(limit)
        if fallback:
            print(f"[info] market-movers: serving {len(fallback)} results from the universe_movers fallback")
            return fallback
        return result or []
    except FutureTimeoutError:
        if _movers_cache["data"] is not None:
            return _movers_cache["data"][:limit]  # serve stale cache rather than failing outright
        fallback = _fetch_fallback_movers_from_db(limit)
        if fallback:
            return fallback
        raise HTTPException(status_code=504, detail="תם הזמן לשליפת המניות הכי זזות בשוק")
    except Exception as e:
        if _movers_cache["data"] is not None:
            return _movers_cache["data"][:limit]
        fallback = _fetch_fallback_movers_from_db(limit)
        if fallback:
            return fallback
        raise HTTPException(status_code=502, detail="שגיאה בשליפת נתוני שוק")
    finally:
        executor.shutdown(wait=False)


# ------------------------------------------------------------------
# Sector performance (Koyfin-style "US Sectors" view): the 11 SPDR
# sector ETFs, with today's 1D % change for the table and a normalized
# (rebased-to-0%) daily close series per ETF for the comparison chart.
# Cached per-period since a full multi-ticker history download is a
# heavier call than a single quote.
# ------------------------------------------------------------------

SECTOR_ETFS = {
    "XLY": "Cons. Discretionary", "XLP": "Cons. Staples", "XLE": "Energy",
    "XLF": "Financials", "XLV": "Health Care", "XLI": "Industrials",
    "XLB": "Materials", "XLRE": "Real Estate", "XLK": "Technology",
    "XLC": "Communications", "XLU": "Utilities",
}

SECTOR_PERIOD_MAP = {"1M": "1mo", "3M": "3mo", "YTD": "ytd", "1Y": "1y"}
SECTOR_CACHE_TTL_SEC = 600  # sector prices move much slower than individual movers
_sector_cache: dict = {}  # period -> {"data": ..., "ts": ...}


def _fetch_sector_performance(period: str) -> dict:
    # NOTE: this used to be a single batched yf.download(tickers, ...) call.
    # That's a different code path than yf.Ticker(x).history(), which is the
    # one already confirmed to work reliably from Railway's IP (see the note
    # above the fundamentals section) — the batched/threaded multi-ticker
    # download appears to be more prone to getting throttled by Yahoo, and
    # since it's all-or-nothing, ANY hiccup meant zero sector data and the
    # frontend stuck on "couldn't load sector data" with nothing to show.
    # Looping over individual, proven-reliable single-ticker calls means one
    # ETF failing doesn't take down the other 10.
    # v115: six at a time, like the 1D / 1W tabs (one after another kept the visitor waiting for 11 answers)
    per_ticker_closes = {}
    all_dates_set = set()
    pool = ThreadPoolExecutor(max_workers=6)
    try:
        futures = {t: pool.submit(_period_closes, yf.Ticker(t), period) for t in SECTOR_ETFS}
    finally:
        pool.shutdown(wait=False)
    for ticker, name in SECTOR_ETFS.items():
        try:
            closes = futures[ticker].result(timeout=30)
        except Exception as e:
            print(f"[warn] sector fetch failed for {ticker}: {type(e).__name__}: {e}")
            continue
        if closes.empty:
            continue
        closes_by_date = {d.strftime("%Y-%m-%d"): float(v) for d, v in closes.items()}
        per_ticker_closes[ticker] = (name, closes_by_date)
        all_dates_set.update(closes_by_date.keys())

    if not per_ticker_closes:
        raise RuntimeError("no sector ETF data could be fetched (all 11 tickers failed)")

    all_dates = sorted(all_dates_set)
    series = []
    table = []

    for ticker, (name, closes_by_date) in per_ticker_closes.items():
        base = next(iter(closes_by_date.values()))
        last_val = None
        normalized = []
        for d in all_dates:
            if d in closes_by_date:
                last_val = closes_by_date[d]
            normalized.append(round((last_val / base - 1) * 100, 2) if last_val is not None else None)
        series.append({"ticker": ticker, "name": name, "values": normalized})

        values_list = list(closes_by_date.values())
        latest_close = values_list[-1]
        prev_close = values_list[-2] if len(values_list) >= 2 else latest_close
        day_chg = round((latest_close / prev_close - 1) * 100, 2) if prev_close else 0.0
        table.append({
            "ticker": ticker, "name": name,
            "price": round(latest_close, 2),
            "change_pct": day_chg,
            "period_change_pct": normalized[-1] if normalized else 0.0,
        })

    table.sort(key=lambda r: r["change_pct"], reverse=True)
    return {"period": period, "dates": all_dates, "series": series, "table": table}


# v79c (owner, 26.11.2026): the sectors by the day and by the week too. "1D" = the last session in 5-minute steps against
# the close before it; "1W" = from Monday's open (the week of the last session) to now in 30-minute steps, against the last
# close before that Monday — not 7 days back. The 11 ETFs are asked together, from Yahoo only (no database).
INTRADAY_SECTOR_STEP = {"1D": "5m", "1W": "30m"}


def _sector_bars(ticker: str, interval: str):
    """(daily closes {date: close}, [(New York time, price)] of the last 5 sessions) of one ETF; regular hours only."""
    tk = yf.Ticker(ticker)
    daily = tk.history(period="1mo", interval="1d", auto_adjust=False)["Close"].dropna()
    intra = tk.history(period="5d", interval=interval, auto_adjust=False)["Close"].dropna()
    idx = pd.DatetimeIndex(intra.index)
    idx = idx.tz_convert(_EM_NY) if idx.tz is not None else idx.tz_localize("UTC").tz_convert(_EM_NY)
    return ({pd.Timestamp(d).date(): float(v) for d, v in daily.items()},
            [(t.to_pydatetime(), float(v)) for t, v in zip(idx, intra.values)])


def sector_window(period: str, daily: dict, bars: list):
    """The stretch a 1D / 1W line covers and the close it is measured against: (first day, base close, last session day)."""
    if not bars:
        return None
    session = bars[-1][0].date()
    first = session if period == "1D" else session - timedelta(days=session.weekday())
    before = [d for d in daily if d < first]
    if not before:
        return None
    return first, daily[max(before)], session


def _fetch_sector_intraday(period: str) -> dict:
    pool = ThreadPoolExecutor(max_workers=6)
    try:
        futures = {t: pool.submit(_sector_bars, t, INTRADAY_SECTOR_STEP[period]) for t in SECTOR_ETFS}
        got = {}
        for t, f in futures.items():
            try:
                got[t] = f.result(timeout=30)
            except Exception as e:  # noqa: BLE001 — one ETF failing does not take the other ten down
                print(f"[warn] sector {period} fetch failed for {t}: {type(e).__name__}: {e}")
    finally:
        pool.shutdown(wait=False)
    per, stamps = {}, set()
    for t, (daily, bars) in got.items():
        w = sector_window(period, daily, bars)
        if not w:
            continue
        first, base, session = w
        pts = [(when, v) for when, v in bars if first <= when.date() <= session]
        if not pts or not base:
            continue
        prev = [d for d in daily if d < session]
        prev_close = daily[max(prev)] if prev else base
        per[t] = (base, prev_close, pts, first, session)
        stamps.update(int(when.timestamp()) for when, _ in pts)
    if not per:
        raise RuntimeError(f"no sector ETF data for {period}")
    order = sorted(stamps)
    series, table = [], []
    for t, (base, prev_close, pts, first, session) in per.items():
        by = {int(when.timestamp()): v for when, v in pts}
        last, values = None, []
        for s in order:
            last = by.get(s, last)
            values.append(round((last / base - 1) * 100, 2) if last is not None else None)
        series.append({"ticker": t, "name": SECTOR_ETFS[t], "values": values})
        price = pts[-1][1]
        table.append({"ticker": t, "name": SECTOR_ETFS[t], "price": round(price, 2),
                      "change_pct": round((price / prev_close - 1) * 100, 2) if prev_close else 0.0,
                      "period_change_pct": round((price / base - 1) * 100, 2)})
    table.sort(key=lambda r: r["period_change_pct"], reverse=True)
    any_t = next(iter(per.values()))
    return {"period": period, "intraday": True, "stamps": order,
            "dates": [dt.fromtimestamp(s, _EM_NY).strftime("%Y-%m-%d %H:%M") for s in order],
            "since": any_t[3].isoformat(), "session_day": any_t[4].isoformat(), "series": series, "table": table}


_heatmap_last: dict = {}     # index -> (time of the newest prices, when read, the answer)


@app.get("/api/heatmap")
@_cached_answer(max_keys=4)
def get_heatmap(index: str = Query(default="sp500", pattern="^(sp500|nasdaq100)$")):
    """Index heatmap data (ticker + today's % change + market cap, for
    treemap tile sizing) for the Market Pulse page. Reuses
    universe_movers — already populated by every scan run with the whole
    universe's daily change and market cap, tagged by index membership —
    so this needs zero extra yfinance calls of its own.

    Also attaches each ticker's GICS sector (from the same CSV-sourced
    S&P 500 info map used for sector-comparison — no extra API calls),
    so the frontend can group the treemap by sector like TradingView's
    heatmap. Nasdaq-100 names not in that S&P 500 list (or without a
    resolvable sector) fall back to an "Other" bucket rather than being
    dropped from the map.
    """
    column = "in_sp500" if index == "sp500" else "in_nasdaq100"
    with db_cursor(dict_cursor=True) as (conn, cur):
        # v36: 500 rows from the database, and no new prices at night or on a weekend: read again only after new ones (see get_stocks)
        cur.execute("SELECT MAX(timestamp) AS t FROM universe_movers")
        newest = cur.fetchone()["t"]
        prev = _heatmap_last.get(index)
        if prev and prev[0] == newest and time.time() - prev[1] < STOCKS_REREAD_SEC:
            return prev[2]
        cur.execute(
            f"""
            SELECT ticker, change_pct, close_price, market_cap, timestamp
            FROM universe_movers
            WHERE {column} = TRUE AND change_pct IS NOT NULL AND change_pct <> 'NaN'
              AND timestamp >= (SELECT MAX(timestamp) FROM universe_movers) - make_interval(days => %s)
            ORDER BY change_pct DESC
            """,
            (MOVERS_MAX_AGE_DAYS,),
        )
        rows = cur.fetchall()
    info_map = get_sp500_info_map()
    stocks = []
    for r in rows:
        d = dict(r)
        sector = info_map.get(d["ticker"], {}).get("sector")
        d["sector"] = sector or "Other"
        stocks.append(d)
    answer = {"index": index, "count": len(stocks), "stocks": stocks}
    _heatmap_last[index] = (newest, time.time(), answer)
    return answer


_EARNINGS_COLUMNS = """ticker, report_date, session, market_cap, eps_estimate, eps_actual, surprise_pct,
                       revenue_estimate, revenue_actual, revenue_surprise_pct, implied_move_pct, implied_move_expiry,
                       company_name, eps_from_release"""
_earnings_last: dict = {"fingerprint": None, "answer": None}
# v38c: a quarter's revenue above 10 times the company's whole market value is in another currency (Yahoo gives Honda's in yen:
# the site showed "$5,816B"), and 0 = no analyst estimate at all. Both are shown as empty. TWIN of pipeline_a_scanner.REV_MCAP_MAX.
_REV_MCAP_MAX = 10


def _usable_revenue(value, market_cap):
    if value is None or value <= 0:
        return None
    return None if market_cap and value > _REV_MCAP_MAX * market_cap else value


@app.get("/api/earnings-calendar")
@_cached_answer(ttl_sec=120, max_keys=1)     # results arrive every 5 minutes in the report hours (the database is awake then)
def get_earnings_calendar():
    """This week's earnings calendar — deliberately notable-names-only
    (the scanner keeps just the top ~40 by market cap among tickers
    reporting in the window; see update_earnings_calendar in
    pipeline_a_scanner.py), similar to the popular "Earnings Whispers"
    weekly roundup rather than a wall of every ticker reporting. Once a
    company has actually reported, eps_actual/surprise_pct are populated
    (one extra yfinance call per notable ticker only — not the whole
    universe) so beat/miss results show up here too, not just the date."""
    with db_cursor(dict_cursor=True) as (conn, cur):
        # v36: the table can be asked for every 2 minutes (the site refreshes it on screen) and ~50 KB comes back. The database
        # first answers with a 32-letter summary of those columns, and the rows are read only when it changed.
        cur.execute(f"""SELECT md5(string_agg(t::text, ',' ORDER BY t::text)) AS fp
                        FROM (SELECT {_EARNINGS_COLUMNS} FROM earnings_calendar) t""")
        fingerprint = cur.fetchone()["fp"]
        if _earnings_last["answer"] is not None and _earnings_last["fingerprint"] == fingerprint:
            return _earnings_last["answer"]
        cur.execute(f"SELECT {_EARNINGS_COLUMNS} FROM earnings_calendar ORDER BY report_date ASC, market_cap DESC")
        rows = cur.fetchall()
    info_map = get_sp500_info_map()
    items = []
    for r in rows:
        d = dict(r)
        d["report_date"] = d["report_date"].isoformat() if d["report_date"] else None
        d["implied_move_expiry"] = d["implied_move_expiry"].isoformat() if d.get("implied_move_expiry") else None
        d["name"] = info_map.get(d["ticker"], {}).get("name") or d.pop("company_name", None)   # v27: non-S&P names
        d.pop("company_name", None)
        for k in ("revenue_estimate", "revenue_actual"):
            d[k] = _usable_revenue(d[k], d.get("market_cap"))
        if d["revenue_estimate"] is None or d["revenue_actual"] is None:
            d["revenue_surprise_pct"] = None
        # v33: revenue alone counts — it was stored but hidden until Yahoo listed the EPS, hours later
        d["reported"] = d["eps_actual"] is not None or d["revenue_actual"] is not None
        items.append(d)
    answer = {"count": len(items), "items": items}
    _earnings_last.update(fingerprint=fingerprint, answer=answer)
    return answer


# ------------------------------------------------------------------
# Economic calendar ("Upcoming Market Events"). All provider logic lives in
# econ_calendar.py — this endpoint only exposes its uniform event structure,
# so swapping a data provider never touches the API contract or the UI.
# ------------------------------------------------------------------

@app.get("/api/econ-calendar")
def get_econ_calendar(days: int = Query(21, ge=1, le=60), limit: int = Query(14, ge=1, le=40),
                      month: Optional[str] = Query(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")):
    """Upcoming (and just-released) US macro events: date/time (ET + UTC),
    impact, forecast / previous / actual, surprise vs forecast, short
    explanation and 'what it affects'. Never 500s: a provider failure just
    leaves fields empty and is reported in meta.providers."""
    try:
        if month:   # monthly calendar view: every event of that month
            return econ_calendar.build_month(get_conn, int(month[:4]), int(month[5:7]))
        return econ_calendar.build_calendar(get_conn, days=days, limit=limit)
    except Exception as e:
        print(f"[error] econ-calendar failed: {e}")
        return {"events": [], "meta": {"error": "calendar temporarily unavailable"}}


# ---- v61 (owner, 17.11.2026): "what happened the previous times" — the S&P 500 on the day of each past release ----
# A fact, not a forecast: for CPI / jobs report / PPI / PCE / Fed decision, how much the S&P 500 moved on the release day
# (close vs the previous close: the releases come out at 08:30 before the open, the Fed at 14:00 inside the session), next
# to an ordinary day of the same period. The release days: econ_calendar.RELEASE_HISTORY (official pages) + the static
# schedules. The index: Yahoo's daily history (works from Render). Built once a day in memory: no database at all.
EVENT_HISTORY_MAX = 24          # the last 24 releases (about two years of a monthly one)
EVENT_HISTORY_MIN = 8           # fewer = nothing is shown
_event_history_cache = {"day": None, "data": None, "ts": 0.0}
_event_history_lock = threading.Lock()


def _event_stats(closes: pd.Series, days: list, max_n: int = EVENT_HISTORY_MAX) -> Optional[dict]:
    """closes = the index's daily closes (date index, completed sessions only); days = release dates (date objects).
    -> {n, avg_abs, normal_abs, up, down, avg, last: [[date, pct] x3]} or None when too few releases have a move."""
    pct = closes.pct_change() * 100
    by_day = {d.date() if hasattr(d, "date") else d: v for d, v in pct.items()}
    moves = [(d, by_day[d]) for d in days if d in by_day and pd.notna(by_day[d])][-max_n:]
    if len(moves) < EVENT_HISTORY_MIN:
        return None
    start = moves[0][0]
    event_days = set(days)
    normal = [abs(v) for d, v in by_day.items() if d >= start and d not in event_days and pd.notna(v)]
    if len(normal) < 20:
        return None
    vals = [v for _, v in moves]
    return {"n": len(moves), "since": start.isoformat(),
            "avg_abs": round(sum(abs(v) for v in vals) / len(vals), 2),
            "normal_abs": round(sum(normal) / len(normal), 2),
            "up": sum(1 for v in vals if v > 0), "down": sum(1 for v in vals if v < 0),
            "avg": round(sum(vals) / len(vals), 2),
            "biggest": round(max(vals, key=abs), 2),
            "last": [[d.isoformat(), round(v, 2)] for d, v in reversed(moves[-3:])]}


def _build_event_history() -> dict:
    hist = yf.Ticker("^GSPC").history(period="3y", interval="1d", auto_adjust=False)
    closes = hist["Close"].dropna()
    closes.index = [d.date() for d in closes.index]
    now_et = dt.now(_EM_NY)
    # today's bar is not a closed day before the close (the same rule as the earnings moves)
    if len(closes) and closes.index[-1] == now_et.date() and (now_et.hour, now_et.minute) < (16, 5):
        closes = closes.iloc[:-1]
    until = closes.index[-1] if len(closes) else now_et.date()
    out = {}
    for kind in ("cpi", "nfp", "ppi", "pce", "fomc"):
        s = _event_stats(closes, econ_calendar.past_release_dates(kind, until))
        if s:
            out[kind] = s
    return {"index": "S&P 500", "as_of": until.isoformat(), "kinds": out, "types": econ_calendar.HISTORY_KIND}


@app.get("/api/event-history")
def event_history():
    """v61: per release kind, the S&P 500's move on the release day vs an ordinary day (see _event_stats). No database."""
    today = dt.now(_EM_NY).date().isoformat()
    c = _event_history_cache
    fresh = c["data"] is not None and c["day"] == today and (time.time() - c["ts"] < 3 * 3600)
    if fresh:
        return c["data"]
    with _event_history_lock:
        if c["data"] is not None and c["day"] == today and (time.time() - c["ts"] < 3 * 3600):
            return c["data"]
        try:
            data = _build_event_history()
            c.update(day=today, data=data, ts=time.time())
        except Exception as e:  # noqa: BLE001
            print(f"[warn] event-history: {type(e).__name__}: {e}")
            if c["data"] is None:
                raise HTTPException(status_code=503, detail="event history unavailable")
            c["ts"] = time.time() - 2 * 3600        # try again in an hour
    return c["data"]


@app.get("/api/econ-calendar/debug", dependencies=[Depends(require_admin)])
def get_econ_calendar_debug():
    """Provider health + forecast-provider titles we could not map to a supported event
    (add an alias in econ_calendar.CATALOG[...]['ff'] if one is a missing event)."""
    return econ_calendar.debug_info()


# ------------------------------------------------------------------
# Fear & Greed Index — the real CNN number, via the same unofficial JSON
# endpoint CNN's own website widget calls (no official public API exists
# for this; this endpoint is widely used by independent trackers/bots for
# exactly that reason). Since it's undocumented, it could change or get
# blocked without notice — cached for an hour, and on failure this serves
# the last successfully-fetched value rather than nothing, so a temporary
# hiccup upstream doesn't blank out the page.
# ------------------------------------------------------------------

_fear_greed_cache = {"data": None, "ts": 0}
FEAR_GREED_CACHE_TTL = 3600  # 1 hour — this index doesn't move faster than that anyway
# v115: a source that did not answer is asked again only after this long; until then the last good copy is served at once
# (every visitor waited for its timeout: 10 s here, 40 s for the sectors)
SOURCE_DOWN_PAUSE_SEC = 240

FEAR_GREED_COMPONENT_KEYS = [
    "market_momentum_sp500", "market_momentum_sp125",
    "stock_price_strength", "stock_price_breadth",
    "put_call_options", "market_volatility_vix", "market_volatility_vix_50",
    "junk_bond_demand", "safe_haven_demand",
]

@app.get("/api/fear-greed")
def get_fear_greed():
    now = time.time()
    if _fear_greed_cache["data"] and (now - _fear_greed_cache["ts"]) < FEAR_GREED_CACHE_TTL:
        return _fear_greed_cache["data"]

    try:
        resp = requests.get(
            "https://production.dataviz.cnn.io/index/fearandgreed/graphdata",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            timeout=10,
        )
        resp.raise_for_status()
        raw = resp.json()
        main = raw.get("fear_and_greed", {})
        result = {
            "score": main.get("score"),
            "rating": main.get("rating"),
            "previous_close": main.get("previous_close"),
            "previous_1_week": main.get("previous_1_week"),
            "previous_1_month": main.get("previous_1_month"),
            "previous_1_year": main.get("previous_1_year"),
            "components": {},
            "source": "cnn",
        }
        for key in FEAR_GREED_COMPONENT_KEYS:
            comp = raw.get(key)
            if isinstance(comp, dict) and comp.get("score") is not None:
                result["components"][key] = {"score": comp.get("score"), "rating": comp.get("rating")}
        if result["score"] is None:
            raise ValueError("CNN response didn't include a score — endpoint shape may have changed")
        _fear_greed_cache["data"] = result
        _fear_greed_cache["ts"] = now
        return result
    except Exception as e:
        print(f"[warn] CNN Fear & Greed fetch failed: {e}")
        if _fear_greed_cache["data"]:
            _fear_greed_cache["ts"] = time.time() - FEAR_GREED_CACHE_TTL + SOURCE_DOWN_PAUSE_SEC
            return _fear_greed_cache["data"]  # serve the last good value rather than nothing
        raise HTTPException(status_code=502, detail="Fear & Greed index temporarily unavailable")



# ------------------------------------------------------------------
# Market ticker strip — the thin "is the market red or green today"
# bar pinned near the top of the page. Deliberately just a handful of
# instruments (indices + VIX + the two majority cryptos + gold), each
# needing only 2 daily closes to compute a %-change — cheap enough to
# refetch every call, but still cached briefly so the frontend's
# polling doesn't hammer Yahoo from Render's shared IP.
# ------------------------------------------------------------------

MARKET_TICKER_SYMBOLS = [
    {"symbol": "^GSPC",  "name_he": "S&P 500",   "name_en": "S&P 500"},
    {"symbol": "^IXIC",  "name_he": "נאסד\"ק",    "name_en": "Nasdaq"},
    {"symbol": "^DJI",   "name_he": "דאו ג'ונס",  "name_en": "Dow Jones"},
    {"symbol": "^VIX",   "name_he": "VIX",        "name_en": "VIX"},
    {"symbol": "BTC-USD","name_he": "ביטקוין",     "name_en": "Bitcoin"},
    {"symbol": "ETH-USD","name_he": "את'ריום",     "name_en": "Ethereum"},
    {"symbol": "GC=F",   "name_he": "זהב",         "name_en": "Gold"},
]

_market_ticker_cache = {"data": None, "ts": 0}
MARKET_TICKER_CACHE_TTL = 90  # seconds — this doesn't need to be live-live, just "not stale"


def _market_ticker_quote(entry: dict) -> Optional[dict]:
    sym = entry["symbol"]
    try:
        if sym in FUTURES_ROOTS:                       # v102: gold, inside one contract
            closes = _futures_closes(sym)
        else:
            hist = yf.Ticker(sym).history(period="5d", interval="1d")
            closes = hist["Close"].dropna() if hist is not None and not hist.empty else None
        if closes is None or len(closes) < 2:
            return None
        last = float(closes.iloc[-1])
        prev = float(closes.iloc[-2])
        if prev == 0:
            return None
        change = last - prev
        return {
            "symbol": sym,
            "name_he": entry["name_he"],
            "name_en": entry["name_en"],
            "price": round(last, 2),
            "change_points": round(change, 2),
            "change_pct": round(change / prev * 100, 2),
        }
    except Exception as e:
        print(f"[warn] market-ticker: failed to fetch {sym}: {e}")
        return None


def _fetch_market_ticker_quotes() -> list:
    # v99c: the 7 symbols together (were one after another: 3-7 s on every page load)
    with ThreadPoolExecutor(max_workers=4) as pool:
        return [q for q in pool.map(_market_ticker_quote, MARKET_TICKER_SYMBOLS) if q]


MARKET_TICKER_STALE_MAX = 30 * 60
_market_ticker_bg = {"on": False}


def _market_ticker_refresh():
    try:
        items = _fetch_market_ticker_quotes()
        if items:
            _market_ticker_cache.update(data=items, ts=time.time())
    except Exception as e:  # noqa: BLE001
        print(f"[warn] market-ticker: background refresh failed: {type(e).__name__}: {e}")
    finally:
        _market_ticker_bg["on"] = False


@app.get("/api/market-ticker")
@_cached_answer(ttl_sec=MARKET_TICKER_CACHE_TTL, max_keys=1)   # v34: also one Yahoo fetch at a time when the copy runs out
def get_market_ticker():
    now = time.time()
    have = _market_ticker_cache["data"]
    if have and (now - _market_ticker_cache["ts"]) < MARKET_TICKER_CACHE_TTL:
        return {"items": have}
    if have and (now - _market_ticker_cache["ts"]) < MARKET_TICKER_STALE_MAX:
        # v99c: the strip on top of every page waited 3-7 s for Yahoo — the copy is served, the new one fetched behind it
        if not _market_ticker_bg["on"]:
            _market_ticker_bg["on"] = True
            threading.Thread(target=_market_ticker_refresh, daemon=True).start()
        return {"items": have}

    executor = ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(_fetch_market_ticker_quotes)
        items = future.result(timeout=15)
        if items:
            _market_ticker_cache["data"] = items
            _market_ticker_cache["ts"] = now
            return {"items": items}
        # Nothing fetched this round — serve the last good snapshot rather
        # than blanking out the strip over a transient Yahoo hiccup.
        if _market_ticker_cache["data"]:
            return {"items": _market_ticker_cache["data"]}
        return {"items": []}
    except FutureTimeoutError:
        if _market_ticker_cache["data"]:
            return {"items": _market_ticker_cache["data"]}
        raise HTTPException(status_code=504, detail="Market ticker fetch timed out")
    except Exception as e:
        if _market_ticker_cache["data"]:
            return {"items": _market_ticker_cache["data"]}
        raise HTTPException(status_code=502, detail="Market ticker fetch failed")
    finally:
        executor.shutdown(wait=False)


# ------------------------------------------------------------------
# Daily news digest — deliberately NOT an AI summary (see CLAUDE.md:
# AI classification/summarization is on hold until this becomes more
# than a personal free-tier project). Instead: pull the last N hours
# from macro_news and surface what actually matters — every Critical
# item, plus one representative (most recent) High-impact story per
# category so the digest reads as "what happened across the board"
# rather than five CPI stories crowding out everything else. Same
# response shape can absorb a real AI-written summary later without
# the frontend needing to change.
# ------------------------------------------------------------------

DIGEST_DEFAULT_TODAY_MIN = 15   # fewer headlines than this today -> open on the previous (complete) day


def _digest_ai_for_day(conn, day):
    """The stored AI digest of one day (running summary, or the final one for a finished day) or None."""
    import ai_digest as aid
    cur = conn.cursor()
    cur.execute("SELECT updated_at, model, payload, last_item_id, is_final FROM ai_daily_digests WHERE day = %s", (day,))
    row = cur.fetchone()
    cur.close()
    if not row:
        return None
    ai = json.loads(row[2])
    ai["generated_at"] = row[0].isoformat()
    ai["model"] = row[1]
    ai["is_final"] = bool(row[4])
    ai["is_today"] = (day == aid.today_local())
    ai.setdefault("covers_to", row[0].isoformat())
    ai["new_since"] = None
    if not row[4] and row[3] is not None:
        try:                                                       # headlines of that day that arrived after the last update
            start, end = aid.day_bounds(day)
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM macro_news WHERE id > %s AND timestamp >= %s AND timestamp < %s", (row[3], start, end))
            ai["new_since"] = int(cur.fetchone()[0])
            cur.close()
        except Exception:
            pass
    return ai


DIGEST_TOP_N = 6
DIGEST_MAX_DAYS_BACK = 60        # = the most that /api/daily-digest/days lists


@app.get("/api/daily-digest")
def get_daily_digest_endpoint(day: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")):
    # v50: `top_n` (1-15, never sent by the site) multiplied the answers kept per day by 15, and any past date was read from
    # the database (~1,000 rows a day). Now: one answer per day, and only the days the site can list.
    if day:
        import ai_digest as aid
        try:
            d = date.fromisoformat(day)
        except ValueError:
            raise HTTPException(status_code=400, detail="bad day")
        today = aid.today_local()
        if d > today:
            raise HTTPException(status_code=400, detail="day is in the future")
        if (today - d).days > DIGEST_MAX_DAYS_BACK:
            raise HTTPException(status_code=404, detail="no summary for this day")
    return get_daily_digest(day)


@_cached_answer(max_keys=70, mark=_digest_refresh_mark)
def get_daily_digest(day: Optional[str] = None, top_n: int = DIGEST_TOP_N):
    """Digest of ONE calendar day (DIGEST_TZ, default US Eastern). No `day` -> today, or yesterday while today is
    still thin. Response: rule-based sections (critical + most-covered topics) + the AI running summary."""
    import ai_digest as aid
    from datetime import date as _date, timedelta as _td
    today = aid.today_local()
    conn = get_conn()
    try:
        if day:
            try:
                d = _date.fromisoformat(day)
            except ValueError:
                raise HTTPException(status_code=400, detail="bad day")
            if d > today:
                raise HTTPException(status_code=400, detail="day is in the future")
        else:
            d = today
            s0, e0 = aid.day_bounds(today)
            c0 = conn.cursor()
            c0.execute("SELECT COUNT(*) FROM macro_news WHERE timestamp >= %s AND timestamp < %s", (s0, e0))
            if int(c0.fetchone()[0]) < DIGEST_DEFAULT_TODAY_MIN:
                d = today - _td(days=1)
            c0.close()
        start, end = aid.day_bounds(d)
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        # v40f: the columns the ranking needs for the whole day, the full rows only for the ~14 headlines shown. SELECT * of
        # ~1,000 rows (bodies in two languages) was ~340 KB per refresh (usage.db 9.11: 3.4 MB a day, second largest)
        cur.execute("""SELECT id, timestamp, category_tag, summary_en, source_name FROM macro_news
                       WHERE timestamp >= %s AND timestamp < %s ORDER BY timestamp DESC""", (start, end))
        rows = [_tidy_news_row(r) for r in cur.fetchall()]        # v34: tidied like the feed (older rows had HTML codes)
        day_events = _key_events(rows, now=max((r["timestamp"] for r in rows), default=None), max_events=8)
        key_ids = {i for e in day_events for i in e["ids"]}
        for r in rows:
            r["impact_level"] = "Critical" if r["id"] in key_ids else "High"
        # "Buzz" ranking — NOT AI: which category had the most separate articles that day (Critical first as the
        # representative story, then the most recent).
        tag_groups: dict = {}
        for r in rows:
            tag_groups.setdefault(r["category_tag"], []).append(r)
        hot_topics = []
        for tag, items in tag_groups.items():
            items_sorted = sorted(items, key=lambda r: r["timestamp"], reverse=True)
            items_sorted.sort(key=lambda r: 0 if r.get("impact_level") == "Critical" else 1)
            hot_topics.append({"tag": tag, "count": len(items), "representative": items_sorted[0]})
        hot_topics.sort(key=lambda h: h["count"], reverse=True)
        hot_topics = hot_topics[:top_n]
        shown = list(dict.fromkeys([e["row"]["id"] for e in day_events] + [h["representative"]["id"] for h in hot_topics]))
        full = {}
        if shown:
            cur.execute("SELECT * FROM macro_news WHERE id = ANY(%s)", (shown,))
            full = {r["id"]: _tidy_news_row(r) for r in cur.fetchall()}
        cur.close()

        def _full(r, level):
            return dict(full.get(r["id"], r), impact_level=level)
        critical = [_full(e["row"], "Critical") for e in day_events]
        for h in hot_topics:
            h["representative"] = _full(h["representative"], h["representative"]["impact_level"])
        try:
            ai_summary = _digest_ai_for_day(conn, d)
        except Exception:
            conn.rollback()
            ai_summary = None
        try:
            ratings = _analyst_ratings_for_day(conn, d)
        except Exception as e:  # noqa: BLE001
            conn.rollback()
            print(f"[warn] analyst ratings skipped: {type(e).__name__}: {e}")
            ratings = None
        try:
            theme_changes = _theme_changes_for_day(conn, d)        # v80d
        except Exception as e:  # noqa: BLE001
            conn.rollback()
            print(f"[warn] theme changes skipped: {type(e).__name__}: {e}")
            theme_changes = None
        try:
            alerts = _breaking_alerts_for_day(conn, start, end)     # v91
        except Exception as e:  # noqa: BLE001 — before the first alert the table does not exist yet
            conn.rollback()
            if "breaking_alerts" not in str(e):
                print(f"[warn] market-moving alerts skipped: {type(e).__name__}: {e}")
            alerts = []
    finally:
        conn.close()
    _mark_market_moving(ai_summary, hot_topics, alerts)

    return {
        "day": d.isoformat(),
        "is_today": d == today,
        "total_items": len(rows),
        "critical": critical,
        "hot_topics": hot_topics,
        "ai_summary": ai_summary,
        "analyst_ratings": ratings,
        "theme_changes": theme_changes,
    }


def _breaking_alerts_for_day(conn, start, end) -> list:
    """v91: the market-moving alerts sent in the summary's day (breaking_alerts, at most 4 a day, ~2 KB)."""
    cur = conn.cursor()
    cur.execute("SELECT key, ticker, titles FROM breaking_alerts WHERE sent_at >= %s AND sent_at < %s", (start, end))
    out = []
    for key, tk, titles in cur.fetchall():
        try:
            t = json.loads(titles or "[]")
        except ValueError:
            t = []
        out.append({"key": key, "ticker": tk, "titles": t if isinstance(t, list) else []})
    cur.close()
    return out


def _mark_market_moving(ai_summary, hot_topics, alerts) -> None:
    """v91 (owner 10.12.2026): `market_moving` True on a summary topic (or, without the AI summary, a most-covered story)
    whose headlines include the story of a market-moving alert sent that day — the site writes "(market-moving)" next to
    it. Only a mark: no section, no button (the owner's choice)."""
    if not alerts:
        return

    def hit(title):
        return any(breaking_news.alert_covers(title, a) for a in alerts)
    for tp in (ai_summary or {}).get("topics") or []:
        if any(hit(s.get("title_en") or "") for s in tp.get("sources") or [] if isinstance(s, dict)):
            tp["market_moving"] = True
    for h in hot_topics or []:
        if hit((h.get("representative") or {}).get("summary_en") or ""):
            h["market_moving"] = True


@app.get("/api/today")
@_cached_answer(ttl_sec=60)         # v94: was 300; it only reads the answer kept above, and the summary changes every half hour
def get_today_line():
    """v43: the two or three sentences on top of the home page ("the market today") — the overview of the daily digest,
    ~1 KB. Taken from the answer /api/daily-digest already keeps in memory, so it adds no database call of its own.
    `is_today` False = the digest shown is still yesterday's (the site says so); available False = no overview to show."""
    try:
        d = get_daily_digest(None)        # the same key the site's own request uses (get_daily_digest_endpoint)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] today line: {type(e).__name__}: {e}")
        return {"available": False}
    ai = d.get("ai_summary") or {}
    if not (ai.get("overview_en") or ai.get("overview_he")):
        return {"available": False, "day": d.get("day")}
    market = ai.get("market") or {}
    return {
        "available": True, "day": d.get("day"), "is_today": bool(d.get("is_today")),
        "overview_he": ai.get("overview_he") or "", "overview_en": ai.get("overview_en") or "",
        "generated_at": ai.get("generated_at"),
        "status": market.get("status"), "session_day": market.get("session_day"), "market_day": market.get("day"),
    }


ANALYST_RATINGS_SHOWN = 12


def _analyst_ratings_for_day(conn, day):
    """v39: the day's rating changes (analyst_ratings.py), the largest companies first, and how many targets alone changed.
    ~2 KB, inside the cached answer of /api/daily-digest. None before the job's first run."""
    cur = conn.cursor()
    try:
        cur.execute("SELECT to_regclass('analyst_ratings') IS NOT NULL")
        if not cur.fetchone()[0]:
            return None
        cur.execute("""SELECT ticker, firm, action, from_grade, to_grade, pt_now, pt_prior FROM analyst_ratings
                       WHERE day = %s AND action IN ('up', 'down', 'init')
                       ORDER BY market_cap DESC NULLS LAST, graded_at LIMIT %s""", (day, ANALYST_RATINGS_SHOWN + 1))
        rows = cur.fetchall()
        cur.execute("""SELECT COUNT(*) FILTER (WHERE action IN ('up', 'down', 'init')),
                              COUNT(*) FILTER (WHERE action NOT IN ('up', 'down', 'init', 'run') AND pt_action IN ('Raises', 'Lowers'))
                       FROM analyst_ratings WHERE day = %s""", (day,))
        n_ratings, n_targets = cur.fetchone()
    finally:
        cur.close()
    changes = [{"ticker": t, "firm": f, "action": a, "from": fg or None, "to": tg or None,
                "target": round(p, 2) if p else None, "prior_target": round(q, 2) if q else None}
               for t, f, a, fg, tg, p, q in rows[:ANALYST_RATINGS_SHOWN]]
    return {"changes": changes, "more": max(0, int(n_ratings) - len(changes)), "target_changes": int(n_targets)}


@app.get("/api/daily-digest/days")
@_cached_answer(max_keys=8)
def get_daily_digest_days(limit: int = Query(default=14, ge=1, le=60)):
    """History: one short card per day that has an AI summary, newest first (overview + topic titles)."""
    out = []
    try:
        conn = get_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT day, updated_at, item_count, is_final, payload FROM ai_daily_digests ORDER BY day DESC LIMIT %s", (limit,))
            for day_, upd, cnt, fin, payload in cur.fetchall():
                p = json.loads(payload)
                out.append({
                    "day": day_.isoformat(), "updated_at": upd.isoformat() if upd else None,
                    "item_count": cnt, "is_final": bool(fin),
                    "overview_en": p.get("overview_en", ""), "overview_he": p.get("overview_he", ""),
                    "topics_en": [t.get("title_en", "") for t in p.get("topics", [])],
                    "topics_he": [t.get("title_he", "") for t in p.get("topics", [])],
                })
            cur.close()
        finally:
            conn.close()
    except Exception:
        out = []
    return {"days": out}


@app.get("/api/sector-performance")
def sector_performance(period: str = Query(default="YTD", pattern="^(1D|1W|1M|3M|YTD|1Y)$")):
    now = time.time()
    cached = _sector_cache.get(period)
    ttl = 300 if period in INTRADAY_SECTOR_STEP else SECTOR_CACHE_TTL_SEC      # v79c: a day's line moves
    if cached and (now - cached["ts"]) < ttl:
        return cached["data"]

    executor = ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(_fetch_sector_intraday if period in INTRADAY_SECTOR_STEP else _fetch_sector_performance, period)
        result = future.result(timeout=40)
        _sector_cache[period] = {"data": result, "ts": now}
        return result
    except FutureTimeoutError:
        if cached:
            cached["ts"] = time.time() - ttl + SOURCE_DOWN_PAUSE_SEC
            return cached["data"]  # serve stale cache rather than failing outright
        raise HTTPException(status_code=504, detail="תם הזמן לשליפת ביצועי הסקטורים")
    except Exception as e:
        print(f"[warn] sector performance {period}: {type(e).__name__}: {e}")
        if cached:
            cached["ts"] = time.time() - ttl + SOURCE_DOWN_PAUSE_SEC
            return cached["data"]
        raise HTTPException(status_code=502, detail="שגיאה בשליפת ביצועי הסקטורים")
    finally:
        executor.shutdown(wait=False)




# ------------------------------------------------------------------
# Fundamentals dashboard (per-stock drawer): quarterly financials,
# net debt, margins, EPS, and a historical P/E band.
#
# Core financial statement data comes from the SEC's own free EDGAR
# XBRL API (data.sec.gov) instead of yfinance's quoteSummary-based
# calls (.info / .quarterly_financials / etc). Those hit the SAME
# Yahoo endpoint class that the market-movers screener does, which is
# the one that appears to be blocked/throttled from Railway's IP —
# unlike .history(), which works reliably and is still used here for
# the P/E band price series. SEC EDGAR is an official US government
# API, free, keyless, and not subject to that same blocking.
#
# Trade-off: SEC has no analyst EPS *estimates* (only actual reported
# figures), so "EPS actual vs estimate" is attempted as a best-effort
# bonus via yfinance and simply omitted if that call is unavailable —
# it never blocks the rest of the section.
# ------------------------------------------------------------------

FUNDAMENTALS_TIMEOUT_SEC = 20  # hard cap so one slow call can't hang a request thread
SEC_HEADERS = {"User-Agent": "SwingDesk-Dashboard admin@swingdesk.app"}  # SEC's fair-use policy
                                                                          # asks automated tools to
                                                                          # send *a* descriptive
                                                                          # User-Agent string — their
                                                                          # servers don't verify it's
                                                                          # real or tied to anyone.
                                                                          # This is a generic made-up
                                                                          # placeholder, not personal
                                                                          # info — nothing to change here.

_cik_cache = {"data": None, "ts": 0.0}
CIK_CACHE_TTL_SEC = 24 * 3600  # ticker->CIK mapping barely changes; refresh once a day


def _get_cik_map() -> dict:
    now = time.time()
    if _cik_cache["data"] is not None and (now - _cik_cache["ts"]) < CIK_CACHE_TTL_SEC:
        return _cik_cache["data"]

    # Render's free tier restarts the process on every sleep/wake cycle
    # (and Neon suspends its own compute after ~5 min idle too), which
    # used to wipe this in-memory cache constantly — every cold visit to
    # fundamentals meant re-downloading SEC's ~1MB company_tickers.json
    # from scratch before anything else could even start. Falling back to
    # our own DB first means a cold container just does one fast SQL
    # query instead of that slow re-fetch.
    try:
        with db_cursor(dict_cursor=True) as (conn, cur):
            cur.execute("SELECT COUNT(*) AS n, MAX(updated_at) AS latest FROM sec_cik_cache")
            row = cur.fetchone()
            if row and row["n"] and row["n"] > 1000 and row["latest"]:
                age_sec = (dt.now(timezone.utc) - row["latest"]).total_seconds()
                if age_sec < CIK_CACHE_TTL_SEC:
                    cur.execute("SELECT ticker, cik10 FROM sec_cik_cache")
                    mapping = {r["ticker"]: r["cik10"] for r in cur.fetchall()}
                    _cik_cache["data"] = mapping
                    _cik_cache["ts"] = now
                    return mapping
    except Exception as e:
        print(f"[warn] sec_cik_cache DB read failed, falling back to SEC fetch: {e}")

    last_error = None
    for attempt in range(3):
        try:
            resp = requests.get("https://www.sec.gov/files/company_tickers.json", headers=SEC_HEADERS, timeout=10)
            resp.raise_for_status()
            raw = resp.json()
            mapping = {row["ticker"].upper(): str(row["cik_str"]).zfill(10) for row in raw.values()}
            _cik_cache["data"] = mapping
            _cik_cache["ts"] = now
            try:
                with db_cursor() as (conn, cur):
                    cur.execute("DELETE FROM sec_cik_cache")
                    psycopg2.extras.execute_values(
                        cur,
                        "INSERT INTO sec_cik_cache (ticker, cik10) VALUES %s",
                        [(t, c) for t, c in mapping.items()],
                    )
                    conn.commit()
            except Exception as e:
                print(f"[warn] sec_cik_cache DB persist failed (non-fatal, will retry SEC fetch next cold start): {e}")
            return mapping
        except Exception as e:
            last_error = e
            print(f"[warn] SEC ticker->CIK map fetch attempt {attempt+1}/3 failed: {type(e).__name__}: {e}")
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
    raise last_error


# v21: the SEC/Yahoo build itself lives in fundamentals.py (shared with the nightly warm-up job,
# fundamentals-refresh.yml — fixed revenue tags, cash-flow quarters and P/E there, HISTORY §27.3טז).
# Here only the caches around it, so a stock page does not wait for a 2-8 MB SEC download:
#   memory (15 min) -> Postgres fundamentals_cache (filled by the warm-up job or an earlier visit; served at once,
#   rebuilt in the background when older than _FUND_DB_STALE_SEC) -> a live build (single-flight, max 2 at once).
# A stored copy's market cap / P/E are re-scaled to the current price on the way out.

def _fund_info_getter(tk, ticker: str) -> dict:
    return _get_info_with_retry(tk, ticker, "fundamentals")   # skipped while .info is blocked (circuit breaker)


def _build_fundamentals(ticker: str) -> dict:
    ticker = _canon_ticker(ticker)
    try:
        cik_map = _get_cik_map()
    except Exception as e:
        print(f"[warn] fundamentals({ticker}): SEC ticker->CIK map fetch failed: {e}")
        cik_map = {}
    data = fundlib.build_fundamentals(ticker, cik_map, info_getter=_fund_info_getter)
    if not cik_map:
        data["sec_unavailable"] = True          # without the map every stock looks like "no SEC data"
    try:
        fundlib.apply_stock_estimates(data, ticker, db_cursor)
    except Exception as e:
        print(f"[warn] fundamentals({ticker}): stock estimates not applied: {type(e).__name__}: {e}")
    return data


_fundamentals_cache = {}  # ticker -> (timestamp, data)
FUNDAMENTALS_CACHE_TTL_SEC = 900           # memory copy of a good result (the stored copy behind it lives longer)
FUNDAMENTALS_NEGATIVE_CACHE_TTL_SEC = 45   # a "no data" result is usually a passing hiccup — retry soon
# stored copy older than this: served, and rebuilt in the background. v87 (owner 9.12.2026, "SNPS's reaction took half a
# minute and then said it could not load"): it was 12 hours, but the nightly warm-up (fundamentals.py, 05:00 ET every day)
# only rebuilds copies older than 18 — so from ~17:00 ET every stock opened started a full SEC build HERE, on Render's
# 0.1 CPU, holding up every other request for many seconds. The warm-up keeps the ~1,500 stocks it covers under ~25 hours
# old; 30 means Render only rebuilds a stock the warm-up missed.
_FUND_DB_STALE_SEC = 30 * 3600
_FUND_DB_MAX_AGE_SEC = 10 * 86400          # older than this: rebuilt first (still the fallback if that fails)
_FUND_PRICE_TTL_SEC = 300


def _is_valid_fundamentals_shape(data: dict) -> bool:
    """Never serve a malformed/partial result from a cache; treat it as a miss."""
    if not isinstance(data, dict):
        return False
    if not data.get("has_fundamentals"):
        return True  # the "no fundamentals for this ticker" shape is valid as-is
    return isinstance(data.get("income_labels"), list)


def _fund_mem_put(ticker: str, data: dict) -> None:
    if len(_fundamentals_cache) > _FUND_CACHE_MAX:
        _fundamentals_cache.clear()          # simple bound instead of LRU bookkeeping
    _fundamentals_cache[ticker] = (time.time(), data)


def _fund_db_load(ticker: str):
    try:
        with db_cursor(dict_cursor=True) as (conn, cur):
            data, age = fundlib.db_load(cur, ticker)
        if data is not None and _is_valid_fundamentals_shape(data) and data.get("has_fundamentals"):
            return data, age
    except Exception as e:
        print(f"[warn] fundamentals_cache read failed for {ticker}: {type(e).__name__}: {e}")
    return None, None


def _fund_db_save(ticker: str, data: dict) -> None:
    try:
        with db_cursor() as (conn, cur):
            fundlib.db_save(cur, ticker, data)
            conn.commit()
    except Exception as e:
        print(f"[warn] fundamentals_cache write failed for {ticker}: {type(e).__name__}: {e}")


def _fund_build_store(ticker: str, old: Optional[dict]) -> dict:
    """Build (at most _FUND_MAX_PARALLEL at once in the whole server), store, memory-cache. A failed or empty
    build never replaces a good stored copy — that copy is served instead."""
    with _fund_build_sem:
        data = _build_fundamentals(ticker)
    if old is not None and (data.get("sec_unavailable") or not data.get("has_fundamentals")):
        print(f"[info] fundamentals({ticker}): new build empty/partial — keeping the stored copy")
        _fund_mem_put(ticker, old)
        return old
    fundlib.carry_over_extras(data, old)
    fundlib.finalize(data)
    _fund_db_save(ticker, data)
    _fund_mem_put(ticker, data)
    return data


def _fund_build_now(ticker: str, old: Optional[dict]) -> dict:
    # v18 memory guard (Render free = 512 MB; "Ran out of memory" on 26.10.2026): a build already running for this
    # ticker is waited for instead of started again.
    with _fund_inflight_lock:
        ev = _fund_inflight.get(ticker)
        owner = ev is None
        if owner:
            ev = _fund_inflight[ticker] = threading.Event()
    if not owner:
        ev.wait(timeout=90)
        done = _fundamentals_cache.get(ticker)
        if done:
            return done[1]
        if old is not None:
            return old
        raise RuntimeError("fundamentals build for this ticker failed in a parallel request")
    try:
        return _fund_build_store(ticker, old)
    except Exception as e:
        if old is None:
            raise
        print(f"[warn] fundamentals({ticker}): rebuild failed ({type(e).__name__}: {e}) — serving the stored copy")
        _fund_mem_put(ticker, old)
        return old
    finally:
        with _fund_inflight_lock:
            _fund_inflight.pop(ticker, None)
        ev.set()


def _fund_refresh_background(ticker: str, old: dict) -> None:
    with _fund_inflight_lock:
        if ticker in _fund_inflight:
            return
        ev = _fund_inflight[ticker] = threading.Event()

    def run():
        try:
            _fund_build_store(ticker, old)
        except Exception as e:
            print(f"[warn] fundamentals({ticker}): background refresh failed: {type(e).__name__}: {e}")
        finally:
            with _fund_inflight_lock:
                _fund_inflight.pop(ticker, None)
            ev.set()

    threading.Thread(target=run, daemon=True).start()


def _get_fundamentals_base(ticker: str) -> dict:
    cached = _fundamentals_cache.get(ticker)
    if cached:
        cached_ts, cached_data = cached
        ttl = FUNDAMENTALS_CACHE_TTL_SEC if cached_data.get("has_fundamentals") else FUNDAMENTALS_NEGATIVE_CACHE_TTL_SEC
        if (time.time() - cached_ts) < ttl and _is_valid_fundamentals_shape(cached_data):
            return cached_data
    old, age = _fund_db_load(ticker)
    if old is not None and age < _FUND_DB_MAX_AGE_SEC:
        _fund_mem_put(ticker, old)
        if age > _FUND_DB_STALE_SEC:
            _fund_refresh_background(ticker, old)
        return old
    return _fund_build_now(ticker, old)


def _fund_live_price(ticker: str) -> Optional[float]:
    hit = _fund_price_cache.get(ticker)
    if hit and time.time() - hit[0] < _FUND_PRICE_TTL_SEC:
        return hit[1]
    ex = ThreadPoolExecutor(max_workers=1)
    try:
        price = ex.submit(fundlib.last_price, ticker).result(timeout=4)
    except Exception:
        price = None
    finally:
        ex.shutdown(wait=False)
    if len(_fund_price_cache) > 2000:
        _fund_price_cache.clear()
    _fund_price_cache[ticker] = (time.time(), price)
    return price


def _get_fundamentals_cached(ticker: str) -> dict:
    """Fundamentals for one ticker (memory -> stored copy -> build), market cap / P/E at the current price.
    Shared by /api/fundamentals and the sector comparison's own-stock valuation."""
    ticker = _canon_ticker(ticker)
    data = _get_fundamentals_base(ticker)
    if not data.get("has_fundamentals") or not data.get("price_at_build"):
        return data
    if time.time() - float(data.get("built_ts") or 0) < _FUND_PRICE_TTL_SEC:
        return data
    return fundlib.rescale_to_price(data, _fund_live_price(ticker))


def _fund_peek(ticker: str) -> Optional[dict]:
    """A good copy from memory or the database — never starts a build (quote lookup and peer valuations must
    stay fast; v18: 4 extra SEC builds per page view were what pushed Render past 512 MB)."""
    ticker = _canon_ticker(ticker)
    cached = _fundamentals_cache.get(ticker)
    if cached and cached[1].get("has_fundamentals"):
        return cached[1]
    data, _ = _fund_db_load(ticker)
    return data


_FUND_MAX_PARALLEL = 2
_FUND_CACHE_MAX = 300
_fund_build_sem = threading.BoundedSemaphore(_FUND_MAX_PARALLEL)
_fund_inflight: dict = {}          # ticker -> threading.Event, set when that build finished
_fund_inflight_lock = threading.Lock()
_fund_price_cache: dict = {}       # ticker -> (timestamp, last close or None)


@app.get("/api/fundamentals/{ticker}")
def get_fundamentals(ticker: str):
    ticker = _canon_ticker(ticker)
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(_get_fundamentals_cached, ticker)
        return future.result(timeout=FUNDAMENTALS_TIMEOUT_SEC)
    except FutureTimeoutError:
        raise HTTPException(status_code=504, detail="החישוב לקח יותר מדי זמן, נסה שוב")
    except Exception as e:
        print(f"[warn] /api/fundamentals/{ticker} failed: {e}")
        raise HTTPException(status_code=502, detail="שגיאה בשליפת נתונים פונדמנטליים")
    finally:
        executor.shutdown(wait=False)


# ------------------------------------------------------------------
# v22: market breadth (market_breadth.py) and insider trades (insider_trades.py, SEC Form 4). Both tables are
# filled by GitHub Actions; these endpoints only read them (light SQL, cached 5 minutes).
# ------------------------------------------------------------------
def _table_exists(cur, name: str) -> bool:
    cur.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (name,))
    row = cur.fetchone()
    return bool(row["ok"] if isinstance(row, dict) else row[0])


def _pct(a, n):
    return round(100.0 * a / n, 1) if (a is not None and n) else None


def _breadth_label(pct50: Optional[float]) -> Optional[str]:
    """Factual description, fixed rule (not advice): share of S&P 500 stocks above their 50-day average."""
    if pct50 is None:
        return None
    return "broad" if pct50 >= 60 else ("narrow" if pct50 < 40 else "mixed")


BREADTH_DAY_SHARE = 70       # %


def _breadth_day_label(advancers, decliners) -> Optional[str]:
    """v37: the label above reads the last ~10 weeks, so it stayed a green "broad" on 5.11.2026: S&P 500 -4.36%, 73 stocks up
    and 430 down, with 62% still above their 50-day average. When at least BREADTH_DAY_SHARE% of the stocks moved the same
    way, the day itself is what the chip says. Fixed rule, a description (api/_learn_market.js says the same)."""
    moved = (advancers or 0) + (decliners or 0)
    if not moved:
        return None
    if decliners * 100 / moved >= BREADTH_DAY_SHARE:
        return "broad_decline"
    return "broad_rise" if advancers * 100 / moved >= BREADTH_DAY_SHARE else None


def _trend_label(close, sma50, sma200) -> Optional[str]:
    """v23, fixed rule (a description, not advice): S&P 500 (SPY) above both averages with the 50 above the 200 = up;
    below both with the 50 under the 200 = down; anything else = mixed."""
    if close is None or sma50 is None or sma200 is None:
        return None
    if close > sma50 and close > sma200 and sma50 > sma200:
        return "up"
    if close < sma50 and close < sma200 and sma50 < sma200:
        return "down"
    return "mixed"


def _vix_label(vix) -> Optional[str]:
    if vix is None:
        return None
    return "calm" if vix < 15 else "normal" if vix < 20 else "elevated" if vix < 30 else "high"


def _curve_label(spread) -> Optional[str]:
    """10Y minus 2Y, percentage points: below 0 = inverted, 0-0.5 = flat, above = normal (upward sloping)."""
    if spread is None:
        return None
    return "inverted" if spread < 0 else "flat" if spread < 0.5 else "normal"


def _regime_part(cur) -> Optional[dict]:
    if not _table_exists(cur, "market_regime"):
        return None
    cur.execute("SELECT * FROM market_regime ORDER BY day DESC LIMIT 140")
    rows = list(reversed(cur.fetchall()))
    if not rows:
        return None
    last = rows[-1]
    week = rows[-6] if len(rows) >= 6 else None
    f = lambda v: round(float(v), 2) if v is not None else None
    close, s50, s200 = f(last["spy_close"]), f(last["spy_sma50"]), f(last["spy_sma200"])
    vix = f(last["vix"])
    return {
        "day": last["day"].isoformat(),
        "spy_close": close, "spy_sma50": s50, "spy_sma200": s200,
        "spy_vs50_pct": round(100.0 * (close / s50 - 1), 1) if close and s50 else None,
        "spy_vs200_pct": round(100.0 * (close / s200 - 1), 1) if close and s200 else None,
        "trend": _trend_label(close, s50, s200),
        "vix": vix, "vix_week_ago": f(week["vix"]) if week else None, "vix_label": _vix_label(vix),
        "vix_history": [{"d": r["day"].isoformat(), "v": f(r["vix"])} for r in rows if r["vix"] is not None],
    }


def _state_part(cur) -> Optional[dict]:
    """v118: market_state.py's payload (~3 KB): what followed each VIX level and the last events. Older than a week = not shown."""
    if not _table_exists(cur, "econ_snapshots"):
        return None
    cur.execute("SELECT payload FROM econ_snapshots WHERE skey = 'market-state' AND updated_at > NOW() - INTERVAL '7 days'")
    row = cur.fetchone()
    return json.loads(row["payload"]) if row else None


def _yields_part(cur) -> Optional[dict]:
    if not _table_exists(cur, "treasury_yields"):
        return None
    cur.execute("SELECT day, curve FROM treasury_yields ORDER BY day DESC LIMIT 300")
    rows = list(reversed(cur.fetchall()))
    if not rows:
        return None

    def curve_of(r):
        c = r["curve"]
        return json.loads(c) if isinstance(c, str) else (c or {})

    def at_or_before(days_back):
        target = rows[-1]["day"] - timedelta(days=days_back)
        older = [r for r in rows if r["day"] <= target]
        return ({"day": older[-1]["day"].isoformat(), "curve": curve_of(older[-1])} if older else None)

    last = curve_of(rows[-1])
    spread = lambda c, short: round(c["10Y"] - c[short], 2) if c.get("10Y") is not None and c.get(short) is not None else None
    hist = []
    for r in rows[-140:]:
        c = curve_of(r)
        hist.append({"d": r["day"].isoformat(), "y10": c.get("10Y"), "y2": c.get("2Y"), "s2": spread(c, "2Y")})
    s2 = spread(last, "2Y")
    return {
        "day": rows[-1]["day"].isoformat(),
        "curve": last,
        "month_ago": at_or_before(30),
        "year_ago": at_or_before(365),
        "spread_10y_2y": s2, "spread_10y_3m": spread(last, "3M"),
        "curve_label": _curve_label(s2),
        "history": hist,
    }


@app.get("/api/market-breadth")
@_cached_answer(max_keys=1)
def get_market_breadth():
    regime = yields = state = None
    rows = []
    with db_cursor(dict_cursor=True) as (conn, cur):
        if _table_exists(cur, "market_breadth"):
            cur.execute("SELECT * FROM market_breadth ORDER BY day DESC LIMIT 140")
            rows = list(reversed(cur.fetchall()))
        try:                                   # v23 — a problem here never hides the breadth itself
            regime = _regime_part(cur)
            yields = _yields_part(cur)
            state = _state_part(cur)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] /api/market-breadth: regime/yields failed: {type(e).__name__}: {e}")
    if not rows:
        return {"available": False, "regime": regime, "yields": yields, "state": state}
    last = rows[-1]
    week = rows[-6] if len(rows) >= 6 else None          # 5 trading days earlier
    pct50 = _pct(last["above50"], last["n50"])
    data = {
        "available": True,
        "day": last["day"].isoformat(),
        "updated_at": last["updated_at"].isoformat() if last.get("updated_at") else None,
        "n": last["n"],
        "pct50": pct50,
        "pct200": _pct(last["above200"], last["n200"]),
        "pct50_week_ago": _pct(week["above50"], week["n50"]) if week else None,
        "pct200_week_ago": _pct(week["above200"], week["n200"]) if week else None,
        "new_highs": last["new_highs"], "new_lows": last["new_lows"],
        "advancers": last["advancers"], "decliners": last["decliners"],
        "unchanged": last.get("unchanged"),          # v31 (None until market_breadth.py has run once)
        "total": last.get("total"),                  # v31: member-list size (503 shares of ~500 companies)
        "label": _breadth_label(pct50),
        "day_label": _breadth_day_label(last["advancers"], last["decliners"]),
        "history": [{"d": r["day"].isoformat(), "p50": _pct(r["above50"], r["n50"]),
                     "p200": _pct(r["above200"], r["n200"])} for r in rows],
        "regime": regime,
        "yields": yields,
        "state": state,
    }
    return data


_themes_last: dict = {}      # "v" -> (updated_at of the stored row, the answer)


@app.get("/api/themes")
@_cached_answer(max_keys=1)
def get_themes():
    """v80: hot market themes, the latest row of theme_snapshots (themes.py, once after the close). The ~30KB payload is
    read again only when a newer row exists — the check itself is one tiny row."""
    with db_cursor(dict_cursor=True) as (conn, cur):
        if not _table_exists(cur, "theme_snapshots"):
            return {"available": False}
        cur.execute("SELECT day, updated_at FROM theme_snapshots ORDER BY day DESC LIMIT 1")
        head = cur.fetchone()
        if not head:
            return {"available": False}
        prev = _themes_last.get("v")
        if prev and prev[0] == head["updated_at"]:
            return prev[1]
        cur.execute("SELECT payload FROM theme_snapshots WHERE day = %s", (head["day"],))
        row = cur.fetchone()
    data = json.loads(row["payload"])
    data["available"] = True
    # v80i: the example headlines are copied from macro_news as stored — the translation fixes run on show, as for the news
    for it in (data.get("phrases") or {}).get("items") or []:
        if it.get("example_he"):
            it["example_he"] = fix_he(it["example_he"])
    _themes_last["v"] = (head["updated_at"], data)
    return data


_theme_tl: dict = {}         # "v" -> (the themes table's day, the timeline answer)


@app.get("/api/themes/timeline")
def get_theme_timeline():
    """v82 (owner 7.12.2026): each theme's state on every session of the last year, its line and SPY's, its story (since
    when it is heating / hot) and the study of what followed "heating" — written by themes.py into ONE row of
    theme_timeline (~60KB). Read once per new day of the themes table (from /api/themes' memory), never per visitor."""
    head = get_themes()
    if not isinstance(head, dict) or not head.get("available"):
        return {"available": False}
    day = head.get("day")
    hit = _theme_tl.get("v")
    if hit and hit[0] == day:
        return hit[1]
    with db_cursor() as (conn, cur):
        if not _table_exists(cur, "theme_timeline"):
            data = {"available": False}
            _theme_tl["v"] = (day, data)
            return data
        cur.execute("SELECT day, payload FROM theme_timeline WHERE id = 1")
        row = cur.fetchone()
    if not row:
        data = {"available": False}
    else:
        data = json.loads(row[1])
        data["available"] = True
        data["day"] = row[0].isoformat()
    _theme_tl["v"] = (day, data)          # by the table's day: a missing / older timeline is not read again until tomorrow
    return data


@app.get("/api/themes/tags")
@_cached_answer(max_keys=1)
def get_theme_tags():
    """v80d: which theme(s) each stock belongs to and the theme's state — the small part of /api/themes the scan rows and the
    stock page need (~6 KB instead of ~70). Read from /api/themes' stored answer, no query of its own."""
    data = get_themes()
    if not data.get("available"):
        return {"available": False}
    tags: dict = {}
    names = {}
    for t in data.get("themes") or []:
        names[t["key"]] = {"he": t["he"], "en": t["en"], "label": t["label"]}
        for m in t.get("members") or []:
            tags.setdefault(m["ticker"], []).append(t["key"])
    return {"available": True, "day": data.get("day"), "themes": names, "tags": tags}


def _theme_changes_for_day(conn, day) -> Optional[list]:
    """v80d: themes whose state changed on this market day into or out of hot / heating / cooling (weak <-> quiet is
    everyday noise and is left out). Two small rows of theme_snapshots."""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('theme_snapshots') IS NOT NULL")
        if not cur.fetchone()[0]:
            return None
        cur.execute("SELECT day, labels FROM theme_snapshots WHERE day <= %s ORDER BY day DESC LIMIT 2", (day,))
        rows = cur.fetchall()
    if len(rows) < 2 or rows[0][0] != day or not rows[0][1] or not rows[1][1]:
        return None
    now, before = json.loads(rows[0][1]), json.loads(rows[1][1])
    from themes import THEMES             # the names live with the list (late import: the server starts without it if it breaks)
    names = {t["key"]: t for t in THEMES}
    loud = {"hot", "heating", "cooling"}
    out = []
    for key, lab in now.items():
        old = before.get(key)
        if old and old != lab and (lab in loud or old in loud) and key in names:
            out.append({"key": key, "he": names[key]["he"], "en": names[key]["en"], "from": old, "to": lab})
    return out


_INSIDER_DAYS = 183


def _insider_role(r) -> dict:
    return {"title": r["owner_title"], "director": bool(r["is_director"]), "officer": bool(r["is_officer"]),
            "ten_pct": bool(r["is_ten_pct"])}


@app.get("/api/insider/{ticker}")
@_cached_answer(ttl_sec=600, max_keys=256)
def get_insider(ticker: str):
    """Open-market buys (P) and sells (S) by insiders in the last 6 months. One row per filing and direction
    (a sale filled at 12 prices is one row: total shares, weighted average price)."""
    ticker = _canon_ticker(ticker)
    with db_cursor(dict_cursor=True) as (conn, cur):
        if not _table_exists(cur, "insider_trades"):
            return {"ticker": ticker, "available": False, "trades": []}
        cur.execute("""SELECT accession, seq, trade_date, filed_date, owner_name, owner_title, is_director, is_officer,
                              is_ten_pct, code, shares, price, value, owned_after, planned, url, issuer_cik
                       FROM insider_trades
                       WHERE ticker = %s AND COALESCE(trade_date, filed_date) >= CURRENT_DATE - %s
                       ORDER BY accession, seq""", (ticker, _INSIDER_DAYS))
        rows = cur.fetchall()
        covered = False
        try:
            cik = (_get_cik_map() or {}).get(ticker) or (_get_cik_map() or {}).get(ticker.replace("-", ""))
            if cik and _table_exists(cur, "insider_sweep_state"):
                cur.execute("SELECT swept_at FROM insider_sweep_state WHERE cik = %s", (cik,))
                st = cur.fetchone()
                covered = bool(st and st["swept_at"])
        except Exception as e:
            print(f"[warn] insider coverage check failed for {ticker}: {e}")
    groups: dict = {}
    for r in rows:
        g = groups.get((r["accession"], r["code"]))
        if g is None:
            g = groups[(r["accession"], r["code"])] = {
                "code": r["code"], "owner": r["owner_name"], **_insider_role(r),
                "date": r["trade_date"], "date_to": r["trade_date"], "filed": r["filed_date"],
                "shares": 0.0, "value": 0.0, "priced_shares": 0.0, "owned_after": None,
                "planned": False, "url": r["url"]}
        g["shares"] += r["shares"] or 0
        if r["price"]:
            g["value"] += (r["shares"] or 0) * r["price"]
            g["priced_shares"] += r["shares"] or 0
        if r["trade_date"]:
            g["date"] = min(g["date"] or r["trade_date"], r["trade_date"])
            g["date_to"] = max(g["date_to"] or r["trade_date"], r["trade_date"])
        if r["owned_after"] is not None:
            g["owned_after"] = r["owned_after"]          # the last line of the filing = holding after it
        g["planned"] = g["planned"] or bool(r["planned"])
    trades = []
    summary = {"buys": {"n": 0, "value": 0.0, "shares": 0.0}, "sells": {"n": 0, "value": 0.0, "shares": 0.0, "planned_n": 0}}
    for g in groups.values():
        side = summary["buys"] if g["code"] == "P" else summary["sells"]
        side["n"] += 1
        side["value"] += g["value"]
        side["shares"] += g["shares"]
        if g["code"] == "S" and g["planned"]:
            summary["sells"]["planned_n"] += 1
        price = round(g["value"] / g["priced_shares"], 2) if g["priced_shares"] else None
        trades.append({
            "code": g["code"], "owner": g["owner"], "title": g["title"], "director": g["director"],
            "officer": g["officer"], "ten_pct": g["ten_pct"],
            "date": g["date"].isoformat() if g["date"] else None,
            "date_to": g["date_to"].isoformat() if g["date_to"] and g["date_to"] != g["date"] else None,
            "filed": g["filed"].isoformat() if g["filed"] else None,
            "shares": round(g["shares"]), "price": price, "value": round(g["value"]) if g["value"] else None,
            "owned_after": round(g["owned_after"]) if g["owned_after"] is not None else None,
            "planned": g["planned"], "url": g["url"]})
    trades.sort(key=lambda t: (t["date"] or t["filed"] or "", t["filed"] or ""), reverse=True)
    for k in ("buys", "sells"):
        summary[k]["value"] = round(summary[k]["value"])
        summary[k]["shares"] = round(summary[k]["shares"])
    return {"ticker": ticker, "available": True, "covered": covered or bool(rows), "days": _INSIDER_DAYS,
            "summary": summary, "trades": trades[:40], "total_rows": len(trades)}


_STREET_MIN_ANALYSTS = 3          # a "consensus" of one or two analysts is not shown
_STREET_MAX_AGE_DAYS = 10


@app.get("/api/street/{ticker}")
@_cached_answer(ttl_sec=600, max_keys=256)
def get_street(ticker: str):
    """v23: analysts' 12-month price targets + short interest, from the scanner's stock_estimates row (Yahoo .info is
    read in GitHub Actions — it is blocked here). Facts only: the site shows the numbers and their source, no rating.
    Stocks outside the scanner universe -> available False (the stock page then hides the section)."""
    ticker = _canon_ticker(ticker)
    with db_cursor(dict_cursor=True) as (conn, cur):
        if not _table_exists(cur, "stock_estimates"):
            return {"ticker": ticker, "available": False}
        cur.execute("""SELECT column_name FROM information_schema.columns
                       WHERE table_name = 'stock_estimates' AND column_name = 'target_mean'""")
        if not cur.fetchone():                     # the scanner with v23 has not run yet
            return {"ticker": ticker, "available": False}
        cur.execute("""SELECT target_mean, target_high, target_low, num_analysts, short_pct_float, short_ratio,
                              shares_short, shares_short_prior, short_date, updated_at
                       FROM stock_estimates WHERE ticker = %s AND updated_at > NOW() - make_interval(days => %s)""",
                    (ticker, _STREET_MAX_AGE_DAYS))
        r = cur.fetchone()
    if not r:
        return {"ticker": ticker, "available": False}
    f = lambda v, d=2: round(float(v), d) if v is not None and float(v) == float(v) else None
    out = {"ticker": ticker, "available": True, "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
           "targets": None, "short": None}
    n = r["num_analysts"]
    if n and n >= _STREET_MIN_ANALYSTS and r["target_mean"] and r["target_mean"] > 0:
        lo, hi = f(r["target_low"]), f(r["target_high"])
        out["targets"] = {"mean": f(r["target_mean"]), "high": hi if hi and hi > 0 else None,
                          "low": lo if lo and lo > 0 else None, "analysts": int(n)}
    pct = r["short_pct_float"]
    if pct is not None and 0 <= pct <= 1:          # Yahoo gives a fraction (0.023 = 2.3% of the float)
        sh, prior = r["shares_short"], r["shares_short_prior"]
        out["short"] = {"pct_float": f(100 * pct, 2), "days_to_cover": f(r["short_ratio"], 1),
                        "shares": int(sh) if sh else None,
                        "change_pct": f(100.0 * (sh / prior - 1), 1) if sh and prior else None,
                        "date": r["short_date"].isoformat() if r["short_date"] else None}
    if not out["targets"] and not out["short"]:
        out["available"] = False
    return out


_corp_cache = {"ts": 0.0, "data": None}
_ipo_live_cache = {"ts": 0.0, "rows": None}


@app.get("/api/corporate-calendar")
def get_corporate_calendar():
    """v25: upcoming ex-dividend dates of the scanned stocks (Yahoo data the scanner stores) and the IPO calendar
    (ipo_calendar, filled by market_breadth.py; if that table is still empty, Nasdaq's calendar is read here once
    every 6 hours). Facts only."""
    now = time.time()
    if _corp_cache["data"] is not None and now - _corp_cache["ts"] < 600:
        return _corp_cache["data"]
    divs, ipos = [], []
    with db_cursor(dict_cursor=True) as (conn, cur):
        if _table_exists(cur, "stock_estimates"):
            cur.execute("""SELECT column_name FROM information_schema.columns
                           WHERE table_name = 'stock_estimates' AND column_name = 'ex_div_date'""")
            if cur.fetchone():
                leaders = _table_exists(cur, "stock_leaders")
                cur.execute(f"""SELECT e.ticker, e.ex_div_date, e.div_rate, e.last_div, e.market_cap
                                       {', l.name, l.close' if leaders else ', NULL AS name, NULL AS close'}
                                FROM stock_estimates e {'LEFT JOIN stock_leaders l ON l.ticker = e.ticker' if leaders else ''}
                                WHERE e.ex_div_date BETWEEN CURRENT_DATE AND CURRENT_DATE + 30
                                  AND e.updated_at > NOW() - INTERVAL '10 days'
                                ORDER BY e.ex_div_date, e.market_cap DESC NULLS LAST LIMIT 120""")
                for r in cur.fetchall():
                    yld = round(100 * r["div_rate"] / r["close"], 2) if r["div_rate"] and r["close"] else None
                    divs.append({"ticker": r["ticker"], "name": r["name"], "ex_date": r["ex_div_date"].isoformat(),
                                 "amount": round(float(r["last_div"]), 4) if r["last_div"] else None,
                                 "annual": round(float(r["div_rate"]), 4) if r["div_rate"] else None,
                                 "yield_pct": yld if yld is not None and 0 < yld < 25 else None})
        if _table_exists(cur, "ipo_calendar"):
            cur.execute("""SELECT ticker, name, exchange, price, shares, value, status, day FROM ipo_calendar
                           WHERE day BETWEEN CURRENT_DATE - 21 AND CURRENT_DATE + 30 ORDER BY day DESC""")
            ipos = [dict(r, day=r["day"].isoformat()) for r in cur.fetchall()]
    if not ipos:
        if _ipo_live_cache["rows"] is None or now - _ipo_live_cache["ts"] > 6 * 3600:
            try:
                import market_breadth                     # same parser as the Actions job
                _ipo_live_cache["rows"] = [dict(x, day=x["day"].isoformat()) for x in market_breadth.fetch_ipos()]
            except Exception as e:  # noqa: BLE001
                print(f"[warn] ipo calendar live fetch failed: {type(e).__name__}: {e}")
                _ipo_live_cache["rows"] = []
            _ipo_live_cache["ts"] = now
        ipos = sorted((x for x in _ipo_live_cache["rows"]), key=lambda x: x["day"], reverse=True)
    data = {"dividends": divs, "ipos": ipos}
    _corp_cache.update(ts=now, data=data)
    return data


_funds_cache = {"ts": 0.0, "data": None}


@app.get("/api/funds")
def get_funds():
    """v25: well-known funds' top holdings from their latest 13F (fund_holdings.py), with the change vs the quarter
    before, and the stocks most funds added to (new + added) this round. Cached 30 minutes."""
    now = time.time()
    if _funds_cache["data"] is not None and now - _funds_cache["ts"] < 1800:
        return _funds_cache["data"]
    with db_cursor(dict_cursor=True) as (conn, cur):
        if not _table_exists(cur, "fund_filings") or not _table_exists(cur, "fund_holdings"):
            return {"available": False}
        cur.execute("SELECT cik, fund, manager, period, filed, total_value, n_positions FROM fund_filings ORDER BY total_value DESC")
        funds = cur.fetchall()
        cur.execute("""SELECT cik, ticker, name, rank, shares, value, pct, prev_shares, change FROM fund_holdings
                       ORDER BY cik, rank NULLS LAST""")
        rows = cur.fetchall()
    if not funds:
        return {"available": False}
    by_fund: dict = {}
    buys: dict = {}
    for r in rows:
        by_fund.setdefault(r["cik"], []).append({
            "ticker": r["ticker"], "name": r["name"], "rank": r["rank"], "value": r["value"], "pct": r["pct"],
            "change": r["change"],
            "shares_chg_pct": round(100 * (r["shares"] / r["prev_shares"] - 1), 1) if r["prev_shares"] and r["shares"] else None})
        if r["change"] in ("new", "added") and r["ticker"]:
            buys.setdefault(r["ticker"], {"ticker": r["ticker"], "name": r["name"], "funds": []})["funds"].append(r["cik"])
    names = {f["cik"]: f["fund"] for f in funds}
    most = sorted(buys.values(), key=lambda b: -len(b["funds"]))[:15]
    for b in most:
        b["funds"] = [names.get(c, c) for c in b["funds"]]
    data = {"available": True,
            "funds": [{"cik": f["cik"], "fund": f["fund"], "manager": f["manager"],
                       "period": f["period"].isoformat() if f["period"] else None,
                       "filed": f["filed"].isoformat() if f["filed"] else None,
                       "total_value": f["total_value"], "n_positions": f["n_positions"],
                       "holdings": by_fund.get(f["cik"], [])} for f in funds],
            "most_bought": [b for b in most if len(b["funds"]) >= 2]}
    _funds_cache.update(ts=now, data=data)
    return data


@app.get("/api/funds/stock/{ticker}")
@_cached_answer(ttl_sec=600, max_keys=256)
def get_funds_for_stock(ticker: str):
    """v25: which of the tracked funds hold this stock among their top positions (or just sold it)."""
    ticker = _canon_ticker(ticker)
    with db_cursor(dict_cursor=True) as (conn, cur):
        if not _table_exists(cur, "fund_holdings"):
            return {"ticker": ticker, "available": False}
        cur.execute("""SELECT f.fund, f.manager, f.period, h.rank, h.value, h.pct, h.change, h.shares, h.prev_shares
                       FROM fund_holdings h JOIN fund_filings f ON f.cik = h.cik
                       WHERE h.ticker = %s ORDER BY h.value DESC""", (ticker,))
        rows = cur.fetchall()
    if not rows:
        return {"ticker": ticker, "available": False}
    return {"ticker": ticker, "available": True, "holders": [
        {"fund": r["fund"], "manager": r["manager"], "period": r["period"].isoformat() if r["period"] else None,
         "rank": r["rank"], "value": r["value"], "pct": r["pct"], "change": r["change"],
         "shares_chg_pct": round(100 * (r["shares"] / r["prev_shares"] - 1), 1) if r["prev_shares"] and r["shares"] else None}
        for r in rows]}


@app.get("/api/ai-note/{ticker}")
@_cached_answer(ttl_sec=600, max_keys=256)
def get_ai_note(ticker: str):
    """v25: the AI summary of a stock written by ai_stock_notes.py (GitHub Actions, once a day) — at most 4 days old.
    Stocks without one -> available False (the stock page hides the section)."""
    ticker = _canon_ticker(ticker)
    with db_cursor(dict_cursor=True) as (conn, cur):
        if not _table_exists(cur, "ai_stock_notes"):
            return {"ticker": ticker, "available": False}
        cur.execute("""SELECT note_he, note_en, created_at FROM ai_stock_notes
                       WHERE ticker = %s AND created_at > NOW() - INTERVAL '4 days'""", (ticker,))
        r = cur.fetchone()
    if not r:
        return {"ticker": ticker, "available": False}
    return {"ticker": ticker, "available": True, "he": r["note_he"], "en": r["note_en"],
            "created_at": r["created_at"].isoformat()}


_GUIDANCE_MAX_ATTEMPTS = 6     # earnings_guidance.MAX_ATTEMPTS: after that a "failed" row is final


@app.get("/api/earnings-guidance")
@_cached_answer(ttl_sec=300, max_keys=16)
def get_earnings_guidance(day: str = Query(..., pattern=r"^\d{4}-\d{2}-\d{2}$")):
    """v40: the companies' own guidance for one report day (earnings_guidance.py reads it from the press release), each
    figure with the analysts' consensus for the same period from before the report. Asked by the earnings calendar only
    for the day on the screen, while it has reports; a row is ~0.5 KB."""
    with db_cursor(dict_cursor=True) as (conn, cur):
        if not _table_exists(cur, "earnings_guidance"):
            return {"day": day, "guidance": {}}
        cur.execute("""SELECT ticker, status, items, attempts FROM earnings_guidance
                       WHERE report_date = %s AND status IS NOT NULL""", (day,))
        rows = cur.fetchall()
    from earnings_guidance import fair_comparisons      # v74: rows saved before it carry comparisons that are not like with like
    return {"day": day, "guidance": {
        r["ticker"]: {"status": r["status"], "items": fair_comparisons(r["items"]),
                      "final": r["status"] != "failed" or (r["attempts"] or 0) >= _GUIDANCE_MAX_ATTEMPTS}
        for r in rows}}


@app.get("/api/company-profile/{ticker}")
@_cached_answer(ttl_sec=600, max_keys=256)      # v50: every call was a database read (and, without a profile, a write)
def get_company_profile(ticker: str):
    """v30: "what the company does and how it makes money" — written by company_profiles.py (GitHub Actions) from the
    business section of the company's annual report to the SEC, organised by the AI. A stock without a profile yet ->
    available False (the page shows the short description instead) and the ticker is queued, so the next run of the
    job writes it first (the queue is capped, so random tickers cannot fill it)."""
    ticker = _canon_ticker(ticker)
    if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", ticker):
        raise HTTPException(status_code=400, detail="bad ticker")
    with db_cursor(dict_cursor=True) as (conn, cur):
        if not _table_exists(cur, "company_profiles"):
            return {"ticker": ticker, "available": False}
        cur.execute("""SELECT name, profile, facts, source, source_url, filing_date, built_at
                       FROM company_profiles WHERE ticker = %s""", (ticker,))
        r = cur.fetchone()
        if not r:
            try:
                cur.execute("""INSERT INTO company_profile_requests (ticker)
                               SELECT %s WHERE (SELECT COUNT(*) FROM company_profile_requests) < 300
                               ON CONFLICT (ticker) DO NOTHING""", (ticker,))
                conn.commit()
            except Exception as e:
                conn.rollback()
                print(f"[warn] company-profile: could not queue {ticker}: {type(e).__name__}: {e}")
            return {"ticker": ticker, "available": False}
    prof = r["profile"] if isinstance(r["profile"], dict) else json.loads(r["profile"])
    facts = r["facts"] if isinstance(r["facts"], dict) else json.loads(r["facts"] or "{}")
    return {"ticker": ticker, "available": True, "name": r["name"], "he": prof.get("he"), "en": prof.get("en"),
            "facts": facts, "source": r["source"], "source_url": r["source_url"],
            "filing_date": r["filing_date"].isoformat() if r["filing_date"] else None,
            "built_at": r["built_at"].isoformat() if r["built_at"] else None}


# ------------------------------------------------------------------
# v35: WHAT THE SEARCH-ENGINE PAGES SHOW. api/page.js (Vercel) puts these facts in the HTML of /stock/KO and /he/stock/KO, so
# a stock page has its own text before any script runs. All the stocks are read at once, at most every 6 hours, and kept in
# memory: Google asking for 860 pages costs one database read. Facts only, each with its date.
# ------------------------------------------------------------------
SEO_TABLE_TTL_SEC = 12 * 3600
_seo_profiles = {"rows": {}, "seen": None}   # the profile texts stay here: only rows changed since the last read come from the database
SEO_NUMBERS_MAX_DAYS = 5    # a stock that left the scan: its old prices are not shown as if they were current (v31d)
SEO_SCAN_MAX_DAYS = 14
SEO_EARNINGS_MAX_DAYS = 45
SEO_PEERS_EACH_SIDE = 3


def _seo_rows(leaders, profiles, scans, earnings, today) -> dict:
    """{ticker: what its page shows}, from rows of stock_leaders, company_profiles, scanned_stocks and earnings_calendar."""
    def num(v, digits=1):
        return round(float(v), digits) if v is not None and math.isfinite(float(v)) else None

    def as_dict(v):
        return v if isinstance(v, dict) else json.loads(v or "{}")

    out = {}
    for r in leaders:
        row = out[r["ticker"]] = {"known": True, "ticker": r["ticker"], "name": r["name"] or r["ticker"],
                                  "sector": _norm_sector(r["sector"]), "market_cap": num(r["market_cap"], 0)}
        day = r["updated_at"].date()
        if (today - day).days <= SEO_NUMBERS_MAX_DAYS:
            stage = re.match(r"Stage (\d)", r["stage"] or "")
            row["numbers"] = {"as_of": day.isoformat(), "close": num(r["close"], 2), "from_high": num(r["pct_from_high"]),
                              "chg_1m": num(r["chg_1m"]), "chg_3m": num(r["chg_3m"]), "rs": r["rs_rating"],
                              "stage": int(stage.group(1)) if stage else None}
    for r in profiles:
        prof, facts = as_dict(r["profile"]), as_dict(r["facts"])
        if r["source"] == "wikipedia" and (prof.get("sv") or 1) < 2:
            continue                    # written before company_profiles.py checked the article (MSFT: a court case)
        row = out.setdefault(r["ticker"], {"known": True, "ticker": r["ticker"], "sector": None, "market_cap": None})
        name = r["name"] or r["ticker"]
        row.setdefault("name", name.title() if name.isupper() else name)
        row["profile"] = {k: prof[k] for k in ("en", "he") if isinstance(prof.get(k), dict) and prof[k].get("summary")}
        row["facts"] = {k: facts[k] for k in ("industry", "hq", "fiscal_year_end") if facts.get(k)}
        if facts.get("employees") and (facts.get("fv") or 1) >= 2:     # before v35 it was the first figure found (KO: 400)
            row["facts"]["employees"] = facts["employees"]
        row["source"] = {"kind": r["source"], "url": r["source_url"],
                         "filed": r["filing_date"].isoformat() if r["filing_date"] else None}
    for r in scans:
        if r["ticker"] in out:
            out[r["ticker"]]["scan"] = {"pattern": r["pattern_type"], "day": r["timestamp"].date().isoformat()}
    for r in earnings:
        if r["ticker"] in out:
            out[r["ticker"]]["next_report"] = r["report_date"].isoformat()
    # the stocks nearest in size in the same sector: links between the pages, so a search engine can reach all of them
    sectors = {}
    for row in out.values():
        if row.get("sector") and row.get("profile"):
            sectors.setdefault(row["sector"], []).append(row)
    for rows in sectors.values():
        rows.sort(key=lambda x: (-(x.get("market_cap") or 0), x["ticker"]))
        for i, row in enumerate(rows):
            near = rows[max(0, i - SEO_PEERS_EACH_SIDE):i] + rows[i + 1:i + 1 + SEO_PEERS_EACH_SIDE]
            row["peers"] = [{"ticker": x["ticker"], "name": x["name"], "langs": sorted(x["profile"])} for x in near]
    return out


@_cached_answer(ttl_sec=SEO_TABLE_TTL_SEC, max_keys=1)
def _seo_table() -> dict:
    with db_cursor(dict_cursor=True) as (conn, cur):
        leaders, profiles, earnings = [], [], []
        if _table_exists(cur, "stock_leaders"):
            cur.execute("""SELECT ticker, name, sector, close, pct_from_high, chg_1m, chg_3m, stage, rs_rating, market_cap, updated_at
                           FROM stock_leaders""")
            leaders = cur.fetchall()
        if _table_exists(cur, "company_profiles"):
            cur.execute("""SELECT ticker, name, profile, facts, source, source_url, filing_date, checked_at FROM company_profiles
                           WHERE %s::timestamptz IS NULL OR checked_at >= %s""", (_seo_profiles["seen"], _seo_profiles["seen"]))
            for r in cur.fetchall():
                _seo_profiles["rows"][r["ticker"]] = r
                _seo_profiles["seen"] = max(_seo_profiles["seen"] or r["checked_at"], r["checked_at"])
            profiles = list(_seo_profiles["rows"].values())
        cur.execute("""SELECT DISTINCT ON (ticker) ticker, pattern_type, timestamp FROM scanned_stocks
                       WHERE timestamp > NOW() - make_interval(days => %s) AND pattern_type IS NOT NULL
                       ORDER BY ticker, timestamp DESC""", (SEO_SCAN_MAX_DAYS,))
        scans = cur.fetchall()
        if _table_exists(cur, "earnings_calendar"):
            cur.execute("""SELECT ticker, MIN(report_date) AS report_date FROM earnings_calendar
                           WHERE report_date >= CURRENT_DATE AND report_date <= CURRENT_DATE + %s::int GROUP BY ticker""",
                        (SEO_EARNINGS_MAX_DAYS,))
            earnings = cur.fetchall()
    return _seo_rows(leaders, profiles, scans, earnings, dt.now(timezone.utc).date())


@app.get("/api/seo/stock/{ticker}")
def get_seo_stock(ticker: str):
    ticker = _canon_ticker(ticker)
    return _seo_table().get(ticker) or {"known": False, "ticker": ticker}


@app.get("/api/seo/index")
def get_seo_index():
    """The stocks that have a page worth a search engine's time (a company profile in at least one language)."""
    return {"stocks": [{"ticker": r["ticker"], "name": r["name"], "sector": r.get("sector"), "langs": sorted(r["profile"]),
                        "day": (r.get("numbers") or {}).get("as_of") or (r.get("source") or {}).get("filed")}
                       for _, r in sorted(_seo_table().items()) if r.get("profile")]}


# ------------------------------------------------------------------
# v25: LEADING STOCKS (stock_leaders, written by every full scan) + "WHAT HAPPENED BEFORE" for a signal.
# Both describe facts (rankings, past results of our own signals) — no recommendation.
# ------------------------------------------------------------------
_leaders_cache = {"ts": 0.0, "data": None}
LEADERS_MIN_RS = 80


@app.get("/api/leaders")
def get_leaders():
    """Stocks with RS >= 80 in a Stage 2 uptrend (strongest first), plus per-sector strength over the whole scanned
    universe: how many stocks, average RS, share in Stage 2. Rows older than 3 days are ignored."""
    now = time.time()
    if _leaders_cache["data"] is not None and now - _leaders_cache["ts"] < 600:
        return _leaders_cache["data"]
    with db_cursor(dict_cursor=True) as (conn, cur):
        if not _table_exists(cur, "stock_leaders"):
            return {"available": False}
        cur.execute("""SELECT ticker, name, sector, close, pct_from_high, chg_1m, chg_3m, stage, rs_rating, market_cap,
                              updated_at FROM stock_leaders WHERE updated_at > NOW() - INTERVAL '3 days'""")
        rows = cur.fetchall()
    if not rows:
        return {"available": False}
    r1 = lambda v: round(float(v), 1) if v is not None else None
    sectors: dict = {}
    for r in rows:
        sec = _norm_sector(r["sector"])
        if not sec:
            continue
        g = sectors.setdefault(sec, {"sector": sec, "n": 0, "rs_sum": 0, "stage2": 0})
        g["n"] += 1
        g["rs_sum"] += r["rs_rating"] or 0
        g["stage2"] += 1 if (r["stage"] or "").startswith("Stage 2") else 0
    sector_list = [{"sector": g["sector"], "n": g["n"], "avg_rs": round(g["rs_sum"] / g["n"]),
                    "pct_stage2": round(100 * g["stage2"] / g["n"])} for g in sectors.values() if g["n"] >= 3]
    sector_list.sort(key=lambda g: g["avg_rs"], reverse=True)
    leaders = [{"ticker": r["ticker"], "name": r["name"], "sector": _norm_sector(r["sector"]), "rs": r["rs_rating"],
                "close": r1(r["close"]), "from_high": r1(r["pct_from_high"]), "chg_1m": r1(r["chg_1m"]),
                "chg_3m": r1(r["chg_3m"]), "market_cap": r["market_cap"]}
               for r in rows if (r["rs_rating"] or 0) >= LEADERS_MIN_RS and (r["stage"] or "").startswith("Stage 2")]
    leaders.sort(key=lambda x: (-x["rs"], x["from_high"] if x["from_high"] is not None else -999))
    data = {"available": True, "updated_at": max(r["updated_at"] for r in rows).isoformat(), "universe": len(rows),
            "leaders": leaders[:60], "n_leaders": len(leaders), "sectors": sector_list}
    _leaders_cache.update(ts=now, data=data)
    return data


_sigctx_cache = {"ts": 0.0, "data": None}
SIGCTX_MIN_N = 10            # fewer past cases than this -> the site says "too few to judge" instead of a percentage


def _sigctx_data():
    """All independent past signals with a 10-day result (same rules as /api/pattern-stats), each tagged with the
    S&P 500 trend on its day and the SPY 10-trading-day return from that day (market_regime). Cached 10 minutes."""
    now = time.time()
    if _sigctx_cache["data"] is not None and now - _sigctx_cache["ts"] < 600:
        return _sigctx_cache["data"]
    with db_cursor(dict_cursor=True) as (conn, cur):
        cur.execute("""SELECT ticker, timestamp, pattern_type, rs_rating, forward_return_10d AS fwd_return
                       FROM scanned_stocks WHERE pattern_type IS NOT NULL AND forward_return_10d IS NOT NULL
                         AND timestamp >= %s
                       ORDER BY timestamp ASC""", (STATS_SINCE,))
        raw = cur.fetchall()
        regime = []
        if _table_exists(cur, "market_regime"):
            cur.execute("SELECT day, spy_close, spy_sma50, spy_sma200 FROM market_regime ORDER BY day")
            regime = cur.fetchall()
    days = [r["day"] for r in regime]
    closes = [r["spy_close"] for r in regime]
    info_by_day = {}
    for i, r in enumerate(regime):
        fwd = (closes[i + 10] / closes[i] - 1) * 100 if i + 10 < len(regime) and closes[i] and closes[i + 10] else None
        info_by_day[r["day"]] = (_trend_label(r["spy_close"], r["spy_sma50"], r["spy_sma200"]), fwd)
    import bisect
    sigs = []
    for s in _independent_signals(raw, 10):
        d = s["timestamp"].date()
        i = bisect.bisect_right(days, d) - 1          # that day, or the last trading day before it
        trend, spy_fwd = info_by_day.get(days[i], (None, None)) if i >= 0 and (d - days[i]).days <= 4 else (None, None)
        sigs.append({"ticker": s["ticker"], "pattern": s["pattern_type"], "rs": s["rs_rating"], "ret": s["fwd_return"],
                     "trend": trend, "spy": spy_fwd})
    _sigctx_cache.update(ts=now, data=sigs)
    return sigs


def _sigctx_slice(sigs):
    n = len(sigs)
    if not n:
        return {"n": 0}
    rets = [s["ret"] for s in sigs]
    spy = [s["spy"] for s in sigs if s["spy"] is not None]
    return {"n": n, "enough": n >= SIGCTX_MIN_N, "win_rate": round(100 * sum(1 for x in rets if x > 0) / n),
            "avg": round(sum(rets) / n, 2),
            "spy_avg": round(sum(spy) / len(spy), 2) if len(spy) >= max(3, n // 2) else None}


@app.get("/api/signal-context")
def get_signal_context(ticker: str = Query(..., max_length=12), pattern: str = Query(..., max_length=60)):
    """What happened after earlier signals like this one, 10 trading days later: the same pattern across the whole
    scanner, the same pattern while the S&P 500 was in an uptrend, the same pattern on stocks with RS >= 80, and this
    stock's own earlier signals (any pattern). Each slice: count, share that went up, average change, and the S&P 500
    over the same days."""
    ticker = _canon_ticker(ticker)
    sigs = _sigctx_data()
    same = [s for s in sigs if s["pattern"] == pattern]
    mine = [s for s in sigs if s["ticker"] == ticker]
    return {
        "ticker": ticker, "pattern": pattern, "horizon_days": 10,
        "pattern_all": _sigctx_slice(same),
        "pattern_uptrend": _sigctx_slice([s for s in same if s["trend"] == "up"]),
        "pattern_rs80": _sigctx_slice([s for s in same if (s["rs"] or 0) >= 80]),
        "ticker_all": _sigctx_slice(mine),
        "ticker_same_pattern": sum(1 for s in mine if s["pattern"] == pattern),
    }


INSIDER_BUY_DAYS = (7, 30, 90)
INSIDER_BUY_MIN_VALUES = (0, 100000, 250000, 1000000)


@app.get("/api/insider-buys")
def get_insider_buys_endpoint(days: int = Query(default=30, ge=1, le=90), min_value: float = Query(default=100000, ge=0)):
    # v50: any number was a new database read (min_value is a decimal: endless values). The site asks for days=30 only.
    return get_insider_buys(_nearest_choice(days, INSIDER_BUY_DAYS), _nearest_choice(min_value, INSIDER_BUY_MIN_VALUES))


@_cached_answer(max_keys=20)
def get_insider_buys(days: int = 30, min_value: float = 100000):
    """Open-market insider PURCHASES filed in the last `days`, one row per stock (all insiders together),
    newest first. Feeds the home-page list and the scanner tag."""
    with db_cursor(dict_cursor=True) as (conn, cur):
        if not _table_exists(cur, "insider_trades"):
            return {"available": False, "items": []}
        cur.execute("""SELECT ticker, owner_name, owner_title, is_director, is_officer, is_ten_pct, filed_date,
                              trade_date, shares, price
                       FROM insider_trades WHERE code = 'P' AND filed_date >= CURRENT_DATE - %s""", (days,))
        rows = cur.fetchall()
    by_ticker: dict = {}
    for r in rows:
        g = by_ticker.setdefault(r["ticker"], {"ticker": r["ticker"], "value": 0.0, "shares": 0.0, "owners": {},
                                               "last_filed": None, "last_trade": None})
        g["shares"] += r["shares"] or 0
        if r["price"]:
            g["value"] += (r["shares"] or 0) * r["price"]
        name = r["owner_name"] or "?"
        g["owners"].setdefault(name, {"name": name, **_insider_role(r)})
        if r["filed_date"] and (g["last_filed"] is None or r["filed_date"] > g["last_filed"]):
            g["last_filed"] = r["filed_date"]
        if r["trade_date"] and (g["last_trade"] is None or r["trade_date"] > g["last_trade"]):
            g["last_trade"] = r["trade_date"]
    items = []
    for g in by_ticker.values():
        if g["value"] < min_value:
            continue
        items.append({"ticker": g["ticker"], "value": round(g["value"]), "shares": round(g["shares"]),
                      "owners": list(g["owners"].values())[:4], "n_owners": len(g["owners"]),
                      "last_filed": g["last_filed"].isoformat() if g["last_filed"] else None,
                      "last_trade": g["last_trade"].isoformat() if g["last_trade"] else None})
    items.sort(key=lambda x: (x["last_filed"] or "", x["value"]), reverse=True)
    data = {"available": True, "days": days, "items": items[:60]}
    return data


# v70: the visitor log (visits.py). Replaces the single-click log of v14-v50 (analytics_events) and its two admin answers.
# Nothing here opens the database: the alert loop writes what waits in memory once an hour, when the database is awake.
@app.post("/api/track", status_code=204)
async def track_visit(request: Request):
    """The visit so far, from the visitor's browser (only with their permission). Always 204: a tab that was open since before
    v70 sends the old message, which is ignored."""
    if request.headers.get("origin") in ALLOWED_ORIGINS and not visits.is_bot(request.headers.get("user-agent") or ""):
        visits.LOG.add(visits.parse(await request.body()), request.headers.get("cf-ipcountry") or "", _client_ip(request),
                       ua=request.headers.get("user-agent") or "")
    return Response(status_code=204)


def _write_waiting_visits():
    """Every upload to GitHub restarts the server: what still waits in memory is written first."""
    if visits.LOG.changed or visits.LOG.forget or visits.LOG.counts:
        try:
            db_meter.set_source("server alerts")
            visits.LOG.flush(get_conn)
        except Exception as e:  # noqa: BLE001 — never holds up a restart
            print(f"[visits] write at shutdown failed: {type(e).__name__}: {e}")
