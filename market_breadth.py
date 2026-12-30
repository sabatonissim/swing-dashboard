"""
Market breadth (v22) — how many S&P 500 stocks take part in the market's move
=============================================================================
Runs in GitHub Actions (market-breadth.yml), started by scheduler.py every hour 10:00-16:00 ET and at 16:20 ET.
Stores one row per trading day in Postgres (market_breadth); the API (/api/market-breadth) only reads it.

Per day, over today's S&P 500 members (survivorship: the list is today's, as on most free breadth pages):
  * above 50 / 200: close above its 50-day / 200-day simple moving average (stocks with enough history)
  * new highs / lows: the day's HIGH is the highest high of the last 252 trading days (LOW: lowest low)
  * advancers / decliners: close above / below the previous close; v31: unchanged too, and `total` = the member list
    size (503 shares of ~500 companies — GOOG/GOOGL, FOX/FOXA, NWS/NWSA are two share classes each), without tickers
    that stopped trading (taken over while the free list still has them)
Prices are as traded (auto_adjust=False, like the scanner and TradingView); Yahoo already adjusts for splits.
Two years of prices are downloaded each run, so the last ~130 days are all recomputed — the history fills in on the
first run and a missed run heals itself. During market hours today's row uses the live (partial) daily bar.

v23 — market state in one line, same run (each part fails on its own, breadth is saved first):
  * market_regime: SPY close + its 50/200-day averages and the VIX close (Yahoo, same download style)
  * treasury_yields: the US Treasury's daily par yield curve (home.treasury.gov CSV, official and keyless), this year
    and last year, so the site can show today's curve next to a month and a year ago and the 10Y-2Y spread history
"""

import csv
import html
import io
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

import pandas as pd
import psycopg2
import requests
import yfinance as yf
from price_splits import install_close_fix

install_close_fix()           # v93: a daily bar Yahoo sends without its close

HISTORY_DAYS = 130            # rows (re)written each run ~ 6 months
CHUNK = 100
MIN_STOCKS = 300              # fewer usable stocks on a day = a data problem, that day is not stored


def sp500_tickers() -> List[str]:
    resp = requests.get("https://raw.githubusercontent.com/datasets/s-and-p-500-companies/master/data/constituents.csv",
                        timeout=15)
    resp.raise_for_status()
    df = pd.read_csv(io.StringIO(resp.text))
    return sorted({str(s).strip().upper().replace(".", "-") for s in df["Symbol"].dropna()})


def download(tickers: List[str]):
    """(close, high, low) DataFrames: dates x tickers."""
    closes, highs, lows = [], [], []
    for i in range(0, len(tickers), CHUNK):
        chunk = tickers[i:i + CHUNK]
        for attempt in range(3):
            try:
                df = yf.download(chunk, period="2y", interval="1d", group_by="column", auto_adjust=False,
                                 threads=True, progress=False)
                if df is not None and not df.empty:
                    closes.append(df["Close"])
                    highs.append(df["High"])
                    lows.append(df["Low"])
                    break
            except Exception as e:
                print(f"[warn] breadth: download chunk {i // CHUNK + 1} attempt {attempt + 1} failed: {e}")
            time.sleep(3 * (attempt + 1))
    if not closes:
        raise RuntimeError("no price data downloaded")

    # v31b: threads=True can lose a random ticker (yfinance's cache: OperationalError 'database is locked', ALGN 3.11) —
    # one more try for whatever came back empty, one at a time. A ticker that truly stopped trading just stays empty.
    got = set()
    for part in closes:
        got |= set(part.columns[part.notna().any()])
    lost = [t for t in tickers if t not in got]
    for attempt in range(2):
        if not lost:
            break
        print(f"market breadth: retrying {len(lost)} ticker(s) with no data: {', '.join(lost[:20])}")
        time.sleep(2)
        try:
            df = yf.download(lost, period="2y", interval="1d", group_by="column", auto_adjust=False,
                             threads=False, progress=False)
        except Exception as e:
            print(f"[warn] breadth: retry {attempt + 1} failed: {e}")
            continue
        if df is None or df.empty:
            continue
        as_frame = lambda s: s.to_frame(lost[0]) if isinstance(s, pd.Series) else s   # one ticker can come back as one column
        closes.append(as_frame(df["Close"]))
        highs.append(as_frame(df["High"]))
        lows.append(as_frame(df["Low"]))
        ok = set(closes[-1].columns[closes[-1].notna().any()])
        lost = [t for t in lost if t not in ok]

    def tidy(parts):
        df = pd.concat(parts, axis=1)
        idx = pd.to_datetime(df.index)
        df.index = (idx.tz_localize(None) if idx.tz is not None else idx).normalize()
        df = df[~df.index.duplicated(keep="last")].sort_index()
        df = df.dropna(axis=1, how="all")      # the empty column of a failed try must not hide its retry below
        return df.loc[:, ~df.columns.duplicated()].apply(pd.to_numeric, errors="coerce")

    close, high, low = tidy(closes), tidy(highs), tidy(lows)
    return close, high.reindex(index=close.index, columns=close.columns), low.reindex(index=close.index, columns=close.columns)


