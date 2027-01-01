"""
Pipeline A - Swing Trading Scanner
==================================
Runs once daily, ~23:00 Israel time (after US market close).

Flow:
  1. Universe filter   -> S&P 500 (fetched live from a public CSV) + a
                          curated list of liquid extras/ETFs not in the
                          index, then liquid/mid/large-cap NYSE/NASDAQ only
                          (anti pump&dump)
  2. Trend structure    -> SMA50/150/200 position + order + slope, classified
                          into a Weinstein-style Stage 1-4 (see
                          compute_trend_structure) — this is what lets the
                          scan tell a breakout in a genuine uptrend apart
                          from the same pattern firing in a downtrend/basing
                          stock, instead of pattern-matching in a vacuum
  3. Relative Strength   -> IBD/O'Neil-style RS Rating (1-99): weighted
                          performance vs SPY over the past year, ranked as a
                          percentile across the whole universe (see
                          compute_rs_raw / compute_rs_ratings). A technically
                          valid pattern on a market laggard scores lower than
                          the same pattern on a genuine relative leader.
  3. Technical filter   -> descending-trendline breakout / ascending-trendline
                          support bounce / continuation pattern breakout
                          (see detect_* functions below)
  4. Volatility         -> ATR(14), both absolute and as % of price
  5. Earnings awareness -> flags + score penalty if a report is due within
                          the next 7 days (info["earningsTimestamp"] — no
                          extra API call, already part of the per-ticker
                          info dict fetched for market cap/exchange)
  5. Volume filter      -> breakout candle volume >= 20% above 20-day average volume
  6. Support/resistance -> real swing-high/swing-low levels (see
                          compute_support_resistance), not an arbitrary % of price
  7. DB upsert           -> scanned_stocks table
  (Social-media fusion and an OpenAI summary step used to be stubbed here;
  both were removed — the project deliberately runs with no AI/paid APIs.)

LEGAL NOTE
----------
Per project requirements, this system must never output direct buy/sell signals
or trade recommendations. All AI-generated text is instructed to stay factual
and descriptive (e.g. "the asset is drawing renewed interest" instead of
"the asset is a buy"). See disclaimer.md for the standard disclaimer text
to display on the site.

Requirements (pip install --break-system-packages):
    yfinance pandas numpy psycopg2-binary requests
"""

import json
import math
import os
import re
import time
import traceback
import psycopg2
import psycopg2.extras
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import dataclass, asdict
from datetime import datetime, timezone, timedelta, date, time as dtime
from typing import List, Optional, Dict, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yfinance as yf
import setups                                     # v120: ready / the move happened (also the stock page's levels)
from price_splits import price_pinned_by_deal     # v103: a stock bought for cash is not scanned
from price_splits import fix_unadjusted_splits, install_close_fix     # v65: splits Yahoo has not applied yet (also api_server.py)
install_close_fix()   # v93: a daily bar Yahoo sends without its close

DB_URL = os.environ.get("SWING_DB_PATH") or os.environ.get("DATABASE_URL")

# Universe to scan. This starter list covers major large/mid-cap names across
# several sectors so the live scan doesn't come back too sparse. For full
# market coverage, replace this with a complete NYSE/NASDAQ ticker list pulled
# from an exchange listing API (e.g. Financial Modeling Prep's /stock/list
# endpoint, or Polygon's /v3/reference/tickers) - that requires its own
# (free-tier) API key.
DEFAULT_UNIVERSE = [
    # Software / Cloud
    "MSFT", "CRM", "NOW", "SNOW", "PANW", "CRWD", "DDOG", "NET", "IGV",
    "OKTA", "ZS", "WDAY", "ADBE", "INTU", "TEAM", "HUBS", "MDB", "S",
    # Semiconductors
    "NVDA", "AMD", "AVGO", "SMH", "MU", "QCOM", "AMAT", "LRCX", "KLAC",
    "ARM", "ON", "MRVL", "TXN",
    # Consumer / E-commerce
    "AMZN", "SHOP", "ABNB", "UBER", "SBUX", "MELI", "CMG", "LULU", "DASH",
    "BKNG", "NKE",
    # Fintech
    "XYZ", "COIN", "PYPL", "AFRM", "HOOD", "SOFI",
    # AI / Data / Big Tech
    "PLTR", "GOOGL", "META", "AAPL", "MSTR", "IONQ",
    # Biotech / Health
    "MRNA", "ISRG", "DXCM", "LLY", "VRTX", "REGN",
    # Energy
    "XLE", "XOM", "CVX", "OXY", "SLB",
    # Industrials / Defense
    "CAT", "DE", "LMT", "RTX", "BA", "GE",
    # Financials / Banks
    "JPM", "GS", "MS", "SCHW", "XLF",
    # Airlines / Travel / Homebuilders
    "DAL", "LEN", "DHI", "NVR",
    # Retail
    "WMT", "COST", "TGT", "HD",
    # ETFs
    "QQQ", "SPY", "ARKK", "IWM", "XLK", "XBI",
]

MIN_AVG_VOLUME_20D = 1_500_000       # shares
MIN_PRICE = 10.0                      # USD
MIN_MARKET_CAP = 1_500_000_000        # USD -- anti pump & dump filter
ALLOWED_EXCHANGES = {"NMS", "NYQ", "NGM", "NCM"}  # yfinance exchange codes for NASDAQ/NYSE variants
BREAKOUT_VOLUME_THRESHOLD_PCT = 20.0   # lowered: breakout candle >= 20% above 20d avg vol
TRENDLINE_LOOKBACK_DAYS = 60           # wider window to catch more patterns
PER_TICKER_TIMEOUT_SEC = 15            # hard cap so a single hung yfinance call can't hang the whole container
INTER_TICKER_DELAY_SEC = 0.3           # small delay to avoid Yahoo Finance rate-limiting on a large universe
MAX_CONSECUTIVE_TIMEOUTS = 8           # circuit breaker: abort the scan early if Yahoo is clearly rate-limiting
                                        # hard right now, instead of piling up abandoned hung threads


def fetch_sp500_tickers() -> List[str]:
    """Pulls the current S&P 500 constituent list from a plain public CSV
    (free, no API key, updated whenever the index changes) — this is what
    takes the universe from ~90 hand-picked names to 500+.

    NOTE: this used to scrape Wikipedia's HTML table via pandas.read_html(),
    which needs lxml (or html5lib) installed to parse HTML. Adding lxml to
    requirements.txt is exactly what broke the Railway deploy — lxml often
    has to compile from source and can fail a build outright depending on
    what's available in the build image, which took down the *entire*
    deployment (API included), not just this one feature. A plain CSV needs
    none of that — pandas.read_csv has zero extra parsing dependencies.

    Falls back to just the curated DEFAULT_UNIVERSE below if the fetch ever
    fails (network issue, source unavailable, etc.) so a bad day for this
    one dependency can't zero out the whole scan.
    """
    try:
        import requests
        import io
        resp = requests.get(
            "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/master/data/constituents.csv",
            timeout=15,
        )
        resp.raise_for_status()
        table = pd.read_csv(io.StringIO(resp.text))
        symbols_col = table["Symbol"].astype(str).tolist()
        # yfinance uses '-' where this source uses '.' for share classes (e.g. BRK.B -> BRK-B)
        return [s.strip().replace(".", "-") for s in symbols_col if s.strip()]
    except Exception as e:
        print(f"[warn] failed to fetch S&P 500 list, using curated list only: {e}")
        return []


def fetch_nasdaq100_tickers() -> List[str]:
    """Same idea as fetch_sp500_tickers, for the Nasdaq-100 — used both to
    widen the scan universe and to tag each ticker's index membership for
    the heatmap feature (see SP500_SET/NASDAQ100_SET below)."""
    try:
        import requests
        import io
        resp = requests.get(
            "https://yfiua.github.io/index-constituents/constituents-nasdaq100.csv",
            timeout=15,
        )
        resp.raise_for_status()
        table = pd.read_csv(io.StringIO(resp.text))
        col = "Symbol" if "Symbol" in table.columns else table.columns[0]
        symbols_col = table[col].astype(str).tolist()
        return [s.strip().replace(".", "-") for s in symbols_col if s.strip()]
    except Exception as e:
        print(f"[warn] failed to fetch Nasdaq-100 list: {e}")
        return []


# Populated once per scan run (see scan_universe) so every ticker's
# universe_movers row can be tagged with which index(es) it belongs to —
# this is what powers the S&P 500 / Nasdaq 100 heatmap toggle without
# needing any separate data fetch for that feature.
SP500_SET: set = set()
NASDAQ100_SET: set = set()


def build_scan_universe() -> List[str]:
    """S&P 500 (broad coverage) + Nasdaq 100 + the curated extras below
    (liquid names and ETFs that aren't in either index, like QQQ/IWM/ARKK
    or newer high-momentum names) — deduplicated.

    Rotated by day-of-year: when Yahoo rate-limits mid-scan, the circuit
    breaker (MAX_CONSECUTIVE_TIMEOUTS) aborts early and everything after
    that point in the list never gets checked that run. With a fixed
    list order, that would systematically starve the SAME tail-end
    tickers of coverage every time it happens — including for the
    earnings calendar and every pattern detector, not just movers.
    Rotating the starting point spreads that risk evenly across the
    whole universe over time instead of leaving a permanent blind spot.
    """
    global SP500_SET, NASDAQ100_SET
    sp500 = fetch_sp500_tickers()
    nasdaq100 = fetch_nasdaq100_tickers()
    SP500_SET = set(sp500)
    NASDAQ100_SET = set(nasdaq100)
    combined = list(dict.fromkeys(sp500 + nasdaq100 + DEFAULT_UNIVERSE))  # dedup, preserve order
    rotate_by = datetime.now(timezone.utc).timetuple().tm_yday % len(combined)
    return combined[rotate_by:] + combined[:rotate_by]


# ------------------------------------------------------------------
# v27 (owner, 2.11.2026: "I want those stocks — big companies that move the market, with high volume"): the core
# universe above is ~520 names; every other US-listed common stock of EXTRA_MIN_MARKET_CAP+ is scanned too (~1,500
# more). Fetching each one the core way (.history + .info per ticker, ~2.5 s) would take over an hour, so the extras
# come from Nasdaq's public stock screener (market cap, sector, name, exchange) + yf.download in chunks of 100 for the
# prices. Same detectors, RS rating and leaders table; no .info -> no analyst estimates / short interest for them.
# ------------------------------------------------------------------
NASDAQ_SCREENER_URL = "https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=10000&exchange={ex}&download=true"
# v27 (owner, after the first wide scan: "so many stocks I never heard of"): $10B+ and $50M a day — ~860 stocks in
# all (was $2B / $20M = ~1,800, many small unknown names)
EXTRA_MIN_MARKET_CAP = 10_000_000_000
EXTRA_MIN_DOLLAR_VOLUME = 50_000_000       # 20-day average daily dollar volume (checked on the downloaded prices)
# ...OR a heavily traded name of $2B+ (owner: OKLO, CIFR, HIMS, RIOT — well known, not in the indexes): the market's
# own measure of "well known" is how much money changes hands. $150M a day on average, ~100 more names.
POPULAR_MIN_MARKET_CAP = 2_000_000_000
POPULAR_MIN_DOLLAR_VOLUME = 150_000_000
LIQUID_MIN_DOLLAR_VOLUME = 20_000_000      # the core list's liquidity filter: 1.5M shares OR this much a day
EXTRA_EXCHANGES = {"nasdaq": "NMS", "nyse": "NYQ"}   # Yahoo's codes, so passes_liquidity_and_cap_filter accepts them
EXTRA_CHUNK = 100
_NASDAQ_SECTOR_TO_YAHOO = {   # the site's sector filter uses Yahoo's names
    "Technology": "Technology", "Health Care": "Healthcare", "Finance": "Financial Services",
    "Consumer Discretionary": "Consumer Cyclical", "Consumer Staples": "Consumer Defensive",
    "Industrials": "Industrials", "Real Estate": "Real Estate", "Utilities": "Utilities", "Energy": "Energy",
    "Basic Materials": "Basic Materials", "Telecommunications": "Communication Services",
}
_NAME_SUFFIX_RE = re.compile(r"\s+(Common Stock|Class [A-Z] Common Stock|Ordinary Shares|American Depositary Shares?.*|"
                             r"Common Shares|Class [A-Z] Ordinary Shares|Subordinate Voting Shares)$", re.I)


# v105 (23.12.2026): from 17.12 Nasdaq's site stopped answering and the scan silently went on without any of these stocks. Now
# three sources in this order: Nasdaq, Yahoo's own screener, the last good list we saved. data_health.py (scan.extras) tells
# which one was used, and warns when the extras are missing.
EXTRA_LIST_MIN = 300                       # ~900 normally; a shorter answer is a broken one, the next source is tried
EXTRA_LIST_KEEP_DAYS = 30                  # an older saved list is not used (market caps and names go stale)
EXTRA_LOOSE_DOLLAR_VOLUME = 50_000_000     # the first cut for $2B-10B companies; the 20-day average decides in the scan
YAHOO_US_EXCHANGES = ("NMS", "NGM", "NCM", "NYQ")


def _extra_wanted(sym: str, price: float, mcap: float, dollar_volume: float) -> bool:
    return bool(re.fullmatch(r"[A-Z]{1,5}", sym)               # preferreds / warrants / units carry ^, / or - in the symbol
                and price >= MIN_PRICE and mcap >= POPULAR_MIN_MARKET_CAP
                and (mcap >= EXTRA_MIN_MARKET_CAP or dollar_volume >= EXTRA_LOOSE_DOLLAR_VOLUME))


def _extras_from_nasdaq() -> Dict[str, dict]:
    import requests
    out = {}
    for ex, code in EXTRA_EXCHANGES.items():       # an exchange that fails raises: half a list is not a list
        r = requests.get(NASDAQ_SCREENER_URL.format(ex=ex), timeout=25,
                         headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Accept": "application/json"})
        r.raise_for_status()
        for row in ((r.json() or {}).get("data") or {}).get("rows") or []:
            sym = str(row.get("symbol") or "").strip().upper()
            mcap, price = _nasdaq_num(row.get("marketCap")) or 0, _nasdaq_num(row.get("lastsale")) or 0
            if sym in out or not _extra_wanted(sym, price, mcap, price * (_nasdaq_num(row.get("volume")) or 0)):
                continue
            out[sym] = {"marketCap": mcap, "exchange": code,
                        "shortName": _NAME_SUFFIX_RE.sub("", str(row.get("name") or "").strip()) or None,
                        "sector": _NASDAQ_SECTOR_TO_YAHOO.get(str(row.get("sector") or "").strip())}
    return out


def _extras_from_yahoo() -> Dict[str, dict]:
    """The same list from Yahoo's screener, one sector at a time (its answer has no sector field): ~14 requests."""
    out = {}
    for sector in _NASDAQ_SECTOR_TO_YAHOO.values():
        query = yf.EquityQuery("and", [yf.EquityQuery("eq", ["sector", sector]),
                                       yf.EquityQuery("is-in", ["exchange", *YAHOO_US_EXCHANGES]),
                                       yf.EquityQuery("gte", ["intradaymarketcap", POPULAR_MIN_MARKET_CAP]),
                                       yf.EquityQuery("gte", ["intradayprice", MIN_PRICE])])
        for offset in range(0, 1000, 250):
            res = yf.screen(query, offset=offset, size=250, sortField="intradaymarketcap", sortAsc=False) or {}
            quotes = res.get("quotes") or []
            for q in quotes:
                sym, price = str(q.get("symbol") or "").upper(), q.get("regularMarketPrice") or 0
                mcap = q.get("marketCap") or 0
                volume = max(q.get("regularMarketVolume") or 0, q.get("averageDailyVolume3Month") or 0)
                if q.get("quoteType", "EQUITY") == "EQUITY" and _extra_wanted(sym, price, mcap, price * volume):
                    out[sym] = {"marketCap": float(mcap), "exchange": q.get("exchange") or "NMS",
                                "shortName": q.get("shortName") or q.get("longName"), "sector": sector}
            if not quotes or offset + len(quotes) >= (res.get("total") or 0):
                break
            time.sleep(INTER_TICKER_DELAY_SEC)
    return out


def _extras_saved() -> Dict[str, dict]:
    import econ_calendar as ec
    got = ec.snap_load(get_conn, "extra-universe", max_age=EXTRA_LIST_KEEP_DAYS * 86400)
    return (got[0] or {}).get("stocks") or {} if got else {}


def fetch_extra_universe(core: set) -> Tuple[Dict[str, dict], dict]:
    """({ticker: info-like dict (marketCap, exchange, sector, shortName)}, status) for US-listed common stocks of
    EXTRA_MIN_MARKET_CAP+ (or smaller and heavily traded) and $MIN_PRICE+ that are not in the core universe. status = which
    source gave the list and why the ones before it did not."""
    errors = []
    for name, read in (("nasdaq", _extras_from_nasdaq), ("yahoo", _extras_from_yahoo), ("saved list", _extras_saved)):
        try:
            stocks = read()
            if len(stocks) < EXTRA_LIST_MIN:
                raise ValueError(f"only {len(stocks)} stocks")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {type(e).__name__}: {str(e)[:80]}")
            print(f"[warn] extra universe, {errors[-1]}")
            continue
        if name != "saved list":
            try:
                import econ_calendar as ec
                ec.snap_save(get_conn, "extra-universe", {"source": name, "stocks": stocks})
            except Exception as e:  # noqa: BLE001
                print(f"[warn] saving the extra universe failed: {type(e).__name__}: {e}")
        out = {t: i for t, i in stocks.items() if t not in core}
        print(f"[info] extra universe: {len(out)} candidate(s) beyond the core list, from {name} (${EXTRA_MIN_MARKET_CAP / 1e9:.0f}B+, "
              f"or ${POPULAR_MIN_MARKET_CAP / 1e9:.0f}B+ and heavily traded — the 20-day average decides)")
        return out, {"source": name, "candidates": len(out), "errors": errors}
    return {}, {"source": None, "candidates": 0, "errors": errors}


def save_extras_status(status: dict):
    """econ_snapshots 'extra-scan', read by data_health.py (scan.extras)."""
    try:
        import econ_calendar as ec
        ec.snap_save(get_conn, "extra-scan", status)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] saving the state of the extra stocks failed: {type(e).__name__}: {e}")

YF_RETRY_MAX = 20     # more lost than this in one request = Yahoo is refusing (rate limit), a slow retry would not help


def _yf_frames(tickers: List[str], **kwargs) -> Dict[str, pd.DataFrame]:
    """v31c: yf.download for many tickers -> {ticker: its DataFrame}, only tickers with prices. threads=True can lose a
    random ticker (yfinance's cache: OperationalError 'database is locked', ALGN 3.11), so what came back empty gets one
    more try, one at a time. A failure of the first request is raised, as with yf.download itself."""
    def frames(df, names):
        out = {}
        if df is None or df.empty:
            return out
        for t in names:
            if isinstance(df.columns, pd.MultiIndex):
                if t not in df.columns.get_level_values(0):
                    continue
                h = df[t]
            elif len(names) == 1:         # a single ticker can come back with plain columns
                h = df
            else:
                continue
            if "Close" in h.columns and h["Close"].notna().any():
                out[t] = fix_unadjusted_splits(h)     # v65: a split Yahoo has not applied yet (EMBJ 17.11: "-76%")
        return out

    kwargs.setdefault("actions", True)                # v65: the "Stock Splits" column fix_unadjusted_splits needs
    out = frames(yf.download(tickers, group_by="ticker", auto_adjust=False, progress=False, threads=True, **kwargs), tickers)
    lost = [t for t in tickers if t not in out]
    if lost and len(lost) <= YF_RETRY_MAX:
        time.sleep(1)
        try:
            out.update(frames(yf.download(lost, group_by="ticker", auto_adjust=False, progress=False, threads=False, **kwargs), lost))
        except Exception as e:
            print(f"[warn] download retry for {len(lost)} ticker(s) failed: {type(e).__name__}: {e}")
        print(f"[info] download retry: {sum(t in out for t in lost)} of {len(lost)} recovered ({', '.join(lost)})")
    return out


def download_histories(tickers: List[str]) -> Dict[str, pd.DataFrame]:
    """2 years of daily prices for many tickers, EXTRA_CHUNK per request (actual prices, like _fetch_ticker_data)."""
    out = {}
    for i in range(0, len(tickers), EXTRA_CHUNK):
        chunk = tickers[i:i + EXTRA_CHUNK]
        try:
            df = _yf_frames(chunk, period="2y", interval="1d")
        except Exception as e:
            print(f"[warn] extra universe download {i}-{i + len(chunk)}: {type(e).__name__}: {e}")
            continue
        for t in chunk:
            try:
                h = df[t].dropna(subset=["Close"])
            except Exception:
                continue
            if len(h) >= 60:
                out[t] = h
        time.sleep(1)
    print(f"[info] extra universe: prices for {len(out)} of {len(tickers)}")
    return out


def upcoming_report_days() -> Dict[str, int]:
    """{ticker: days until its report} from the stored earnings calendar — the extras have no .info earnings date."""
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT ticker, MIN(report_date) FROM earnings_calendar WHERE report_date >= CURRENT_DATE GROUP BY ticker")
        today = datetime.now(timezone.utc).date()
        out = {t: (d - today).days for t, d in cur.fetchall()}
        cur.close()
        conn.close()
        return out
    except Exception as e:
        print(f"[warn] upcoming report days: {type(e).__name__}: {e}")
        return {}


# v69 (owner, 22.11.2026: "a lot of the volume the scanner flags is an earnings report — you can't build a pattern on
# that"). Measured on the scans of 3-6.11 (HISTORY §27.3עה): results 0-2 days after a report were no worse in general,
# but a momentum surge after a report — 16 of them — went on to -9% on average after 5 days and only 1 went up (without a
# report: -5.2%, 17%). The surge is a 5-day change, so when the report's reaction day is inside those 5 days, the surge IS
# the report: not shown. Every other result is kept and the site tags it "report N days ago".
POST_REPORT_TAG_DAYS = 5          # the site tags a result whose stock reacted to a report within this many trading days
POST_REPORT_SURGE_DAYS = 4        # reaction day among the last 5 bars (0-4 days ago) = the 5-day surge is the report
# v94 (owner's decision, 16.12.2026): a momentum surge alone is not a scan result. Against the S&P 500: -3.0% after 5 trading
# days (77 scans of November-December), and 1 of 13 beat it on the days not used to choose the rule (HISTORY §27.3קכ).
# Scanner only, like the quality gate: the stock page still names the pattern. A stock that has another pattern is listed by it.
LIST_MOMENTUM_SURGE = False


def keep_momentum(momentum, since_report):
    """The momentum surge if it may be a scan result, else None."""
    if not momentum or not LIST_MOMENTUM_SURGE or (since_report is not None and since_report <= POST_REPORT_SURGE_DAYS):
        return None
    return momentum


def recent_reports() -> Dict[str, tuple]:
    """{ticker: (report_date, session)} — each stock's latest report of the last 12 days, from the stored calendar.
    v76: only a report that really came: it has results, or the SEC confirmed its time (today's and yesterday's may still wait
    for theirs). VEEV, listed on 19.11.2026 and not reporting before December, was tagged "3 trading days after a report"."""
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("""SELECT DISTINCT ON (ticker) ticker, report_date, session FROM earnings_calendar
                       WHERE report_date BETWEEN CURRENT_DATE - 12 AND CURRENT_DATE
                         AND (report_date >= CURRENT_DATE - 1 OR eps_actual IS NOT NULL OR revenue_actual IS NOT NULL
                              OR session_source = 'sec')
                       ORDER BY ticker, report_date DESC""")
        out = {t: (d, s) for t, d, s in cur.fetchall()}
        cur.close()
        conn.close()
        return out
    except Exception as e:
        print(f"[warn] recent reports: {type(e).__name__}: {e}")
        return {}


def days_since_report(hist: pd.DataFrame, report_date, session) -> Optional[int]:
    """Trading days since the market's first reaction to the report: the report day itself for a morning (or unknown)
    release, the next bar for an evening one. 0 = the last bar is the reaction. None = not yet reacted, or longer ago
    than POST_REPORT_TAG_DAYS."""
    if report_date is None or hist is None or not len(hist):
        return None
    days = [ts.date() for ts in hist.index[-(POST_REPORT_TAG_DAYS + 3):]]
    after = [d for d in days if (d > report_date if session == "amc" else d >= report_date)]
    if not after:
        return None
    n = len(after) - 1
    return n if n <= POST_REPORT_TAG_DAYS else None



@dataclass
class ScanResult:
    ticker: str
    trigger_text_en: str
    trigger_text_he: str
    swing_score: int
    entry_price: float
    support_level: float
    resistance_targets: List[float]
    social_volume_spike_pct: float
    market_cap: float
    avg_volume_20d: float
    breakout_volume_pct: float
    exchange: str
    change_pct: float = 0.0
    ai_summary_en: Optional[str] = None
    ai_summary_he: Optional[str] = None
    sma50: Optional[float] = None
    sma150: Optional[float] = None
    sma200: Optional[float] = None
    trend_stage: Optional[str] = None
    atr_value: Optional[float] = None
    atr_pct: Optional[float] = None
    rs_rating: Optional[int] = None
    pattern_type: Optional[str] = None
    days_to_earnings: Optional[int] = None
    sector: Optional[str] = None          # v19: Yahoo's sector ("Technology"...) for the site's sector filter
    days_since_report: Optional[int] = None   # v69: trading days since the market reacted to an earnings report (0 = today)
    ready: Optional[dict] = None              # v120: setups.find_ready (kept in econ_snapshots 'setups', not in this table)


# ------------------------------------------------------------------
# Step 1+2+3: Liquidity + Technical + Volume filters
# ------------------------------------------------------------------

def passes_liquidity_and_cap_filter(ticker: str, info: dict, hist: pd.DataFrame) -> bool:
    """Anti pump-and-dump gate: real exchange, real size, real liquidity."""
    if hist.empty or len(hist) < TRENDLINE_LOOKBACK_DAYS:
        return False

    price = hist["Close"].iloc[-1]
    avg_vol_20d = hist["Volume"].tail(20).mean()
    market_cap = info.get("marketCap") or 0
    exchange = info.get("exchange", "")

    if price < MIN_PRICE:
        return False
    # v27: OR $20M a day — a $500 stock trading 300K shares ($150M a day) is liquid, the share count alone cut it out
    if avg_vol_20d < MIN_AVG_VOLUME_20D and avg_vol_20d * price < LIQUID_MIN_DOLLAR_VOLUME:
        return False
    if market_cap < MIN_MARKET_CAP:
        return False
    if exchange not in ALLOWED_EXCHANGES:
        return False
    return True


# ------------------------------------------------------------------
# Trend structure (Weinstein/Minervini-style "trend template") + ATR
# ------------------------------------------------------------------
# This is the piece that was missing before: pattern detectors below can
# flag a technically-valid breakout on a stock that's still in a long-term
# downtrend, which is a much lower-quality setup than the same breakout
# happening on a stock in a genuine Stage 2 uptrend (price above a RISING
# 150/200-day MA, in the right order). Computing this once per ticker and
# feeding it into both the score and the displayed reasoning is what makes
# the scan precise instead of just pattern-matching in a vacuum.

def compute_trend_structure(hist: pd.DataFrame) -> Optional[dict]:
    """Returns SMA50/150/200, whether price/MAs are in bullish order, and a
    Stage 1-4 classification (Weinstein stage analysis):
      Stage 1 - Basing:      price chopping around a flat/falling 150MA
      Stage 2 - Uptrend:     price > rising SMA50 > SMA150 > SMA200 (the
                              "buy zone" — this is what the Google chart
                              example in the request shows)
      Stage 3 - Topping:     price below/around a flattening 150MA after an uptrend
      Stage 4 - Downtrend:   price < falling SMA150 < SMA200
    """
    if len(hist) < 210:
        return None
    closes = hist["Close"]
    sma50 = closes.rolling(50).mean()
    sma150 = closes.rolling(150).mean()
    sma200 = closes.rolling(200).mean()
    if sma200.isna().iloc[-1]:
        return None

    price = float(closes.iloc[-1])
    s50, s150, s200 = float(sma50.iloc[-1]), float(sma150.iloc[-1]), float(sma200.iloc[-1])
    # slope over the last ~20 bars — sign matters more than magnitude here
    sma150_slope = float(sma150.iloc[-1] - sma150.iloc[-20]) if not sma150.iloc[-20:].isna().any() else 0.0
    sma200_slope = float(sma200.iloc[-1] - sma200.iloc[-20]) if not sma200.iloc[-20:].isna().any() else 0.0

    above_50 = price > s50
    above_150 = price > s150
    above_200 = price > s200
    bullish_order = s50 > s150 > s200  # short-term MA above medium above long-term

    if above_50 and above_150 and above_200 and bullish_order and sma150_slope > 0:
        stage = "Stage 2 - Uptrend"
    elif price < s150 and price < s200 and sma150_slope < 0:
        stage = "Stage 4 - Downtrend"
    elif above_150 and sma150_slope <= 0:
        stage = "Stage 3 - Topping"
    else:
        stage = "Stage 1 - Basing"

    return {
        "sma50": round(s50, 2), "sma150": round(s150, 2), "sma200": round(s200, 2),
        "above_sma50": above_50, "above_sma150": above_150, "above_sma200": above_200,
        "bullish_ma_order": bullish_order, "sma150_rising": sma150_slope > 0,
        "sma200_rising": sma200_slope > 0, "stage": stage,
    }


def compute_atr(hist: pd.DataFrame, period: int = 14) -> Optional[dict]:
    """Average True Range (Wilder's) — the standard volatility yardstick for
    sizing stops/targets, shown here the same way most charting platforms
    display it (absolute $ value + % of price)."""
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
    return {"atr_value": round(atr_val, 2), "atr_pct": round(atr_val / price * 100, 2)}


def find_swing_points(values: np.ndarray, mode: str = "high", window: int = 2) -> List[tuple]:
    """Generalized local-extremum finder shared by every pattern detector
    below (previously each detector reimplemented its own copy of this).
    Returns [(index, value), ...] for swing highs (mode='high') or swing
    lows (mode='low')."""
    points = []
    for i in range(window, len(values) - window):
        if mode == "high":
            if all(values[i] > values[i - k] for k in range(1, window + 1)) and \
               all(values[i] > values[i + k] for k in range(1, window + 1)):
                points.append((i, float(values[i])))
        else:
            if all(values[i] < values[i - k] for k in range(1, window + 1)) and \
               all(values[i] < values[i + k] for k in range(1, window + 1)):
                points.append((i, float(values[i])))
    return points


def compute_support_resistance(hist: pd.DataFrame, lookback: int = 120) -> dict:
    """Real support/resistance from actual swing highs/lows in recent price
    structure, replacing the old placeholder (which was just close*1.05 and
    close*1.10 — not a real technical level at all). Support = the nearest
    genuine swing low below current price; resistance = the nearest 1-2
    genuine swing highs above current price (prior highs price will need to
    clear), falling back to the recent 20-day low/a round % above price only
    if the window doesn't have enough real structure to work with."""
    window = hist.tail(lookback).reset_index(drop=True)
    price = float(window["Close"].iloc[-1])

    swing_lows = find_swing_points(window["Low"].values, mode="low")
    swing_highs = find_swing_points(window["High"].values, mode="high")

    supports_below = sorted([v for _, v in swing_lows if v < price], reverse=True)
    resistances_above = sorted([v for _, v in swing_highs if v > price])

    support = supports_below[0] if supports_below else float(hist["Low"].tail(20).min())
    resistance_targets = resistances_above[:2] if resistances_above else [
        round(price * 1.05, 2), round(price * 1.10, 2)
    ]
    return {"support_level": round(support, 2), "resistance_targets": [round(r, 2) for r in resistance_targets]}


# ------------------------------------------------------------------
# Trendlines — how a line is chosen (v7)
# ------------------------------------------------------------------
# A trendline is drawn the way a trader draws it by hand: through two real
# swing points (wick lows for a support line, wick highs for a resistance
# line), and it is only VALID if no candle pierces it. The old version fit
# a least-squares line through all swing lows, which runs through the
# MIDDLE of the lows — price kept dipping below it, so the drawn line hung
# in the middle of the candles instead of under them.
#
# Among all valid lines we prefer the one with the most touches, then the
# longest span, then the most recent last touch. api_server.py has a twin
# copy of this function (_fit_trendline) — change both together.
TRENDLINE_SEARCH_DAYS = 250        # how far back the two anchor points may be (v18: was 150 — only a MAXIMUM; the
                                   # line is chosen by touches/fit, so it can be short or long. KO's Jan->Oct line,
                                   # 8 touches incl. the early-October bounce, started before the old 150-bar limit)