def compute(close: pd.DataFrame, high: pd.DataFrame, low: pd.DataFrame) -> pd.DataFrame:
    # v106, 23.12.2026: Yahoo sent 22.12 with no prices. One such day empties every average for 50 / 200 days (the site showed
    # "0% above the 50-day average"), and the next day has nothing to be compared with ("1 stock rose, 0 fell"). The day is left
    # out of the averages, and the day after it is not written: what an earlier run saved for it stays.
    short = close.notna().sum(axis=1) < MIN_STOCKS
    after_gap = close.index[short.shift(1, fill_value=False) & ~short]
    if short.any() and not short.all():
        close = close[~short]
    sma50 = close.rolling(50, min_periods=50).mean()
    sma200 = close.rolling(200, min_periods=200).mean()
    # v37b: new highs and lows are by the CLOSE, as the guide on the site always said. By the day's high and low, 5.11.2026 (S&P 500
    # -4.36%, 430 of 503 down) showed 77 new highs: stocks that touched a high at the open and ended the day far below it.
    hh = close.rolling(252, min_periods=252).max()
    ll = close.rolling(252, min_periods=252).min()
    prev = close.shift(1)

    has50, has200 = sma50.notna() & close.notna(), sma200.notna() & close.notna()
    has_hl = hh.notna() & close.notna()
    has_chg = close.notna() & prev.notna()
    out = pd.DataFrame({
        "n": close.notna().sum(axis=1),
        "n50": has50.sum(axis=1),
        "above50": ((close > sma50) & has50).sum(axis=1),
        "n200": has200.sum(axis=1),
        "above200": ((close > sma200) & has200).sum(axis=1),
        "n_hl": has_hl.sum(axis=1),
        "new_highs": ((close >= hh) & has_hl).sum(axis=1),
        "new_lows": ((close <= ll) & has_hl).sum(axis=1),
        "advancers": ((close > prev) & has_chg).sum(axis=1),
        "decliners": ((close < prev) & has_chg).sum(axis=1),
        "unchanged": ((close == prev) & has_chg).sum(axis=1),      # v31: so up + down + unchanged = all counted
    })
    out = out[(out["n"] >= MIN_STOCKS) & ~out.index.isin(after_gap)]
    return out.tail(HISTORY_DAYS)


def drop_delisted(close: pd.DataFrame) -> List[str]:
    """v31: tickers with no close in the last 2 trading days (taken over / delisted while the free list still has them,
    e.g. KVUE after the Kimberly-Clark deal). They are removed from all frames so the index size stays honest."""
    if len(close.index) < 3:
        return []
    cutoff = close.index[-2]
    last_seen = close.apply(lambda s: s.last_valid_index())
    return sorted(t for t, d in last_seen.items() if d is None or pd.isna(d) or d < cutoff)


def save(rows: pd.DataFrame, total: int) -> int:
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        raise RuntimeError("DATABASE_URL is not set")
    conn = psycopg2.connect(db_url)          # opened only now, right before writing (Neon auto-suspend)
    try:
        cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS market_breadth (
            day DATE PRIMARY KEY,
            n INTEGER, n50 INTEGER, above50 INTEGER, n200 INTEGER, above200 INTEGER,
            n_hl INTEGER, new_highs INTEGER, new_lows INTEGER, advancers INTEGER, decliners INTEGER,
            updated_at TIMESTAMPTZ DEFAULT NOW())""")
        # v31: unchanged stocks + the size of the member list (503 shares of ~500 companies: GOOG/GOOGL, FOX/FOXA, NWS/NWSA)
        cur.execute("ALTER TABLE market_breadth ADD COLUMN IF NOT EXISTS unchanged INTEGER")
        cur.execute("ALTER TABLE market_breadth ADD COLUMN IF NOT EXISTS total INTEGER")
        for day, r in rows.iterrows():
            cur.execute("""INSERT INTO market_breadth (day, n, n50, above50, n200, above200, n_hl, new_highs, new_lows,
                                                       advancers, decliners, unchanged, total, updated_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
                           ON CONFLICT (day) DO UPDATE SET n=EXCLUDED.n, n50=EXCLUDED.n50, above50=EXCLUDED.above50,
                               n200=EXCLUDED.n200, above200=EXCLUDED.above200, n_hl=EXCLUDED.n_hl,
                               new_highs=EXCLUDED.new_highs, new_lows=EXCLUDED.new_lows,
                               advancers=EXCLUDED.advancers, decliners=EXCLUDED.decliners,
                               unchanged=EXCLUDED.unchanged, total=EXCLUDED.total, updated_at=NOW()""",
                        (day.date(), *[int(r[c]) for c in ("n", "n50", "above50", "n200", "above200", "n_hl",
                                                           "new_highs", "new_lows", "advancers", "decliners",
                                                           "unchanged")], int(total)))
        conn.commit()
        cur.close()
    finally:
        conn.close()
    return len(rows)


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None    # NaN / inf never reach the database


def regime_rows() -> pd.DataFrame:
    """SPY close, its 50/200-day simple averages and the VIX close, one row per day (last HISTORY_DAYS)."""
    df = yf.download(["SPY", "^VIX"], period="2y", interval="1d", group_by="column", auto_adjust=False,
                     threads=True, progress=False)
    if df is None or df.empty:
        raise RuntimeError("no SPY/VIX data")
    close = df["Close"]

    def daily(col):
        # Each series on its own, one value per calendar day. Together in one table the SPY and VIX rows came with
        # different times of day, so SPY had a gap on every other row and the 50/200-day averages were always empty
        # (seen live 29.10.2026: spy_sma50 = null with 130 days stored).
        s = pd.to_numeric(close[col], errors="coerce").dropna()
        idx = pd.to_datetime(s.index)
        s.index = (idx.tz_localize(None) if idx.tz is not None else idx).normalize()
        return s.groupby(level=0).last().sort_index()

    spy = daily("SPY")
    vix = daily("^VIX")
    out = pd.DataFrame({
        "spy_close": spy,
        "spy_sma50": spy.rolling(50, min_periods=50).mean(),
        "spy_sma200": spy.rolling(200, min_periods=200).mean(),
        "vix": vix.reindex(spy.index).ffill(limit=3),     # the VIX can miss a day that SPY has
    })
    return out.tail(HISTORY_DAYS)


TREASURY_URL = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/"
                "{y}/all?type=daily_treasury_yield_curve&field_tdr_date_value={y}&page&_format=csv")
# CSV column -> the label the site shows; the odd maturities (1.5/2/4 months) are left out on purpose
TREASURY_COLS = {"1 Mo": "1M", "3 Mo": "3M", "6 Mo": "6M", "1 Yr": "1Y", "2 Yr": "2Y", "3 Yr": "3Y", "5 Yr": "5Y",
                 "7 Yr": "7Y", "10 Yr": "10Y", "20 Yr": "20Y", "30 Yr": "30Y"}


def treasury_curves() -> Dict[date, dict]:
    """{day: {"3M": 4.18, "2Y": 4.67, ...}} for this year and last year (official Treasury par yield curve)."""
    out: Dict[date, dict] = {}
    this_year = date.today().year
    for y in (this_year - 1, this_year):
        try:
            resp = requests.get(TREASURY_URL.format(y=y), timeout=30, headers={"User-Agent": "Mozilla/5.0 swing-desk"})
            resp.raise_for_status()
        except Exception as e:
            print(f"[warn] treasury yields {y}: {type(e).__name__}: {e}")
            continue
        for row in csv.DictReader(io.StringIO(resp.content.decode("utf-8-sig", errors="replace"))):   # BOM-safe "Date"
            try:
                day = datetime.strptime((row.get("Date") or "").strip(), "%m/%d/%Y").date()
            except ValueError:
                continue
            curve = {label: _num(row.get(col)) for col, label in TREASURY_COLS.items()}
            curve = {k: v for k, v in curve.items() if v is not None}
            if "10Y" in curve and "2Y" in curve:
                out[day] = curve
    return out


def save_regime(regime: pd.DataFrame, curves: Dict[date, dict]) -> None:
    db_url = os.environ.get("DATABASE_URL")
    conn = psycopg2.connect(db_url)          # opened right before writing (Neon auto-suspend)
    try:
        cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS market_regime (
            day DATE PRIMARY KEY, spy_close REAL, spy_sma50 REAL, spy_sma200 REAL, vix REAL,
            updated_at TIMESTAMPTZ DEFAULT NOW())""")
        cur.execute("""CREATE TABLE IF NOT EXISTS treasury_yields (
            day DATE PRIMARY KEY, curve JSONB NOT NULL, updated_at TIMESTAMPTZ DEFAULT NOW())""")
        for day, r in regime.iterrows():
            cur.execute("""INSERT INTO market_regime (day, spy_close, spy_sma50, spy_sma200, vix, updated_at)
                           VALUES (%s,%s,%s,%s,%s,NOW())
                           ON CONFLICT (day) DO UPDATE SET spy_close=EXCLUDED.spy_close, spy_sma50=EXCLUDED.spy_sma50,
                               spy_sma200=EXCLUDED.spy_sma200, vix=COALESCE(EXCLUDED.vix, market_regime.vix),
                               updated_at=NOW()""",
                        (day.date(), _num(r["spy_close"]), _num(r["spy_sma50"]), _num(r["spy_sma200"]), _num(r["vix"])))
        for day, curve in curves.items():
            cur.execute("""INSERT INTO treasury_yields (day, curve, updated_at) VALUES (%s, %s, NOW())
                           ON CONFLICT (day) DO UPDATE SET curve=EXCLUDED.curve, updated_at=NOW()""",
                        (day, json.dumps(curve)))
        conn.commit()
        cur.close()
    finally:
        conn.close()