TRENDLINE_TOLERANCE = 0.005        # a wick may pierce the line by at most 0.5% (v18: was 1.5% — KO's line from 20 Jan
                                   # cut through the 4 Jun low by 1.4% and was still "valid"; at 0.5% the line found is
                                   # the one a trader draws: 7 Jan $67.27 -> 4 Jun -> 5 Oct)
TRENDLINE_TOUCH_TOL = 0.01         # a swing point within 1% of the line counts as a touch
TRENDLINE_MIN_SPAN_BARS = 15       # anchors must be at least this many bars apart
TRENDLINE_MIN_TOUCHES = 3          # 2 anchors + at least 1 more real touch = a confirmed line
TRENDLINE_WICK_BARS = 3            # v55 (owner, AVGO 12.11.2026): on the 3 sessions just before a breakout only the CLOSE
                                   # has to stay under a falling line. AVGO gapped up on 11.11, its high went 3.9% over
                                   # the line from the 3.6 high and it closed $1 under it; the next day it closed 6.5%
                                   # above — and the scanner said nothing, because the 11.11 wick had "cut" the line.


def fit_trendline(window: pd.DataFrame, kind: str, accept=None, free_bars: int = 1) -> Optional[dict]:
    """kind='support': rising line under swing lows. kind='resistance':
    falling line over swing highs. `accept(fit)` lets the caller keep only
    lines that are relevant today (e.g. price is right at the line).
    `free_bars` (resistance only): how many of the last bars may be above the
    line — 1 = today may break out (the scanner); the stock page passes more
    to find a line that was broken a few sessions ago."""
    support = (kind == "support")
    vals = window["Low"].values if support else window["High"].values
    all_closes = window["Close"].values
    n = len(vals)
    if n < 40:
        return None
    pts = find_swing_points(vals, mode="low" if support else "high")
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
            if i2 - i1 < TRENDLINE_MIN_SPAN_BARS:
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
                viol = float(((line - seg) / line).max())              # wicks below the line
            else:
                # highs above the line, up to the free bars; on the TRENDLINE_WICK_BARS bars before them only the close
                end = n - free_bars - i1
                body = max(1, end - TRENDLINE_WICK_BARS)
                viol = float(((seg[:body] - line[:body]) / line[:body]).max())
                if end > body:
                    viol = max(viol, float(((all_closes[i1 + body:i1 + end] - line[body:end]) / line[body:end]).max()))
            if viol > TRENDLINE_TOLERANCE:
                continue
            touches = [(i, v) for (i, v) in pts if i >= i1
                       and abs(v - (v1 + slope * (i - i1))) / (v1 + slope * (i - i1)) <= TRENDLINE_TOUCH_TOL]
            if len(touches) < TRENDLINE_MIN_TOUCHES:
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


# v65 (approved by the owner 18.11.2026): a BOUNCE needs buyers on the day itself. On 17.11.2026 the market fell (429 of
# 503 down) and 118 bounce scans came out (a normal day: 5-30): every stock that fell onto a support and closed a cent
# above it counted, even one that closed near the day's low. Now the close has to be at least this far up the day's
# range (0 = at the low, 1 = at the high). Measured on the scans of 6-17.11.2026 (final daily bars from Yahoo): 17.11
# 118 -> 37, 16.11 31 -> 12, the quiet days (6, 9, 10, 11.11) 26 of 27 kept. 0.4 and not 0.5: ZS on 13.11 (the owner's
# own example of an old resistance tested as support) closed at 0.497. Twin: api_server._BOUNCE_MIN_CLOSE_POS.
BOUNCE_MIN_CLOSE_POS = 0.4


def closed_off_the_low(hist: pd.DataFrame) -> bool:
    """Today's close at least BOUNCE_MIN_CLOSE_POS up the day's range (twin: api_server._closed_off_the_low)."""
    try:
        high, low, close = (float(hist[c].iloc[-1]) for c in ("High", "Low", "Close"))
    except Exception:  # noqa: BLE001
        return True
    if not high > low:
        return True
    return (close - low) / (high - low) >= BOUNCE_MIN_CLOSE_POS


def detect_ascending_trendline_support(hist: pd.DataFrame) -> Optional[dict]:
    """Price bouncing off a RISING support line that really runs under the
    swing lows (see fit_trendline). Flagged when today's close is 0-3%
    above the line AND a candle in the last 3 sessions touched it — a
    real bounce, not just proximity. A continuation signal inside an
    existing uptrend. v65: and today closed off its low (closed_off_the_low)."""
    if not closed_off_the_low(hist):
        return None
    window = hist.tail(TRENDLINE_SEARCH_DAYS).reset_index(drop=True)
    # "Bounce" = holding 0-3% above the line AND a candle in the last 3 sessions
    # actually came down to it (within 1.5%) — not just sitting near a line
    # it never tested.
    fit = fit_trendline(
        window, "support",
        lambda f: 0 <= f["dist_pct"] <= 3.0 and f["recent_low"] <= f["value_today"] * 1.015,
    )
    if not fit:
        return None
    return {
        "trendline_value": round(fit["value_today"], 2),
        "distance_pct": round(fit["dist_pct"], 1),
        "touches": len(fit["touches"]),
    }


def detect_ma150_support_bounce(hist: pd.DataFrame) -> Optional[dict]:
    """The 150-day MA acting as dynamic support in an uptrend — price
    pulls back to (or slightly through) the line and bounces off it, the
    way a stock can repeatedly "respect" its 150-day average for months
    before eventually breaking it (the ANET reference chart from the
    request: repeated bounces off the rising 150 MA, each one a decent
    entry, until it finally broke down through it).

    Distinct from detect_ascending_trendline_support (a diagonal line
    fit through swing lows) — this uses the 150-day SMA itself as the
    level being tested, which is a specific, widely-watched level for
    a lot of technical traders rather than a subjective trendline.

    Requires: the 150 MA itself sloping up (confirms a genuine uptrend,
    not a flat/declining average some other price action happens to sit
    near), price was clearly trading above the MA in the days just
    before the touch (a pullback within an uptrend, not a stock already
    stuck below a falling average), today's low came within
    BOUNCE_TOLERANCE_PCT of the MA, and today's close finished back
    above it (a bounce, not a breakdown through it).
    """
    BOUNCE_TOLERANCE_PCT = 0.03   # today's low must come within 3% of the MA to count as "testing" it
    MIN_PRIOR_ABOVE_PCT = 0.7     # at least 70% of the 10 closes before today were above the MA

    if len(hist) < 170 or not closed_off_the_low(hist):      # v65
        return None
    closes = hist["Close"]
    sma150 = closes.rolling(150).mean()
    if sma150.isna().iloc[-21:].any():
        return None

    slope = float(sma150.iloc[-1] - sma150.iloc[-20])
    if slope <= 0:
        return None  # MA itself isn't rising -> not a genuine uptrend to "respect"

    ma_today = float(sma150.iloc[-1])
    if ma_today <= 0:
        return None

    today_low = float(hist["Low"].iloc[-1])
    today_close = float(closes.iloc[-1])

    distance_pct = abs(today_low - ma_today) / ma_today
    if distance_pct > BOUNCE_TOLERANCE_PCT:
        return None
    if today_close <= ma_today:
        return None  # still below/at the MA -> not a confirmed bounce yet

    # Confirm this is a pullback within an uptrend, not a stock that was
    # already sitting below the MA for a while (that's more like a
    # breakout setup — see detect_ma150_breakout below — than one
    # "respecting support").
    prior_closes = closes.iloc[-11:-1]
    prior_sma = sma150.iloc[-11:-1]
    prior_above = (prior_closes > prior_sma).mean()
    if prior_above < MIN_PRIOR_ABOVE_PCT:
        return None

    return {
        "ma150": round(ma_today, 2),
        "distance_pct": round(distance_pct * 100, 1),
    }


def detect_horizontal_level_bounce(hist: pd.DataFrame, lookback: int = 150) -> Optional[dict]:
    """The AMZN/AVGO pattern from the request: price repeatedly testing the
    SAME horizontal price level (not a diagonal trendline — that's
    detect_ascending_trendline_support above) and bouncing off it again.
    A level only counts as "real" support/resistance here if price has
    actually touched it 2+ times before — a single old swing low isn't a
    validated level, it's just a random dip. More touches = a level more
    traders are watching = a stronger reaction when price returns to it.

    Method: cluster nearby swing lows (within LEVEL_CLUSTER_PCT of each
    other) to find levels tested multiple times; flag when today's low
    came within BOUNCE_TOLERANCE_PCT of that level and today's close
    finished back above it (a bounce, not a breakdown through it)."""
    LEVEL_CLUSTER_PCT = 0.02     # swing lows within 2% of each other = "the same level"
    BOUNCE_TOLERANCE_PCT = 0.015  # today's low must come within 1.5% of the level to count as "testing" it
    MIN_TOUCHES = 2
    # v27 (owner, LEN 30.10.2026): a bounce = a pullback FROM ABOVE onto the level. LEN, IP and LOW were below their
    # level on 8-9 of the 10 previous closes — price coming up through it from below, not support holding.
    MIN_PRIOR_ABOVE_PCT = 0.6    # at least 6 of the 10 closes before today were above the level

    if not closed_off_the_low(hist):                         # v65 (covers flipped_level_bounce too)
        return None
    window = hist.tail(lookback).reset_index(drop=True)
    if len(window) < 30:
        return None

    swing_lows = find_swing_points(window["Low"].values, mode="low")
    if len(swing_lows) < MIN_TOUCHES:
        return flipped_level_bounce(hist)

    vals = sorted(v for _, v in swing_lows)
    # Simple 1D clustering: walk the sorted lows, group consecutive ones
    # that stay within LEVEL_CLUSTER_PCT of the group's running average.
    clusters = []
    current = [vals[0]]
    for v in vals[1:]:
        avg = sum(current) / len(current)
        if abs(v - avg) / avg <= LEVEL_CLUSTER_PCT:
            current.append(v)
        else:
            clusters.append(current)
            current = [v]
    clusters.append(current)

    validated_levels = [(sum(c) / len(c), len(c)) for c in clusters if len(c) >= MIN_TOUCHES]
    if not validated_levels:
        return flipped_level_bounce(hist)

    today_low = float(window["Low"].iloc[-1])
    today_close = float(window["Close"].iloc[-1])
    prior_closes = window["Close"].values[-11:-1]

    # If several validated levels qualify, the one closest to today's low
    # is the one actually in play right now.
    best = None
    best_dist = None
    for level, touches in validated_levels:
        if level <= 0:
            continue
        dist_pct = abs(today_low - level) / level
        if dist_pct <= BOUNCE_TOLERANCE_PCT and today_close > level \
                and float((prior_closes > level).mean()) >= MIN_PRIOR_ABOVE_PCT:
            # BUGFIX: this used to compare the fraction (0.012) against the
            # already-rounded PERCENT stored in best["distance_pct"] (1.2),
            # so the comparison was almost always True and the LAST
            # qualifying level won instead of the closest one. Track the
            # raw fraction separately so "closest to today's low" is real.
            if best is None or dist_pct < best_dist:
                best_dist = dist_pct
                best = {"level": round(level, 2), "touches": touches, "distance_pct": round(dist_pct * 100, 2)}
    return best or flipped_level_bounce(hist)


def close_crossings(closes, lo: float, hi: float) -> int:
    """How many times the closes moved from one side of the band lo..hi to the other (twin: api_server._crossings)."""
    side = np.where(closes > hi, 1, np.where(closes < lo, -1, 0))
    side = side[side != 0]
    return int((side[1:] != side[:-1]).sum()) if len(side) > 1 else 0


FLIP_TEST_BARS = 10            # the highs that make the level are all older than this
FLIP_MAX_PIERCE = 0.03         # today's low may dip up to 3% under the level, as long as the close is back above it


def flipped_level_bounce(hist: pd.DataFrame) -> Optional[dict]:
    """v55b (owner, ZS 13.11.2026, approved 16.11): old RESISTANCE tested as support. ZS: three swing highs at $191
    (26 May, 18 and 31 August), a breakout in September, and in November the price came back down onto $191 and closed
    above it. detect_horizontal_level_bounce looks at swing LOWS only, so it never saw this.

    A level = 2+ swing highs within 2% of each other in the last TRENDLINE_SEARCH_DAYS bars, all older than
    FLIP_TEST_BARS; its price is the FIRST of those highs (the wick the line is drawn on). Flagged when today's low is
    between 3% under and 1.5% over the level, today's close is above it, at least 6 of the 10 closes before today were
    above it (it was broken, and this is a pullback from above), and the closes did not cross it more times than it
    was touched (a level sliced again and again is not a level). Twin: api_server._scanner_rule_flipped_level."""
    if not closed_off_the_low(hist):                         # v65
        return None
    window = hist.tail(TRENDLINE_SEARCH_DAYS).reset_index(drop=True)
    n = len(window)
    if n < 60:
        return None
    closes = window["Close"].values
    pts = sorted((p for p in find_swing_points(window["High"].values, mode="high") if p[0] < n - FLIP_TEST_BARS),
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
    today_close = float(closes[-1])
    prior_closes = closes[-11:-1]
    best = None
    best_dist = None
    for c in clusters:
        if len(c) < 2:
            continue
        first_idx, level = min(c, key=lambda p: p[0])
        if level <= 0 or today_close <= level:
            continue
        if not (level * (1 - FLIP_MAX_PIERCE) <= today_low <= level * 1.015):
            continue
        if float((prior_closes > level).mean()) < 0.6:
            continue
        if close_crossings(closes[first_idx:], level * 0.99, level * 1.01) > len(c):
            continue
        dist = abs(today_low - level) / level
        if best is None or dist < best_dist:
            best_dist = dist
            best = {"level": round(level, 2), "touches": len(c), "distance_pct": round(dist * 100, 2),
                    "role_reversal": True, "first_bar": int(first_idx)}
    return best



def detect_descending_trendline_breakout(hist: pd.DataFrame) -> Optional[dict]:
    """Breakout above a FALLING resistance line that really runs over the
    swing highs (see fit_trendline). Freshness rule: yesterday's close was
    still at/below the line and today's close is above it — otherwise a
    stock that broke out weeks ago would re-flag every day."""
    window = hist.tail(TRENDLINE_SEARCH_DAYS).reset_index(drop=True)
    fit = fit_trendline(
        window, "resistance",
        lambda f: f["close"] > f["value_today"] and f["prev_close"] <= f["prev_value"],
    )
    if not fit:
        return None
    return {
        "trendline_value": float(fit["value_today"]),
        "breakout_price": float(fit["close"]),
    }


def detect_horizontal_resistance_breakout(hist: pd.DataFrame, lookback: int = 150) -> Optional[dict]:
    """The FTI pattern from the request: price tests a horizontal
    resistance level, pulls back, then comes back and actually breaks
    through it — the mirror image of detect_horizontal_level_bounce
    above, but for a breakout instead of a bounce.

    v18 (owner, 27.10.2026): a level must have been tested at least
    MIN_LEVEL_TOUCHES (2) times. A single prior spike high used to count
    (the old GOOGL 2025 example), but on ANET it produced a "resistance"
    made of one wick next to real support/resistance zones — noise, not
    a level. Twin rule in api_server._setup_horizontal_resistance_breakout.

    Method: cluster nearby swing highs (within LEVEL_CLUSTER_PCT) to
    group repeat tests of the same level; flag when today's close breaks
    above the level by at least MIN_BREAKOUT_PCT (a hair above it isn't a
    convincing break — FTI's example cleared its ~$77.78 level by several
    points, not a few cents)."""
    LEVEL_CLUSTER_PCT = 0.02
    MIN_BREAKOUT_PCT = 0.01   # close must clear the level by at least 1%
    MIN_LEVEL_TOUCHES = 2     # v18: a level = at least two swing highs

    window = hist.tail(lookback).reset_index(drop=True)
    if len(window) < 30:
        return None

    swing_highs = find_swing_points(window["High"].values, mode="high")
    if not swing_highs:
        return None

    pts = sorted(swing_highs, key=lambda p: p[1])
    clusters = []
    current = [pts[0]]
    for p in pts[1:]:
        avg = sum(v for _, v in current) / len(current)
        if abs(p[1] - avg) / avg <= LEVEL_CLUSTER_PCT:
            current.append(p)
        else:
            clusters.append(current)
            current = [p]
    clusters.append(current)

    # (level, touches, bar of the LAST touch)
    levels = [(sum(v for _, v in c) / len(c), len(c), max(i for i, _ in c)) for c in clusters]

    closes = window["Close"].values
    today_close = float(closes[-1])
    # Only a level BELOW today's close can have just been broken through;
    # among those, the highest one is the most recent/relevant ceiling
    # that was cleared (breaking a lower old level isn't news if a higher
    # one was already broken earlier).
    broken = [lv for lv in levels
              if lv[0] > 0 and lv[1] >= MIN_LEVEL_TOUCHES and today_close >= lv[0] * (1 + MIN_BREAKOUT_PCT)]
    if not broken:
        return None
    level, touches, last_touch = max(broken, key=lambda x: x[0])

    # Freshness check: this must be the level's breakout DAY, not a level
    # price cleared long ago. v18c (owner, ANET 27.10.2026): checking only
    # yesterday's close was not enough — ANET cleared its June level in
    # early July, ran to $217, fell back onto the level and bounced, and
    # the bounce was flagged as a "breakout". Now no close between the
    # level's last touch and yesterday may have cleared it: today must be
    # the FIRST break since the level formed. Twin: api_server
    # _setup_horizontal_resistance_breakout.
    if any(float(c) >= level * (1 + MIN_BREAKOUT_PCT) for c in closes[last_touch + 1:-1]):
        return None

    return {"level": round(level, 2), "touches": touches, "breakout_pct": round((today_close/level - 1) * 100, 2)}


def detect_52w_high_breakout(hist: pd.DataFrame) -> Optional[dict]:
    """Detects when price breaks above its 52-week high — very bullish signal."""
    if len(hist) < 252:
        return None
    week52_high = hist["High"].iloc[-252:-1].max()
    today_close = float(hist["Close"].iloc[-1])
    if today_close > week52_high:
        return {"breakout_price": today_close, "week52_high": float(week52_high)}
    return None


def detect_momentum_surge(hist: pd.DataFrame) -> Optional[dict]:
    """Detects a strong 5-day momentum surge with rising volume."""
    if len(hist) < 25:
        return None
    close_5d_ago = float(hist["Close"].iloc[-6])
    close_today = float(hist["Close"].iloc[-1])
    pct_change = ((close_today - close_5d_ago) / close_5d_ago) * 100
    avg_vol = hist["Volume"].iloc[-21:-1].mean()
    recent_vol = hist["Volume"].iloc[-5:].mean()
    vol_surge = ((recent_vol - avg_vol) / avg_vol) * 100 if avg_vol > 0 else 0
    if pct_change >= 5.0 and vol_surge >= 15.0:
        return {"pct_change_5d": round(pct_change, 1), "vol_surge_pct": round(vol_surge, 1)}
    return None


def check_breakout_volume(hist: pd.DataFrame) -> float:
    """Returns the % by which today's volume exceeds the 20d average (0 if below)."""
    avg_vol_20d = hist["Volume"].iloc[-21:-1].mean()
    today_vol = hist["Volume"].iloc[-1]
    if avg_vol_20d <= 0:
        return 0.0
    pct_above = ((today_vol - avg_vol_20d) / avg_vol_20d) * 100
    # IMPORTANT: round() on a numpy/pandas scalar returns another numpy
    # scalar, not a native Python float — despite this function's type
    # hint. psycopg2 can't properly adapt numpy types when they land in
    # a query parameter; it silently falls back to their repr() (e.g.
    # "np.float64(76.0)"), which gets embedded as literal invalid SQL
    # text and crashes with "schema np does not exist". Casting to
    # float() here guarantees a real Python float leaves this function.
    return float(round(max(0.0, pct_above), 1))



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
# breakout: first close above the rim within the last CUP_FRESH_BARS bars and
# not more than CUP_MAX_EXTENSION above it.
# api_server.py keeps a twin (_find_cup) — change both together.
CUP_SEARCH_BARS = 130
CUP_MIN_BARS = 20
CUP_MAX_BARS = 110
CUP_MIN_DEPTH = 0.12
CUP_MAX_DEPTH = 0.35
CUP_RIM_TOL = 0.05
CUP_FRESH_BARS = 5
CUP_MAX_EXTENSION = 0.08


def find_cup(closes) -> Optional[dict]:
    """Best cup ending at the last bar, or None. `closes` = 1-D numpy array."""
    n = len(closes)
    if n < CUP_MIN_BARS + 10:
        return None
    best = None
    for iL in range(4, n - CUP_MIN_BARS):
        pL = float(closes[iL])
        # left rim must be a real local high (highest close within +-4 bars)
        if pL < closes[max(0, iL - 4):iL + 5].max():
            continue
        # walk right: drop >= MIN_DEPTH, then recover to within RIM_TOL of pL
        low, iB, dropped, iR = pL, iL, False, None
        for k in range(iL + 1, min(n, iL + CUP_MAX_BARS + 1)):
            c = float(closes[k])
            if c > pL * 1.02 and not dropped:
                break                        # a higher high came first: pL is not the rim
            if c < low:
                low, iB = c, k
            if (pL - low) / pL >= CUP_MIN_DEPTH:
                dropped = True
            if dropped and c >= pL * (1 - CUP_RIM_TOL):
                iR = k
                break
        if iR is None:
            continue
        depth = (pL - low) / pL
        span = iR - iL
        if depth > CUP_MAX_DEPTH or span < CUP_MIN_BARS:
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
            if today < pL * (1 - CUP_RIM_TOL):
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


def detect_cup_and_handle(hist: pd.DataFrame) -> Optional[dict]:
    """Fresh cup breakout (see find_cup). Returns None unless the first close
    above the cup's rim happened within CUP_FRESH_BARS bars and price is not
    more than CUP_MAX_EXTENSION above the rim."""
    window = hist.tail(CUP_SEARCH_BARS)
    if len(window) < 65:
        return None
    cup = find_cup(window["Close"].values)
    if not cup or cup["iX"] is None:
        return None
    if cup["days_since_breakout"] > CUP_FRESH_BARS or cup["extension"] > CUP_MAX_EXTENSION:
        return None
    return {
        "left_rim": round(cup["pL"], 2),
        "cup_bottom": round(cup["pB"], 2),
        "handle": cup["handle"],
        "depth_pct": round(cup["depth"] * 100, 1),
    }


def detect_bull_flag(hist: pd.DataFrame) -> Optional[dict]:
    """
    Bull Flag heuristic:
    - Pole: strong rally of 8%+ over 5-15 bars
    - Flag: tight consolidation (pullback < 50% of pole) over 5-20 bars
    - Breakout: today's close breaks above the flag's upper boundary
    """
    if len(hist) < 30:
        return None
    closes = hist["Close"].values

    # scan for a pole: find the best 10-bar rally in the last 50 bars
    best_pole_pct = 0.0
    best_pole_end = -1
    scan = closes[-50:]
    for i in range(5, len(scan) - 5):
        for pole_len in [5, 7, 10, 12, 15]:
            if i - pole_len < 0:
                continue
            pct = (scan[i] - scan[i - pole_len]) / scan[i - pole_len] * 100
            if pct > best_pole_pct:
                best_pole_pct = pct
                best_pole_end = i

    if best_pole_pct < 8.0 or best_pole_end < 0:
        return None

    # flag = consolidation after the pole top
    pole_top = scan[best_pole_end]
    flag_section = scan[best_pole_end:]
    if len(flag_section) < 5:
        return None

    flag_low = flag_section.min()
    pullback_pct = (pole_top - flag_low) / pole_top * 100

    # pullback should be less than 50% of the pole
    if pullback_pct > best_pole_pct * 0.5:
        return None

    # breakout = the FIRST close at/above the flag's high (pole top included), at least 4 bars after the pole top.
    # v27 (owner, LOW/LEN/KIM 30.10.2026): today must be that first close — a stock that broke out yesterday and
    # closed higher again today used to be re-flagged as a "breakout". Twin: api_server._bull_flag_breakout_bar.
    if bull_flag_breakout_bar(scan, best_pole_end) != len(scan) - 1:
        return None
    return {"pole_pct": round(best_pole_pct, 1), "pullback_pct": round(pullback_pct, 1)}


def bull_flag_breakout_bar(scan, pole_end: int) -> Optional[int]:
    """Index of the first close >= every close since the pole top, at least 4 bars after it; None if none yet."""
    for k in range(pole_end + 4, len(scan)):
        if scan[k] >= scan[pole_end:k].max():
            return k
    return None


def detect_ascending_triangle(hist: pd.DataFrame) -> Optional[dict]:
    """
    Ascending Triangle heuristic:
    - Flat resistance: top 3 highs in last 40 bars within 2% of each other
    - Rising support: each successive low is higher than the previous
    - Breakout: today's close above the flat resistance
    """
    if len(hist) < 45:
        return None
    window = hist.tail(45).reset_index(drop=True)
    highs = window["High"].values
    lows = window["Low"].values
    closes = window["Close"].values

    # find local swing highs
    swing_highs = []
    for i in range(2, len(highs) - 2):
        if highs[i] > highs[i-1] and highs[i] > highs[i-2] and \
           highs[i] > highs[i+1] and highs[i] > highs[i+2]:
            swing_highs.append(highs[i])

    if len(swing_highs) < 3:
        return None

    # check flat resistance: top 3 highs within 2%
    top3 = sorted(swing_highs)[-3:]
    resistance = np.mean(top3)
    if (max(top3) - min(top3)) / resistance > 0.02:
        return None

    # check rising lows: find swing lows and verify they're rising
    swing_lows = []
    for i in range(2, len(lows) - 2):
        if lows[i] < lows[i-1] and lows[i] < lows[i-2] and \
           lows[i] < lows[i+1] and lows[i] < lows[i+2]:
            swing_lows.append(lows[i])

    if len(swing_lows) < 2:
        return None
    if swing_lows[-1] <= swing_lows[-2]:  # lows must be rising
        return None

    # breakout above resistance
    today_close = float(closes[-1])
    if today_close > resistance:
        # Freshness check (see detect_horizontal_resistance_breakout for
        # why): yesterday's close must not have already cleared the
        # resistance, or this is a stale breakout from days/weeks ago
        # re-triggering, not today's actual move.
        if len(closes) >= 2 and float(closes[-2]) > resistance:
            return None
        return {"resistance": round(float(resistance), 2)}
    return None


def detect_golden_cross(hist: pd.DataFrame) -> Optional[dict]:
    """
    Golden Cross heuristic:
    - 50-day SMA crosses above the 200-day SMA within the last 3 bars.
    - Classic long-term bullish trend-change signal.
    """
    if len(hist) < 210:
        return None
    closes = hist["Close"]
    sma50 = closes.rolling(50).mean()
    sma200 = closes.rolling(200).mean()
    if sma50.isna().iloc[-4:].any() or sma200.isna().iloc[-4:].any():
        return None

    diff_today = float(sma50.iloc[-1] - sma200.iloc[-1])
    # look back up to 3 bars for the actual cross-over point
    for lookback in range(0, 3):
        prev = float(sma50.iloc[-2 - lookback] - sma200.iloc[-2 - lookback])
        if prev <= 0 and diff_today > 0:
            return {
                "sma50": round(float(sma50.iloc[-1]), 2),
                "sma200": round(float(sma200.iloc[-1]), 2),
            }
    return None


def detect_ma150_breakout(hist: pd.DataFrame) -> Optional[dict]:
    """Price reclaiming the 150-day MA after being below it — often an
    early signal of a stock going from basing/downtrend into recovery.
    The ANET reference chart from the request shows this exact sequence:
    repeated bounces off the MA while it acted as support, then a
    breakdown through it (the MA flips to resistance for a while), and
    finally a breakout back above it that led into a strong sustained
    uptrend — "worth knowing about" per the request, as a possible good
    entry point.

    Freshness-checked like the other breakout detectors in this file:
    yesterday's close must still have been at/below the MA, with today
    the actual crossing day — otherwise a stock that crossed weeks ago
    and kept climbing away from the MA would re-flag this every scan.
    """
    if len(hist) < 170:
        return None
    closes = hist["Close"]
    sma150 = closes.rolling(150).mean()
    if sma150.isna().iloc[-20:].any():
        return None

    ma_today = float(sma150.iloc[-1])
    ma_yesterday = float(sma150.iloc[-2])
    today_close = float(closes.iloc[-1])
    prev_close = float(closes.iloc[-2])
    if ma_today <= 0 or ma_yesterday <= 0:
        return None
    rising = float(sma150.iloc[-1] - sma150.iloc[-20]) > 0

    if prev_close <= ma_yesterday and today_close > ma_today:
        return {"ma150": round(ma_today, 2), "held": False, "ma_rising": rising}
    # v27 (owner, LEN 30.10.2026): LEN reclaimed the MA on light volume, so the volume gate dropped it. A SECOND close
    # above the MA (crossed yesterday, still above today) confirms the reclaim instead of volume. Twin: api_server
    # _scanner_rule_ma150_breakout.
    if float(closes.iloc[-3]) <= float(sma150.iloc[-3]) and prev_close > ma_yesterday and today_close > ma_today:
        return {"ma150": round(ma_today, 2), "held": True, "ma_rising": rising}
    return None


def detect_double_bottom(hist: pd.DataFrame) -> Optional[dict]:
    """
    Double Bottom ("W") heuristic:
    - Two swing lows in the last ~60 bars within 3% of each other.
    - A peak (the "neckline") between them, at least 8% above the lows.
    - Breakout: today's close above the neckline.
    """
    if len(hist) < 60:
        return None
    window = hist.tail(60).reset_index(drop=True)
    lows = window["Low"].values
    closes = window["Close"].values
    n = len(lows)

    swing_idx, swing_val = [], []
    for i in range(3, n - 3):
        if lows[i] < lows[i - 1] and lows[i] < lows[i - 2] and \
           lows[i] < lows[i + 1] and lows[i] < lows[i + 2]:
            swing_idx.append(i)
            swing_val.append(lows[i])

    if len(swing_idx) < 2:
        return None

    # take the two lowest swing lows, far enough apart to be distinct bottoms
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

    neckline = float(closes[lo_idx:hi_idx + 1].max())
    if lo_low <= 0 or (neckline - lo_low) / lo_low < 0.08:
        return None  # not enough of a bounce between the two bottoms

    today_close = float(closes[-1])
    if today_close <= neckline:
        return None
    # v27 (owner, IFF/IR 30.10.2026): only the breakout DAY — the first close above the neckline after the second
    # bottom. IFF broke out 13 sessions earlier and was still flagged daily. Twin: api_server._setup_double_bottom.
    if (closes[hi_idx + 1:-1] > neckline).any():
        return None
    return {"neckline": round(neckline, 2), "bottom_price": round(float(min(lo_low, hi_low)), 2)}


def _macd_lines(closes: pd.Series):
    ema12 = closes.ewm(span=12, adjust=False).mean()
    ema26 = closes.ewm(span=26, adjust=False).mean()
    macd = ema12 - ema26
    signal = macd.ewm(span=9, adjust=False).mean()
    return macd, signal


def detect_macd_bullish_crossover(hist: pd.DataFrame) -> Optional[dict]:
    """
    MACD Bullish Crossover:
    - The MACD line crosses above its signal line within the last 2 bars.
    - Standard 12/26/9 EMA settings.
    """
    if len(hist) < 40:
        return None
    macd, signal = _macd_lines(hist["Close"])
    diff_today = float(macd.iloc[-1] - signal.iloc[-1])
    diff_yesterday = float(macd.iloc[-2] - signal.iloc[-2])
    if diff_yesterday <= 0 and diff_today > 0:
        return {"macd": round(float(macd.iloc[-1]), 3), "signal": round(float(signal.iloc[-1]), 3)}
    return None


def _rsi(closes: pd.Series, period: int = 14) -> pd.Series:
    delta = closes.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))
    return rsi.fillna(50)


def detect_rsi_oversold_bounce(hist: pd.DataFrame) -> Optional[dict]:
    """
    RSI Oversold Bounce:
    - RSI(14) dipped below 30 at some point in the last 10 bars.
    - Today RSI closes back above 30, with price ticking up -> early reversal signal.
    """
    if len(hist) < 30:
        return None
    rsi = _rsi(hist["Close"])
    recent = rsi.tail(11)
    if not (recent.iloc[:-1] < 30).any():
        return None
    if rsi.iloc[-1] <= 30:
        return None
    today_close = float(hist["Close"].iloc[-1])
    yesterday_close = float(hist["Close"].iloc[-2])
    if today_close > yesterday_close:
        return {"rsi": round(float(rsi.iloc[-1]), 1)}
    return None


# ------------------------------------------------------------------
# Step 6: DB upsert
# ------------------------------------------------------------------

def get_conn():
    return psycopg2.connect(DB_URL)


# GitHub Actions' `schedule` trigger isn't guaranteed to fire exactly on
# time (documented delays during high load, especially at popular
# round-number minutes). To compensate we run this workflow twice per
# session (a primary trigger + a backup ~15 min later) instead of once.
# This guard makes that safe: if the primary already completed a scan
# recently, the backup run exits immediately instead of scanning twice
# and writing duplicate rows for the same session.
MIN_MINUTES_BETWEEN_SCANS = 90


def should_skip_scan(conn):
    cur = conn.cursor()
    cur.execute("SELECT MAX(timestamp) FROM scanned_stocks;")
    last_ts = cur.fetchone()[0]
    cur.close()
    if last_ts is None:
        return False
    age_minutes = (datetime.now(timezone.utc) - last_ts).total_seconds() / 60
    if age_minutes < MIN_MINUTES_BETWEEN_SCANS:
        print(f"[info] last scan was {age_minutes:.0f} min ago (< {MIN_MINUTES_BETWEEN_SCANS}) "
              f"— skipping, this run is treated as a backup trigger for the same session.")
        return True
    return False


_db_ready = False     # v34: once per run — a quick refresh called this three times, ~45 statements each


def init_db():
    global _db_ready
    if _db_ready:
        return
    conn = get_conn()
    cur = conn.cursor()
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
    """)
    # ADD COLUMN IF NOT EXISTS patches a table that was already created
    # before this column existed (CREATE TABLE IF NOT EXISTS above is a
    # no-op once the table exists, so this is needed for already-deployed DBs).
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS change_pct REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sma50 REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sma150 REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sma200 REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS trend_stage TEXT;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS atr_value REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS atr_pct REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS rs_rating INTEGER;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS pattern_type TEXT;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS forward_return_10d REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS forward_return_20d REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS days_to_earnings INTEGER;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS days_since_report INTEGER;")   # v69
    # Demo-portfolio simulation (stop / target / time exit) — see simulate_trade()
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sim_stop REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sim_target REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sim_exit_reason TEXT;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sim_exit_price REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sim_exit_days INTEGER;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sim_exit_date DATE;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sim_exit_return REAL;")
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sim_rules INTEGER;")   # v41: SIM_RULES_VERSION of the outcome
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS score_rules INTEGER;") # v42: SCORE_RULES_VERSION of swing_score
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS fwd_rules INTEGER;")   # v117: FORWARD_RULES_VERSION of the returns
    cur.execute("ALTER TABLE scanned_stocks ADD COLUMN IF NOT EXISTS sector TEXT;")   # v19: sector filter
    cur.execute("""
        CREATE TABLE IF NOT EXISTS universe_movers (
            ticker TEXT PRIMARY KEY,
            change_pct REAL,
            close_price REAL,
            timestamp TIMESTAMPTZ DEFAULT NOW()
        );
    """)
    cur.execute("ALTER TABLE universe_movers ADD COLUMN IF NOT EXISTS in_sp500 BOOLEAN DEFAULT FALSE;")
    cur.execute("ALTER TABLE universe_movers ADD COLUMN IF NOT EXISTS in_nasdaq100 BOOLEAN DEFAULT FALSE;")
    cur.execute("ALTER TABLE universe_movers ADD COLUMN IF NOT EXISTS market_cap REAL;")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS earnings_calendar (
            ticker TEXT NOT NULL,
            report_date DATE NOT NULL,
            session TEXT,
            market_cap REAL,
            eps_estimate REAL,
            eps_actual REAL,
            surprise_pct REAL,
            revenue_estimate REAL,
            revenue_actual REAL,
            revenue_surprise_pct REAL,
            updated_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (ticker, report_date)
        );
    """)
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS revenue_estimate REAL;")
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS revenue_actual REAL;")
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS revenue_surprise_pct REAL;")
    # Provenance: WHICH period each stored "actual" really belongs to. Added
    # after Micron/Jabil/FactSet showed the PREVIOUS quarter's revenue (and for
    # Micron its EPS) as if it were the report that had just come out.
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS revenue_period_end DATE;")
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS eps_source_date DATE;")
    # v27: options-implied move before the report (refresh_implied_moves)
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS implied_move_pct REAL;")
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS implied_move_expiry DATE;")
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS implied_move_at TIMESTAMPTZ;")
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS company_name TEXT;")   # v27: Nasdaq's name
    # v68: 'sec' = the time (and day) confirmed by the SEC filing of the press release (confirm_earnings_times)
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS session_source TEXT;")
    cur.execute("""CREATE TABLE IF NOT EXISTS earnings_time_fix (
                       ticker TEXT NOT NULL, listed_date DATE NOT NULL, real_date DATE, session TEXT,
                       accepted_at TIMESTAMPTZ, checked_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (ticker, listed_date))""")
    cur.execute("ALTER TABLE earnings_calendar ADD COLUMN IF NOT EXISTS eps_from_release BOOLEAN DEFAULT FALSE;")   # v33
    # Values stored before provenance existed can't be verified, so drop them
    # once; the next scan refetches them with the validated logic. Idempotent:
    # every value written from now on carries its provenance date.
    cur.execute("""UPDATE earnings_calendar SET revenue_actual = NULL, revenue_surprise_pct = NULL
                   WHERE revenue_actual IS NOT NULL AND revenue_period_end IS NULL;""")
    cur.execute("""UPDATE earnings_calendar SET eps_actual = NULL, eps_estimate = NULL, surprise_pct = NULL
                   WHERE (eps_actual IS NOT NULL OR eps_estimate IS NOT NULL) AND eps_source_date IS NULL;""")
    conn.commit()
    cur.close()
    conn.close()
    _db_ready = True


def _native(v):
    """Converts a numpy scalar (float64, int64, bool_, etc.) to its native
    Python equivalent. psycopg2 doesn't have a proper adapter for numpy
    types — passing one as a query parameter can silently fall back to
    embedding its repr() (e.g. "np.float64(76.0)") as literal, invalid SQL
    text instead of a real value, which crashes with a cryptic Postgres
    parse error. Any pandas/numpy computation anywhere upstream can leak
    one of these in, so this is applied as a blanket safety net right
    before the values hit the database, not just fixed at the one
    known source."""
    if isinstance(v, np.generic):
        v = v.item()
    # NaN/Infinity must never reach a REAL column: Postgres stores it happily,
    # but the API then cannot serialize it to JSON (heatmap/backtest 500).
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def upsert_scan_result(conn, result):
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO scanned_stocks (
            ticker, trigger_text_he, trigger_text_en, swing_score,
            entry_price, support_level, resistance_targets,
            social_volume_spike_pct, ai_summary_he, ai_summary_en,
            market_cap, avg_volume_20d, breakout_volume_pct, exchange,
            change_pct, sma50, sma150, sma200, trend_stage, atr_value, atr_pct,
            rs_rating, pattern_type, days_to_earnings, sector, timestamp, score_rules, days_since_report
        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """,
        (
            result.ticker, result.trigger_text_he, result.trigger_text_en,
            _native(result.swing_score), _native(result.entry_price), _native(result.support_level),
            json.dumps([_native(x) for x in result.resistance_targets]), _native(result.social_volume_spike_pct),
            result.ai_summary_he, result.ai_summary_en, _native(result.market_cap),
            _native(result.avg_volume_20d), _native(result.breakout_volume_pct), result.exchange,
            _native(result.change_pct), _native(result.sma50), _native(result.sma150), _native(result.sma200),
            result.trend_stage, _native(result.atr_value), _native(result.atr_pct), _native(result.rs_rating),
            result.pattern_type, _native(result.days_to_earnings), result.sector, datetime.now(timezone.utc).isoformat(),
            SCORE_RULES_VERSION, _native(result.days_since_report),
        ),
    )
    conn.commit()
    cur.close()


# ------------------------------------------------------------------
# Resilient data fetch — a single hung yfinance call (Yahoo rate-limit,
# network stall, etc.) must never be able to hang the whole container.
# Every fetch runs in a worker thread with a hard wall-clock timeout;
# if it doesn't return in time we abandon it and move to the next ticker.
# ------------------------------------------------------------------

def _fetch_ticker_data(ticker: str):
    tk = yf.Ticker(ticker)
    # NOTE: this used to be period="6mo" (~126 trading days). That's LESS
    # than the 210 bars compute_trend_structure() requires for SMA200 + its
    # slope check — meaning the whole trend-stage feature was silently
    # returning None for every single ticker since it was added. 2y gives
    # enough room for SMA200 and for the RS Rating's 12-month lookback below.
    # v18: actual (not dividend-adjusted) prices, like TradingView — levels and trendlines must sit on the wicks the
    # trader sees (KO: adjusted lows were 0.58% lower before the last dividend, which moved the support zone and the line)
    hist = fix_unadjusted_splits(tk.history(period="2y", interval="1d", auto_adjust=False))   # v65 (price_splits.py)
    info = tk.info
    return hist, info


def fetch_ticker_data_with_timeout(ticker: str, timeout: int = PER_TICKER_TIMEOUT_SEC):
    """Runs the yfinance fetch in a worker thread with a hard timeout.
    Raises on failure or timeout — caller is expected to catch and skip.
    Uses shutdown(wait=False) so a hung request doesn't block us waiting
    for it to finish; the orphaned thread is abandoned and cleaned up
    by the interpreter once it eventually returns (or never does)."""
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(_fetch_ticker_data, ticker)
        return future.result(timeout=timeout)  # raises FutureTimeoutError if it hangs
    finally:
        executor.shutdown(wait=False)


# ------------------------------------------------------------------
# Relative Strength (RS) Rating — IBD/O'Neil style: how has this stock
# performed vs. the S&P 500 (SPY) over the past year, weighted so recent
# performance counts more? This is the main lever for scan PRECISION: a
# technically valid breakout on a stock that's been quietly lagging the
# market for a year is a much weaker signal than the same breakout on a
# stock that's been genuinely outperforming. Computed once per scan run
# across the whole universe, then ranked into a 1-99 percentile so "RS 90"
# means "outperforming 90% of everything else scanned today" — the same
# scale IBD uses, which the user may already be familiar with.
# ------------------------------------------------------------------

RS_LOOKBACK_WEIGHTS = {63: 0.4, 126: 0.2, 189: 0.2, 252: 0.2}  # ~3/6/9/12 months, weighted


def fetch_benchmark_returns() -> Dict[int, float]:
    """SPY's own return over each lookback window — the yardstick every
    ticker's RS score gets compared against. Fetched once per scan run,
    not once per ticker."""
    try:
        spy_hist = yf.Ticker("SPY").history(period="2y", interval="1d", auto_adjust=False)   # same basis as the stocks
        closes = spy_hist["Close"]
        rets = {}
        for days in RS_LOOKBACK_WEIGHTS:
            if len(closes) > days:
                rets[days] = float(closes.iloc[-1] / closes.iloc[-days - 1] - 1)
        return rets
    except Exception as e:
        print(f"[warn] failed to fetch SPY benchmark for RS Rating: {e}")
        return {}


def compute_rs_raw(hist: pd.DataFrame, benchmark_rets: Dict[int, float]) -> Optional[float]:
    """Weighted excess return vs SPY across the available lookback windows.
    Positive = outperforming the market over that horizon, negative = lagging."""
    if not benchmark_rets:
        return None
    closes = hist["Close"]
    score = 0.0
    total_weight = 0.0
    for days, weight in RS_LOOKBACK_WEIGHTS.items():
        if len(closes) > days and days in benchmark_rets:
            stock_ret = float(closes.iloc[-1] / closes.iloc[-days - 1] - 1)
            score += weight * (stock_ret - benchmark_rets[days])
            total_weight += weight
    if total_weight == 0:
        return None
    return score / total_weight


def compute_rs_ratings(rs_raw_by_ticker: Dict[str, float]) -> Dict[str, int]:
    """Converts raw excess-return scores into a 1-99 percentile rank across
    everything scanned this run — the actual "RS Rating" number."""
    if not rs_raw_by_ticker:
        return {}
    ranked = sorted(rs_raw_by_ticker.items(), key=lambda kv: kv[1])
    n = len(ranked)
    ratings = {}
    for i, (ticker, _) in enumerate(ranked):
        ratings[ticker] = int(round((i / max(n - 1, 1)) * 98)) + 1  # 1..99
    return ratings


# ------------------------------------------------------------------
# Earnings-date awareness — a real risk-management concern for swing
# trades: entering a breakout right before an earnings report means the
# stock can gap hard against you overnight, regardless of how good the
# technical setup looked the day before. Uses info["earningsTimestamp"],
# which is already part of the per-ticker info dict fetched for market cap
# etc. — no extra API call needed.
# ------------------------------------------------------------------

EARNINGS_WARNING_WINDOW_DAYS = 7  # flag + score penalty inside this window


# ------------------------------------------------------------------
# The scan score (v42). One function, used for today's results and to recompute the stored ones
# (rescore_since_stats_start), so the same result always gets the same score.
#
# Until v42 volume added up to +20 and a strong RS one step of +8: the first 8 results of 9.11.2026 were all
# exactly 100 (the demo portfolio buys the top 3 of a day, so it could not tell them apart), while the v27
# measurement on 3,687 past results found that volume made no difference and RS did. Now RS counts point by
# point and volume only breaks ties. There is no evidence yet that a higher score means a better outcome —
# the demo portfolio's "does a higher score help" table will show.
#   base      : the pattern (structural patterns 68-80, pure-indicator ones 40-45, as before)
#   touches   : +2 for each test of a horizontal level beyond the second, up to +8 (as before)
#   volume    : up to +2 (at 100% above the 20-day average); not for the patterns that never had a volume bonus
#   trend     : Stage 2 +8, Stage 3 -10, Stage 4 -20 (as before)
#   RS        : 70 and up: (RS - 70) x 0.345, up to +10; 40-69: nothing, as before (a stock reclaiming its 150-day
#               MA — a setup the owner asked to keep, outside the quality gate — has a middling RS by nature: with a
#               penalty there, FERG of 9.11.2026 fell from 88 to 55); under 40: (RS - 40) x 0.75, down to -15 at RS 20
#   earnings  : -12 when the report is within EARNINGS_WARNING_WINDOW_DAYS (as before)
# ------------------------------------------------------------------
SCORE_RULES_VERSION = 2       # raise it when swing_score_of changes: results since STATS_SINCE are scored again
SCORE_PATTERN_BASE = {
    "cup_handle": 80, "double_bottom": 79, "52w_high": 78, "cup_no_handle": 76,
    "horizontal_resistance_breakout": 75, "golden_cross": 74, "ma150_breakout": 73, "bull_flag": 72,
    "ma150_support_bounce": 70, "ascending_trendline": 69, "ascending_triangle": 68, "horizontal_level_bounce": 68,
    "descending_trendline_breakout": 55, "macd_cross": 45, "momentum_surge": 44, "rsi_bounce": 40,
}
SCORE_NO_VOLUME_BONUS = {"ascending_trendline", "ma150_support_bounce", "horizontal_level_bounce"}
SCORE_TREND = {"Stage 2 - Uptrend": 8, "Stage 3 - Topping": -10, "Stage 4 - Downtrend": -20}


def swing_score_of(pattern_type, vol_pct, trend_stage, rs_rating, days_to_earnings, trigger_text_en="") -> int:
    """The 1-100 score of a scan result. Everything it needs is stored with the result (the number of tests of a
    horizontal level, and the second close above the 150-day MA, are read from the English trigger text)."""
    score = float(SCORE_PATTERN_BASE.get(pattern_type, 55))
    text = trigger_text_en or ""
    if pattern_type in ("horizontal_resistance_breakout", "horizontal_level_bounce"):
        m = re.search(r"tested (\d+)x", text)
        if m:
            score += max(0, min(int(m.group(1)) - 2, 4)) * 2
    held = pattern_type == "ma150_breakout" and "second close" in text      # confirmed by time, not by volume
    if pattern_type not in SCORE_NO_VOLUME_BONUS and not held and vol_pct is not None and math.isfinite(float(vol_pct)):
        score += min(2.0, max(0.0, float(vol_pct)) / 50)
    score += SCORE_TREND.get(trend_stage, 0)
    if rs_rating is not None:
        rs = float(rs_rating)
        score += min(10.0, (rs - 70) * 0.345) if rs >= 70 else max(-15.0, (rs - 40) * 0.75) if rs < 40 else 0.0
    if days_to_earnings is not None and 0 <= days_to_earnings <= EARNINGS_WARNING_WINDOW_DAYS:
        score -= 12
    return int(round(max(1.0, min(100.0, score))))


def compute_days_to_earnings(info: dict) -> Optional[int]:
    ts = info.get("earningsTimestamp")
    if not ts:
        return None
    try:
        earnings_date = datetime.fromtimestamp(ts, tz=timezone.utc).date()
        today = datetime.now(timezone.utc).date()
        return (earnings_date - today).days
    except Exception:
        return None


# ------------------------------------------------------------------
# Orchestration
# ------------------------------------------------------------------

def scan_universe(universe: List[str] = None, target_language: str = "he") -> List[ScanResult]:
    with_extras = universe is None
    universe = universe or build_scan_universe()
    # v27: the extra $2B+ stocks (see fetch_extra_universe) — no .info; their prices are downloaded in chunks when the
    # loop reaches them (after the ~20-minute core list, so the latest bar is as fresh as the core's)
    extra_info: Dict[str, dict] = {}
    extra_hist: Dict[str, pd.DataFrame] = {}
    extra_report_days: Dict[str, int] = {}
    extras_status: dict = {}
    extras_scanned = 0
    if with_extras:
        try:
            extra_info, extras_status = fetch_extra_universe(set(universe))
            extra_report_days = upcoming_report_days()
        except Exception as e:
            print(f"[warn] extra universe failed — scanning the core list only: {type(e).__name__}: {e}")
            extra_info = {}
            extras_status = {"source": None, "candidates": 0, "errors": [f"{type(e).__name__}: {str(e)[:80]}"]}
    extras_downloaded = False
    reports = recent_reports()          # v69: one query for the whole scan
    surges_aside: List[str] = []
    deal_checked: set = set()          # v103
    deal_stocks: List[str] = []
    waiting = load_setups() if with_extras else []     # v120: the stocks already waiting for their move
    waiting_by_ticker = {r["ticker"]: r for r in waiting}
    last_bar_day = None
    results: List[ScanResult] = []
    consecutive_timeouts = 0
    all_changes: List[tuple] = []  # (ticker, change_pct, close, market_cap) for EVERY ticker fetched —
                                     # a reliable fallback for the movers strip if Yahoo's
                                     # whole-market screener endpoint is unavailable, since
                                     # this uses .history(), the endpoint proven to work here.
    earnings_candidates: List[tuple] = []  # (ticker, market_cap, earnings_timestamp) — piggybacks
                                     # on the .info fetch every ticker already gets above, so the
                                     # weekly earnings calendar costs zero extra yfinance calls.
    estimate_rows: List[tuple] = []  # analyst EPS estimates per ticker, from the same .info fetch (see save_stock_estimates)
    benchmark_rets = fetch_benchmark_returns()
    rs_raw_by_ticker: Dict[str, float] = {}  # computed for every ticker fetched, used for
                                              # percentile ranking after the full loop below
    leader_rows: Dict[str, dict] = {}        # v25: every liquid stock's leadership data (see save_stock_leaders)

    core_aborted = False
    for ticker in universe + list(extra_info):
        is_extra = ticker in extra_info
        if is_extra:
            if not extras_downloaded:
                extras_downloaded = True
                try:
                    extra_hist = download_histories(list(extra_info))
                except Exception as e:
                    print(f"[warn] extra universe download failed: {type(e).__name__}: {e}")
            if ticker not in extra_hist:
                continue
            hist, info = extra_hist[ticker], extra_info[ticker]
            tail = hist.tail(20)
            dollar_vol = float((tail["Close"] * tail["Volume"]).mean())
            big = (info.get("marketCap") or 0) >= EXTRA_MIN_MARKET_CAP and dollar_vol >= EXTRA_MIN_DOLLAR_VOLUME
            if not (big or dollar_vol >= POPULAR_MIN_DOLLAR_VOLUME):
                continue                       # neither large nor heavily traded — not for this scan
            extras_scanned += 1
        elif core_aborted:
            continue
        try:
            if not is_extra:
                hist, info = fetch_ticker_data_with_timeout(ticker)
                consecutive_timeouts = 0  # reset on any successful fetch
        except FutureTimeoutError:
            print(f"[warn] {ticker}: timed out after {PER_TICKER_TIMEOUT_SEC}s, skipping")
            consecutive_timeouts += 1
            if consecutive_timeouts >= MAX_CONSECUTIVE_TIMEOUTS:
                # Yahoo is very likely heavily rate-limiting right now. Each
                # timeout leaves an abandoned thread still trying to connect
                # in the background — piling up dozens of these can exhaust
                # memory and get the whole container OOM-killed with no
                # Python traceback (which is what made past crashes silent).
                # Better to stop cleanly now and keep whatever we already found.
                print(f"[fatal] {consecutive_timeouts} consecutive timeouts — Yahoo Finance appears to be "
                      f"heavily rate-limiting right now. Aborting scan early to avoid resource exhaustion. "
                      f"Saving the {len(results)} result(s) found so far.")
                core_aborted = True     # v27: the rest of the core list is skipped; the already-downloaded extras still run
            continue
        except Exception as e:
            print(f"[warn] failed to fetch {ticker}: {e}")
            consecutive_timeouts = 0
            continue
        finally:
            if not is_extra:
                time.sleep(INTER_TICKER_DELAY_SEC)  # be gentle with Yahoo Finance's rate limits

        if hist is not None and len(hist) >= 2:
            try:
                _close_now = float(hist["Close"].iloc[-1])
                _prev_close = float(hist["Close"].iloc[-2])
                _chg = round(((_close_now - _prev_close) / _prev_close) * 100, 2) if _prev_close else 0.0
                # info is already fetched above for the liquidity/cap
                # filter — capturing market_cap here too (for the WHOLE
                # universe, not just tickers that end up flagged) is
                # what lets the heatmap size tiles by actual company
                # size instead of every ticker getting an identical box.
                _mcap = (info or {}).get("marketCap")
                all_changes.append((ticker, _chg, round(_close_now, 2), _mcap))
                _earnings_ts = (info or {}).get("earningsTimestamp")
                if _earnings_ts:
                    earnings_candidates.append((ticker, _mcap, _earnings_ts))
                _est = _estimates_row(ticker, info)
                if _est:
                    estimate_rows.append(_est)
            except Exception as e:
                print(f"[warn] change_pct calc failed for {ticker}: {e}")

        # v103: under a cash buyout the price is pinned to the offer: no scan result, no "leading stock", no RS rating
        deal_checked.add(ticker)
        if price_pinned_by_deal(hist):
            deal_stocks.append(ticker)
            waiting_by_ticker.pop(ticker, None)
            continue

        finished = closed_bars(hist)       # v120: a level is broken by a close, never by the price in the middle of the day
        if finished is not None and len(finished):
            last_bar_day = max(filter(None, (last_bar_day, finished.index[-1].date())))
            if ticker in waiting_by_ticker:
                waiting_by_ticker[ticker] = follow_setup(waiting_by_ticker[ticker], hist, finished)

        if not passes_liquidity_and_cap_filter(ticker, info, hist):
            continue

        rs_raw = compute_rs_raw(hist, benchmark_rets)
        if rs_raw is not None:
            rs_raw_by_ticker[ticker] = rs_raw

        # Run all pattern detectors
        trendline_break  = detect_descending_trendline_breakout(hist)
        asc_trendline    = detect_ascending_trendline_support(hist)
        ma150_bounce     = detect_ma150_support_bounce(hist)
        level_bounce     = detect_horizontal_level_bounce(hist)
        resistance_break = detect_horizontal_resistance_breakout(hist)
        high_52w         = detect_52w_high_breakout(hist)
        momentum         = detect_momentum_surge(hist)
        cup_handle       = detect_cup_and_handle(hist)
        bull_flag        = detect_bull_flag(hist)
        asc_triangle     = detect_ascending_triangle(hist)
        golden_cross     = detect_golden_cross(hist)
        ma150_breakout   = detect_ma150_breakout(hist)
        double_bottom    = detect_double_bottom(hist)
        macd_cross       = detect_macd_bullish_crossover(hist)
        rsi_bounce       = detect_rsi_oversold_bounce(hist)

        vol_pct = check_breakout_volume(hist)
        trend = compute_trend_structure(hist)
        atr = compute_atr(hist)
        days_to_earnings = extra_report_days.get(ticker) if is_extra else compute_days_to_earnings(info)
        # v69: a report the market already reacted to — the stored calendar, else Yahoo's date when it is still the past one
        rep = reports.get(ticker)
        if rep is None and days_to_earnings is not None and -12 <= days_to_earnings < 0:
            rep = (datetime.now(timezone.utc).date() + timedelta(days=days_to_earnings), None)
        since_report = days_since_report(hist, rep[0], rep[1]) if rep else None
        if momentum and not keep_momentum(momentum, since_report):
            momentum = None
            surges_aside.append(ticker)

        # v25: leadership data for EVERY liquid stock (not only pattern matches) -> stock_leaders, the site's
        # "leading stocks" table. Same hist/info already fetched — no extra Yahoo calls.
        if rs_raw is not None:
            try:
                _c = float(hist["Close"].iloc[-1])
                _hi = float(hist["High"].tail(252).max())
                _ago = lambda n: float(hist["Close"].iloc[-1 - n]) if len(hist) > n else None
                _c21, _c63 = _ago(21), _ago(63)
                leader_rows[ticker] = {
                    "name": (info or {}).get("shortName") or (info or {}).get("longName"),
                    "sector": (info or {}).get("sector"),
                    "close": _c,
                    "pct_from_high": (_c / _hi - 1) * 100 if _hi > 0 else None,
                    "chg_1m": (_c / _c21 - 1) * 100 if _c21 else None,
                    "chg_3m": (_c / _c63 - 1) * 100 if _c63 else None,
                    "stage": trend["stage"] if trend else None,
                    "market_cap": (info or {}).get("marketCap"),
                }
            except Exception as e:
                print(f"[warn] leader row failed for {ticker}: {e}")

        # Volume confirmation gate: a genuine breakout should show real
        # buying volume behind it. Without this, "breakout" patterns were
        # being flagged even on weak/below-average volume, which is a
        # classic false-breakout setup. Structural patterns based on a
        # real, validated support/resistance level (ascending trendline,
        # horizontal support bounce, horizontal resistance breakout, cup
        # breakout with or without a handle, 150-MA support bounce) are
        # exempted per an explicit request — the level itself, tested and
        # now held/broken, is considered a strong enough signal on its
        # own even without a volume spike. 52w-high, bull-flag,
        # ascending-triangle, double-bottom, and 150-MA breakouts are more
        # purely volume-driven setups by nature and keep the gate.
        volume_confirmed = vol_pct >= BREAKOUT_VOLUME_THRESHOLD_PCT
        if not volume_confirmed:
            double_bottom = None
            high_52w = None
            bull_flag = None
            asc_triangle = None
            trendline_break = None  # descending-trendline breakout — a different, older pattern not part of this request; left gated as before
            if ma150_breakout and not ma150_breakout["held"]:
                ma150_breakout = None   # v27: a light-volume reclaim waits for its second close above the MA
        # v27: the second-close confirmation only stands in for volume — a reclaim that already had the volume yesterday
        # was flagged then
        if ma150_breakout and ma150_breakout["held"] and check_breakout_volume(hist.iloc[:-1]) >= BREAKOUT_VOLUME_THRESHOLD_PCT:
            ma150_breakout = None

        # Skip if no pattern found at all
        if not any([trendline_break, asc_trendline, ma150_bounce, level_bounce, resistance_break, high_52w, momentum, cup_handle, bull_flag,
                    asc_triangle, golden_cross, ma150_breakout, double_bottom, macd_cross, rsi_bounce]):
            continue

        close   = float(hist["Close"].iloc[-1])
        sr = compute_support_resistance(hist)
        support, resistance = sr["support_level"], sr["resistance_targets"]
        prev_close = float(hist["Close"].iloc[-2]) if len(hist) > 1 else close
        change_pct = round(((close - prev_close) / prev_close) * 100, 2) if prev_close else 0.0

        # Priority: strongest/rarest patterns first (their score: SCORE_PATTERN_BASE)
        if cup_handle and cup_handle.get("handle"):
            trigger_en = "Cup & Handle breakout"
            trigger_he = "פריצת תבנית כוס וידית (Cup & Handle)"
            pattern_type = "cup_handle"
        elif double_bottom:
            trigger_en = f"Double Bottom breakout above ${double_bottom['neckline']}"
            trigger_he = f"פריצת תבנית תחתית כפולה (W) מעל ${double_bottom['neckline']}"
            pattern_type = "double_bottom"
        elif high_52w:
            trigger_en = "Breaking above 52-week high"
            trigger_he = "פריצת שיא 52 שבועות"
            pattern_type = "52w_high"
        elif cup_handle:
            # Cup formed and broke out, but never built the tight handle
            # consolidation first — the "just a cup that broke" case from
            # the request. Still a real, valid breakout; scored a bit
            # below the full Cup & Handle since the handle normally adds
            # confirmation (a final shakeout before the real move).
            trigger_en = "Cup breakout (no handle)"
            trigger_he = "פריצת תבנית כוס (ללא ידית)"
            pattern_type = "cup_no_handle"
        elif resistance_break:
            trigger_en = f"Breaking above horizontal resistance at ${resistance_break['level']} (tested {resistance_break['touches']}x)"
            trigger_he = f"פריצת התנגדות אופקית ב-${resistance_break['level']} ({_tested_he(resistance_break['touches'])})"
            pattern_type = "horizontal_resistance_breakout"
        elif golden_cross:
            trigger_en = "Golden Cross (50D SMA crossed above 200D SMA)"
            trigger_he = "פריצת גולדן קרוס (ממוצע 50 יום חצה מעל ממוצע 200 יום)"
            pattern_type = "golden_cross"
        elif ma150_breakout and ma150_breakout["held"]:
            trigger_en = f"Back above the 150-day MA (~${ma150_breakout['ma150']}) — second close above it"
            trigger_he = f"חזרה מעל ממוצע 150 יום (סביב ${ma150_breakout['ma150']}) — סגירה שנייה ברצף מעליו"
            pattern_type = "ma150_breakout"
        elif ma150_breakout:
            trigger_en = f"Breaking back above the 150-day MA (~${ma150_breakout['ma150']}) — possible recovery signal"
            trigger_he = f"פריצה מעל ממוצע 150 יום (סביב ${ma150_breakout['ma150']}) — ייתכן שזה סימן להתאוששות"
            pattern_type = "ma150_breakout"
        elif bull_flag:
            trigger_en = f"Bull Flag breakout (pole +{bull_flag['pole_pct']}%)"
            trigger_he = f"פריצת דגל שורי (עמוד +{bull_flag['pole_pct']}%)"
            pattern_type = "bull_flag"
        elif asc_triangle:
            trigger_en = f"Ascending Triangle breakout above ${asc_triangle['resistance']}"
            trigger_he = f"פריצת משולש עולה מעל ${asc_triangle['resistance']}"
            pattern_type = "ascending_triangle"
        elif asc_trendline:
            trigger_en = f"Bouncing off rising trendline support (~${asc_trendline['trendline_value']})"
            trigger_he = f"התאוששות מקו מגמה עולה (סביב ${asc_trendline['trendline_value']})"
            pattern_type = "ascending_trendline"
        elif ma150_bounce:
            trigger_en = f"Bouncing off the 150-day MA as support (~${ma150_bounce['ma150']}, {ma150_bounce['distance_pct']}% away)"
            trigger_he = f"התאוששות מממוצע 150 יום כתמיכה (סביב ${ma150_bounce['ma150']}, במרחק {ma150_bounce['distance_pct']}%)"
            pattern_type = "ma150_support_bounce"
        elif level_bounce:
            trigger_en = f"Bouncing off horizontal support at ${level_bounce['level']} (tested {level_bounce['touches']}x)"
            trigger_he = f"התאוששות מרמת תמיכה אופקית ב-${level_bounce['level']} ({_tested_he(level_bounce['touches'])})"
            if level_bounce.get("role_reversal"):       # v55b: old resistance, broken, now tested from above
                trigger_en = f"Testing old resistance at ${level_bounce['level']} as support (tested {level_bounce['touches']}x as resistance before the breakout)"
                trigger_he = f"בדיקה מלמעלה של רמת ${level_bounce['level']}: התנגדות שנפרצה ונבחנת כתמיכה ({level_bounce['touches']} שיאים ברמה לפני הפריצה)"
            pattern_type = "horizontal_level_bounce"
        # Below this point: pure-indicator patterns (MACD crossover,
        # momentum/volume surge, RSI bounce) — no real chart structure
        # (a validated support/resistance level, a trendline, a cup)
        # behind them, just an indicator or volume reading. Their base score
        # (SCORE_PATTERN_BASE) is far below the structural patterns above, per
        # an explicit request that those matter more for technical analysis
        # than a generic indicator/volume signal.
        elif macd_cross:
            trigger_en = "MACD bullish crossover"
            trigger_he = "חציית MACD שורית"
            pattern_type = "macd_cross"
        elif momentum:
            trigger_en = f"Strong momentum surge (+{momentum['pct_change_5d']}% / 5 days)"
            trigger_he = f"מומנטום חזק ב-5 ימים (+{momentum['pct_change_5d']}%)"
            pattern_type = "momentum_surge"
        elif rsi_bounce:
            trigger_en = f"RSI oversold bounce (RSI {rsi_bounce['rsi']})"
            trigger_he = f"התאוששות מאזור מכירת יתר (RSI {rsi_bounce['rsi']})"
            pattern_type = "rsi_bounce"
        else:
            trigger_en = "Breakout above descending trendline on strong volume"
            trigger_he = "פריצת שיאים יורדים בווליום חזק"
            pattern_type = "descending_trendline_breakout"

        # Trend-quality adjustment: the same pattern is a meaningfully
        # better setup when the broader trend structure backs it up (Stage
        # 2 uptrend — price above a rising 150-day MA, in bullish MA order)
        # vs. the same pattern firing on a stock that's still in a downtrend
        # or basing phase. This is the main lever for making the scan more
        # precise rather than just pattern-matching in a vacuum.
        trend_stage = trend["stage"] if trend else None

        # A technically great setup right before earnings is still a much
        # riskier trade — the stock can gap against the position overnight
        # regardless of the chart. Penalize (don't disqualify) so it's a
        # visible warning rather than a hidden risk.
        earnings_soon = days_to_earnings is not None and 0 <= days_to_earnings <= EARNINGS_WARNING_WINDOW_DAYS
        # the RS part is added once every ticker has been seen (below); until then the score is without it
        tech_score = swing_score_of(pattern_type, vol_pct, trend_stage, None, days_to_earnings, trigger_en)

        ai_summary_en = f"{trigger_en}. Volume {vol_pct:.0f}% above 20d average."
        ai_summary_he = f"{trigger_he}. נפח גבוה ב-{vol_pct:.0f}% מהממוצע."
        if trend_stage:
            ai_summary_en += f" Trend: {trend_stage}."
            stage_he = {
                "Stage 2 - Uptrend": "שלב 2 - מגמת עלייה",
                "Stage 1 - Basing": "שלב 1 - בסיס/איחוד",
                "Stage 3 - Topping": "שלב 3 - היפוך אפשרי מלמעלה",
                "Stage 4 - Downtrend": "שלב 4 - מגמת ירידה",
            }.get(trend_stage, trend_stage)
            ai_summary_he += f" מגמה: {stage_he}."
        # Distance to the nearest resistance target above current price —
        # turns "here's a support/resistance number" into an actual
        # answer to "how much room does this have before it hits a wall".
        targets_above = [r for r in resistance if r > close] if resistance else []
        if targets_above:
            nearest_res = min(targets_above)
            room_pct = round((nearest_res / close - 1) * 100, 1)
            ai_summary_en += f" Room to next resistance (${nearest_res}): {room_pct:+.1f}%."
            ai_summary_he += f" מרחק להתנגדות הקרובה (${nearest_res}): {room_pct:+.1f}%."
        if earnings_soon:
            ai_summary_en += f" ⚠️ Earnings report in {days_to_earnings} day(s) — expect elevated volatility risk."
            ai_summary_he += f" ⚠️ דוחות כספיים בעוד {days_to_earnings} ימים — צפויה תנודתיות מוגברת."
        if since_report is not None:
            ago_en = "today" if since_report == 0 else f"{since_report} trading day(s) ago"
            ago_he = "היום" if since_report == 0 else f"לפני {since_report} ימי מסחר"
            ai_summary_en += f" The stock reacted to its earnings report {ago_en} — part of the move and the volume may be that reaction."
            ai_summary_he += f" המניה הגיבה לדוח הרבעוני {ago_he} — חלק מהתנועה ומהנפח עשוי להיות התגובה לדוח."

        result = ScanResult(
            ticker=ticker,
            trigger_text_en=trigger_en,
            trigger_text_he=trigger_he,
            swing_score=tech_score,
            entry_price=close,
            support_level=support,
            resistance_targets=resistance,
            social_volume_spike_pct=0.0,
            market_cap=float(info.get("marketCap") or 0),
            avg_volume_20d=float(hist["Volume"].tail(20).mean()),
            breakout_volume_pct=vol_pct,
            exchange=info.get("exchange", ""),
            change_pct=change_pct,
            ai_summary_en=ai_summary_en,
            ai_summary_he=ai_summary_he,
            sma50=trend["sma50"] if trend else None,
            sma150=trend["sma150"] if trend else None,
            sma200=trend["sma200"] if trend else None,
            trend_stage=trend_stage,
            atr_value=atr["atr_value"] if atr else None,
            atr_pct=atr["atr_pct"] if atr else None,
            pattern_type=pattern_type,
            days_to_earnings=days_to_earnings,
            sector=(info.get("sector") or None),
            days_since_report=since_report,
        )
        if with_extras and trend_stage == "Stage 2 - Uptrend" and not earnings_soon and finished is not None and len(finished):
            # the finished sessions, also in the morning scan: VLO, BTSG and PG on 31.12.2026 were found only at 10:00
            result.ready = ready_setup(finished, compute_support_resistance(finished)["support_level"], compute_atr(finished))
        results.append(result)

    # RS Rating can only be computed as a percentile AFTER seeing every
    # ticker's raw score, so this pass happens once the whole universe has
    # been scanned — same idea as the trend-stage adjustment above, applied
    # after the fact rather than ticker-by-ticker.
    rs_ratings = compute_rs_ratings(rs_raw_by_ticker)
    for result in results:
        rating = rs_ratings.get(result.ticker)
        result.rs_rating = rating
        result.swing_score = swing_score_of(result.pattern_type, result.breakout_volume_pct, result.trend_stage, rating,
                                            result.days_to_earnings, result.trigger_text_en)
        if rating is not None:
            if rating >= 80:      # genuine market leader
                result.ai_summary_en += f" RS Rating {rating}/99 — outperforming {rating}% of the scanned universe over the past year."
                result.ai_summary_he += f" דירוג RS {rating}/99 — מתעלה על {rating}% מהיקום שנסרק בשנה האחרונה."
            elif rating >= 60:
                result.ai_summary_en += f" RS Rating {rating}/99."
                result.ai_summary_he += f" דירוג RS {rating}/99."
            elif rating < 40:     # pattern firing on a market laggard = low conviction
                result.ai_summary_en += f" RS Rating {rating}/99 — this pattern is firing on a market laggard, lower conviction."
                result.ai_summary_he += f" דירוג RS {rating}/99 — התבנית מתרחשת על מניה שפחות מובילה את השוק, רמת ביטחון נמוכה יותר."

    # v27 quality gate (owner, 2.11.2026: "fewer, as long as they are good and accurate"). Measured on the 3,687 past
    # scan results of Aug-Oct 2026, each rebuilt from its chart on the day (HISTORY §27.3כט): the results that pass —
    # RS >= 70 in a Stage 2 uptrend with ATR >= 3%, or RS >= 90 — went up in 50% of cases 20 trading days later,
    # average +2.1%; the rest 36%, average -2.4% (the S&P 500 over the same days: ~+0.05% per 10 days). Volume made
    # no difference, so it is not part of it.
    if surges_aside:
        print(f"[info] momentum surge set aside (not a scan result by itself, v94): {', '.join(surges_aside)}")
    print(f"[info] set aside, the price is pinned by a cash buyout: {', '.join(deal_stocks) or 'none'}")
    save_deal_stocks(deal_stocks, deal_checked)
    before = len(results)
    results = [r for r in results if passes_quality_gate(r)]
    if with_extras:
        save_extras_status({**extras_status, "scanned": extras_scanned, "kept": sum(r.ticker in extra_info for r in results)})
    mega = [r.ticker for r in results if not passes_quality_gate(r, mega=False)]
    print(f"[info] quality gate: {len(results)} of {before} scan result(s) kept"
          + (f"; through the giant-company exception: {', '.join(mega)}" if mega else ""))
    if with_extras:
        save_setups(list(waiting_by_ticker.values()), results, last_bar_day)

    upsert_universe_movers(all_changes)
    update_earnings_calendar(earnings_candidates)
    try:
        save_stock_estimates(estimate_rows)
    except Exception as e:
        print(f"[warn] saving stock estimates failed: {type(e).__name__}: {e}")
    try:
        backfill_estimate_trend(estimate_rows)
    except Exception as e:
        print(f"[warn] estimate history backfill failed: {type(e).__name__}: {e}")
    try:
        save_stock_leaders(leader_rows, rs_ratings)
    except Exception as e:
        print(f"[warn] saving stock leaders failed: {type(e).__name__}: {e}")
    return results


DEAL_KEEP_DAYS = 60            # a bought company leaves the exchange and is not scanned again; the site shows 45 days of results


def merge_deal_stocks(stored: Optional[dict], found: List[str], checked: set, today: date) -> dict:
    """{ticker: the last day it was seen pinned}. A stock this scan checked and did not find is dropped (the deal fell
    through); one it did not reach (delisted, or the scan stopped early) stays for DEAL_KEEP_DAYS."""
    out = {t: d for t, d in (stored or {}).items()
           if t not in checked and (today - date.fromisoformat(d)).days <= DEAL_KEEP_DAYS}
    out.update({t: today.isoformat() for t in found})
    return out


def save_deal_stocks(found: List[str], checked: set):
    """v103: econ_snapshots 'deal-stocks'. The server hides the earlier scan results of these stocks, and data_health.py
    lists them (scan.deal_stocks), so a stock hidden by mistake is seen."""
    try:
        import econ_calendar as ec
        stored = ec.snap_load(get_conn, "deal-stocks", max_age=DEAL_KEEP_DAYS * 86400)
        today = datetime.now(ZoneInfo("America/New_York")).date()
        tickers = merge_deal_stocks((stored[0] if stored else {}).get("tickers"), found, checked, today)
        ec.snap_save(get_conn, "deal-stocks", {"tickers": tickers, "checked": len(checked)})
    except Exception as e:  # noqa: BLE001
        print(f"[warn] saving the cash-buyout list failed: {type(e).__name__}: {e}")


SETUPS_KEEP_DAYS = 45          # a waiting stock whose prices did not arrive for this long is dropped
SETUPS_LOG_MAX = 1500          # how each ended (about 4 a day): for measuring the rule on real scans later; only the scan reads it


def load_setups() -> List[dict]:
    """v120: econ_snapshots 'setups': the stocks waiting for their move, or that made it in the last sessions."""
    try:
        import econ_calendar as ec
        stored = ec.snap_load(get_conn, "setups", max_age=SETUPS_KEEP_DAYS * 86400)
        return list((stored[0] if stored else {}).get("rows") or [])
    except Exception as e:  # noqa: BLE001
        print(f"[warn] the waiting stocks were not read: {type(e).__name__}: {e}")
        return []


def follow_setup(row: dict, hist: pd.DataFrame, finished: pd.DataFrame) -> dict:
    """The row with its state after the finished sessions; unchanged when its first day is not in the prices."""
    try:
        state = setups.follow(row, finished, split_factor(hist, date.fromisoformat(row["since"])))
        return {**row, "state": state} if state else row
    except Exception as e:  # noqa: BLE001
        print(f"[warn] {row.get('ticker')}: its state was not worked out: {type(e).__name__}: {e}")
        return row


def ready_setup(hist: pd.DataFrame, swing_support: float, atr: Optional[dict]) -> Optional[dict]:
    """setups.find_ready with this scan's trendlines. The RS rating is checked later (save_setups): it needs every stock."""
    try:
        atr_value = atr["atr_value"] if atr else None
        if not setups.not_stretched(hist, atr_value):
            return None
        window = hist.tail(TRENDLINE_SEARCH_DAYS).reset_index(drop=True)
        rising = fit_trendline(window, "support", lambda f: f["dist_pct"] >= 0)
        falling = fit_trendline(window, "resistance", lambda f: f["value_today"] > f["close"])
        found = setups.find_ready(hist, rising, falling, swing_support, atr_value)
        return {**found, "close": round(float(hist["Close"].iloc[-1]), 2)} if found else None
    except Exception as e:  # noqa: BLE001 — never at the price of the scan result itself
        print(f"[warn] ready rule failed: {type(e).__name__}: {e}")
        return None


def new_setups(results: List["ScanResult"]) -> List[dict]:
    """The scan results that are ready now. A new row starts in the state "ready", 0 sessions."""
    out = []
    for r in results:
        if r.ready and (r.rs_rating or 0) >= setups.READY_MIN_RS:
            out.append({"ticker": r.ticker, "pattern": r.pattern_type, "rs": r.rs_rating, **r.ready,
                        "state": {"state": "ready", "happened": None, "volume_pct": None, "bounced": None, "bars": 0, "day": r.ready["since"],
                                  "close": r.ready.get("close", round(float(r.entry_price), 2)), "level": r.ready["level"], "support": r.ready["support"]}})
    return out


def log_endings(log: List[dict], rows: List[dict]) -> List[dict]:
    """How each one ended, one line per stock and first day; a price corrected the next morning corrects the line."""
    key = lambda r: (r["ticker"], r["since"])
    ended = {key(r): {"ticker": r["ticker"], "since": r["since"], "pattern": r.get("pattern"), "kind": r["kind"], "end": r["state"]["state"],
                      "day": r["state"]["happened"], "level": r["state"]["level"], "volume_pct": r["state"]["volume_pct"], "bounced": r["state"]["bounced"]}
             for r in rows if r["state"]["state"] != "ready"}
    seen = {key(r) for r in rows}                      # also one that went back to waiting: its line goes
    return ([r for r in log if key(r) not in seen] + list(ended.values()))[-SETUPS_LOG_MAX:]


_last_setup_moves: List[dict] = []          # v121: the rows of this scan whose move came on the last session (for the notification)


def setup_moves(rows: List[dict]) -> List[dict]:
    """The waiting stocks that closed above their level on the last session of this scan, the highest volume first."""
    now = [r for r in rows if r["state"]["state"] == "broke" and r["state"]["bars"] == 0 and r["state"]["level"]]
    last = max((r["state"]["happened"] for r in now), default=None)
    return sorted((r for r in now if r["state"]["happened"] == last), key=lambda r: -(r["state"]["volume_pct"] or 0))


def notify_setup_moves():
    """v121: the push "a ready stock made its move". The list itself was saved before (save_setups)."""
    import push_alerts
    if not _last_setup_moves or not push_alerts.ready():
        return
    day = _last_setup_moves[0]["state"]["happened"]
    if (datetime.now(ZoneInfo("America/New_York")).date() - date.fromisoformat(day)).days > 5:
        return                              # prices that stopped coming: not news
    conn = get_conn()
    try:
        push_alerts.notify_setup_moves(conn, day, [{"ticker": r["ticker"], **{k: r["state"][k] for k in ("close", "level", "volume_pct")}}
                                                   for r in _last_setup_moves])
    finally:
        conn.close()


def save_setups(old: List[dict], results: List["ScanResult"], day: Optional[date]):
    """v120: what the site shows (econ_snapshots 'setups') and how the earlier ones ended ('setups-log')."""
    try:
        import econ_calendar as ec
        today = day or datetime.now(ZoneInfo("America/New_York")).date()
        old = [r for r in old if (today - date.fromisoformat(r["state"]["day"])).days <= SETUPS_KEEP_DAYS]
        if any(r["state"]["state"] != "ready" for r in old):
            stored = ec.snap_load(get_conn, "setups-log", max_age=400 * 86400)
            ec.snap_save(get_conn, "setups-log", {"rows": log_endings((stored[0] if stored else {}).get("rows") or [], old)})
        rows = setups.merge_setups([r for r in old if setups.shown(r["state"])], new_setups(results))
        ec.snap_save(get_conn, "setups", {"day": today.isoformat(), "rows": rows})
        _last_setup_moves[:] = setup_moves(rows)
        print(f"[info] setups {today}: {sum(r['state']['state'] == 'ready' for r in rows)} waiting, "
              f"{sum(r['state']['state'] == 'broke' for r in rows)} made the move")
    except Exception as e:  # noqa: BLE001 — never at the price of the scan itself
        print(f"[warn] saving the waiting stocks failed: {type(e).__name__}: {e}")


QUALITY_MIN_RS = 70            # with a Stage 2 uptrend and ATR >= QUALITY_MIN_ATR_PCT
QUALITY_MIN_ATR_PCT = 3.0
QUALITY_STRONG_RS = 90         # alone is enough
FOCUS_MIN_RS = 90              # "today's focus": RS >= 90 + Stage 2 + ATR >= 3% + no report within 7 days
FOCUS_MAX = 5
# v105b (owner, 23.12.2026: "really good stocks, not many"): an indicator or a price move alone is not enough for today's focus.
# 25 scan days of 3.11-8.12, 10 trading days against the S&P 500: strong stocks with these patterns -0.88% (152 results), with
# the others +2.15% (223). They stay ordinary scan results. The same list as weakB in tests/local_check/scan_compare_tpl.html.
FOCUS_WEAK_PATTERNS = ("momentum_surge", "macd_cross", "52w_high", "rsi_bounce", "golden_cross", "descending_trendline_breakout")

MA150_BOUNCE_MIN_ATR_PCT = 2.5

# v58 (owner, 16.11.2026, about AVGO: "below the 150 MA is still weakness — but Google, Broadcom and such giants below
# it can still make patterns"): a narrow exception to the gate. Only companies worth more than MEGA_CAP_MIN (the owner
# raised it from $200B to $300B), and only patterns that REPAIR a structure: a broken descending line, a level holding
# as support (also old resistance), a double bottom. The site tags every result below its 150-day MA. "Today's focus"
# needs a Stage 2 uptrend, so these never enter it. To be judged on their own results about a month later (~16.12):
# a result that failed the old gate = market_cap >= MEGA_CAP_MIN and not passes_quality_gate(..., mega=False).
MEGA_CAP_MIN = 300e9
MEGA_CAP_PATTERNS = ("descending_trendline_breakout", "horizontal_level_bounce", "double_bottom")


def passes_quality_gate(r, mega: bool = True) -> bool:
    if mega and (r.market_cap or 0) >= MEGA_CAP_MIN and r.pattern_type in MEGA_CAP_PATTERNS:
        return True
    # v27 (owner: "crossing the 150 MA and holding, and support on the MA, are setups I like"): the two 150-MA setups
    # have their own rule. Bounce: ATR >= 2.5% (history: 55% higher after 20 days, avg +1.2%, vs 31% / -2.6% for quieter
    # stocks; 184 results). Reclaim (cross / second close above): kept as is — 19 past results are too few to judge;
    # the statistics from 3.11 will show.
    if r.pattern_type == "ma150_support_bounce":
        return (r.atr_pct or 0) >= MA150_BOUNCE_MIN_ATR_PCT
    if r.pattern_type == "ma150_breakout":
        return True
    rs = r.rs_rating or 0
    stage2 = r.trend_stage == "Stage 2 - Uptrend"
    return rs >= QUALITY_STRONG_RS or (rs >= QUALITY_MIN_RS and stage2 and (r.atr_pct or 0) >= QUALITY_MIN_ATR_PCT)


def pick_focus(results: List["ScanResult"]) -> List["ScanResult"]:
    """v27: up to FOCUS_MAX scan results that pass the strictest rule — in the Aug-Oct 2026 history these went up in
    64% of cases 20 trading days later, average +6.2% (220 results, ~4 a day). Strongest RS first."""
    def ok(r):
        return ((r.rs_rating or 0) >= FOCUS_MIN_RS and r.trend_stage == "Stage 2 - Uptrend"
                and (r.atr_pct or 0) >= QUALITY_MIN_ATR_PCT and r.pattern_type not in FOCUS_WEAK_PATTERNS
                and not (r.days_to_earnings is not None and 0 <= r.days_to_earnings <= EARNINGS_WARNING_WINDOW_DAYS))
    return sorted((r for r in results if ok(r)), key=lambda r: (-(r.rs_rating or 0), -r.swing_score))[:FOCUS_MAX]


def save_focus_picks(results: List["ScanResult"]):
    """Today's focus (New York date) replaces what an earlier scan of the same day picked — the last scan of the day
    (the close) is the one the track record measures, from its entry price."""
    picks = pick_focus(results)
    day = datetime.now(ZoneInfo("America/New_York")).date()
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS focus_picks (
        day DATE NOT NULL, ticker TEXT NOT NULL, rank INTEGER, rs_rating INTEGER, trend_stage TEXT, atr_pct REAL,
        pattern_type TEXT, trigger_text_he TEXT, trigger_text_en TEXT, entry_price REAL, sector TEXT,
        ret_10d REAL, ret_20d REAL, spy_10d REAL, spy_20d REAL, created_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (day, ticker))""")
    cur.execute("ALTER TABLE focus_picks ADD COLUMN IF NOT EXISTS ret_rules INTEGER")      # v117: FORWARD_RULES_VERSION
    cur.execute("DELETE FROM focus_picks WHERE day = %s", (day,))
    for i, r in enumerate(picks, 1):
        cur.execute("""INSERT INTO focus_picks (day, ticker, rank, rs_rating, trend_stage, atr_pct, pattern_type,
                           trigger_text_he, trigger_text_en, entry_price, sector)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (day, r.ticker, i, r.rs_rating, r.trend_stage, _native(r.atr_pct), r.pattern_type,
                     r.trigger_text_he, r.trigger_text_en, _native(r.entry_price), r.sector))
    conn.commit()
    cur.close()
    conn.close()
    import econ_calendar as ec
    ec.snap_save(get_conn, "focus-scan", {"day": day.isoformat()})      # a day with no pick leaves no row: the site must say "none", not show the day before
    print(f"[info] focus {day}: {', '.join(r.ticker for r in picks) or 'none passed'}")