IPO_URL = "https://api.nasdaq.com/api/ipo/calendar?date={ym}"
_SPAC_RE = re.compile(r"acquisition|spac\b|blank check", re.I)


# v107: Nasdaq's calendar stopped answering on 17.12.2026. The second source is the SEC: the final prospectus of an IPO (form
# 424B4) is filed within a day or two of the pricing, and its first page has the price, the exchange and the symbol. Yahoo's
# "IPO" calendar was checked and is not one: 100 lines in three weeks, no prices, nearly all of them new ETFs and old
# companies that changed their listing. The SEC gives only deals already priced; expected dates come from Nasdaq alone.
SEC_HEADERS = {"User-Agent": "SwingDesk-Dashboard admin@swingdesk.app", "Accept-Encoding": "gzip, deflate"}
SEC_SEARCH_URL = "https://efts.sec.gov/LATEST/search-index"
SEC_IPO_DAYS = 30
SEC_IPO_MAX = 40                   # prospectuses opened in one run; ~10 a month are normal
SEC_COVER_BYTES = 400_000          # the file is 3-10 MB, the first page is at its start
BLANK_CHECK_SIC = "6770"
_COVER_CHARS = 9000
_IPO_PRICE = re.compile(r"initial public offering price[^$]{0,60}\$\s?(\d{1,4}(?:\.\d{1,2})?)(?![\d,])", re.I)
_ALREADY_TRADED = re.compile(r"last reported (?:sales?|closing) price|closing sales? price|\b(?:is|are) (?:currently |already )?"
                             r"(?:listed|traded|quoted) on|began trading", re.I)
_BLANK_CHECK = re.compile(r"blank check|initial business combination", re.I)
_COVER_EXCHANGE = re.compile(r"Nasdaq (?:Global Select|Global|Capital) Market|New York Stock Exchange|NYSE American|NYSE|Nasdaq")
_COVER_SYMBOL = re.compile(r"symbols?,?\s+[“\"]([A-Z]{1,5})\b")
_COVER_DATE = re.compile(r"(?:prospectus dated|date of this prospectus is)\s+([A-Z][a-z]+ \d{1,2}, \d{4})", re.I)