def backfill_focus_returns():
    """10 / 20 trading days after each focus day: the pick's return from its entry price, and the S&P 500 (SPY)
    over the same days — the public track record."""
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT to_regclass('focus_picks')")
    if cur.fetchone()[0] is None:
        cur.close(); conn.close()
        return
    cur.execute("ALTER TABLE focus_picks ADD COLUMN IF NOT EXISTS ret_rules INTEGER")
    cur.execute("SELECT day, ticker, entry_price FROM focus_picks WHERE (ret_10d IS NULL OR ret_20d IS NULL "
                "OR COALESCE(ret_rules, 1) < %s) AND day <= CURRENT_DATE - 13 AND day >= CURRENT_DATE - %s ORDER BY day",
                (FORWARD_RULES_VERSION, BACKFILL_MAX_AGE_DAYS))
    todo = cur.fetchall()
    conn.commit()
    cur.close()
    conn.close()
    if not todo:
        return
    tickers = sorted({t for _, t, _ in todo} | {"SPY"})
    start = (min(d for d, _, _ in todo) - timedelta(days=5)).isoformat()
    try:
        df = _yf_frames(tickers, start=start, interval="1d")
    except Exception as e:
        print(f"[warn] focus returns: download failed: {type(e).__name__}: {e}")
        return

    spy = df.get("SPY")
    updates = []
    for day, tk, entry in todo:
        s = df.get(tk)
        if s is None or spy is None or not entry:
            continue
        spy_entry = next((float(v) for ts, v in spy["Close"].items() if ts.date() >= day), None)   # the focus day's own close
        out = {}
        for n in (10, 20):
            pair = (forward_return(s, day, entry, n), forward_return(spy, day, spy_entry, n))
            if None not in pair:
                out[n] = pair
        if out:
            updates.append((out.get(10, (None, None)), out.get(20, (None, None)), day, tk))
    if not updates:
        return
    conn = get_conn()
    cur = conn.cursor()
    for (r10, s10), (r20, s20), day, tk in updates:
        cur.execute("""UPDATE focus_picks SET ret_10d = COALESCE(%s, ret_10d), spy_10d = COALESCE(%s, spy_10d),
                           ret_20d = COALESCE(%s, ret_20d), spy_20d = COALESCE(%s, spy_20d), ret_rules = %s
                       WHERE day = %s AND ticker = %s""", (r10, s10, r20, s20, FORWARD_RULES_VERSION, day, tk))
    conn.commit()
    cur.close()
    conn.close()
    print(f"[info] focus returns: {len(updates)} pick(s) updated")


def save_stock_leaders(rows: Dict[str, dict], rs_ratings: Dict[str, int]):
    """v25: one row per liquid stock of this scan — RS rating, trend stage, distance from the 52-week high, 1/3-month
    change. The API's "leading stocks" table reads it (rows older than 3 days are ignored, so a stock that dropped
    out of the universe disappears by itself)."""
    if not rows:
        print("[info] stock leaders: nothing to save.")
        return
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS stock_leaders (
        ticker TEXT PRIMARY KEY, name TEXT, sector TEXT, close REAL, pct_from_high REAL, chg_1m REAL, chg_3m REAL,
        stage TEXT, rs_rating INTEGER, market_cap DOUBLE PRECISION, updated_at TIMESTAMPTZ DEFAULT NOW())""")
    n = 0
    for tk, r in rows.items():
        rating = rs_ratings.get(tk)
        if rating is None:
            continue
        cur.execute(
            """INSERT INTO stock_leaders (ticker, name, sector, close, pct_from_high, chg_1m, chg_3m, stage, rs_rating,
                                          market_cap, updated_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
               ON CONFLICT (ticker) DO UPDATE SET name = EXCLUDED.name, sector = EXCLUDED.sector, close = EXCLUDED.close,
                   pct_from_high = EXCLUDED.pct_from_high, chg_1m = EXCLUDED.chg_1m, chg_3m = EXCLUDED.chg_3m,
                   stage = EXCLUDED.stage, rs_rating = EXCLUDED.rs_rating, market_cap = EXCLUDED.market_cap,
                   updated_at = NOW()""",
            (tk, r.get("name"), r.get("sector"), _native(r.get("close")), _native(r.get("pct_from_high")),
             _native(r.get("chg_1m")), _native(r.get("chg_3m")), r.get("stage"), int(rating),
             _native(r.get("market_cap"))),
        )
        n += 1
    conn.commit()
    cur.close()
    conn.close()
    print(f"[info] stock leaders: saved {n} stocks.")


# ------------------------------------------------------------------
# Analyst estimates for the forward (NTM) P/E — v18.
# Yahoo's .info is blocked from Render, so the API server could never show a forward P/E. Here (GitHub Actions) .info
# works and is fetched for every ticker anyway, so its estimate fields are stored in stock_estimates and the server
# computes the NTM P/E from them (api_server._apply_stock_estimates). Checked against Yahoo on 26.10.2026:
# forwardEps = next fiscal year's consensus ("+1y"), epsCurrentYear = current fiscal year ("0y"),
# nextFiscalYearEnd = end of the current fiscal year (KO 2026-12-31, AAPL 2026-09-27).
# ------------------------------------------------------------------
# v23: from the same .info dict — analysts' 12-month price targets and the short interest (Yahoo takes it from the
# exchanges' twice-a-month short interest report; dateShortInterest = the settlement date it refers to).
_STREET_FIELDS = ("targetMeanPrice", "targetHighPrice", "targetLowPrice", "numberOfAnalystOpinions",
                  "shortPercentOfFloat", "shortRatio", "sharesShort", "sharesShortPriorMonth", "dateShortInterest",
                  "exDividendDate", "dividendRate", "lastDividendValue")   # v25: dividends calendar


def _epoch_date(ts):
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).date().isoformat() if ts else None
    except Exception:
        return None


def _estimates_row(ticker, info):
    info = info or {}
    eps_next = info.get("forwardEps")
    eps_cur = info.get("epsCurrentYear")
    fy_end_ts = info.get("nextFiscalYearEnd")
    if (eps_next is None and eps_cur is None and info.get("trailingPE") is None
            and all(info.get(k) is None for k in _STREET_FIELDS)):
        return None
    fy_end = _epoch_date(fy_end_ts)
    num = lambda k: _native(info.get(k)) if isinstance(info.get(k), (int, float, np.generic)) else None
    return (ticker, _native(eps_cur), _native(eps_next), fy_end, _native(info.get("trailingPE")), _native(info.get("marketCap")),
            num("targetMeanPrice"), num("targetHighPrice"), num("targetLowPrice"), num("numberOfAnalystOpinions"),
            num("shortPercentOfFloat"), num("shortRatio"), num("sharesShort"), num("sharesShortPriorMonth"),
            _epoch_date(info.get("dateShortInterest")),
            _epoch_date(info.get("exDividendDate")), num("dividendRate"), num("lastDividendValue"),
            # v35e: the next report, for every stock (earnings_calendar holds only the coming week). Often Yahoo's own guess.
            _epoch_date(info.get("earningsTimestampStart") or info.get("earningsTimestamp")),
            bool(info.get("isEarningsDateEstimate")))


# v80o: stock_estimates holds only today's consensus, so the forward P/E of past days could not be drawn. Every full scan
# also keeps the day's figures here (the server computes the NTM P/E of any day from them, like today's). Daily rows are
# kept ESTIMATE_DAILY_KEEP_DAYS days, then one a week (Friday): ~900 rows a day, ~4MB a year.
ESTIMATE_DAILY_KEEP_DAYS = 60
ESTIMATE_HISTORY_DDL = """CREATE TABLE IF NOT EXISTS estimate_history (
    ticker TEXT NOT NULL, day DATE NOT NULL, eps_cur_fy REAL, eps_next_fy REAL, fy_end DATE,
    source TEXT NOT NULL DEFAULT 'daily', PRIMARY KEY (ticker, day))"""


def save_estimate_history(cur, rows: List[tuple], today: Optional[date] = None):
    today = today or datetime.now(timezone.utc).date()
    cur.execute(ESTIMATE_HISTORY_DDL)
    n = 0
    for r in rows:
        ticker, eps_cur, eps_next, fy_end = r[0], r[1], r[2], r[3]
        if eps_cur is None and eps_next is None:
            continue
        cur.execute("""INSERT INTO estimate_history (ticker, day, eps_cur_fy, eps_next_fy, fy_end, source)
                       VALUES (%s, %s, %s, %s, %s, 'daily')
                       ON CONFLICT (ticker, day) DO UPDATE SET eps_cur_fy = EXCLUDED.eps_cur_fy,
                           eps_next_fy = EXCLUDED.eps_next_fy, fy_end = EXCLUDED.fy_end, source = 'daily'""",
                    (ticker, today, eps_cur, eps_next, fy_end))
        n += 1
    cur.execute("""DELETE FROM estimate_history WHERE source = 'daily' AND day < %s AND EXTRACT(ISODOW FROM day) <> 5""",
                (today - timedelta(days=ESTIMATE_DAILY_KEEP_DAYS),))
    print(f"[info] estimate history: {n} stock(s) saved for {today}.")


# v80o: the past 90 days at once instead of waiting for them — Yahoo's EPS trend gives the consensus of the current and the
# next fiscal year as it was 7, 30, 60 and 90 days ago. A day before the start of the current fiscal year is left out: its
# "current year" was the previous one, which the trend does not give. Runs only in the first weeks (then the daily rows
# have the history), at most TREND_BACKFILL_PER_RUN stocks a run.
TREND_POINTS = (("7daysAgo", 7), ("30daysAgo", 30), ("60daysAgo", 60), ("90daysAgo", 90))
TREND_BACKFILL_UNTIL = date(2026, 12, 20)
TREND_BACKFILL_PER_RUN = 300


def _trend_value(trend, period: str, col: str):
    try:
        v = trend.loc[period, col]
    except Exception:
        return None
    return _native(v) if v is not None and pd.notna(v) else None


def trend_history_rows(ticker: str, trend, fy_end, today: date) -> List[tuple]:
    """[(ticker, day, eps_cur_fy, eps_next_fy, fy_end)] from yfinance's eps_trend table (index 0y/+1y, columns 7daysAgo...)."""
    if trend is None or getattr(trend, "empty", True) or not fy_end:
        return []
    fy = fy_end if isinstance(fy_end, date) else date.fromisoformat(str(fy_end)[:10])
    out = []
    for col, back in TREND_POINTS:
        day = today - timedelta(days=back)
        if day <= fy - timedelta(days=365):
            continue
        cur_v, next_v = _trend_value(trend, "0y", col), _trend_value(trend, "+1y", col)
        if cur_v is None and next_v is None:
            continue
        out.append((ticker, day, cur_v, next_v, fy))
    return out


def backfill_estimate_trend(rows: List[tuple]):
    today = datetime.now(timezone.utc).date()
    if today > TREND_BACKFILL_UNTIL:
        return
    fy_of = {r[0]: r[3] for r in rows if r[3] and (r[1] is not None or r[2] is not None)}
    if not fy_of:
        return
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(ESTIMATE_HISTORY_DDL)
    cur.execute("SELECT DISTINCT ticker FROM estimate_history WHERE source = 'trend'")
    done = {r[0] for r in cur.fetchall()}
    conn.commit()
    cur.close()
    conn.close()                                   # Yahoo takes minutes: no open connection meanwhile (Neon)
    todo = sorted(t for t in fy_of if t not in done)[:TREND_BACKFILL_PER_RUN]
    if not todo:
        return
    found, failed, empty = [], [], []
    for t in todo:
        try:
            got = trend_history_rows(t, yf.Ticker(t).eps_trend, fy_of[t], today)
        except Exception as e:
            failed.append(f"{t} ({type(e).__name__})")
            continue
        (found.extend(got) if got else empty.append(t))
    if found:
        conn = get_conn()
        cur = conn.cursor()
        for row in found:
            cur.execute("""INSERT INTO estimate_history (ticker, day, eps_cur_fy, eps_next_fy, fy_end, source)
                           VALUES (%s, %s, %s, %s, %s, 'trend') ON CONFLICT (ticker, day) DO NOTHING""", row)
        conn.commit()
        cur.close()
        conn.close()
    print(f"[info] estimate history: past 90 days from the EPS trend for {len(todo) - len(failed) - len(empty)} of "
          f"{len(todo)} stock(s), {len(found)} row(s); {len(fy_of) - len(done) - len(todo)} left for the next runs"
          + (f"; no trend: {', '.join(empty[:30])}" if empty else "") + (f"; failed: {', '.join(failed[:30])}" if failed else ""))


def save_stock_estimates(rows: List[tuple]):
    if not rows:
        print("[info] stock estimates: nothing to save (no .info estimate fields came back).")
        return
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS stock_estimates (
        ticker TEXT PRIMARY KEY, eps_cur_fy REAL, eps_next_fy REAL, fy_end DATE,
        trailing_pe REAL, market_cap DOUBLE PRECISION, updated_at TIMESTAMPTZ DEFAULT NOW())""")
    for col, typ in (("target_mean", "REAL"), ("target_high", "REAL"), ("target_low", "REAL"), ("num_analysts", "INTEGER"),
                     ("short_pct_float", "REAL"), ("short_ratio", "REAL"), ("shares_short", "DOUBLE PRECISION"),
                     ("shares_short_prior", "DOUBLE PRECISION"), ("short_date", "DATE"),
                     ("ex_div_date", "DATE"), ("div_rate", "REAL"), ("last_div", "REAL"),      # v25 dividends
                     ("next_report", "DATE"), ("next_report_est", "BOOLEAN")):                 # v35e
        cur.execute(f"ALTER TABLE stock_estimates ADD COLUMN IF NOT EXISTS {col} {typ}")   # fixed names, not user input
    for (ticker, eps_cur, eps_next, fy_end, tpe, mcap, t_mean, t_high, t_low, n_an,
         s_pct, s_ratio, s_sh, s_prior, s_date, ex_div, div_rate, last_div, next_report, next_est) in rows:
        cur.execute(
            """INSERT INTO stock_estimates (ticker, eps_cur_fy, eps_next_fy, fy_end, trailing_pe, market_cap,
                   target_mean, target_high, target_low, num_analysts,
                   short_pct_float, short_ratio, shares_short, shares_short_prior, short_date,
                   ex_div_date, div_rate, last_div, next_report, next_report_est, updated_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
               ON CONFLICT (ticker) DO UPDATE SET eps_cur_fy = EXCLUDED.eps_cur_fy, eps_next_fy = EXCLUDED.eps_next_fy,
                   fy_end = EXCLUDED.fy_end, trailing_pe = EXCLUDED.trailing_pe, market_cap = EXCLUDED.market_cap,
                   target_mean = EXCLUDED.target_mean, target_high = EXCLUDED.target_high,
                   target_low = EXCLUDED.target_low, num_analysts = EXCLUDED.num_analysts,
                   short_pct_float = EXCLUDED.short_pct_float, short_ratio = EXCLUDED.short_ratio,
                   shares_short = EXCLUDED.shares_short, shares_short_prior = EXCLUDED.shares_short_prior,
                   short_date = EXCLUDED.short_date, ex_div_date = EXCLUDED.ex_div_date, div_rate = EXCLUDED.div_rate,
                   last_div = EXCLUDED.last_div, next_report = EXCLUDED.next_report,
                   next_report_est = EXCLUDED.next_report_est, updated_at = NOW()""",
            (ticker, eps_cur, eps_next, fy_end, tpe, mcap, t_mean, t_high, t_low,
             int(n_an) if n_an is not None else None, s_pct, s_ratio, s_sh, s_prior, s_date, ex_div, div_rate, last_div,
             next_report, next_est),
        )
    cur.execute("SAVEPOINT estimate_history")      # a failed snapshot must not lose the estimates written above
    try:
        save_estimate_history(cur, rows)
        cur.execute("RELEASE SAVEPOINT estimate_history")
    except Exception as e:
        cur.execute("ROLLBACK TO SAVEPOINT estimate_history")
        print(f"[warn] estimate history: snapshot failed: {type(e).__name__}: {e}")
    conn.commit()
    cur.close()
    conn.close()
    with_ntm = sum(1 for r in rows if r[2] is not None)
    with_tgt = sum(1 for r in rows if r[6] is not None)
    with_short = sum(1 for r in rows if r[10] is not None)
    with_report = sum(1 for r in rows if r[18] is not None)
    print(f"[info] stock estimates: saved {len(rows)} tickers ({with_ntm} with a next-year EPS estimate, "
          f"{with_tgt} with a price target, {with_short} with short interest, {with_report} with a next report date).")


def upsert_universe_movers(all_changes: List[tuple]):
    """One current row per ticker (whole scanned universe, not just
    pattern-matched stocks) — used by api_server.py's /api/market-movers
    as a fallback when Yahoo's whole-market screener endpoint is
    unavailable, since this data comes from .history(), which is
    proven to work reliably from this deployment. Also tagged with index
    membership (SP500_SET/NASDAQ100_SET, populated by build_scan_universe)
    so /api/heatmap can filter to one index without any separate fetch."""
    if not all_changes:
        return
    conn = get_conn()
    cur = conn.cursor()
    for ticker, chg, close_price, mcap in all_changes:
        cur.execute(
            """
            INSERT INTO universe_movers (ticker, change_pct, close_price, in_sp500, in_nasdaq100, market_cap, timestamp)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (ticker) DO UPDATE SET
                change_pct = EXCLUDED.change_pct,
                close_price = EXCLUDED.close_price,
                in_sp500 = EXCLUDED.in_sp500,
                in_nasdaq100 = EXCLUDED.in_nasdaq100,
                market_cap = EXCLUDED.market_cap,
                timestamp = EXCLUDED.timestamp
            """,
            (ticker, _native(chg), _native(close_price), ticker in SP500_SET, ticker in NASDAQ100_SET,
             _native(mcap), datetime.now(timezone.utc).isoformat()),
        )
    conn.commit()
    cur.close()
    conn.close()
    print(f"Updated universe_movers fallback table for {len(all_changes)} tickers.")


# Weekly earnings calendar. This deliberately does NOT check the whole
# universe (that would double the scan's yfinance calls, and the user
# specifically only wants "interesting" — i.e. large/well-known — names,
# similar to the popular "Earnings Whispers" Twitter-style weekly
# roundup, not a wall of every micro-cap reporting). It costs zero extra
# calls: earnings_candidates was built during the scan's normal .info
# fetch already performed for every ticker anyway.
EARNINGS_CALENDAR_TOP_N = 40          # how many notable names to keep PER DAY, by market cap (v27: was 40 for the
                                      # whole 2-week window = ~20 a week; Earnings Hub shows 30-60 a day)
EARNINGS_MIN_MARKET_CAP = 2_000_000_000   # v27: names from Nasdaq's calendar below this are left out
EARNINGS_ENRICH_BUDGET_SEC = 480      # Yahoo estimate/result calls per scan stop after this; the rest next run
NASDAQ_EARNINGS_URL = "https://api.nasdaq.com/api/calendar/earnings?date={d}"
# Was 2 days. revenue_actual comes from yfinance's quarterly_income_stmt,
# which often lags the EPS release itself by several days (the statement
# isn't refreshed the instant a company reports). A 2-day window was
# deleting rows before revenue_actual ever had a chance to populate,
# leaving reported companies stuck showing EPS with no revenue figure
# forever. Widened so there's real time for it to land on a later run,
# without keeping stale weeks-old reports around.
EARNINGS_CALENDAR_WINDOW_PAST_DAYS = 6
EARNINGS_CALENDAR_WINDOW_FUTURE_DAYS = 7  # ...through the coming week


def _tested_he(n) -> str:
    """'(נבדקה N פעמים)' with correct Hebrew for one touch ('נבדקה 1 פעמים' read wrong)."""
    return "נבדקה פעם אחת" if n == 1 else f"נבדקה {n} פעמים"


def _earnings_session(dt_utc: datetime) -> str:
    """Before-open / after-close / during-market, based on the Eastern
    Time hour of the reported earnings timestamp (yfinance gives this in
    UTC as a unix timestamp)."""
    try:
        et = dt_utc.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        et = dt_utc
    if et.hour < 9 or (et.hour == 9 and et.minute < 30):
        return "bmo"
    if et.hour >= 16:
        return "amc"
    return "unknown"


EPS_ROW_MAX_DATE_GAP_DAYS = 3        # Yahoo's row must be within this of the report date
REVENUE_MAX_DAYS_AFTER_QUARTER_END = 85  # a statement column older than this is the PREVIOUS quarter


def _fetch_eps_result(ticker: str, report_date) -> tuple:
    """Actual-vs-estimate EPS for the report on `report_date`.

    Returns (eps_estimate, eps_actual, surprise_pct, source_date). The row is
    only used if Yahoo's own date for it is within EPS_ROW_MAX_DATE_GAP_DAYS
    of the report date. Before this check the NEAREST row was used however far
    away it was: when Yahoo had not yet listed the new report, the previous
    quarter's row (months earlier) was picked and its actual/estimate shown
    as today's result (Micron: $25.11 vs $20.69, last quarter's numbers,
    instead of $33.42 vs $31.16).
    """
    try:
        df = yf.Ticker(ticker).get_earnings_dates(limit=8)
    except Exception as e:
        print(f"[warn] earnings result fetch failed for {ticker}: {e}")
        return (None, None, None, None)
    if df is None or df.empty:
        return (None, None, None, None)
    best_row, best_diff, best_date = None, None, None
    for ts, row in df.iterrows():
        diff = abs((ts.date() - report_date).days)
        if best_diff is None or diff < best_diff:
            best_diff, best_row, best_date = diff, row, ts.date()
    if best_row is None or best_diff > EPS_ROW_MAX_DATE_GAP_DAYS:
        print(f"[info] earnings {ticker}: no Yahoo EPS row within {EPS_ROW_MAX_DATE_GAP_DAYS} days of "
              f"{report_date} (closest is {best_diff} days away) — leaving EPS empty rather than showing another quarter.")
        return (None, None, None, None)
    eps_est = best_row.get("EPS Estimate")
    eps_actual = best_row.get("Reported EPS")
    surprise = best_row.get("Surprise(%)")
    return (
        _native(eps_est) if pd.notna(eps_est) else None,
        _native(eps_actual) if pd.notna(eps_actual) else None,
        _native(surprise) if pd.notna(surprise) else None,
        best_date,
    )


def _pick_statement_revenue(inc, report_date) -> tuple:
    """(revenue, period_end) from a quarterly income statement, or (None, None).

    Takes the newest column that ends on/before the report date AND is at most
    REVENUE_MAX_DAYS_AFTER_QUARTER_END days before it. Yahoo's statements lag
    the press release by days: until they refresh, the newest column is the
    PREVIOUS quarter, ~3 months older, and must not be presented as the
    figure just reported (it showed Micron's $41.46B instead of $54.23B,
    Jabil's $8.75B instead of $10.6B, FactSet's $622.9M instead of $634.7M —
    each with a surprise arrow pointing the wrong way). Returning None keeps
    the row empty until a later scan finds the fresh column."""
    if inc is None or inc.empty or "Total Revenue" not in inc.index:
        return (None, None)
    best = None
    for col in inc.columns:
        try:
            end = pd.Timestamp(col).date()
        except Exception:
            continue
        if end > report_date:
            continue
        if best is None or end > best:
            best = end
    if best is None or (report_date - best).days > REVENUE_MAX_DAYS_AFTER_QUARTER_END:
        return (None, None)
    for col in inc.columns:
        try:
            if pd.Timestamp(col).date() == best:
                val = inc.loc["Total Revenue", col]
                return ((_native(val), best) if pd.notna(val) else (None, None))
        except Exception:
            continue
    return (None, None)


# ------------------------------------------------------------------
# Revenue "actual" fallback: the earnings press release itself (SEC 8-K).
#
# yfinance's quarterly_income_stmt is built from the 10-Q/10-K, which is filed
# days to WEEKS after the earnings release — so right after a report the
# statement still holds the previous quarter and (correctly, see v9) we leave
# revenue empty. By the time Yahoo catches up the row has usually left the
# calendar window, so revenue almost never showed. The press release is filed
# on EDGAR (Item 2.02, Exhibit 99.1) the same day: official, keyless, free.
#
# Guard rails (a wrong number is worse than a blank — see the v8 incident):
#   * only an 8-K with Item 2.02 filed from 1 day before to 3 days after the report
#   * the figure must be within 0.5x–2x of a reference (the stored estimate or
#     the last statement revenue); with no reference it must sit in the first
#     2,500 characters (the headline paragraph)
#   * any failure returns None -> revenue stays empty and a later scan retries
# ------------------------------------------------------------------
SEC_HEADERS = {"User-Agent": "SwingDesk-Dashboard admin@swingdesk.app", "Accept-Encoding": "gzip, deflate"}
_sec_ticker_cik = None

# Dollar amounts only: "US$4.1 billion" and "$4.1 billion" count, but "NT$759 billion", "C$1.2 billion", "HK$" etc. do NOT
# (a foreign-currency figure shown as dollars would be a wrong number).
_REV_NUM = r"(?:US\$|U\.S\.\$|(?<![A-Za-z])\$)\s?([\d,]+(?:\.\d+)?)\s*(billion|million|bn|mm|b|m)\b"
_REV_NOUN = r"(?:(?:total|net|quarterly|record|gaap|consolidated)\s+)*(?:revenues?|net\s+sales|sales)(?:\s*\((?:GAAP|reported|non-GAAP|total)\))?"
_REV_LEAD = r"(?:(?:were|was|of|totaled|reached|came\s+in\s+at|stood\s+at)\s+|:\s*)?(?:(?:a|an)\s+)?(?:record\s+)?(?:approximately\s+|about\s+|nearly\s+|roughly\s+|~\s*)?"
_REV_PATTERNS = [
    # "Revenue was $54.2 billion" / "Total revenue of $634.7 million" / "Revenue: $850 million" / "Revenue (GAAP) was a record $4.1 billion"
    re.compile(_REV_NOUN + r"\s*" + _REV_LEAD + _REV_NUM, re.I),
    # "Revenue increased 8% to $2.4 billion" / "Revenue increased $120 million, or 6%, to $2.1 billion" / "Revenue up 11% year over year to $3.3 billion"
    re.compile(r"(?:revenues?|net\s+sales)\s+(?:(?:was|were)\s+)?(?:increased|decreased|rose|fell|grew|declined|climbed|jumped|surged|up|down|increase|decrease|growth)\b.{0,120}?\b(?:to|at)\s+(?:approximately\s+|about\s+|nearly\s+|roughly\s+|~\s*)?" + _REV_NUM, re.I),
    # "$12.5 billion in revenue"
    re.compile(_REV_NUM + r"\s+(?:in|of)\s+(?:total\s+|net\s+)?(?:revenues?|net\s+sales)", re.I),
    # "Revenues for the third quarter were $1.2 billion" / "Net sales for the quarter totaled $850 million"
    re.compile(r"(?:revenues?|net\s+sales)\s+for\s+the\s+[^$.]{0,80}?(?:were|was|of|totaled|reached)\s+(?:(?:a|an)\s+)?(?:record\s+)?(?:approximately\s+|about\s+|nearly\s+|roughly\s+|~\s*)?" + _REV_NUM, re.I),
]
# A figure is NOT this quarter's result when the words right before it (in the same clause) say it is guidance, a comparison,
# a prior period, a longer period or only one segment — v17: found by testing 41 realistic phrasings (the old parser took
# "expects revenue of $5.1 billion" and "compared with revenue of $2.0 billion a year ago" as the result).
_BAD_BEFORE = re.compile(
    r"(expect|anticipat|outlook|guidance|forecast|project|target|predict|estimat|"
    r"compared\s+(?:with|to)|versus|\bvs\.?\b|\bfrom\b|prior[-\s]year|year[-\s]ago|last\s+year|"
    r"full[-\s]year|fiscal[-\s]year|year\s+ended|twelve\s+months|nine\s+months|six\s+months|first\s+half|second\s+half|"
    r"year[-\s]to[-\s]date|\bytd\b|pro\s+forma|\bsegment\b|\bwould\b|\bto\s+be\b|\bbacklog\b|\bbookings\b|"
    # v18 (26.10.2026, live): one LINE of revenue, not the total — Verizon "Mobility and broadband service revenue of $23.5
    # billion" (total was $34.3B), Blackstone "Net Accrued Performance Revenues of $7.3 billion" (a balance, not revenue)
    r"\bservice|\bsubscription|\bproducts?\b|\bequipment\b|\baccrued\b|\bdeferred\b|\bunearned\b)\W*(?:\w+\W+){0,6}$", re.I)
# A forward-looking word is cancelled by a past-result verb AFTER it in the same clause — only with a stored estimate (v18)
_FORWARD_WORD = re.compile(r"expect|anticipat|outlook|guidance|forecast|project|target|predict|estimat", re.I)
_RESULT_VERB = re.compile(r"\b(?:delivered|reported|posted|generated|achieved|recorded)\b", re.I)
# ...or the words right after it say "a year ago" / "in the prior-year quarter"
_BAD_AFTER = re.compile(
    r"^\W{0,3}(?:a\s+year\s+ago|last\s+year|in\s+the\s+(?:year[-\s]ago|prior|same)|(?:in|for)\s+(?:the\s+)?(?:year[-\s]ago|prior[-\s]year|same\s+(?:quarter|period)))", re.I)


def _sec_get(url, as_json=True, timeout=12):
    import requests
    r = requests.get(url, headers=SEC_HEADERS, timeout=timeout)
    r.raise_for_status()
    time.sleep(0.15)   # SEC fair-use limit is 10 requests/second
    return r.json() if as_json else r.text


def _sec_cik_for(ticker):
    global _sec_ticker_cik
    if _sec_ticker_cik is None:
        data = _sec_get("https://www.sec.gov/files/company_tickers.json")
        _sec_ticker_cik = {v["ticker"].upper(): int(v["cik_str"]) for v in data.values()}
    t = ticker.upper()
    return _sec_ticker_cik.get(t) or _sec_ticker_cik.get(t.replace("-", ".")) or _sec_ticker_cik.get(t.replace(".", "-"))


def _sec_release_accessions(cik, report_date, limit=3):
    """Accession numbers of the filing(s) that carry the earnings press release, best first.
    US companies: an 8-K with Item 2.02. Foreign private issuers (ADRs) furnish their results on a 6-K, which has no item
    numbers — those are tried after the 8-Ks (the text is checked for a dollar revenue figure anyway)."""
    sub = _sec_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
    recent = (sub.get("filings") or {}).get("recent") or {}
    forms, dates = recent.get("form", []), recent.get("filingDate", [])
    accs, items = recent.get("accessionNumber", []), recent.get("items", [])
    k8, k6 = [], []
    for i, form in enumerate(forms):
        if form not in ("8-K", "6-K") or i >= len(dates):
            continue
        if form == "8-K" and "2.02" not in (items[i] if i < len(items) else ""):
            continue
        diff = (datetime.strptime(dates[i], "%Y-%m-%d").date() - report_date).days
        if -1 <= diff <= 3:
            (k8 if form == "8-K" else k6).append(accs[i])
    return (k8 + k6)[:limit]


def _sec_find_release_accession(cik, report_date):
    found = _sec_release_accessions(cik, report_date, 1)
    return found[0] if found else None


def _sec_exhibit_names(cik, accession):
    """File names of the earnings press release (EX-99.x) of an 8-K, best candidate first."""
    base = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}"
    ranked = []   # (priority, name)
    # 1) the filing's index page lists every document WITH its type — EX-99.1 is the press release.
    #    Much more reliable than guessing from file names (companies name them anything).
    try:
        page = _sec_get(f"{base}/{accession}-index.htm", as_json=False)
        for row in re.findall(r"(?is)<tr[^>]*>(.*?)</tr>", page):
            mt = re.search(r">\s*(EX-99(?:\.0?[12])?)\s*<", row, re.I)
            mh = re.search(r'href="([^"]+?\.(?:htm|html|txt))"', row, re.I)
            if mt and mh:
                typ = mt.group(1).upper()
                ranked.append((0 if typ in ("EX-99", "EX-99.1", "EX-99.01") else 1, mh.group(1).split("/")[-1]))
    except Exception as e:
        print(f"[info] SEC filing index page unavailable for {cik}/{accession}: {type(e).__name__}: {e}")
    # 2) directory listing + file-name guess, 3) last resort: the biggest ordinary document
    try:
        items = (_sec_get(base + "/index.json").get("directory") or {}).get("item", [])
    except Exception as e:
        items = []
        print(f"[info] SEC directory listing unavailable for {cik}/{accession}: {type(e).__name__}: {e}")
    names = [it.get("name", "") for it in items]
    for n in names:
        if re.search(r"(ex|exhibit)[-_]?99", n, re.I) and n.lower().endswith((".htm", ".html", ".txt")):
            ranked.append((0 if re.search(r"99[-_.]?0?1", n) else 1, n))
    if not ranked:
        sized = []
        for it in items:
            n = it.get("name", "")
            if n.lower().endswith((".htm", ".html")) and not re.search(r"^R\d+\.htm$|index|filingsummary|8-?k\b", n, re.I):
                try:
                    sized.append((int(str(it.get("size", "0")).replace(",", "") or 0), n))
                except ValueError:
                    pass
        ranked += [(2, n) for _, n in sorted(sized, reverse=True)[:2]]
    seen, ordered = set(), []
    for _, n in sorted(ranked, key=lambda r: r[0]):
        if n not in seen:
            seen.add(n)
            ordered.append(n)
    return ordered


_release_text_cache = {}   # v33: accession -> text, for this run (revenue and EPS read the same release)


def _sec_release_text(cik, accession):
    """Plain text of the earnings press release (Exhibit 99.x) of an 8-K filing."""
    import html as _html
    if accession in _release_text_cache:
        return _release_text_cache[accession]
    base = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}"
    for name in _sec_exhibit_names(cik, accession)[:3]:
        raw = _sec_get(f"{base}/{name}", as_json=False)
        text = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", _html.unescape(text)).strip()
        if re.search(r"revenue|net sales", text[:20000], re.I):
            _release_text_cache[accession] = text
            return text
    return None


# ------------------------------------------------------------------ v68: the report's real time and day
# Nasdaq gives "pre-market" / "after-hours" only BEFORE the report: once the day passed it answers "time-not-supplied" for
# every row (18.11.2026: 53 of 55), and each run wrote that over the time it had. Some days are also wrong: WSM, UGI and JOYY
# were listed on 18.11 and filed on 19.11. The SEC keeps the minute each earnings filing was accepted (8-K Item 2.02, or a
# foreign company's 6-K), so after the report its time is a fact. A filing the next morning is either the evening's release
# filed late (UGI: "November 18, 2026 ... today reported", filed 19.11 07:45 ET) or a morning report Nasdaq dated a day
# early (JOYY: "November 19, 2026"), so then the release's own date decides.
EARNINGS_TIME_BUDGET_SEC = 120         # SEC calls per quick run
EARNINGS_TIME_GIVE_UP_DAYS = 6         # = the calendar's past window: every past day on the site gets its times
_ET = ZoneInfo("America/New_York")
_DATELINE = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2}),?\s+(20\d\d)\b")
_MONTH_NO = {m: i for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}


def release_dateline(text):
    """The date a press release gives itself ("VALLEY FORGE, PA, November 18, 2026 - ..."), from its first lines."""
    m = _DATELINE.search((text or "")[:1500])
    if not m:
        return None
    try:
        return date(int(m.group(3)), _MONTH_NO[m.group(1)], int(m.group(2)))
    except ValueError:
        return None


def earnings_filings(sub):
    """[(accepted, New York time), form, accession)] of the filings that can carry results: 8-K with Item 2.02, and 6-K."""
    recent = (sub.get("filings") or {}).get("recent") or {}
    forms, items = recent.get("form", []), recent.get("items", [])
    accepted, accs = recent.get("acceptanceDateTime", []), recent.get("accessionNumber", [])
    out = []
    for i, form in enumerate(forms):
        if i >= len(accepted) or i >= len(accs):
            break
        if not (form == "6-K" or (form == "8-K" and "2.02" in (items[i] if i < len(items) else ""))):
            continue
        try:
            at = datetime.fromisoformat(accepted[i].replace("Z", "+00:00")).astimezone(_ET)
        except (ValueError, AttributeError):
            continue
        out.append((at, form, accs[i]))
    return out


def _session_at(at):
    if at.time() < dtime(9, 30):
        return "bmo"
    return "amc" if at.time() >= dtime(16, 0) else None      # during trading: may be a morning release filed late


def confirm_report_time(filings, listed, dateline_of):
    """(real report day, 'bmo' | 'amc', accession) from the earnings filings around the listed day, or None when they do not
    settle it. 6-K: a foreign company files many, so only when it is the only one within a day."""
    near = [f for f in filings if -1 <= (f[0].date() - listed).days <= 1]
    six = [f for f in near if f[1] == "6-K"]
    pool = [f for f in near if f[1] == "8-K"] or (six if len(six) == 1 else [])
    for at, _form, acc in sorted(pool, key=lambda f: (abs((f[0].date() - listed).days), f[0].date() < listed, f[0])):
        day, sess = at.date(), _session_at(at)
        if day == listed and sess:
            return listed, sess, acc
        if day == listed + timedelta(days=1) and sess == "bmo":
            told = dateline_of(acc)
            if told == listed:
                return listed, "amc", acc
            if told == day:
                return day, "bmo", acc
        if day == listed - timedelta(days=1) and sess == "amc":
            return day, "amc", acc
    return None


def _apply_time_fix(cur, ticker, listed, real, session):
    """Writes a confirmed time; a confirmed other day moves the row (or, if that day already has one, replaces it)."""
    if real == listed:
        cur.execute("UPDATE earnings_calendar SET session = %s, session_source = 'sec' WHERE ticker = %s AND report_date = %s",
                    (session, ticker, listed))
        return
    cur.execute("""UPDATE earnings_calendar SET report_date = %s, session = %s, session_source = 'sec'
                   WHERE ticker = %s AND report_date = %s
                     AND NOT EXISTS (SELECT 1 FROM earnings_calendar WHERE ticker = %s AND report_date = %s)""",
                (real, session, ticker, listed, ticker, real))
    if cur.rowcount == 0:
        cur.execute("UPDATE earnings_calendar SET session = %s, session_source = 'sec' WHERE ticker = %s AND report_date = %s",
                    (session, ticker, real))
        cur.execute("DELETE FROM earnings_calendar WHERE ticker = %s AND report_date = %s", (ticker, listed))


def confirm_earnings_times():
    """v68, in the quick run: every report of the last days whose time is not confirmed yet is looked up in the SEC once its
    day came (today's again every run until its filing is there; older ones every 6 hours, for EARNINGS_TIME_GIVE_UP_DAYS).
    Load (quick run every 30 minutes, 06:00-20:00 ET): one join of ~150 small rows + a few writes = ~15 KB a run, at a time
    the database is awake for the quick run anyway; SEC: 1 request a report (+2 for a release read for its date)."""
    today = datetime.now(_ET).date()
    now = datetime.now(timezone.utc)
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""SELECT c.ticker, c.report_date, f.checked_at, c.session FROM earnings_calendar c
                   LEFT JOIN earnings_time_fix f ON f.ticker = c.ticker AND f.listed_date = c.report_date
                   WHERE c.report_date BETWEEN %s AND %s AND COALESCE(c.session_source, '') <> 'sec'
                     AND (f.real_date IS NULL)
                   ORDER BY c.report_date DESC, c.market_cap DESC NULLS LAST""",
                (today - timedelta(days=EARNINGS_TIME_GIVE_UP_DAYS), today))
    rows = cur.fetchall()
    cur.close()
    conn.close()
    evening = datetime.now(_ET).time() >= dtime(16, 0)
    due = [(t, d) for t, d, checked, sess in rows
           if not (d == today and sess == "amc" and not evening)          # its filing cannot be there before the close
           and (checked is None or (now - checked).total_seconds() > (0 if d == today else 6 * 3600))]
    results, t0 = [], time.time()
    for ticker, listed in due:
        if time.time() - t0 > EARNINGS_TIME_BUDGET_SEC:
            print(f"[info] earnings times: time budget reached, {len(due) - len(results)} left for the next run")
            break
        found = None
        try:
            cik = _sec_cik_for(ticker)
            if cik:
                sub = _sec_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
                found = confirm_report_time(earnings_filings(sub), listed,
                                            lambda acc, c=cik: release_dateline(_sec_release_text(c, acc)))
        except Exception as e:  # noqa: BLE001
            print(f"[warn] earnings time {ticker} {listed}: {type(e).__name__}: {e}")
        results.append((ticker, listed, found))
    if not results:
        return
    conn = get_conn()
    cur = conn.cursor()
    confirmed = []
    for ticker, listed, found in results:
        real, session, _acc = found or (None, None, None)
        cur.execute("""INSERT INTO earnings_time_fix (ticker, listed_date, real_date, session, checked_at) VALUES (%s, %s, %s, %s, NOW())
                       ON CONFLICT (ticker, listed_date) DO UPDATE SET real_date = EXCLUDED.real_date, session = EXCLUDED.session,
                           checked_at = NOW()""", (ticker, listed, real, session))
        if found:
            _apply_time_fix(cur, ticker, listed, real, session)
            confirmed.append(f"{ticker} {session}" + (f" on {real}" if real != listed else ""))
    cur.execute("DELETE FROM earnings_time_fix WHERE listed_date < %s", (today - timedelta(days=30),))
    conn.commit()
    cur.close()
    conn.close()
    print(f"[info] earnings times: {len(results)} looked up in the SEC, {len(confirmed)} confirmed: {', '.join(confirmed) or 'none'}")