def ipo_from_prospectus(page: str) -> Optional[dict]:
    """{price, exchange, ticker, day} from the first page of a 424B4, or None when it is not a company's IPO (a later sale
    of shares, a merger, a SPAC)."""
    text = html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(style|script)\b.*?</\1>", " ", page)))
    text = re.sub(r"[\s\u200b\ufeff]+", " ", text)
    cover = text[:_COVER_CHARS]
    price = _IPO_PRICE.search(cover)
    if not price or _ALREADY_TRADED.search(cover) or _BLANK_CHECK.search(cover):
        return None
    exchange, symbol, dated = _COVER_EXCHANGE.search(cover), _COVER_SYMBOL.search(cover), _COVER_DATE.search(text[:20000])
    try:
        day = datetime.strptime(dated.group(1), "%B %d, %Y").date() if dated else None
    except ValueError:
        day = None
    return {"price": f"{float(price.group(1)):.2f}", "exchange": exchange.group(0) if exchange else "",
            "ticker": symbol.group(1) if symbol else None, "day": day}


def _sec_search(start: date, end: date) -> List[dict]:
    params = {"q": '"initial public offering price"', "forms": "424B4", "dateRange": "custom",
              "startdt": start.isoformat(), "enddt": end.isoformat()}
    for attempt in range(4):            # the search answers 500 now and then, and the next try is fine
        r = requests.get(SEC_SEARCH_URL, params=params, headers=SEC_HEADERS, timeout=20)
        if r.status_code < 500 or attempt == 3:
            break
        time.sleep(1 + attempt)
    r.raise_for_status()
    return ((r.json() or {}).get("hits") or {}).get("hits") or []


def _sec_first_page(url: str) -> str:
    with requests.get(url, headers=SEC_HEADERS, timeout=20, stream=True) as r:
        r.raise_for_status()
        got = b""
        for part in r.iter_content(65536):
            got += part
            if len(got) >= SEC_COVER_BYTES:
                break
    return got.decode("utf-8", errors="ignore")


def ipos_from_sec(today: date) -> List[dict]:
    """IPOs priced in the last SEC_IPO_DAYS days, as the rows of fetch_ipos. A search that fails raises."""
    out, failed = [], 0
    for hit in _sec_search(today - timedelta(days=SEC_IPO_DAYS), today)[:SEC_IPO_MAX]:
        src = hit.get("_source") or {}
        label, (filing, _, file) = (src.get("display_names") or [""])[0], str(hit.get("_id") or "").partition(":")
        name = re.split(r"\s+\(", label)[0].strip()
        if not name or not file or not src.get("ciks") or BLANK_CHECK_SIC in (src.get("sics") or []) or _SPAC_RE.search(name):
            continue
        try:
            page = _sec_first_page(f"https://www.sec.gov/Archives/edgar/data/{int(src['ciks'][0])}/{filing.replace('-', '')}/{file}")
        except Exception as e:  # noqa: BLE001 - one prospectus; the others are still read
            print(f"[warn] ipo prospectus of {name}: {type(e).__name__}: {e}")
            failed += 1
            continue
        deal = ipo_from_prospectus(page)
        time.sleep(0.2)
        if deal:
            out.append({"deal_id": f"sec-{filing}", "ticker": deal["ticker"], "name": name[:120], "exchange": deal["exchange"],
                        "price": deal["price"], "shares": "", "value": "", "status": "priced",
                        "day": deal["day"] or date.fromisoformat(src["file_date"])})
    if failed and not out:
        raise RuntimeError(f"none of {failed} prospectus(es) could be read")
    return out


def fetch_ipos() -> List[dict]:
    return fetch_ipos_with_status()[0]


def fetch_ipos_with_status() -> Tuple[List[dict], dict]:
    """(deals, {"source", "deals", "errors"}): Nasdaq's calendar, and the SEC when Nasdaq does not answer for a month."""
    out, errors = _ipos_from_nasdaq()
    source = "nasdaq" if len(errors) < 2 else None
    if errors:
        try:
            sec = ipos_from_sec(date.today())
            known = {x["ticker"] for x in out if x["ticker"]}
            out += [x for x in sec if x["ticker"] not in known]
            source = "nasdaq + SEC" if source else "SEC"
        except Exception as e:  # noqa: BLE001
            print(f"[warn] ipos from the SEC: {type(e).__name__}: {e}")
            errors.append(f"SEC: {type(e).__name__}: {str(e)[:80]}")
    return out, {"source": source, "deals": len(out), "errors": errors}