# v18: with the pre-report consensus stored, the figure must sit close to it. The old 0.5x–2x band around the last statement
# revenue let Verizon's $23.5B service line (estimate $34.9B) and Blackstone's $7.3B accrued balance (estimate $3.4B) through.
REV_ESTIMATE_BAND = (0.8, 1.25)


def _in_band(val, reference, estimate):
    if estimate:
        return REV_ESTIMATE_BAND[0] <= val / estimate <= REV_ESTIMATE_BAND[1]
    if reference:
        return 0.5 <= val / reference <= 2.0
    return None   # nothing to compare with


def _parse_press_release_revenue(text, reference=None, estimate=None):
    """Revenue in dollars from press-release text, or None. See guard rails above.
    Sentences first ("revenue was $X billion"); then — only when a pre-report estimate exists — the income-statement
    table ("Revenues $ 46,098 $ 32,168", see _parse_table_revenue)."""
    if not text:
        return None
    val = _parse_sentence_revenue(text, reference, estimate)
    if val is None and estimate:
        val = _parse_table_revenue(text, estimate)
    return val


# Income-statement table rows. Abbott, Valero and Kinder Morgan give revenue ONLY in the table, e.g.
#   "(In millions ...) Three Months Ended September 30, ... 2026 2025 2026 2025 Revenues $ 4,531 $ 4,146 $ 13,836 $ 12,429"
_TBL_LABEL = re.compile(r"\b(?:total\s+)?(?:net\s+|operating\s+)?(?:revenues?|sales)\b", re.I)
_TBL_BAD_PREFIX = re.compile(r"(cost\s+of|intersegment|deferred|unearned|accrued|service|product|equipment|subscription)\s*$", re.I)
_TBL_UNIT = re.compile(r"\(\s*(?:\$\s*|U\.?S\.?\s*dollars\s*)?(?:in\s+)?(millions|thousands|billions)\b|\bin\s+(millions|thousands|billions)\b", re.I)
# Column-header years: "2026", "3Q26", "3Q'26", "Q3 2026", "3Q’26"
_TBL_YEAR = re.compile(r"(?<![\d,.$])(?:(20\d\d)|\d?Q\d?\s?[’'`]?\s?(\d\d))(?![\d,])", re.I)


def _parse_table_revenue(text, estimate):
    """Current-quarter revenue from the release's income-statement table, or None.
    Accepted only when (a) a unit line ("in millions"/"in thousands") is found above the row, (b) the value is within
    REV_ESTIMATE_BAND of the stored estimate, and (c) the column is unambiguous: either the header years show which of the
    first two columns is the current year, or exactly ONE number in the row passes the band (NextEra's FPL/NEER/total row)."""
    mult = {"millions": 1e6, "thousands": 1e3, "billions": 1e9}
    for m in _TBL_LABEL.finditer(text):
        if _TBL_BAD_PREFIX.search(text[max(0, m.start() - 25):m.start()]):
            continue
        region = re.match(r"[\s$\d,.()—–-]*", text[m.end():m.end() + 160]).group(0)
        nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", region)]
        nums = [n for n in nums if n >= 100][:6]
        if len(nums) < 1:
            continue
        before = text[max(0, m.start() - 2500):m.start()]
        units = list(_TBL_UNIT.finditer(before))
        if not units:
            continue
        unit = mult[(units[-1].group(1) or units[-1].group(2)).lower()]
        values = [n * unit for n in nums]
        in_band = [v for v in values if _in_band(v, None, estimate)]
        if not in_band:
            continue
        # header order: the LAST run of column-header years (tokens less than 40 characters apart). Trusted only when it
        # alternates current/prior year — "2026 2025 2026 2025" or "3Q'25 3Q'26 3Q'25 YTD 3Q'26 YTD". A five-quarter table
        # ("Q3-2025 Q4-2025 Q1-2026 Q2-2026 Q3-2026", Tesla/Newmont) is NOT a two-column header: there the second column
        # is an older quarter, so the order is left unknown.
        toks = [(g.start(), int(g.group(1) or ("20" + g.group(2)))) for g in _TBL_YEAR.finditer(before[-2000:])]
        run = toks[-1:]
        for tok in reversed(toks[:-1]):
            if run[0][0] - tok[0] > 40:
                break
            run.insert(0, tok)
        years = [y for _, y in run]
        order = None
        # ...and only when every number in the row has its own header year (Newmont: "2025 2026" over Q1 Q2 Q3 Q4 FY columns)
        if len(values) <= len(years) and len(years) >= 2 and all(abs(a - b) == 1 for a, b in zip(years, years[1:])):
            order = 0 if years[0] > years[1] else 1
        if order is not None and len(values) >= 2 and _in_band(values[order], None, estimate):
            return values[order]
        if len(in_band) == 1 and (order is None or len(values) == 1):
            return in_band[0]
    return None


def _parse_sentence_revenue(text, reference=None, estimate=None):
    head = text[:15000]
    best = None   # (position, value)
    for rx in _REV_PATTERNS:
        for m in rx.finditer(head):
            unit = m.group(2).lower()
            val = float(m.group(1).replace(",", "")) * (1e9 if unit in ("billion", "bn", "b") else 1e6)
            # only the clause the figure sits in counts ("...a year ago, revenue was $2.3 billion" is a new clause)
            before = re.split(r"[;,.!?]\s|\s[-\u2013\u2014]\s|[()]", head[max(0, m.start() - 60):m.start()])[-1]
            after = head[m.end():m.end() + 45]
            bad = _BAD_BEFORE.search(before)
            if bad and estimate and _FORWARD_WORD.match(bad.group(1)) and _RESULT_VERB.search(before[bad.end(1):]):
                bad = None   # "...EPS GUIDANCE COMPANY DELIVERED RECORD Q3 REVENUE OF $20.1 BILLION" (AmEx headline, no punctuation)
            if bad or _BAD_AFTER.match(after):
                continue
            ok = _in_band(val, reference, estimate)
            if ok is False:
                continue
            if ok is None and (m.start() > 2500 or val < 1e7):
                continue
            if best is None or m.start() < best[0]:
                best = (m.start(), val)
            break
    return best[1] if best else None


def _revenue_from_press_release(ticker, report_date, reference=None, estimate=None):
    try:
        cik = _sec_cik_for(ticker)
        if not cik:
            print(f"[info] SEC revenue {ticker}: no CIK found for this ticker")
            return None
        accessions = _sec_release_accessions(cik, report_date)
        if not accessions:
            print(f"[info] SEC revenue {ticker}: no 8-K (Item 2.02) or 6-K filed around {report_date} yet")
            return None
        for acc in accessions:
            text = _sec_release_text(cik, acc)
            if not text:
                print(f"[info] SEC revenue {ticker}: filing {acc} has no readable press-release exhibit")
                continue
            val = _parse_press_release_revenue(text, reference, estimate)
            if val is not None:
                return val
            print(f"[info] SEC revenue {ticker}: press release {acc} read ({len(text)} chars) but no revenue figure passed the checks"
                  f" (estimate={estimate}, reference={reference}) — start of text: {text[:160]!r}")
        return None
    except Exception as e:
        print(f"[warn] press-release revenue fetch failed for {ticker}: {type(e).__name__}: {e}")
        return None


# ------------------------------------------------------------------
# v33: EPS from the same press release, because Yahoo lists "Reported EPS" hours after the report (3.11.2026: 75 minutes
# after the close, 0 of 16 evening reports had EPS and 11 had revenue from the 8-K).
# ONLY the adjusted / non-GAAP figure: the analysts' estimate is on that basis, so GAAP would show a false miss (AMD: GAAP
# $1.46, non-GAAP $2.09, estimate $1.94). A release with no clear adjusted figure stays empty until Yahoo has it.
# Checked by hand on 67 real releases (29.10-3.11.2026): 27 gave a figure, 26 equal to Yahoo's; the other is Linde, where the
# release says adjusted $4.59 and Yahoo holds the GAAP $3.66. Tuned on the same releases, so it is not a guarantee: Yahoo's
# figure replaces this one when it arrives (eps_from_release marks it until then, and the site says where it came from).
# ------------------------------------------------------------------
RELEASE_RECHECK_MAX = 8          # v77: figures from a release read again per run (about 3 SEC requests each)
EPS_RELEASE_BAND = 0.4           # at most this far from the estimate (or $0.10), else it is some other figure
_EPS_NOUN = (r"(?:(?:net\s+|continuing\s+)?EPS|(?:earnings|profit)\s+per\s+(?:diluted\s+)?(?:common\s+)?share|"
             r"(?:net\s+)?income\s+per\s+(?:diluted\s+)?(?:common\s+)?share)")
_EPS_GAP = r"(?:[^$.;]|\.(?=\d))"            # v77: "Adjusted EPS (1) increased 10.3% to $3.52" (Stryker): a decimal point is not a full stop
_EPS_NUM = r"\(?\$\s?(\d{1,4}\.\d{2,3})\)?"
_EPS_ADJ = r"(?:non[-\s]?GAAP|adjusted|core|comparable)"
_EPS_PATTERNS = [
    # "GAAP and non-GAAP diluted earnings per share of $1.22 and $1.20, respectively" (Arista): the SECOND figure
    re.compile(r"GAAP\s+and\s+non[-\s]?GAAP\s+(?:diluted\s+)?" + _EPS_NOUN + r"[^$.;]{0,40}?\$\s?[\d.]+\s+and\s+" + _EPS_NUM, re.I),
    # "On a non-GAAP basis, gross margin was 56%, ... and diluted earnings per share was $2.09" (AMD)
    re.compile(r"non[-\s]?GAAP(?:\s*\(\*\))?\s+basis,(?:(?!\.\s).){0,200}?" + _EPS_NOUN + r"\s+(?:was|were|of)\s+" + _EPS_NUM, re.I),
    # "Non-GAAP EPS increased 14% from $5.64 to $6.45" (Amgen): the figure after "to"
    re.compile(_EPS_ADJ + r"\s+(?:diluted\s+)?" + _EPS_NOUN + r"[^$.;]{0,40}?\bfrom\s+\(?\$\s?[\d.]+\)?\s+to\s+" + _EPS_NUM, re.I),
    # "Adjusted Diluted EPS of $3.82" / "Non-GAAP EPS was $2.49" / "non-GAAP EPS (a) increased 70% to $20.07"
    # v77: "Adjusted (3) Diluted EPS of" (Pfizer), "Adjusted-diluted EPS" (West), "non-GAAP diluted net EPS of" (HP)
    re.compile(_EPS_ADJ + r"(?:\s*\(\d\)|\s\d(?=\s))?[-\s]+(?:diluted\s+)?" + _EPS_NOUN + r"(?:\s*\([^)]{0,30}\))?" + _EPS_GAP + r"{0,50}?" + _EPS_NUM, re.I),
    # "Earnings per share (non-GAAP) $ 7.48" (Lilly)
    re.compile(_EPS_NOUN + r"[^$.;]{0,25}?\b" + _EPS_ADJ + r"\b[^$.;]{0,30}?" + _EPS_NUM, re.I),
    # "$1.20 adjusted diluted EPS"
    # v77: not the end of a table row with the next row's name after it ("Earnings per share $2.29 Adjusted earnings per share 1,2,3
    # $2.21", "... $2.22 - $2.28 Adjusted diluted EPS growth"), nor "to $1.02 Adjusted EPS was $0.78"
    re.compile(_EPS_NUM + r"\s+(?:of\s+|in\s+)?" + _EPS_ADJ + r"\s+(?:diluted\s+)?" + _EPS_NOUN +
               r"(?!\s*(?:\([^)]{0,30}\)|[\d,*]+)?\s*(?:\$|growth|was\b|were\b|of\b|increased|decreased|grew|up\b|down\b|rose|fell))", re.I),
    # v77: "Non-GAAP net income was $143.4 million, or $3.52 per diluted share" (Tyler, Monolithic, Zoom, Allstate)
    re.compile(_EPS_ADJ + r",?\s+(?:adjusted\s+)?(?:net\s+income|(?:net\s+|operating\s+)?earnings|operating\s+income|profit)(?:\s*(?:\(\d\)|\*+|\d))?"
               r"(?:[^$.;]|\.(?=\d)){0,90}?\$\s?[\d,.]+\s+(?:million|billion)(?:\s*\(\d\))?\s*,?\s+or\s+(?:a\s+record\s+)?" + _EPS_NUM +
               r"\s+per\s+(?:fully\s+)?(?:diluted\s+)?(?:common\s+)?share", re.I),
    # "Adjusted earnings for the third quarter were a record $2.21 per diluted share" (AMETEK)
    re.compile(_EPS_ADJ + r"\s+(?:net\s+income|(?:operating\s+)?earnings|profit)[^$.;]{0,60}?" + _EPS_NUM + r"\s+per\s+(?:diluted\s+)?share", re.I),
]
# Not this quarter's figure: guidance, a comparison, an older or longer period, or a sum that "includes" other items
_EPS_BAD = re.compile(
    r"(includ|expect|anticipat|outlook|guidance|forecast|project|target|estimat|compared\s+(?:with|to)|versus|\bvs\.?\b|\bfrom\b|"
    r"prior[-\s]year|year[-\s]ago|last\s+year|full[-\s]year|fiscal\s+(?:year\s+)?20\d\d|nine\s+months|six\s+months|"
    r"year\s+to\s+date|year[-\s]to[-\s]date|range|next\s+quarter|current\s+quarter|second\s+half|\bto\s+be\b|\bwould\b)", re.I)
_EPS_BAD_AFTER = re.compile(
    r"^\W{0,3}(?:a\s+year\s+ago|last\s+year|in\s+the\s+(?:year[-\s]ago|prior|same)|for\s+the\s+(?:year|full)|excluding\s+(?:total\s+)?notable)", re.I)
# v77: ", compared to ..." after the figure says it IS this quarter's when the figure itself is stated ("was $2.82, compared to", Workday)
_EPS_COMPARED_AFTER = re.compile(r"^\W{0,3}compared", re.I)
_EPS_STATED = re.compile(r"\b(?:was|were|of|to)\s+\(?\$\s?[\d.]+\)?", re.I)
# v76b, DELL 24.11.2026: the release said "record non-GAAP diluted EPS of $9.45" (43% above the estimate, outside the band), so the
# next figure was taken: the fourth quarter's forecast in "Guidance Summary ... Non-GAAP diluted EPS $ 8.40 116 %".
_EPS_TABLE_ROW = re.compile(r"(?:EPS|share)\s*(?:\([^)]{0,30}\)\s*)?\(?\$\s?\(?\d[\d.]*\)?$", re.I)
_GUIDANCE_HEADING = re.compile(r"\b(?:Guidance|GUIDANCE|Outlook|OUTLOOK)\b(?!.*\b(?:Results|RESULTS|Highlights|HIGHLIGHTS)\b)", re.S)
_EPS_RANGE_AFTER = re.compile(r"^\s*(?:to|-|–|—)\s*\$", re.I)    # "$5.90 to $6.20" = guidance (Lumentum)


_EPS_QUARTER_RE = r"\b(?:first|second|third|fourth)[-\s]+quarter\s+(?:of\s+)?(?:fiscal\s+)?(?:year\s+)?"
_EPS_QUARTER_OF = re.compile(_EPS_QUARTER_RE + r"(20\d\d)\b", re.I)
_EPS_SECOND_COLUMN = re.compile(r"^\s*\$\s?(\d{1,4}\.\d{2,3})\s+\$?\s?(\(?-?[\d.]+\)?)\s*(%?)")
_EPS_RESPECTIVELY = re.compile(r"^\s*and\s+\$\s?(\d{1,4}\.\d{2,3})\s*,?\s+respectively", re.I)


def _this_quarters_column(val, after):
    """v77: a table row with last year first ("Adjusted Earnings Per Share $1.62 $1.86 15%", Emerson; "$ 0.45 $ 0.49 $ 0.04",
    Ford): the change column says which of the two is this quarter's. Not clear = the first one, as before."""
    m = _EPS_SECOND_COLUMN.match(after)
    if not m or val <= 0:
        return val
    second = float(m.group(1))
    try:
        change = float(re.sub(r"[()\-]", "", m.group(2))) * (-1 if re.search(r"[(\-]", m.group(2)) else 1)
    except ValueError:
        return val
    if second <= 0 or abs(second - val) < 0.005:
        return val
    up, down, near = ((second / val - 1) * 100, (val / second - 1) * 100, 1.0) if m.group(3) else (second - val, val - second, 0.006)
    return second if abs(change - up) <= near < abs(change - down) else val


def _parse_press_release_eps(text, estimate):
    """This quarter's adjusted EPS from press-release text, or None. Without an estimate there is nothing to check it
    against, so nothing is taken."""
    if not text or estimate is None:
        return None
    head = text[:15000]
    best = None   # (position, value)
    far = None    # v76b: position of the first clean adjusted figure that is too far from the estimate
    for rx in _EPS_PATTERNS:
        for m in rx.finditer(head):
            val = float(m.group(1))
            if re.search(r"\(\s?\$\s?$", head[max(0, m.start(1) - 5):m.start(1)]):
                val = -val                            # "($0.05)" is a loss
            before = re.split(r"[;.!?]\s", head[max(0, m.start() - 70):m.start()])[-1]
            if re.search(r"outlook|guidance", before, re.I):
                continue
            before = re.split(r"[•●▪■◦○]", before)[-1]               # v77: the bullet above ("up 61% compared to prior year ● Adjusted ...")
            before = re.sub(r"\bfrom\s+continuing\s+operations\b", " ", before, flags=re.I)
            after = head[m.end():m.end() + 40]
            # "from $A to $B" is fine; v77: so is "for the first quarter of fiscal year 2027", when it is the newest one the release names
            # (Zoom: "In the third quarter of fiscal year 2026, non-GAAP net income was ... $1.52 per share" is last year's)
            inside = re.sub(r"\bfrom\s+\(?\$\s?[\d.]+\)?\s+to\b|\bfrom\s+continuing\s+operations\b", " ", m.group(0), flags=re.I)
            named = _EPS_QUARTER_OF.search(inside)
            if named and not re.search(_EPS_QUARTER_RE + str(int(named.group(1)) + 1) + r"\b", head, re.I):
                inside = _EPS_QUARTER_OF.sub(" ", inside)
            both = _EPS_RESPECTIVELY.match(after)
            if both and re.search(r"\band\s+" + _EPS_ADJ, before + m.group(0), re.I):       # "diluted EPS and Adjusted Diluted EPS were $0.22 and $0.44, respectively"
                val = float(both.group(1))
            else:
                val = _this_quarters_column(val, after)
            if _EPS_BAD.search(before) or _EPS_BAD.search(inside):
                continue
            if _EPS_RANGE_AFTER.match(after) or _EPS_BAD_AFTER.match(after):
                continue
            if _EPS_COMPARED_AFTER.match(after) and not _EPS_STATED.search(m.group(0)):
                continue
            if re.search(r"GAAP\s+and\s+$", before, re.I) and not re.match(r"GAAP\s+and", m.group(0), re.I):
                continue                              # the GAAP half of "GAAP and non-GAAP ... of $A and $B"
            if _EPS_TABLE_ROW.search(m.group(0)) and _GUIDANCE_HEADING.search(head[max(0, m.start() - 260):m.start()]):
                continue                              # a row of a guidance table (its heading is further up than `before` looks)
            if abs(val - estimate) > max(EPS_RELEASE_BAND * abs(estimate), 0.10):
                far = m.start() if far is None else min(far, m.start())
                continue
            if best is None or m.start() < best[0]:
                best = (m.start(), val)
    if best and far is not None and far < best[0]:
        return None                                   # the release's own first figure did not fit, so a later one is something else
    return best[1] if best else None


def _read_release_eps(ticker, report_date, estimate):
    """(adjusted EPS or None, was a release really read). "Read and not found" and "could not be read" are different answers."""
    read = False
    try:
        cik = _sec_cik_for(ticker)
        if not cik or estimate is None:
            return None, False
        for acc in _sec_release_accessions(cik, report_date):
            text = _sec_release_text(cik, acc)
            read = read or bool(text)
            val = _parse_press_release_eps(text, float(estimate))
            if val is not None:
                return val, True
        return None, read
    except Exception as e:
        print(f"[warn] press-release EPS fetch failed for {ticker}: {type(e).__name__}: {e}")
        return None, False


def _eps_from_press_release(ticker, report_date, estimate):
    return _read_release_eps(ticker, report_date, estimate)[0]


def recheck_release_eps(ticker, report_date, estimate, stored):
    """v77: a figure already taken from a release, read again until Yahoo has one: "same", "clear" (the release was read and has
    no such figure) or the corrected number. DELL, 24.11.2026: 8.40 (its forecast) stood on the site for hours after the
    reader was fixed, because only a blank was ever read. A release that cannot be read now changes nothing."""
    val, read = _read_release_eps(ticker, report_date, estimate)
    if val is None:
        return "clear" if read else "same"
    return "same" if abs(val - float(stored)) < 0.005 else val


def _latest_statement_revenue(inc):
    """Newest 'Total Revenue' in a quarterly statement, whatever quarter it is —
    used only as an order-of-magnitude reference, never shown."""
    try:
        if inc is None or inc.empty or "Total Revenue" not in inc.index:
            return None
        cols = sorted(inc.columns, key=lambda c: pd.Timestamp(c))
        val = inc.loc["Total Revenue", cols[-1]]
        return float(val) if pd.notna(val) and val > 0 else None
    except Exception:
        return None


# v38c: a quarter's revenue above 10 times the company's whole market value is in another currency (Yahoo gives Honda's and KT's
# in yen / won; the site showed "$5,816B"), and 0 = no analyst estimate. Neither is stored. TWIN of api_server._REV_MCAP_MAX.
REV_MCAP_MAX = 10


def _usable_revenue(ticker, value, market_cap):
    if value is None:
        return None
    if value <= 0 or (market_cap and value > REV_MCAP_MAX * market_cap):
        print(f"[info] earnings {ticker}: revenue figure {value:,.0f} against a market cap of {market_cap or 0:,.0f} — not stored "
              "(no estimate, or another currency)")
        return None
    return value


def _fetch_revenue_result(ticker: str, report_dt, stored_estimate=None) -> tuple:
    """Returns (revenue_estimate, revenue_actual, revenue_period_end).

    * estimate: Yahoo's "0q" row is the quarter being reported ONLY until the
      company reports; right after, it rolls to the next quarter. So it is
      fetched only while the report is still in the future, and the stored
      pre-report value is kept afterwards (see the upsert).
    * actual: see _pick_statement_revenue (period-validated).
    The surprise % is computed in SQL at upsert time from the final stored
    estimate and actual, never from a freshly fetched (possibly rolled) one."""
    t = yf.Ticker(ticker)
    revenue_estimate = None
    if datetime.now(timezone.utc) < report_dt:
        try:
            df = t.revenue_estimate
            if df is not None and not df.empty and "0q" in df.index and "avg" in df.columns:
                val = df.loc["0q", "avg"]
                revenue_estimate = _native(val) if pd.notna(val) else None
        except Exception as e:
            print(f"[warn] revenue estimate fetch failed for {ticker}: {type(e).__name__}: {e}")

    revenue_actual, period_end = None, None
    if datetime.now(timezone.utc) >= report_dt:
        inc = None
        try:
            inc = t.quarterly_income_stmt
            revenue_actual, period_end = _pick_statement_revenue(inc, report_dt.date())
        except Exception as e:
            print(f"[warn] revenue actual fetch failed for {ticker}: {type(e).__name__}: {e}")
        if revenue_actual is None:
            # Yahoo's statement still holds the previous quarter -> take the figure from the
            # company's own earnings press release (SEC 8-K), validated against the last known revenue.
            rev_pr = _revenue_from_press_release(ticker, report_dt.date(), _latest_statement_revenue(inc),
                                                 float(stored_estimate or revenue_estimate or 0) or None)
            if rev_pr is not None:
                revenue_actual, period_end = rev_pr, report_dt.date()   # period_end = report date marker (non-NULL keeps the sanitizer happy)
                print(f"[info] earnings {ticker}: revenue ${rev_pr/1e9:.2f}B taken from the SEC press release (8-K).")
        if revenue_actual is None:
            print(f"[info] earnings {ticker}: statement not yet updated for the report of {report_dt.date()} "
                  f"and no usable press release — revenue left empty (will fill on a later scan).")
    return (revenue_estimate, revenue_actual, period_end)


def _nasdaq_num(s) -> Optional[float]:
    """'$1,234,500' -> 1234500.0; '($0.05)' -> -0.05; '' / 'N/A' -> None."""
    txt = str(s or "").strip()
    neg = txt.startswith("(") and txt.endswith(")")
    txt = re.sub(r"[^\d.]", "", txt)
    try:
        v = float(txt)
    except ValueError:
        return None
    return -v if neg else v


# v107: Nasdaq's calendar stopped answering on 17.12.2026, and with it every report of a company outside the scan's core list.
# The days it does not answer for now come from Yahoo's own calendar, one or two requests for the whole window.
YAHOO_EARNINGS_PAGES = 5                      # of 100 reports; a peak fortnight has ~400 of $2B+
_OTC_TICKER = re.compile(r"[A-Z]{4}[FYQ]")    # FRCOF, SVNDY: foreign companies traded over the counter, not on an exchange


def yahoo_earnings_rows(df, days: set) -> List[tuple]:
    """Yahoo's calendar as the rows of fetch_nasdaq_earnings, only for these days (New York dates)."""
    et = ZoneInfo("America/New_York")
    out = []
    for sym, row in df.iterrows():
        sym, mcap, when = str(sym or "").strip().upper(), row.get("Marketcap"), row.get("Event Start Date")
        if not re.fullmatch(r"[A-Z][A-Z0-9\-]{0,9}", sym) or _OTC_TICKER.fullmatch(sym) or pd.isna(when) or pd.isna(mcap):
            continue
        if mcap < EARNINGS_MIN_MARKET_CAP:
            continue
        when = pd.Timestamp(when)
        when = (when.tz_localize("UTC") if when.tzinfo is None else when.tz_convert("UTC")).to_pydatetime()
        kind = str(row.get("Timing") or "")
        if kind == "TAS":                     # a real time; the others carry a placeholder hour, only the day counts
            dt_utc = when
        else:
            hh, mm = {"BMO": (8, 0), "AMC": (16, 30)}.get(kind, (12, 0))
            dt_utc = datetime(when.year, when.month, when.day, hh, mm, tzinfo=et).astimezone(timezone.utc)
        if dt_utc.astimezone(et).date() not in days:
            continue
        eps = row.get("EPS Estimate")
        out.append((sym, float(mcap), dt_utc, str(row.get("Company") or "").strip()[:120] or None,
                    None if pd.isna(eps) else float(eps)))
    return out


def fetch_yahoo_earnings(days: set) -> List[tuple]:
    cal = yf.Calendars()
    first, last = min(days).isoformat(), (max(days) + timedelta(days=1)).isoformat()
    out = {}
    for page in range(YAHOO_EARNINGS_PAGES):
        df = cal.get_earnings_calendar(market_cap=EARNINGS_MIN_MARKET_CAP, filter_most_active=False, start=first, end=last,
                                       limit=100, offset=100 * page)
        for r in yahoo_earnings_rows(df, days):
            out.setdefault((r[0], r[2]), r)
        if len(df) < 100:
            break
        time.sleep(INTER_TICKER_DELAY_SEC)
    return list(out.values())


def fetch_nasdaq_earnings(start, end) -> List[tuple]:
    """v27: [(ticker, market cap, report moment UTC, company name, EPS forecast)] for every weekday from start to end
    — Nasdaq's public earnings calendar (the JSON its own website uses, no key; the IPO calendar in market_breadth.py
    comes from the same API). The whole US market, $2B+ only. Time: pre-market = 08:00 ET, after-hours = 16:30 ET,
    not supplied = 12:00 ET (shown as "time not confirmed")."""
    import requests
    et = ZoneInfo("America/New_York")
    out, d = [], start
    asked, failed, error, missing = 0, 0, None, set()
    while d <= end:
        if d.weekday() < 5:
            asked += 1
            try:
                if failed >= 2 and failed == asked - 1:       # v105: Nasdaq is not answering at all, do not wait 20 s for every day
                    raise RuntimeError("not asked, Nasdaq does not answer")
                r = requests.get(NASDAQ_EARNINGS_URL.format(d=d.isoformat()), timeout=20,
                                 headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Accept": "application/json"})
                r.raise_for_status()
                rows = ((r.json() or {}).get("data") or {}).get("rows") or []
            except Exception as e:
                print(f"[warn] nasdaq earnings {d}: {type(e).__name__}: {e}")
                failed, error = failed + 1, error or f"{type(e).__name__}: {str(e)[:80]}"
                missing.add(d)
                rows = []
            for row in rows:
                sym = str(row.get("symbol") or "").strip().upper().replace(".", "-")   # BRK.B -> Yahoo's BRK-B
                if not re.fullmatch(r"[A-Z][A-Z0-9\-]{0,9}", sym):
                    continue
                mcap = _nasdaq_num(row.get("marketCap")) or 0
                if mcap < EARNINGS_MIN_MARKET_CAP:
                    continue
                tm = str(row.get("time") or "")
                hh, mm = (8, 0) if "pre-market" in tm else (16, 30) if "after-hours" in tm else (12, 0)
                dt_utc = datetime(d.year, d.month, d.day, hh, mm, tzinfo=et).astimezone(timezone.utc)
                name = str(row.get("name") or "").strip()[:120] or None
                out.append((sym, mcap, dt_utc, name, _nasdaq_num(row.get("epsForecast"))))
            time.sleep(0.5)
        d += timedelta(days=1)
    status = {"days": asked, "failed": failed, "reports": len(out), "error": error}
    if missing:                                     # v107
        try:
            extra = fetch_yahoo_earnings(missing)
            out += extra
            status["yahoo"] = {"reports": len(extra), "error": None}
            print(f"[info] earnings calendar: {len(extra)} report(s) from Yahoo for the {failed} day(s) Nasdaq did not answer")
        except Exception as e:  # noqa: BLE001
            print(f"[warn] yahoo earnings calendar: {type(e).__name__}: {e}")
            status["yahoo"] = {"reports": 0, "error": f"{type(e).__name__}: {str(e)[:80]}"}
    try:                                            # read by data_health.py (earnings.nasdaq)
        import econ_calendar as ec
        ec.snap_save(get_conn, "nasdaq-earnings", status)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] saving the state of Nasdaq's calendar failed: {type(e).__name__}: {e}")
    print(f"[info] earnings calendars: {len(out)} report(s) of $2B+ companies {start}..{end}")
    return out


# v73: a company reports once in the two weeks of this table. When a report's day moved, the old day's row stayed (24.11.2026:
# BHP, PDD, BZ, GFF, DY, GDS, BSP, VIPS and KT each twice, three of them with the same results under both days), and every
# run left it "time unknown". The row to go is the one no source lists any more; a row the SEC confirmed never goes.
_MOVED_COLUMNS = ("eps_estimate", "eps_source_date", "revenue_estimate", "implied_move_pct", "implied_move_expiry", "implied_move_at")


def moved_reports(rows, listed_keys, stored_keys):
    """[(ticker, old day, new day)]: stored rows to drop. rows = (ticker, report_date, session_source) now in the table,
    listed_keys = every (ticker, day) the sources gave this run, stored_keys = those just written."""
    new_day, twice = {}, set()
    for t, d in stored_keys:
        if t in new_day and new_day[t] != d:
            twice.add(t)                      # the sources themselves give two days: not settled here
        new_day[t] = d
    return [(t, d, new_day[t]) for t, d, source in rows
            if t in new_day and t not in twice and d != new_day[t] and (t, d) not in listed_keys and source != "sec"]


# v76: the new day can be further than the week this table covers. Nasdaq still listed VEEV on 19.11.2026 five days later, with no
# filing and no results; Yahoo had 3.12. A past day with neither results nor an SEC time, when Yahoo's next date is this close, is
# the same report postponed (a real next quarter is ~90 days away).
POSTPONED_MAX_DAYS = 45


def postponed_reports(keys, yahoo_next, proven, today):
    """The (ticker, day) keys to leave out. yahoo_next = {ticker: Yahoo's report date}, proven = keys with results or an SEC time."""
    return {(t, d) for t, d in keys if d < today and (t, d) not in proven and yahoo_next.get(t) and yahoo_next[t] > today
            and (yahoo_next[t] - d).days <= POSTPONED_MAX_DAYS}


def _drop_postponed(cur, postponed):
    for t, d in sorted(postponed):
        cur.execute("""DELETE FROM earnings_calendar WHERE ticker = %s AND report_date = %s AND eps_actual IS NULL
                       AND revenue_actual IS NULL AND COALESCE(session_source, '') <> 'sec'""", (t, d))
    if postponed:
        print("[info] earnings calendar: not reported yet, a later date is known: " + ", ".join(f"{t} {d}" for t, d in sorted(postponed)))


def _drop_moved_reports(cur, listed_keys, stored_keys, window_start, window_end):
    cur.execute("SELECT ticker, report_date, session_source FROM earnings_calendar WHERE report_date BETWEEN %s AND %s",
                (window_start.isoformat(), window_end.isoformat()))
    moved = moved_reports(cur.fetchall(), listed_keys, stored_keys)
    for t, old, new in moved:
        # what was known before the report goes along (fixed column names, not input)
        cur.execute("UPDATE earnings_calendar n SET " + ", ".join(f"{c} = COALESCE(n.{c}, o.{c})" for c in _MOVED_COLUMNS)
                    + " FROM earnings_calendar o WHERE n.ticker = %s AND n.report_date = %s AND o.ticker = %s AND o.report_date = %s",
                    (t, new, t, old))
        cur.execute("DELETE FROM earnings_calendar WHERE ticker = %s AND report_date = %s AND COALESCE(session_source, '') <> 'sec'",
                    (t, old))
    if moved:
        print("[info] earnings calendar: moved to another day: " + ", ".join(f"{t} {old} -> {new}" for t, old, new in moved))


# v80o: earnings_calendar keeps only the last EARNINGS_CALENDAR_WINDOW_PAST_DAYS days (older rows are deleted above), and no
# free source keeps a history of revenue ESTIMATES (Yahoo, Nasdaq: EPS only, checked 29.11.2026) — so every report with
# results is copied here, and this table is never trimmed. "Sales vs estimate" over the quarters is built from it.
# One INSERT ... SELECT inside the database: nothing comes back over the network. While a row is still in the calendar its
# copy follows it (a corrected or removed figure, recheck_release_eps); only a row that changed is written.
EARNINGS_HISTORY_COLUMNS = ("session", "market_cap", "eps_estimate", "eps_actual", "eps_from_release",
                            "revenue_estimate", "revenue_actual", "revenue_period_end")


def archive_reported_earnings(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS earnings_history (
                       ticker TEXT NOT NULL, report_date DATE NOT NULL, session TEXT, market_cap REAL,
                       eps_estimate REAL, eps_actual REAL, eps_from_release BOOLEAN,
                       revenue_estimate REAL, revenue_actual REAL, revenue_period_end DATE,
                       saved_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (ticker, report_date))""")
    cols = ", ".join(EARNINGS_HISTORY_COLUMNS)                 # fixed names, not input
    new = ", ".join(f"EXCLUDED.{c}" for c in EARNINGS_HISTORY_COLUMNS)
    old = ", ".join(f"earnings_history.{c}" for c in EARNINGS_HISTORY_COLUMNS)
    cur.execute(f"""INSERT INTO earnings_history (ticker, report_date, {cols}, saved_at)
                    SELECT ticker, report_date, session, market_cap, eps_estimate, eps_actual, COALESCE(eps_from_release, FALSE),
                           revenue_estimate, revenue_actual, revenue_period_end, NOW()
                    FROM earnings_calendar
                    WHERE report_date <= CURRENT_DATE AND (eps_actual IS NOT NULL OR revenue_actual IS NOT NULL)
                    ON CONFLICT (ticker, report_date) DO UPDATE SET ({cols}, saved_at) = ({new}, NOW())
                    WHERE ({old}) IS DISTINCT FROM ({new})""")
    print(f"[info] earnings history: {cur.rowcount} report(s) saved or updated.")


def update_earnings_calendar(earnings_candidates: List[tuple]):
    """earnings_candidates: (ticker, market_cap, earnings_timestamp) from the scan; v27: plus Nasdaq's calendar."""
    earnings_candidates = earnings_candidates or []
    today = datetime.now(timezone.utc).date()
    window_start = today - timedelta(days=EARNINGS_CALENDAR_WINDOW_PAST_DAYS)
    window_end = today + timedelta(days=EARNINGS_CALENDAR_WINDOW_FUTURE_DAYS)

    in_window, yahoo_next = [], {}
    for ticker, mcap, ts in earnings_candidates:
        try:
            dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
        except Exception:
            continue
        yahoo_next[ticker] = dt_utc.date()
        if window_start <= dt_utc.date() <= window_end:
            in_window.append((ticker, mcap or 0, dt_utc))

    # v27 (owner, compared with Earnings Hub: "very few companies"): the scan universe is only the S&P 500 +
    # Nasdaq-100, and 40 names were kept for the whole two-week window. Now Nasdaq's public calendar adds every
    # company of $2B+ reporting in the window (Yahoo's date/time wins for a ticker both have), and the top
    # EARNINGS_CALENDAR_TOP_N by market cap are kept for EACH day.
    names, nasdaq_eps = {}, {}
    yahoo_tickers = {r[0] for r in in_window}
    seen_name_day = set()
    for sym, mcap, dt_utc, name, eps_f in sorted(fetch_nasdaq_earnings(window_start, window_end),
                                                  key=lambda r: (r[0] not in yahoo_tickers, -r[1])):
        if name:
            names[sym] = name
            key = (name.lower(), dt_utc.date())
            if key in seen_name_day:
                continue                    # a second share class of the same company (BRK.A / BRK.B)
            seen_name_day.add(key)
        if sym in yahoo_tickers:
            continue
        in_window.append((sym, mcap, dt_utc))
        nasdaq_eps[(sym, dt_utc.date())] = eps_f

    # Keep only the top N by market cap PER DAY — notable names, not every micro-cap reporting that day.
    by_day = {}
    for r in in_window:
        by_day.setdefault(r[2].date(), []).append(r)
    top = []
    for day_rows in by_day.values():
        top += sorted(day_rows, key=lambda r: r[1], reverse=True)[:EARNINGS_CALENDAR_TOP_N]
    top_tickers = {r[0] for r in top}

    # Protect names that ALREADY reported and already have a real result
    # sitting in the table for this window — otherwise widening the window
    # (see EARNINGS_CALENDAR_WINDOW_PAST_DAYS) just means more candidates
    # compete for the same fixed top-N-by-market-cap slots, and a genuine
    # already-fetched result can get silently bumped out even though its
    # date never left the window. A handful of extra protected rows beyond
    # the top-N cutoff is a small, deliberate trade-off against that.
    try:
        conn_chk = get_conn()
        cur_chk = conn_chk.cursor()
        cur_chk.execute(
            "SELECT ticker, report_date, eps_actual IS NOT NULL, revenue_estimate, revenue_actual IS NOT NULL, "
            "eps_estimate IS NOT NULL FROM earnings_calendar WHERE report_date BETWEEN %s AND %s",
            (window_start.isoformat(), window_end.isoformat()),
        )
        chk_rows = cur_chk.fetchall()
        already_reported = {row[0] for row in chk_rows if row[2]}
        # the pre-report revenue estimate, used to sanity-check a press-release figure (v18)
        stored_rev_est = {(row[0], row[1]): row[3] for row in chk_rows if row[3]}
        # v27: rows that need no Yahoo call this run — both results in, or (before the report) both estimates in
        complete = {(row[0], row[1]) for row in chk_rows if row[2] and row[4]}
        estimated = {(row[0], row[1]) for row in chk_rows if row[3] and row[5]}
        proven = {(row[0], row[1]) for row in chk_rows if row[2] or row[4]}          # v76
        # v68: the days and times the SEC filings confirmed (confirm_earnings_times); Nasdaq still lists the old day
        cur_chk.execute("""SELECT ticker, listed_date, real_date, session FROM earnings_time_fix
                           WHERE real_date IS NOT NULL AND listed_date BETWEEN %s AND %s""",
                        (window_start.isoformat(), window_end.isoformat()))
        time_fixes = {(r[0], r[1]): (r[2], r[3]) for r in cur_chk.fetchall()}
        cur_chk.close()
        conn_chk.close()
    except Exception as e:
        print(f"[warn] earnings calendar: failed to check already-reported protection list: {e}")
        already_reported = set()
        stored_rev_est = {}
        complete, estimated = set(), set()
        time_fixes = {}
        chk_rows, proven, yahoo_next = [], set(), {}         # results unknown: nothing is called postponed

    def _fixed(r):
        fix = time_fixes.get((r[0], r[2].date()))
        if not fix:
            return r
        real, sess = fix
        hh, mm = (8, 0) if sess == "bmo" else (16, 30)
        return (r[0], r[1], datetime(real.year, real.month, real.day, hh, mm, tzinfo=_ET).astimezone(timezone.utc))
    sec_keys = {(k[0], v[0]) for k, v in time_fixes.items()}
    top = list({(r[0], r[2].date()): r for r in map(_fixed, top)}.values())
    in_window = [_fixed(r) for r in in_window]
    postponed = postponed_reports({(r[0], r[2].date()) for r in top + in_window} | {(row[0], row[1]) for row in chk_rows},
                                  yahoo_next, proven | sec_keys, today)
    top = [r for r in top if (r[0], r[2].date()) not in postponed]
    in_window = [r for r in in_window if (r[0], r[2].date()) not in postponed]

    protected = [r for r in in_window if r[0] in already_reported and r[0] not in top_tickers]
    if protected:
        print(f"[info] earnings calendar: protecting {len(protected)} already-reported ticker(s) "
              f"that fell outside the top-{EARNINGS_CALENDAR_TOP_N}-by-market-cap cut.")
    top = top + protected
    if not top:
        print("[info] earnings calendar: nothing in this week's window among notable names.")
        return

    # 2 extra yfinance calls per notable ticker (~40, not the whole
    # universe) on top of the 1 for EPS — this is what lets the
    # dashboard show revenue beat/miss too, not just EPS.
    # v27: with ~10x more rows, Yahoo is only asked about rows that still miss something, within a time budget —
    # the rest are stored as they are (the upsert keeps what is already there) and filled on the next runs
    enriched = []
    now_utc = datetime.now(timezone.utc)
    t_start, skipped, deferred = time.time(), 0, 0
    top.sort(key=lambda r: (abs((r[2].date() - today).days), -(r[1] or 0)))   # nearest days first if time runs out
    for ticker, mcap, dt_utc in top:
        key = (ticker, dt_utc.date())
        eps_est = eps_actual = eps_surprise = eps_src = rev_est = rev_actual = rev_period_end = None
        if key in complete or (dt_utc > now_utc and key in estimated):
            skipped += 1
        elif time.time() - t_start > EARNINGS_ENRICH_BUDGET_SEC:
            deferred += 1
        else:
            eps_est, eps_actual, eps_surprise, eps_src = _fetch_eps_result(ticker, dt_utc.date())
            time.sleep(INTER_TICKER_DELAY_SEC)
            rev_est, rev_actual, rev_period_end = _fetch_revenue_result(ticker, dt_utc, stored_rev_est.get(key))
            time.sleep(INTER_TICKER_DELAY_SEC)
            rev_est, rev_actual = _usable_revenue(ticker, rev_est, mcap), _usable_revenue(ticker, rev_actual, mcap)
            if rev_actual is None:
                rev_period_end = None
        if eps_est is None and dt_utc > now_utc and nasdaq_eps.get(key) is not None:
            # Nasdaq's consensus until Yahoo's is fetched; its "source date" is this report (init_db clears
            # estimates that have none)
            eps_est, eps_src = nasdaq_eps[key], dt_utc.date()
        enriched.append((ticker, mcap, dt_utc, eps_est, eps_actual, eps_surprise, rev_est, rev_actual, eps_src, rev_period_end))
    print(f"[info] earnings calendar: {len(top)} row(s), {skipped} already complete, {deferred} left for the next run")

    conn = get_conn()
    cur = conn.cursor()
    # Clean up rows that fell out of this week's window (old dates, or a
    # ticker no longer in the notable-names top N) — but otherwise a real
    # per-row UPSERT rather than a blanket delete+reinsert, because the
    # revenue *estimate* specifically needs to survive across scans: once
    # a company reports, yfinance's forward "0q" estimate rolls to the
    # NEXT quarter, so if we re-fetched it fresh every run we'd lose the
    # pre-report estimate we actually want to compare the actual against.
    cur.execute(
        "DELETE FROM earnings_calendar WHERE report_date < %s OR report_date > %s",
        (window_start.isoformat(), window_end.isoformat()),
    )
    for ticker, mcap, dt_utc, eps_est, eps_actual, eps_surprise, rev_est, rev_actual, eps_src, rev_period_end in enriched:
        cur.execute(
            """
            INSERT INTO earnings_calendar
                (ticker, report_date, session, market_cap, eps_estimate, eps_actual, surprise_pct, eps_source_date,
                 revenue_estimate, revenue_actual, revenue_period_end, updated_at, company_name, session_source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (ticker, report_date) DO UPDATE SET
                -- v68: a time the SEC confirmed stays; "unknown" never replaces a known time (Nasdaq drops it after the day)
                session = CASE WHEN earnings_calendar.session_source = 'sec' AND EXCLUDED.session_source IS DISTINCT FROM 'sec'
                                    THEN earnings_calendar.session
                               WHEN EXCLUDED.session = 'unknown' AND earnings_calendar.session IN ('bmo', 'amc')
                                    THEN earnings_calendar.session
                               ELSE EXCLUDED.session END,
                session_source = CASE WHEN earnings_calendar.session_source = 'sec' THEN 'sec' ELSE EXCLUDED.session_source END,
                market_cap = EXCLUDED.market_cap,
                company_name = COALESCE(EXCLUDED.company_name, earnings_calendar.company_name),
                eps_estimate = COALESCE(EXCLUDED.eps_estimate, earnings_calendar.eps_estimate),
                eps_actual = COALESCE(EXCLUDED.eps_actual, earnings_calendar.eps_actual),
                surprise_pct = COALESCE(EXCLUDED.surprise_pct, earnings_calendar.surprise_pct),
                eps_source_date = COALESCE(EXCLUDED.eps_source_date, earnings_calendar.eps_source_date),
                -- the revenue ESTIMATE keeps the OLD stored value: after the report
                -- Yahoo's forward row rolls to the next quarter (see _fetch_revenue_result)
                revenue_estimate = COALESCE(earnings_calendar.revenue_estimate, EXCLUDED.revenue_estimate),
                revenue_actual = COALESCE(EXCLUDED.revenue_actual, earnings_calendar.revenue_actual),
                revenue_period_end = CASE WHEN EXCLUDED.revenue_actual IS NOT NULL
                                          THEN EXCLUDED.revenue_period_end
                                          ELSE earnings_calendar.revenue_period_end END,
                updated_at = EXCLUDED.updated_at
            """,
            (ticker, dt_utc.date().isoformat(), _earnings_session(dt_utc), _native(mcap),
             eps_est, eps_actual, eps_surprise, eps_src.isoformat() if eps_src else None,
             rev_est, rev_actual, rev_period_end.isoformat() if rev_period_end else None,
             datetime.now(timezone.utc).isoformat(), names.get(ticker),
             "sec" if (ticker, dt_utc.date()) in sec_keys else "listed"),
        )
    # v68: a row the SEC moved to its real day is not written back on the day Nasdaq still lists
    for (t, listed), (real, _s) in time_fixes.items():
        if real != listed:
            cur.execute("DELETE FROM earnings_calendar WHERE ticker = %s AND report_date = %s AND COALESCE(session_source, '') <> 'sec'",
                        (t, listed))
    _drop_postponed(cur, postponed)
    _drop_moved_reports(cur, {(r[0], r[2].date()) for r in in_window}, {(r[0], r[2].date()) for r in enriched},
                        window_start, window_end)
    # Revenue surprise is always derived from what is NOW stored (pre-report
    # estimate + validated actual), so it can never mix two different quarters.
    cur.execute(
        """
        UPDATE earnings_calendar SET revenue_surprise_pct =
            CASE WHEN revenue_estimate > 0 AND revenue_actual IS NOT NULL
                 THEN ROUND(((revenue_actual - revenue_estimate) / revenue_estimate * 100)::numeric, 2)
                 ELSE NULL END
        WHERE report_date BETWEEN %s AND %s
        """,
        (window_start.isoformat(), window_end.isoformat()),
    )
    cur.execute("SAVEPOINT earnings_history")      # a failed copy must not lose the calendar written above
    try:
        archive_reported_earnings(cur)
        cur.execute("RELEASE SAVEPOINT earnings_history")
    except Exception as e:
        cur.execute("ROLLBACK TO SAVEPOINT earnings_history")
        print(f"[warn] earnings history: copy failed: {type(e).__name__}: {e}")
    conn.commit()
    cur.close()
    conn.close()
    reported_count = sum(1 for row in enriched if row[4] is not None)
    # row layout: (ticker, mcap, dt_utc, eps_est, eps_actual, eps_surprise, rev_est, rev_actual, rev_surprise)
    missing_revenue = sum(1 for row in enriched if row[4] is not None and row[7] is None)
    print(f"[info] earnings calendar: {len(enriched)} notable tickers reporting "
          f"{window_start.isoformat()}..{window_end.isoformat()} ({reported_count} already have results).")
    if missing_revenue:
        print(f"[info] earnings calendar: {missing_revenue} reported ticker(s) still missing "
              f"revenue_actual (yfinance statement lag) — should backfill on a later run within the window.")


# ------------------------------------------------------------------
# Pattern win-rate stats — filling in "what actually happened" after the
# fact. A signal from N trading days ago now has a knowable outcome; this
# looks up each such row's price ~10 and ~20 trading days after it was
# flagged and records the return, so /api/pattern-stats can later show
# real win rates per pattern instead of nothing. Runs at the start of every
# scan (cheap: only touches rows that don't have an outcome yet).
# ------------------------------------------------------------------

FORWARD_RETURN_HORIZONS = {"forward_return_10d": 10, "forward_return_20d": 20}
BACKFILL_BATCH_SIZE = 300  # cap per run so a huge backlog can't blow out scan runtime
STATS_SINCE = "2026-11-03"       # = api_server.STATS_SINCE (a test compares them): the statistics count scans from here on
BACKFILL_MAX_AGE_DAYS = 90       # v41: a row older than this will never fill

# v117 (30.12.2026): what a scan result earned was wrong in two ways.
#   1. The scan of 09:45 fills the results, and today's daily bar is already there with the price of that minute. A result whose
#      10th / 20th day is today was closed at ~10:00, not at the close: 60 of 70 checked 20-day results (1.3 points off on average,
#      next to an S&P 500 measured at the close). Now a day counts only once it is over (closed_bars).
#   2. Yahoo divides the older prices after a stock split, the entry price saved on the scan day stays as it was: EMBJ (4:1) was
#      kept as -75% and SNDK (8:1) as -92%. Now the later prices are brought back to the scan day's share (split_factor).
FORWARD_RULES_VERSION = 2        # results stored under older rules since STATS_SINCE are computed once more (repair_forward_returns)


def closed_bars(df, now=None):
    """The daily bars without today's, until the session is over (16:05 in New York)."""
    if df is None or not len(df):
        return df
    ny = (now or datetime.now(timezone.utc)).astimezone(_ET)
    return df.iloc[:-1] if df.index[-1].date() == ny.date() and ny.time() < dtime(16, 5) else df


def split_factor(df, day) -> float:
    """How many of today's shares one share of `day` became: the splits after that day, multiplied (1.0 = none)."""
    out = 1.0
    if df is not None and "Stock Splits" in df.columns:
        for ts, s in df["Stock Splits"].items():
            if ts.date() > day and pd.notna(s) and float(s) > 0:
                out *= float(s)
    return out


def forward_return(df, day, entry, horizon, now=None) -> Optional[float]:
    """% from `entry` (the price of `day`) to the close `horizon` trading days later, or None when that day is not over.
    df = the stock's daily bars from `day` or earlier until now, with the "Stock Splits" column."""
    bars = closed_bars(df, now)
    if bars is None or not len(bars) or not entry:
        return None
    pos = next((i for i, ts in enumerate(bars.index) if ts.date() >= day), None)
    if pos is None or pos + horizon >= len(bars):
        return None
    close = float(bars["Close"].iloc[pos + horizon])
    if not (math.isfinite(close) and math.isfinite(float(entry)) and float(entry) > 0):
        return None
    return round((close * split_factor(df, day) / float(entry) - 1) * 100, 2)


def repair_forward_returns():
    """v117: the stored returns of older rules (FORWARD_RULES_VERSION) from the right prices, once. ~600 stocks in batched
    downloads; what Yahoo does not answer keeps its value and is asked again by the next scan."""
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """SELECT id, ticker, entry_price, timestamp, forward_return_10d, forward_return_20d FROM scanned_stocks
           WHERE pattern_type IS NOT NULL AND entry_price > 0 AND timestamp >= %s AND COALESCE(fwd_rules, 1) < %s
             AND timestamp >= NOW() - make_interval(days => %s)
             AND (forward_return_10d IS NOT NULL OR forward_return_20d IS NOT NULL)""",
        (STATS_SINCE, FORWARD_RULES_VERSION, BACKFILL_MAX_AGE_DAYS))
    rows = cur.fetchall()
    cur.close()
    conn.close()                    # not held open during the downloads (Neon)
    if not rows:
        return
    tickers = sorted({r[1] for r in rows})
    start = (min(r[3] for r in rows).date() - timedelta(days=3)).isoformat()
    frames = {}
    for i in range(0, len(tickers), 100):
        try:
            frames.update(_yf_frames(tickers[i:i + 100], start=start, interval="1d"))
        except Exception as e:  # noqa: BLE001 — the next scan tries again
            print(f"[warn] forward-return repair: download {i // 100 + 1} failed: {type(e).__name__}: {e}")
        time.sleep(1)
    fixed, moved = [], 0
    for rid, ticker, entry, ts, r10, r20 in rows:
        df = frames.get(ticker)
        if df is None:
            continue
        new = [forward_return(df, ts.date(), entry, h) if old is not None else None for h, old in ((10, r10), (20, r20))]
        moved += any(n is not None and abs(n - old) > 0.1 for n, old in zip(new, (r10, r20)))
        fixed.append((rid, *new))
    if fixed:
        conn = get_conn()
        cur = conn.cursor()
        psycopg2.extras.execute_values(
            cur, f"""UPDATE scanned_stocks AS s SET forward_return_10d = COALESCE(v.r10::real, s.forward_return_10d),
                         forward_return_20d = COALESCE(v.r20::real, s.forward_return_20d), fwd_rules = {FORWARD_RULES_VERSION}
                     FROM (VALUES %s) AS v(id, r10, r20) WHERE s.id = v.id""", fixed, page_size=500)
        conn.commit()
        cur.close()
        conn.close()
    print(f"Forward-return repair: {len(fixed)} of {len(rows)} stored result(s) computed again, {moved} changed.")


def backfill_forward_returns():
    conn = get_conn()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    # Each horizon is only fetched once enough trading days have actually
    # passed for it — 10 trading days is ~14 calendar days, 20 is ~28.
    # Previously both columns waited on a single 30-day gate, which meant
    # forward_return_10d (and therefore /api/pattern-stats, which requires
    # it) sat empty for 2+ extra weeks per signal for no reason.
    horizon_min_age_days = {"forward_return_10d": 14, "forward_return_20d": 28}

    # NaN forward returns (a NaN Yahoo close) used to be stored as-is. In
    # Postgres NaN sorts ABOVE every number, so "NaN > 0" counted as a WIN and
    # AVG() turned into NaN ("null%" in the dashboard). Reset any that already
    # exist so they get recomputed properly below.
    for col in horizon_min_age_days:
        cur.execute(f"UPDATE scanned_stocks SET {col} = NULL WHERE {col} = 'NaN'")
    conn.commit()

    filled = 0
    for col, min_age in horizon_min_age_days.items():
        # v41: the queue was oldest-first with no way out — a row that can never be computed (no entry price, a
        # delisted stock) stayed at its head for good, and rows from before STATS_SINCE (not counted in any
        # statistic) were served before the ones the site is waiting for. Now: only rows that can still fill,
        # and the ones the statistics use first.
        cur.execute(
            f"""
            SELECT id, ticker, entry_price, timestamp FROM scanned_stocks
            WHERE pattern_type IS NOT NULL
              AND entry_price > 0
              AND timestamp <= NOW() - INTERVAL '{min_age} days'
              AND timestamp >= NOW() - INTERVAL '{BACKFILL_MAX_AGE_DAYS} days'
              AND {col} IS NULL
            ORDER BY (timestamp >= %s) DESC, timestamp ASC
            LIMIT %s
            """,
            (STATS_SINCE, BACKFILL_BATCH_SIZE),
        )
        rows = cur.fetchall()
        horizon = FORWARD_RETURN_HORIZONS[col]

        for row in rows:
            ticker, entry_price, ts = row["ticker"], row["entry_price"], row["timestamp"]
            if not entry_price:
                continue
            try:
                # same price basis as entry_price (v18: the scan stores actual, not dividend-adjusted, prices); until today,
                # not a window after the scan: a later split changes the older prices too (split_factor)
                hist = fix_unadjusted_splits(yf.Ticker(ticker).history(start=ts.date(), interval="1d", auto_adjust=False))
                value = forward_return(hist, ts.date(), entry_price, horizon)
                if value is None:          # that day is not over yet, or Yahoo has no close for it
                    continue
                upd_cur = conn.cursor()
                other = "forward_return_20d" if horizon == 10 else "forward_return_10d"   # one of older rules still waits for its repair
                upd_cur.execute(
                    f"UPDATE scanned_stocks SET {col} = %s, fwd_rules = CASE WHEN {other} IS NULL THEN %s ELSE fwd_rules END WHERE id = %s",
                    (value, FORWARD_RULES_VERSION, row["id"]),
                )
                conn.commit()
                upd_cur.close()
                filled += 1
            except Exception as e:
                print(f"[warn] {col} backfill failed for {ticker} (id={row['id']}): {e}")
            time.sleep(INTER_TICKER_DELAY_SEC)

    cur.close()
    conn.close()
    print(f"Forward-return backfill: updated {filled} column-values.")


# ------------------------------------------------------------------
# Demo-portfolio simulation (stop / target / time exit).
#
# The dashboard's "historical test" is a demo portfolio: it buys the
# high-score signals with a fixed amount and exits at the stop, at the
# target, or after SIM_MAX_HOLD_DAYS trading days — whichever comes first.
# The path-dependent outcome of every signal is computed HERE (we have the
# daily bars) and stored, so the API only has to replay the portfolio.
#
# Rules (kept deliberately simple and explicit):
#   entry  : the scan price (entry_price); bars from the NEXT trading day on
#   stop   : the signal's support level if it is far enough below entry to be a real stop
#            (at least 1 ATR, or 2% when there is no ATR) and at most 12%,
#            else entry - 1.5*ATR, else entry - 7%
#            (v41: a support 1% under the entry was the stop — ANET $178.48 / $176.77 — and 3 of the
#            first 4 closed trades were stopped out the next day by ordinary daily movement)
#   target : the first resistance target that pays at least 1R,
#            else entry + 2R   (R = entry - stop)
#   a bar that opens beyond a level exits at the OPEN (gap), otherwise at the
#   level; if one bar touches both stop and target the STOP wins (pessimistic)
#   time   : close of the SIM_MAX_HOLD_DAYS-th bar
#   No fees or slippage.
# ------------------------------------------------------------------
SIM_MAX_HOLD_DAYS = 20
SIM_MIN_SCORE = 60            # only signals that could ever be "high score" are simulated
SIM_MAX_TICKERS_PER_RUN = 400
SIM_RULES_VERSION = 3         # v41 (minimum stop distance), v117 (closed days only, splits). Raise it when sim_levels / simulate_trade change:
                              # outcomes of older rules since STATS_SINCE are computed again
SIM_MIN_STOP_PCT = 0.02       # the closest a stop may be when the signal has no ATR


def sim_levels(entry, support, resistances, atr):
    """(stop, target) for a signal, or None if no sane levels exist."""
    entry = float(entry)
    has_atr = bool(atr) and math.isfinite(float(atr)) and float(atr) > 0
    min_gap = float(atr) / entry if has_atr else SIM_MIN_STOP_PCT
    stop = None
    if support and min_gap <= (entry - float(support)) / entry <= 0.12:
        stop = float(support)
    elif has_atr and 1.5 * float(atr) < entry * 0.25:
        stop = entry - 1.5 * float(atr)
    else:
        stop = entry * 0.93
    risk = entry - stop
    if risk <= 0:
        return None
    target = None
    for r in (resistances or []):
        r = float(r)
        if r - entry >= risk:
            target = r
            break
    if target is None:
        target = entry + 2 * risk
    return round(stop, 4), round(target, 4)


def simulate_trade(entry, stop, target, bars, max_days=SIM_MAX_HOLD_DAYS):
    """bars: [(date, open, high, low, close), ...] AFTER the signal date.
    Returns {reason, exit_price, exit_days, exit_date, return_pct} or None while
    the trade is still open (no level hit and fewer than max_days bars)."""
    for i, (d, o, h, l, c) in enumerate(bars[:max_days], start=1):
        if not all(math.isfinite(x) for x in (o, h, l, c)):
            continue
        if o <= stop:
            reason, px = "stop", o
        elif l <= stop:
            reason, px = "stop", stop
        elif o >= target:
            reason, px = "target", o
        elif h >= target:
            reason, px = "target", target
        elif i == max_days:
            reason, px = "time", c
        else:
            continue
        return {"reason": reason, "exit_price": round(px, 4), "exit_days": i, "exit_date": d,
                "return_pct": round((px / entry - 1) * 100, 2)}
    return None


def rescore_since_stats_start():
    """v42: results saved under older score rules (since STATS_SINCE — the ones the demo portfolio and the statistics
    use) get the score the current rules give them, once, so everything the site counts is on one scale."""
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """SELECT id, pattern_type, breakout_volume_pct, trend_stage, rs_rating, days_to_earnings, trigger_text_en, swing_score
           FROM scanned_stocks
           WHERE pattern_type IS NOT NULL AND timestamp >= %s AND COALESCE(score_rules, 1) < %s""",
        (STATS_SINCE, SCORE_RULES_VERSION),
    )
    rows = cur.fetchall()
    changed = []
    for rid, pattern, vol, stage, rs, dte, text, old in rows:
        new = swing_score_of(pattern, vol, stage, rs, dte, text)
        if new != old:
            changed.append((rid, new))
    if changed:
        psycopg2.extras.execute_values(
            cur, "UPDATE scanned_stocks AS s SET swing_score = v.score FROM (VALUES %s) AS v(id, score) WHERE s.id = v.id",
            changed, page_size=500)
    if rows:
        cur.execute(
            """UPDATE scanned_stocks SET score_rules = %s
               WHERE pattern_type IS NOT NULL AND timestamp >= %s AND COALESCE(score_rules, 1) < %s""",
            (SCORE_RULES_VERSION, STATS_SINCE, SCORE_RULES_VERSION),
        )
    conn.commit()
    cur.close()
    conn.close()
    print(f"Scan scores: {len(rows)} stored result(s) checked against the current rules, {len(changed)} changed.")