def _ipos_from_nasdaq() -> Tuple[List[dict], List[str]]:
    """v25: Nasdaq's public IPO calendar (no key) for this month and next — upcoming (expected pricing date) and
    recently priced deals. SPACs / blank-check units are left out (they are not operating companies)."""
    out, seen, errors = [], set(), []
    today = date.today()
    nxt_y, nxt_m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    months = [today.strftime("%Y-%m"), f"{nxt_y}-{nxt_m:02d}"]
    for ym in months:
        try:
            r = requests.get(IPO_URL.format(ym=ym), timeout=20,
                             headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Accept": "application/json"})
            r.raise_for_status()
            data = (r.json() or {}).get("data") or {}
        except Exception as e:
            print(f"[warn] ipo calendar {ym}: {type(e).__name__}: {e}")
            errors.append(f"nasdaq {ym}: {type(e).__name__}: {str(e)[:80]}")
            continue
        groups = [("upcoming", ((data.get("upcoming") or {}).get("upcomingTable") or {}).get("rows") or [], "expectedPriceDate"),
                  ("priced", (data.get("priced") or {}).get("rows") or [], "pricedDate")]
        for status, rows, date_key in groups:
            for row in rows:
                name, tk = (row.get("companyName") or "").strip(), (row.get("proposedTickerSymbol") or "").strip().upper()
                if not name or _SPAC_RE.search(name) or (tk.endswith("U") and len(tk) == 5):
                    continue
                try:
                    d = datetime.strptime((row.get(date_key) or "").strip(), "%m/%d/%Y").date()
                except ValueError:
                    continue
                key = (row.get("dealID") or name, status)
                if key in seen:
                    continue
                seen.add(key)
                out.append({"deal_id": str(row.get("dealID") or name)[:60], "ticker": tk[:12] or None, "name": name[:120],
                            "exchange": (row.get("proposedExchange") or "")[:40], "price": (row.get("proposedSharePrice") or "")[:20],
                            "shares": (row.get("sharesOffered") or "")[:20], "value": (row.get("dollarValueOfSharesOffered") or "")[:24],
                            "status": status, "day": d})
    return out, errors


def save_ipos(ipos: List[dict]) -> None:
    conn = psycopg2.connect(os.environ.get("DATABASE_URL"))
    try:
        cur = conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS ipo_calendar (
            deal_id TEXT PRIMARY KEY, ticker TEXT, name TEXT, exchange TEXT, price TEXT, shares TEXT, value TEXT,
            status TEXT, day DATE, updated_at TIMESTAMPTZ DEFAULT NOW())""")
        for x in ipos:     # a deal moves from "upcoming" to "priced": the newer status replaces the row
            cur.execute("""INSERT INTO ipo_calendar (deal_id, ticker, name, exchange, price, shares, value, status, day, updated_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
                           ON CONFLICT (deal_id) DO UPDATE SET ticker=EXCLUDED.ticker, name=EXCLUDED.name,
                               exchange=EXCLUDED.exchange, price=EXCLUDED.price, shares=EXCLUDED.shares, value=EXCLUDED.value,
                               status=CASE WHEN ipo_calendar.status = 'priced' THEN 'priced' ELSE EXCLUDED.status END,
                               day=CASE WHEN ipo_calendar.status = 'priced' AND EXCLUDED.status <> 'priced'
                                        THEN ipo_calendar.day ELSE EXCLUDED.day END,
                               updated_at=NOW()""",
                        (x["deal_id"], x["ticker"], x["name"], x["exchange"], x["price"], x["shares"], x["value"],
                         x["status"], x["day"]))
        # v107: the same deal from both sources. Priced by Nasdaq too: its row stays. Only "expected" there: it was priced since.
        cur.execute("""DELETE FROM ipo_calendar s USING ipo_calendar n
                       WHERE LEFT(s.deal_id, 4) = 'sec-' AND LEFT(n.deal_id, 4) <> 'sec-' AND n.status = 'priced'
                         AND n.ticker = s.ticker AND ABS(n.day - s.day) <= 10""")
        cur.execute("""DELETE FROM ipo_calendar n USING ipo_calendar s
                       WHERE LEFT(s.deal_id, 4) = 'sec-' AND LEFT(n.deal_id, 4) <> 'sec-' AND n.status = 'upcoming'
                         AND n.ticker = s.ticker AND ABS(n.day - s.day) <= 45""")
        conn.commit()
        cur.close()
    finally:
        conn.close()


def main() -> int:
    started = time.time()
    tickers = sp500_tickers()
    close, high, low = download(tickers)
    never = sorted(set(tickers) - set(close.columns))
    if never:
        print(f"[warn] market breadth: no data at all for: {', '.join(never)}")
    gone = drop_delisted(close)
    if gone:
        close, high, low = (f.drop(columns=gone) for f in (close, high, low))
        print(f"market breadth: dropped {len(gone)} ticker(s) with no recent price (delisted?): {', '.join(gone)}")
    total = len(close.columns)
    rows = compute(close, high, low)
    status = 0
    if rows.empty:
        print("market breadth: nothing to store (too few stocks with data)")
        status = 1
    else:
        n = save(rows, total)
        last = rows.iloc[-1]
        no_price = sorted(t for t in close.columns if pd.isna(close[t].iloc[-1]))
        print(f"market breadth: saved {n} days, latest {rows.index[-1].date()}: "
              f"{int(last['above50'])}/{int(last['n50'])} above 50d, {int(last['above200'])}/{int(last['n200'])} above 200d, "
              f"highs {int(last['new_highs'])} lows {int(last['new_lows'])}, "
              f"adv {int(last['advancers'])} dec {int(last['decliners'])} unch {int(last['unchanged'])} "
              f"({int(last['n'])} priced of {total} in list{' — no price today: ' + ', '.join(no_price) if no_price else ''}; "
              f"{int(time.time() - started)}s)")
    # v25: IPO calendar (Nasdaq) — on its own, a failure only prints a warning
    try:
        ipos, ipo_status = fetch_ipos_with_status()
        if ipos:
            save_ipos(ipos)
        print(f"ipo calendar: saved {len(ipos)} deal(s) from {ipo_status['source'] or 'nowhere'}")
        import econ_calendar as ec            # read by data_health.py (ipo.source)
        ec.snap_save(lambda: psycopg2.connect(os.environ.get("DATABASE_URL")), "ipo-source", ipo_status)
    except Exception as e:
        print(f"[warn] ipo calendar failed: {type(e).__name__}: {e}")
    # v118: what the state of the market meant in the past, the last events (death cross...) — on its own as well
    try:
        import market_state
        market_state.update(lambda: psycopg2.connect(os.environ.get("DATABASE_URL")))
    except Exception as e:  # noqa: BLE001
        print(f"[warn] market state failed: {type(e).__name__}: {e}")
    # v23: market state (SPY trend, VIX) + Treasury yield curve — a failure here never loses the breadth above
    try:
        regime = regime_rows()
    except Exception as e:
        print(f"[warn] market regime: SPY/VIX download failed: {type(e).__name__}: {e}")
        regime = pd.DataFrame()
    curves = treasury_curves()
    if regime.empty and not curves:
        print("[warn] market regime: nothing to store")
        return status
    save_regime(regime, curves)
    msg = f"market regime: saved {len(regime)} days"
    if not regime.empty:
        r = regime.iloc[-1]
        fmt = lambda v: "—" if _num(v) is None else f"{_num(v):.2f}"
        msg += (f", latest {regime.index[-1].date()}: SPY {fmt(r['spy_close'])} (50d {fmt(r['spy_sma50'])}, "
                f"200d {fmt(r['spy_sma200'])}), VIX {fmt(r['vix'])}")
    if curves:
        d = max(curves)
        msg += f"; treasury yields: {len(curves)} days, latest {d}: 2Y {curves[d].get('2Y')} 10Y {curves[d].get('10Y')}"
    else:
        msg += "; treasury yields: none"
    print(msg)
    return status


if __name__ == "__main__":
    import db_meter                       # v38: what this run reads from the database (data_health.py reports it)
    db_meter.install()
    sys.exit(main())