def backfill_sim_outcomes():
    conn = get_conn()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    # v41: outcomes closed under older rules (since STATS_SINCE — the only ones the site counts) are computed again. v117: the old
    # outcome stays until its new one is written (it used to be emptied first: the site showed closed trades as open meanwhile)
    cur.execute(
        """
        SELECT id, ticker, entry_price, support_level, resistance_targets, atr_value, timestamp
        FROM scanned_stocks
        WHERE pattern_type IS NOT NULL AND swing_score >= %s AND entry_price > 0
          AND (sim_exit_reason IS NULL OR (COALESCE(sim_rules, 1) < %s AND timestamp >= %s))
          AND timestamp <= NOW() - INTERVAL '2 days'
        ORDER BY (timestamp >= %s) DESC, timestamp ASC
        LIMIT 6000
        """,
        (SIM_MIN_SCORE, SIM_RULES_VERSION, STATS_SINCE, STATS_SINCE),
    )
    rows = cur.fetchall()
    by_ticker = {}
    for r in rows:
        by_ticker.setdefault(r["ticker"], []).append(r)

    resolved = evaluated = 0
    for ticker in list(by_ticker)[:SIM_MAX_TICKERS_PER_RUN]:
        group = by_ticker[ticker]
        first = min(r["timestamp"] for r in group).date()
        try:
            hist = fix_unadjusted_splits(yf.Ticker(ticker).history(start=first, interval="1d",
                                                                   auto_adjust=False))   # same basis as entry_price / stop / target (v18)
            bars_all = [(idx.date(), float(r_["Open"]), float(r_["High"]), float(r_["Low"]), float(r_["Close"]))
                        for idx, r_ in closed_bars(hist).iterrows()]
        except Exception as e:
            print(f"[warn] sim history failed for {ticker}: {e}")
            time.sleep(INTER_TICKER_DELAY_SEC)
            continue
        for r in group:
            try:
                res_list = json.loads(r["resistance_targets"]) if r["resistance_targets"] else []
            except Exception:
                res_list = []
            levels = sim_levels(r["entry_price"], r["support_level"], res_list, r["atr_value"])
            if levels is None:
                continue
            stop, target = levels
            day = r["timestamp"].date()
            f = split_factor(hist, day)          # v117: later prices per share of the scan day
            bars = [(b[0], *(x * f for x in b[1:])) for b in bars_all if b[0] > day]
            out = simulate_trade(float(r["entry_price"]), stop, target, bars)
            upd = conn.cursor()
            if out:
                upd.execute(
                    """UPDATE scanned_stocks SET sim_stop=%s, sim_target=%s, sim_exit_reason=%s, sim_exit_price=%s,
                       sim_exit_days=%s, sim_exit_date=%s, sim_exit_return=%s, sim_rules=%s WHERE id=%s""",
                    (stop, target, out["reason"], out["exit_price"], out["exit_days"], out["exit_date"], out["return_pct"],
                     SIM_RULES_VERSION, r["id"]),
                )
                resolved += 1
            else:   # still open: remember the levels so the API knows it was evaluated
                upd.execute("""UPDATE scanned_stocks SET sim_stop=%s, sim_target=%s, sim_exit_reason=NULL, sim_exit_price=NULL,
                               sim_exit_days=NULL, sim_exit_date=NULL, sim_exit_return=NULL, sim_rules=%s WHERE id=%s""",
                            (stop, target, SIM_RULES_VERSION, r["id"]))
            conn.commit()
            upd.close()
            evaluated += 1
        time.sleep(INTER_TICKER_DELAY_SEC)

    cur.close()
    conn.close()
    print(f"Demo-portfolio simulation: evaluated {evaluated} signals, {resolved} closed (stop/target/time).")


# ------------------------------------------------------------------
# Quick refresh jobs (run by earnings-refresh.yml, every ~20 minutes on weekdays).
# The full scan takes many minutes and everything it produces — stocks, heatmap,
# earnings results — only lands in the database when the WHOLE run ends, twice a
# day. These two jobs are small and independent:
#   * refresh_earnings_results(): re-checks only companies that have already reported
#     but still miss EPS or revenue (Yahoo, then the SEC press release).
#   * refresh_movers_only(): one batched price download -> heatmap / movers table.
# ------------------------------------------------------------------
_SESSION_REPORT_HOUR_UTC = {"bmo": 10, "amc": 20}   # earliest moment the figures can plausibly exist
EARNINGS_REFRESH_BUDGET_SEC = 300    # v27: per quick run (the workflow stops at 15 minutes)
EARNINGS_FAST_BUDGET_SEC = 150       # v33: per fast run (one starts every 5 minutes)
IMPLIED_MOVE_MAX_PER_RUN = 60        # v27: per quick run; the least recently priced first


def refresh_earnings_results(fast: bool = False):
    """fast (v33, --earnings-fast, every 5 minutes around the report hours): only today's reports still missing a figure,
    and revenue only from the SEC release (Yahoo's statement lags by days, so asking it the same day is wasted time)."""
    if not fast:          # v34: fast runs every 5 minutes; the quick refresh and the scan keep the tables up to date
        init_db()
    now = datetime.now(timezone.utc)
    today = now.astimezone(ZoneInfo("America/New_York")).date() if fast else now.date()
    start = today if fast else today - timedelta(days=EARNINGS_CALENDAR_WINDOW_PAST_DAYS)
    conn = get_conn()
    cur = conn.cursor()
    # v18: re-check press-release revenues against the stored estimate (press-release rows are the ones whose
    # revenue_period_end is the report date itself). The old, looser check stored Verizon's $23.5B service line and
    # Blackstone's $7.3B accrued balance; clearing them lets this run fetch the right figure, or leave it empty.
    lo, hi = REV_ESTIMATE_BAND
    cur.execute(
        """UPDATE earnings_calendar SET revenue_actual = NULL, revenue_period_end = NULL, revenue_surprise_pct = NULL
           WHERE report_date BETWEEN %s AND %s AND revenue_period_end = report_date
             AND revenue_actual IS NOT NULL AND revenue_estimate > 0
             AND (revenue_actual / revenue_estimate < %s OR revenue_actual / revenue_estimate > %s)
           RETURNING ticker""",
        (start, today, lo, hi),
    )
    cleared = [r[0] for r in cur.fetchall()]
    conn.commit()
    if cleared:
        print(f"[info] earnings refresh: cleared {len(cleared)} press-release revenue(s) far from the estimate: {', '.join(cleared)}")
    # v33: a release figure is looked at again until Yahoo's replaces it (not in a fast run: that one only fills blanks)
    recheck = "" if fast else " OR COALESCE(eps_from_release, FALSE)"
    cur.execute(
        f"""SELECT ticker, report_date, session, eps_actual, revenue_actual, revenue_estimate, eps_estimate,
                   COALESCE(eps_from_release, FALSE) FROM earnings_calendar
            WHERE report_date BETWEEN %s AND %s AND (eps_actual IS NULL OR revenue_actual IS NULL{recheck})
            ORDER BY report_date DESC, market_cap DESC NULLS LAST""",
        (start, today),
    )
    rows = cur.fetchall()
    cur.close()
    conn.close()

    todo = []
    for ticker, rdate, session, eps_actual, rev_actual, rev_est, eps_stored, from_release in rows:
        report_dt = datetime(rdate.year, rdate.month, rdate.day, _SESSION_REPORT_HOUR_UTC.get(session or "", 15), 0, tzinfo=timezone.utc)
        if report_dt <= now:
            todo.append((ticker, rdate, report_dt, eps_actual, rev_actual, rev_est, eps_stored, from_release))
    print(f"[info] earnings refresh{' (fast)' if fast else ''}: {len(todo)} reported name(s) still missing EPS or revenue.")

    updates, wrong, rechecks = [], [], 0
    t_start = time.time()
    budget = EARNINGS_FAST_BUDGET_SEC if fast else EARNINGS_REFRESH_BUDGET_SEC
    for ticker, rdate, report_dt, eps_actual, rev_actual, rev_est, eps_stored, from_release in todo:
        # v27: the calendar is ~10x larger — newest reports first (the query's order), the rest on the next run, so
        # the quick job (15-minute limit) always finishes
        if time.time() - t_start > budget:
            print(f"[info] earnings refresh: time budget reached — the remaining names wait for the next run")
            break
        eps_est = eps_new = eps_sur = eps_src = rev_new = rev_pe = release_flag = None
        if eps_actual is None or from_release:
            eps_est, eps_new, eps_sur, eps_src = _fetch_eps_result(ticker, rdate)
            time.sleep(INTER_TICKER_DELAY_SEC)
            if eps_new is not None:
                release_flag = False
                if from_release and abs(float(eps_new) - float(eps_actual)) > 0.02:
                    print(f"[warn] earnings {ticker}: the release said {eps_actual}, Yahoo says {eps_new} — using Yahoo's.")
            elif eps_actual is None:
                est = eps_est if eps_est is not None else eps_stored
                eps_new = _eps_from_press_release(ticker, rdate, est)
                if eps_new is not None:
                    release_flag = True
                    eps_src = rdate      # init_db clears any EPS without a source date (the v8 cleanup)
                    eps_sur = round((eps_new - float(est)) / abs(float(est)) * 100, 2) if est else None
                    print(f"[info] earnings {ticker}: adjusted EPS ${eps_new} taken from the SEC press release (estimate {est}).")
            elif rechecks < RELEASE_RECHECK_MAX:          # from a release, and Yahoo still has nothing
                rechecks += 1
                est = eps_est if eps_est is not None else eps_stored
                again = recheck_release_eps(ticker, rdate, est, eps_actual)
                if again == "clear":
                    wrong.append((ticker, rdate))
                    print(f"[warn] earnings {ticker}: {eps_actual} from the release is not its result after all — cleared.")
                elif again != "same":
                    eps_new, release_flag, eps_src = again, True, rdate
                    eps_sur = round((again - float(est)) / abs(float(est)) * 100, 2) if est else None
                    print(f"[warn] earnings {ticker}: {eps_actual} from the release corrected to {again}.")
        if rev_actual is None:
            if fast:
                rev_new = _revenue_from_press_release(ticker, rdate, None, float(rev_est) if rev_est else None)
                rev_pe = rdate if rev_new is not None else None
            else:
                _, rev_new, rev_pe = _fetch_revenue_result(ticker, report_dt, rev_est)
            time.sleep(INTER_TICKER_DELAY_SEC)
        if eps_new is not None or rev_new is not None:
            updates.append((ticker, rdate, eps_est, eps_new, eps_sur, eps_src, rev_new, rev_pe, release_flag))

    if updates or wrong:
        conn = get_conn()
        cur = conn.cursor()
        for ticker, rdate in wrong:
            cur.execute("""UPDATE earnings_calendar SET eps_actual = NULL, surprise_pct = NULL, eps_source_date = NULL,
                               eps_from_release = FALSE, updated_at = NOW()
                           WHERE ticker = %s AND report_date = %s AND eps_from_release""", (ticker, rdate))
        for ticker, rdate, eps_est, eps_new, eps_sur, eps_src, rev_new, rev_pe, release_flag in updates:
            cur.execute(
                """UPDATE earnings_calendar SET
                       eps_estimate = COALESCE(%s, eps_estimate), eps_actual = COALESCE(%s, eps_actual),
                       surprise_pct = COALESCE(%s, surprise_pct), eps_source_date = COALESCE(%s, eps_source_date),
                       eps_from_release = CASE WHEN %s IS NOT NULL THEN %s ELSE eps_from_release END,
                       revenue_actual = COALESCE(%s, revenue_actual),
                       revenue_period_end = CASE WHEN %s IS NOT NULL THEN %s ELSE revenue_period_end END,
                       updated_at = NOW()
                   WHERE ticker = %s AND report_date = %s""",
                (eps_est, eps_new, eps_sur, eps_src, release_flag, release_flag, rev_new, rev_new, rev_pe, ticker, rdate),
            )
        cur.execute(
            """UPDATE earnings_calendar SET revenue_surprise_pct =
                   CASE WHEN revenue_estimate > 0 AND revenue_actual IS NOT NULL
                        THEN ROUND(((revenue_actual - revenue_estimate) / revenue_estimate * 100)::numeric, 2)
                        ELSE NULL END
               WHERE report_date BETWEEN %s AND %s""",
            (start, today),
        )
        conn.commit()
        cur.close()
        conn.close()
    print(f"[info] earnings refresh: {len(updates)} row(s) updated with new results.")


# ------------------------------------------------------------------
# Expected move before a report (v27, owner's request): what the options market prices in. The at-the-money
# STRADDLE (call + put at the strike nearest the price) of the first expiry that still includes the reaction to the
# report, as a % of the price — the usual "expected move" (it also carries the few ordinary days until that expiry).
# Stored per report and frozen once the report is out, so the site can show the prediction next to the real move.
# Yahoo options work from GitHub Actions (not from Render).
# ------------------------------------------------------------------
IMPLIED_MOVE_DAYS_AHEAD = 8          # reports up to this many days ahead
IMPLIED_MOVE_REFRESH_H = 3           # re-price at most every 3 hours (option prices move as the report gets closer)
IMPLIED_MOVE_MAX_EXPIRY_GAP = 10     # an expiry more than 10 days after the report says little about the report itself


def _option_mid(row) -> Optional[float]:
    bid, ask, last = (float(row.get(k) or 0) for k in ("bid", "ask", "lastPrice"))
    if bid > 0 and ask >= bid:
        return (bid + ask) / 2
    return last if last > 0 else None


def compute_implied_move(ticker: str, report_date, session: Optional[str]) -> Optional[tuple]:
    """(move %, expiry date) or None. The expiry must come after the reaction: on/after the report day for a
    before-the-open report, strictly after it for an after-the-close (or unknown-time) one."""
    tk = yf.Ticker(ticker)
    expiry = None
    for e in tk.options or ():
        d = datetime.strptime(e, "%Y-%m-%d").date()
        if d > report_date or (d == report_date and session == "bmo"):
            expiry = d
            break
    if expiry is None or (expiry - report_date).days > IMPLIED_MOVE_MAX_EXPIRY_GAP:
        return None
    h = tk.history(period="5d", auto_adjust=False)
    if h is None or h.empty:
        return None
    price = float(h["Close"].iloc[-1])
    chain = tk.option_chain(expiry.isoformat())
    calls, puts = chain.calls, chain.puts
    common = sorted(set(calls["strike"]) & set(puts["strike"]))
    if not common or price <= 0:
        return None
    strike = min(common, key=lambda s: abs(s - price))
    c = _option_mid(calls[calls["strike"] == strike].iloc[0])
    p = _option_mid(puts[puts["strike"] == strike].iloc[0])
    if c is None or p is None:
        return None
    pct = (c + p) / price * 100
    if not 0.3 <= pct <= 40:          # a stale or broken quote, not a real price
        return None
    return round(pct, 1), expiry


def refresh_implied_moves():
    init_db()
    now = datetime.now(timezone.utc)
    today = now.date()
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """SELECT ticker, report_date, session FROM earnings_calendar
           WHERE report_date BETWEEN %s AND %s
             AND (implied_move_at IS NULL OR implied_move_at < NOW() - make_interval(hours => %s))
           ORDER BY implied_move_at NULLS FIRST, report_date, market_cap DESC NULLS LAST""",
        (today, today + timedelta(days=IMPLIED_MOVE_DAYS_AHEAD), IMPLIED_MOVE_REFRESH_H),
    )
    rows = cur.fetchall()
    cur.close()
    conn.close()
    results, tried = [], 0
    for ticker, rdate, session in rows:
        # frozen at the report: from the moment the figures can exist the options price the NEXT event
        report_dt = datetime(rdate.year, rdate.month, rdate.day, _SESSION_REPORT_HOUR_UTC.get(session or "", 15), 0, tzinfo=timezone.utc)
        if report_dt <= now:
            continue
        if tried >= IMPLIED_MOVE_MAX_PER_RUN:
            break                                   # the rest (priced longest ago first) on the next run
        tried += 1
        try:
            res = compute_implied_move(ticker, rdate, session)
        except Exception as e:
            print(f"[info] implied move {ticker}: {type(e).__name__}: {e}")
            res = None
        if res:
            results.append((res[0], res[1], ticker, rdate))
        time.sleep(INTER_TICKER_DELAY_SEC)
    if results:
        conn = get_conn()
        cur = conn.cursor()
        for pct, expiry, ticker, rdate in results:
            cur.execute("""UPDATE earnings_calendar SET implied_move_pct = %s, implied_move_expiry = %s, implied_move_at = NOW()
                           WHERE ticker = %s AND report_date = %s""", (pct, expiry, ticker, rdate))
        conn.commit()
        cur.close()
        conn.close()
    print(f"[info] implied moves: {len(results)} of {tried} upcoming report(s) priced"
          + (f" (e.g. {results[0][2]} ±{results[0][0]}% to {results[0][1]})" if results else ""))


def movers_row(closes, newest_session):
    """(change %, last close) of one ticker, or None. v37e: a download without the latest session must not overwrite the table:
    the runs of 7.11.2026 00:00-01:00 UTC wrote Thursday's moves over Friday's (AMD -17.26% for +11.04%), and the heatmap and the
    day's summary showed them, with a fresh time on the row, until Monday morning."""
    if len(closes) < 2 or (newest_session and closes.index[-1].date() < newest_session):
        return None
    last, prev = float(closes.iloc[-1]), float(closes.iloc[-2])
    return (round((last - prev) / prev * 100, 2), round(last, 2)) if prev else None


def refresh_movers_only():
    init_db()
    universe = build_scan_universe()
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT ticker, market_cap FROM universe_movers")
    mcaps = {r[0]: r[1] for r in cur.fetchall()}
    newest_session = None
    try:
        cur.execute("SELECT MAX(day) FROM market_breadth")      # saved right after the close
        newest_session = cur.fetchone()[0]
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print(f"[warn] movers refresh: no last session to compare with: {type(e).__name__}: {e}")
    cur.close()
    conn.close()

    # dates, not period="5d": what the download returns for a period was the suspect in the case above (not proven)
    now = datetime.now(timezone.utc)
    start, end = (now - timedelta(days=10)).date().isoformat(), (now + timedelta(days=2)).date().isoformat()
    changes, behind = [], 0
    for i in range(0, len(universe), 100):
        chunk = universe[i:i + 100]
        try:
            df = _yf_frames(chunk, start=start, end=end, interval="1d")
        except Exception as e:
            print(f"[warn] movers refresh: batch {i // 100} failed: {type(e).__name__}: {e}")
            continue
        for t in chunk:
            try:
                closes = df[t]["Close"].dropna()
            except Exception:
                continue
            row = movers_row(closes, newest_session)
            if row is None:
                behind += len(closes) >= 2
                continue
            changes.append((t, row[0], row[1], mcaps.get(t)))
        time.sleep(1.0)
    if behind:
        print(f"[warn] movers refresh: {behind} ticker(s) came back without the session of {newest_session}; their rows were kept.")
    if len(changes) < 50:
        print(f"[warn] movers refresh: only {len(changes)} prices came back — not overwriting the table.")
        return
    upsert_universe_movers(changes)


def check_price_alerts_job():
    """v19 alerts: the users' price alerts ("KO above $90"), checked on every quick refresh (~20 min in market hours).
    Latest daily close = the current (15-min delayed) price during the session. Sending: push_alerts.py."""
    import push_alerts
    conn = get_conn()
    try:
        tickers = push_alerts.open_alert_tickers(conn)
    finally:
        conn.close()
    if not tickers:
        print("[info] price alerts: none open.")
        return
    prices = {}
    sessions = {}      # v60: the daily bar dates — a trend-line alert counts its steps on them (a year back)
    close_list = {}
    for i in range(0, len(tickers), 100):
        chunk = tickers[i:i + 100]
        try:
            df = _yf_frames(chunk, period="1y", interval="1d")
        except Exception as e:
            print(f"[warn] price alerts: download failed: {type(e).__name__}: {e}")
            continue
        for t in chunk:
            try:
                closes = df[t]["Close"].dropna()
            except Exception:
                continue
            if len(closes):
                prices[t] = round(float(closes.iloc[-1]), 4)
                sessions[t] = sorted({ts.date() for ts in closes.index})
                close_list[t] = [(ts.date(), float(v)) for ts, v in closes.items()]   # v60b: moving-average alerts
    # v27 "touch" alerts: the 5-minute bars of the last sessions — whether the price traded AT the level at any moment
    # since the alert was set, not only where it is at this check (every ~20 min)
    bars = {}
    for i in range(0, len(tickers), 100):
        chunk = tickers[i:i + 100]
        try:
            df = _yf_frames(chunk, period="5d", interval="5m", prepost=False)
        except Exception as e:
            print(f"[warn] price alerts: 5-minute download failed: {type(e).__name__}: {e}")
            continue
        for t in chunk:
            try:
                sub = df[t][["Low", "High"]].dropna()
            except Exception:
                continue
            if sub.empty:
                continue
            idx = sub.index.tz_convert("UTC") if sub.index.tz is not None else sub.index.tz_localize("UTC")
            bars[t] = [(ts.to_pydatetime(), float(lo), float(hi), timedelta(minutes=5))
                       for ts, lo, hi in zip(idx, sub["Low"], sub["High"])]
    conn = get_conn()   # fresh connection after the download (Neon auto-suspend)
    try:
        push_alerts.check_price_alerts(conn, prices, bars, sessions, close_list)
    finally:
        conn.close()


# ------------------------------------------------------------------
# v20d: earnings alerts for watchlist stocks. On every quick refresh (~20 min): the next report date of each stock that
# is on the watchlist of someone with notifications on (Yahoo's earnings dates; the large-cap earnings_calendar is
# preferred when it has the stock — better session time + verified revenue). Two pushes per report and person:
# a reminder the business day before / the same day before the report, and the reported figures once they exist.
# Dates are cached in watch_earnings so Yahoo is asked again only every 12 h, or every run while a result is awaited.
# ------------------------------------------------------------------
WATCH_EARNINGS_RECHECK_HOURS = 12
WATCH_EARNINGS_MAX_FETCH = 60          # Yahoo calls per quick run
WATCH_EARNINGS_RESULT_DAYS = 2         # look for / announce the figures up to this many days after the report date


def _next_business_day(d):
    from ai_digest import nyse_holidays
    d = d + timedelta(days=1)
    while d.weekday() >= 5 or d in nyse_holidays(d.year):      # v117: on the eve of a holiday, the report of the day after it
        d += timedelta(days=1)
    return d


def _fetch_next_earnings(ticker: str, today_et):
    """(report_date_et, session, eps_estimate, eps_actual, surprise_pct) of the nearest report that is upcoming or at
    most WATCH_EARNINGS_RESULT_DAYS old; None when Yahoo lists none; "error" when the call failed."""
    try:
        df = yf.Ticker(ticker).get_earnings_dates(limit=8)
    except Exception as e:
        print(f"[warn] watch earnings: {ticker}: {type(e).__name__}: {e}")
        return "error"
    if df is None or df.empty:
        return None
    et_zone = ZoneInfo("America/New_York")
    best = None
    for ts, row in df.iterrows():
        try:
            dt_utc = ts.to_pydatetime().astimezone(timezone.utc)
        except Exception:
            continue
        d_et = dt_utc.astimezone(et_zone).date()
        if d_et < today_et - timedelta(days=WATCH_EARNINGS_RESULT_DAYS):
            continue
        if best is None or d_et < best[0]:
            best = (d_et, dt_utc, row)
    if best is None:
        return None
    d_et, dt_utc, row = best
    et_time = dt_utc.astimezone(et_zone)
    # a bare date (midnight) says nothing about before/after the session
    session = "unknown" if (et_time.hour == 0 and et_time.minute == 0) else _earnings_session(dt_utc)

    def num(k):
        v = row.get(k)
        return _native(v) if v is not None and pd.notna(v) else None
    return (d_et, session, num("EPS Estimate"), num("Reported EPS"), num("Surprise(%)"))


def earnings_alerts_job():
    import push_alerts
    if not push_alerts.ready():
        print("[info] watch earnings: push not configured — skipped.")
        return
    now = datetime.now(timezone.utc)
    today = now.astimezone(ZoneInfo("America/New_York")).date()
    since = today - timedelta(days=WATCH_EARNINGS_RESULT_DAYS)

    conn = get_conn()
    try:
        tickers = push_alerts.watched_tickers(conn)
        if not tickers:
            print("[info] watch earnings: no watchlists with notifications on.")
            return
        cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS watch_earnings (
                           ticker TEXT PRIMARY KEY, report_date DATE, session TEXT, eps_estimate REAL,
                           eps_actual REAL, surprise_pct REAL, checked_at TIMESTAMPTZ)""")
        cur.execute("""SELECT ticker, report_date, session, eps_estimate, eps_actual, surprise_pct, checked_at
                       FROM watch_earnings WHERE ticker = ANY(%s)""", (tickers,))
        known = {r[0]: list(r[1:]) for r in cur.fetchall()}   # [report_date, session, est, actual, surprise, checked_at]
        cur.execute("""SELECT ticker, report_date, session, eps_estimate, eps_actual, surprise_pct,
                              revenue_estimate, revenue_actual, revenue_surprise_pct
                       FROM earnings_calendar WHERE ticker = ANY(%s) AND report_date >= %s
                       ORDER BY report_date ASC""", (tickers, since))
        cal = {}
        for r in cur.fetchall():
            cal.setdefault(r[0], r)                               # the nearest report of each ticker
        conn.commit()
        cur.close()
    finally:
        conn.close()

    todo = []
    for tk in tickers:
        k = known.get(tk)
        if k is None or k[5] is None or (now - k[5]).total_seconds() > WATCH_EARNINGS_RECHECK_HOURS * 3600:
            todo.append(tk)
            continue
        rdate, session, eps_act = k[0], k[1], k[3]
        if rdate and eps_act is None and since <= rdate <= today:
            report_dt = datetime(rdate.year, rdate.month, rdate.day, _SESSION_REPORT_HOUR_UTC.get(session or "", 15), tzinfo=timezone.utc)
            if report_dt <= now:
                todo.append(tk)                                   # reported (or about to) — look for the figures
    fetched = {}
    for tk in todo[:WATCH_EARNINGS_MAX_FETCH]:
        r = _fetch_next_earnings(tk, today)
        time.sleep(INTER_TICKER_DELAY_SEC)
        if r != "error":
            fetched[tk] = r

    conn = get_conn()   # fresh connection after the Yahoo calls (Neon auto-suspend)
    try:
        cur = conn.cursor()
        for tk, r in fetched.items():
            d, sess, est, act, sur = r if r is not None else (None, None, None, None, None)
            cur.execute("""INSERT INTO watch_earnings (ticker, report_date, session, eps_estimate, eps_actual, surprise_pct, checked_at)
                           VALUES (%s, %s, %s, %s, %s, %s, NOW())
                           ON CONFLICT (ticker) DO UPDATE SET report_date = EXCLUDED.report_date, session = EXCLUDED.session,
                               eps_estimate = EXCLUDED.eps_estimate, eps_actual = EXCLUDED.eps_actual,
                               surprise_pct = EXCLUDED.surprise_pct, checked_at = NOW()""",
                        (tk, d, sess, est, act, sur))
            known[tk] = [d, sess, est, act, sur, now]
        conn.commit()
        cur.close()

        events = []
        for tk in tickers:
            k, c = known.get(tk), cal.get(tk)
            info = None
            if c is not None:
                info = {"report_date": c[1], "session": c[2], "eps_estimate": c[3], "eps_actual": c[4], "surprise_pct": c[5],
                        "revenue_estimate": c[6], "revenue_actual": c[7], "revenue_surprise_pct": c[8]}
                if k and k[0] == c[1]:                            # same report: fill EPS gaps from Yahoo's dates
                    for i, f in ((2, "eps_estimate"), (3, "eps_actual"), (4, "surprise_pct")):
                        if info[f] is None:
                            info[f] = k[i]
            elif k and k[0]:
                info = {"report_date": k[0], "session": k[1], "eps_estimate": k[2], "eps_actual": k[3], "surprise_pct": k[4]}
            if not info or not info["report_date"]:
                continue
            rd, sess = info["report_date"], info["session"]
            report_dt = datetime(rd.year, rd.month, rd.day, _SESSION_REPORT_HOUR_UTC.get(sess or "", 15), tzinfo=timezone.utc)
            base = dict(info, ticker=tk, is_today=(rd == today), is_next_day=(rd == today + timedelta(days=1)))
            if info["eps_actual"] is not None and since <= rd <= today:
                events.append(dict(base, kind="res"))
            elif info["eps_actual"] is None and now < report_dt and rd in (today, _next_business_day(today)):
                events.append(dict(base, kind="pre"))
        print(f"[info] watch earnings: {len(tickers)} watched ticker(s), {len(fetched)} re-read from Yahoo, {len(events)} event(s).")
        push_alerts.notify_watchlist_earnings(conn, events)
    finally:
        conn.close()


def notify_new_signals(results):
    """v19 alerts: a push to everyone who has the ticker in their watchlist and notifications on (once a day per ticker)."""
    import push_alerts
    if not push_alerts.ready():
        print("[info] push: VAPID_PRIVATE_KEY / pywebpush not available — no watchlist notifications sent.")
        return
    conn = get_conn()
    try:
        push_alerts.notify_watchlist_signals(conn, [(r.ticker, r.trigger_text_he, r.trigger_text_en) for r in results])
    finally:
        conn.close()


def market_holiday_today(now=None):
    """v73: is today (New York) one of the stock market's holidays?"""
    from ai_digest import nyse_holidays
    day = (now or datetime.now(timezone.utc)).astimezone(_ET).date()
    return day in nyse_holidays(day.year)


def main():
    import sys
    if "--quick" in sys.argv:
        for job in (refresh_movers_only, refresh_earnings_results, confirm_earnings_times, refresh_implied_moves,
                    check_price_alerts_job, earnings_alerts_job):
            try:
                job()
            except Exception:
                print(f"[fatal] {job.__name__} crashed:")
                print(traceback.format_exc())
        return
    if "--earnings-fast" in sys.argv:
        refresh_earnings_results(fast=True)
        return
    if "--earnings-only" in sys.argv:
        refresh_earnings_results()
        return
    if "--movers-only" in sys.argv:
        refresh_movers_only()
        return

    if market_holiday_today():
        # v73: also a run started by hand. There is no new bar on a holiday: the scan would save the last session's results again,
        # dated today, and the statistics would count them twice, one day off.
        print("[info] the stock market is closed today (holiday): no scan.")
        return

    init_db()

    guard_conn = get_conn()
    try:
        # A manual "Run workflow" click must always scan. The guard exists only to stop the
        # scheduled backup trigger from duplicating the primary one; it used to swallow manual runs too.
        if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
            print("[info] manual run — skipping the duplicate-scan guard.")
        elif should_skip_scan(guard_conn):
            return
    finally:
        guard_conn.close()

    try:
        repair_forward_returns()
    except Exception as e:  # noqa: BLE001 — the repair must never block the scan itself
        print(f"[warn] forward-return repair failed: {type(e).__name__}: {e}")
    backfill_forward_returns()
    try:
        rescore_since_stats_start()      # before the simulation: it only follows results with a score of SIM_MIN_SCORE+
    except Exception as e:
        print(f"[warn] rescoring stored results failed: {type(e).__name__}: {e}")
    try:
        backfill_sim_outcomes()
    except Exception as e:   # the simulation must never block the scan itself
        print(f"[warn] demo-portfolio simulation failed: {type(e).__name__}: {e}")
    # scan_universe() takes several minutes (network calls to Yahoo Finance
    # for every ticker) and doesn't touch the database at all during that
    # time. Neon's free tier auto-suspends its compute after ~5 minutes of
    # DB inactivity to stay free — so a connection opened before the scan
    # and reused after it is often already dead by the time we get here
    # (psycopg2.OperationalError: SSL connection has been closed
    # unexpectedly). Opening the connection fresh right before the writes
    # avoids that entirely.
    results = scan_universe()

    conn = get_conn()
    try:
        saved = 0
        for r in results:
            try:
                upsert_scan_result(conn, r)
            except psycopg2.OperationalError:
                # Belt-and-suspenders: if Neon still drops the connection
                # mid-loop (e.g. a slow patch of tickers), reconnect once
                # and retry this single row instead of losing everything
                # saved so far.
                print("[warn] DB connection dropped mid-write, reconnecting...")
                conn.close()
                conn = get_conn()
                upsert_scan_result(conn, r)
            saved += 1
        print(f"Scan complete. {saved}/{len(results)} tickers flagged and saved to Postgres.")
    except Exception:
        # Make sure a crash is actually visible in the logs with a full
        # traceback, instead of the process just going quiet (which is
        # what made the last crash impossible to diagnose from the logs).
        print("[fatal] scan crashed:")
        print(traceback.format_exc())
        raise
    finally:
        conn.close()
    for job in (lambda: save_focus_picks(results), backfill_focus_returns,   # v27 focus + its track record
                lambda: notify_new_signals(results), notify_setup_moves, check_price_alerts_job):   # v19 alerts — never fail the scan
        try:
            job()
        except Exception:
            print("[warn] alerts step failed:")
            print(traceback.format_exc())


if __name__ == "__main__":
    import db_meter                       # v38: what this run reads from the database (data_health.py reports it)
    db_meter.install()
    main()
