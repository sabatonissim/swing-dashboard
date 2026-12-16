"""
Company fundamentals (v21) — shared by the API server and the nightly warm-up job
==================================================================================
Used by:
  * api_server.py (Render)  -> /api/fundamentals, sector comparison, lookup
  * GitHub Actions (fundamentals-refresh.yml) -> `python -u fundamentals.py`
    builds the numbers in advance for S&P 500 + Nasdaq 100 + scanner hits + watchlists and stores them in
    Postgres (table fundamentals_cache), so a stock page opens with its fundamentals at once.

Sources: the company's own SEC filings (XBRL companyfacts, 10-Q/10-K); Yahoo only for extras (analyst EPS
estimates, P/E band price history, last price) and for foreign filers that file no quarterly XBRL.

v21 fixes (checked on real SEC data, 29.10.2026 — HISTORY §27.3טז):
  * revenue tag list: CRWD reports RevenueFromContractWithCustomerIncludingAssessedTax, GS/banks
    RevenuesNetOfInterestExpense, utilities RegulatedAndUnregulatedOperatingRevenue. Before, their revenue
    was empty (CRWD, GS) or stopped years ago (WFC 2020, DUK 2018, NEE 2013). Tags are now tried freshest-first.
  * cash flow quarters come from start/end dates (year-to-date minus the previous year-to-date of the SAME
    fiscal year), per tag. The old fy/fp grouping mixed in prior-year comparatives: CRWD Q4 FY24 operating
    cash flow showed 498M instead of 347M. New method: 4 quarters always add up to the 10-K total (CRWD, AAPL).
  * P/E: a loss or a P/E above PE_NM_ABOVE is "not meaningful" (CRWD showed 4611.7); the P/E band's last
    value is only used when it is recent.
  * slow Yahoo extras run in parallel with a time limit — a slow extra is skipped, the SEC data still comes back.
  * price_at_build: market cap / P/E are re-scaled to the current price when a stored copy is served.
"""

import io
import json
import math
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextlib import contextmanager
from datetime import date, datetime as dt, timedelta, timezone
from typing import Callable, List, Optional

import pandas as pd
import requests
import yfinance as yf
from price_splits import install_close_fix

install_close_fix()   # v93: a daily bar Yahoo sends without its close

SEC_HEADERS = {"User-Agent": "SwingDesk-Dashboard admin@swingdesk.app"}   # SEC fair-use: a descriptive User-Agent

CACHE_VERSION = 5             # bump when the numbers' logic changes, so stored copies are rebuilt, not served
PE_NM_ABOVE = 300              # trailing P/E above this = earnings near zero -> shown as "not meaningful"
SIDE_CALLS_BUDGET_SEC = 9      # all Yahoo extras together; whatever is slower is skipped (SEC data still returned)

_CLASS_SHARE_DOT_RE = re.compile(r"^([A-Z]{1,5})\.([A-Z])$")


def canon_ticker(raw: str) -> str:
    """Same rule as api_server._canon_ticker: BRK.B -> BRK-B."""
    t = (raw or "").upper().strip()
    m = _CLASS_SHARE_DOT_RE.match(t)
    return f"{m.group(1)}-{m.group(2)}" if m else t


def json_safe(obj):
    """NaN/Infinity -> None (a browser's JSON parser rejects them), numpy numbers -> plain floats."""
    if isinstance(obj, dict):
        return {k: json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    if isinstance(obj, bool) or obj is None or isinstance(obj, str):
        return obj
    if isinstance(obj, (int, float)) or hasattr(obj, "item"):
        try:
            f = float(obj)
        except Exception:
            return None
        if math.isnan(f) or math.isinf(f):
            return None
        return int(obj) if isinstance(obj, int) else f
    return obj


# ------------------------------------------------------------------ SEC
def fetch_cik_map() -> dict:
    """ticker -> 10-digit CIK, straight from SEC (the server has its own DB-cached version)."""
    last_error = None
    for attempt in range(3):
        try:
            resp = requests.get("https://www.sec.gov/files/company_tickers.json", headers=SEC_HEADERS, timeout=15)
            resp.raise_for_status()
            return {row["ticker"].upper(): str(row["cik_str"]).zfill(10) for row in resp.json().values()}
        except Exception as e:
            last_error = e
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"SEC ticker->CIK map failed: {last_error}")


def sec_company_facts(cik10: str) -> Optional[dict]:
    """The parsed companyfacts file; {} = SEC has none for this CIK; None = SEC did not answer (outage/limit)."""
    last_error = None
    for attempt in range(3):
        try:
            resp = requests.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json",
                                headers=SEC_HEADERS, timeout=15)
            if resp.status_code == 200:
                return resp.json()
            # log the real status: a 403/429/5xx from SEC must not look like "this company has no data"
            print(f"[warn] SEC companyfacts CIK{cik10} attempt {attempt+1}/3: HTTP {resp.status_code}")
            if resp.status_code == 404:
                return {}    # genuinely no XBRL for this CIK (not an outage) — retrying won't help
            last_error = f"HTTP {resp.status_code}"
        except Exception as e:
            last_error = e
            print(f"[warn] SEC companyfacts CIK{cik10} attempt {attempt+1}/3 failed: {type(e).__name__}: {e}")
        if attempt < 2:
            time.sleep(1.5 * (attempt + 1))
    print(f"[warn] SEC companyfacts CIK{cik10}: all 3 attempts failed, last error: {last_error}")
    return None


def _main_unit_rows(node: dict) -> list:
    """Rows of the unit with the MOST entries, not simply the first one: Coca-Cola's EarningsPerShareDiluted lists
    an old mis-tagged unit "pure" (4 rows, 2008-09) before "USD/shares" (213 rows), so the EPS history stopped in
    2009 and the P/E came back empty (KO, KMB, PEP) or wrong (HSY 84.4 instead of ~23)."""
    units = (node or {}).get("units") or {}
    unit_key = max(units, key=lambda k: len(units[k] or []), default=None)
    return (units.get(unit_key) or []) if unit_key else []


def _latest_end(node: dict, need_start: bool) -> str:
    best = ""
    for rows in ((node or {}).get("units") or {}).values():
        for e in rows or []:
            if e.get("form") not in ("10-Q", "10-K") or not e.get("end"):
                continue
            if need_start and not e.get("start"):
                continue
            if e["end"] > best:
                best = e["end"]
    return best


def _order_by_freshness(facts: dict, tags: List[str], need_start: bool) -> List[str]:
    """Tags that exist, the one with the most recent period first; ties keep the given order (stable sort).
    WFC still has 'Revenues' rows, but only up to 2020 — its current revenue lives under another tag."""
    present = [(t, _latest_end(facts[t], need_start)) for t in tags if facts.get(t)]
    return [t for t, _ in sorted(present, key=lambda p: p[1], reverse=True)]


MAX_QUARTER_DAYS = 120          # v75: a 17-week quarter (119 days: Costco's of Sep 2023 was missing); 4-month transition periods are ~122


def consecutive(ends: List[str]) -> bool:
    """v75: four quarter-end dates that really are four quarters in a row (a missing one in between = not a 12-month sum)."""
    try:
        d = [date.fromisoformat(x) for x in ends]
    except (TypeError, ValueError):
        return False
    return len(d) == 4 and 245 <= (d[3] - d[0]).days <= 300 and all(60 <= (b - a).days <= 125 for a, b in zip(d, d[1:]))


def for_splits(rows: list, splits: list) -> list:
    """v75: per-share rows as of today's share. A company restates old per-share figures only in filings made AFTER a split, so
    the old filings' figures are divided by every split since their own filing date ("filed"). Before this the two kinds were
    mixed: NFLX (10-for-1, 17.11.2025) had an EPS of -17.14 for Dec 2025 (the year of 2.53 minus nine months of 19.67) and the
    P/E history divided today's split-adjusted prices by old EPS (NVDA's of 2021: 4 instead of ~80, ORLY's: 1.5).
    splits = [(day 'YYYY-MM-DD', ratio)]; ratio 10.0 = 10-for-1, 0.1 = 1-for-10."""
    if not splits:
        return rows
    out = []
    for e in rows:
        f = 1.0
        for day, ratio in splits:
            if day > (e.get("filed") or ""):
                f *= ratio
        out.append({**e, "val": e["val"] / f} if f != 1.0 and e.get("val") is not None else e)
    return out


def _flow_quarters(rows: list) -> dict:
    """{period end: value} for ONE tag of a flow measure (revenue, profit, EPS, cash flow).
    A clean single-quarter row (~75-105 days) is taken as is. Otherwise the quarter is derived from year-to-date
    totals of the same fiscal year (same start date): Q2 = 6-month YTD - 3-month YTD, Q4 = full year - 9-month YTD.
    Grouping by start date (not by SEC's fy/fp fields, which belong to the FILING and also tag the prior-year
    comparatives) is what makes the four quarters add up exactly to the 10-K total."""
    out = {}
    entries = []
    for e in rows:
        if e.get("form") not in ("10-Q", "10-K"):
            continue
        start, end, val = e.get("start"), e.get("end"), e.get("val")
        if not start or not end or val is None:
            continue
        try:
            span = (date.fromisoformat(end) - date.fromisoformat(start)).days
        except Exception:
            continue
        entries.append((start, end, val))
        if 75 <= span <= 105:
            out.setdefault(end, val)

    by_start: dict = {}
    for start, end, val in entries:
        by_start.setdefault(start, []).append((end, val))
    for start, group in by_start.items():
        prev_end = date.fromisoformat(start)
        prev_val = 0.0
        for end, val in sorted(group, key=lambda x: x[0]):
            end_d = date.fromisoformat(end)
            gap = (end_d - prev_end).days
            if gap <= 0:
                continue        # the same period filed again (comparative / restated) — the first one is kept
            if end not in out and 60 <= gap <= MAX_QUARTER_DAYS:
                out[end] = val - prev_val
            prev_val, prev_end = val, end_d
    return out


def sec_quarterly_series(facts: dict, tag_candidates: List[str], instant: bool, splits: Optional[list] = None) -> dict:
    """{end date: value} merged across the candidate tags (companies switch tags between years).
    Flow measures: per tag (never subtracting one tag's YTD from another's), freshest tag first, older tags only
    fill dates the fresher ones lack. Instant measures (cash, debt, shares): point-in-time, given order."""
    out = {}
    if instant:
        for tag in tag_candidates:
            for e in _main_unit_rows(facts.get(tag)):
                if e.get("form") not in ("10-Q", "10-K"):
                    continue
                end, val = e.get("end"), e.get("val")
                if end is not None and val is not None:
                    out.setdefault(end, val)
        return out
    for tag in _order_by_freshness(facts, tag_candidates, need_start=True):
        for end, val in _flow_quarters(for_splits(_main_unit_rows(facts[tag]), splits or [])).items():
            out.setdefault(end, val)
    return out


# Order matters on a tie (same latest quarter): the TOTAL-revenue tags first. Banks and utilities also file
# contract revenue, which for them is only a part (fees; NEE's is a rounded footnote figure).
REVENUE_TAGS = [
    "Revenues",
    "RevenuesNetOfInterestExpense",                            # banks / brokers (GS, JPM, WFC)
    "RegulatedAndUnregulatedOperatingRevenue",                 # utilities (NEE, DUK)
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",     # CRWD
    "SalesRevenueNet",
    "Revenue",                                                 # IFRS
]
NET_INCOME_TAGS = ["NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic",
                   "ProfitLossAttributableToOwnersOfParent"]
EPS_TAGS = ["EarningsPerShareDiluted", "EarningsPerShareBasic", "DilutedEarningsLossPerShare", "BasicEarningsLossPerShare"]
OCF_TAGS = ["NetCashProvidedByUsedInOperatingActivities", "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
            "CashFlowsFromUsedInOperatingActivities"]
CAPEX_TAGS = [
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsForCapitalImprovements",
    # some large filers use one of these instead (one megacap had no FCF at all with the first two only)
    "PaymentsToAcquireProductiveAssets",
    "PaymentsForProceedsFromProductiveAssets",
    "PaymentsToAcquireMachineryAndEquipment",
    "PaymentsToAcquireOtherPropertyPlantAndEquipment",
    "PurchaseOfPropertyPlantAndEquipment",  # IFRS naming
]
# v27 (owner, GOOGL had no gross margin): many filers never tag GrossProfit (GOOGL, META, AMZN) or stopped years ago
# (NFLX 2020, COST 2019) — gross profit = revenue - cost of revenue for the quarters GrossProfit does not cover
COST_OF_REVENUE_TAGS = [
    "CostOfRevenue",
    "CostOfGoodsAndServicesSold",
    "CostOfGoodsSold",
    "CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization",
    "CostOfSales",                                             # IFRS
]
CASH_TAGS = ["CashAndCashEquivalentsAtCarryingValue", "CashAndCashEquivalentsAtCarryingValueIncludingDiscontinuedOperations",
             "CashAndCashEquivalents",
             "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"]   # v27: LEN's only current cash tag
DEBT_TAGS = ["LongTermDebtNoncurrent", "LongTermDebt", "DebtLongtermAndShorttermCombinedAmount",
             "LongTermDebtAndCapitalLeaseObligations",   # v27: KO (other debt tags ended 2024) and XOM (had none)
             "NoncurrentBorrowings", "Borrowings"]
STALE_SERIES_DAYS = 400   # v27: a series whose last figure is this much older than the latest revenue/profit quarter
                          # was dropped by the company (JPM debt 2014, BRK EPS 2013) — shown as missing, not as old data


# ------------------------------------------------------------------ Yahoo extras
def last_price(ticker: str) -> Optional[float]:
    h = yf.Ticker(ticker).history(period="5d")
    if h is None or h.empty:
        return None
    p = float(h["Close"].iloc[-1])
    return p if p > 0 else None


# v80o: Yahoo keeps EPS actual vs estimate back to ~2015 (checked 29.11.2026, AAPL); 12 rows (a few of them future dates)
# showed ~2 years. 24 = ~5 years, like the other charts of the tab.
ANALYST_EPS_ROWS = 24


def analyst_eps_rows(ed, now):
    """v80o: the reported quarters, plus the next report that has an estimate (drawn as an estimate bar only)."""
    ed = ed.sort_index()
    idx = ed.index if getattr(ed.index, "tz", None) is not None else ed.index.tz_localize("UTC")
    done = ed["Reported EPS"].notna()
    ahead = ed[(~done) & ed["EPS Estimate"].notna() & (idx > now)].head(1)
    return pd.concat([ed[done], ahead]).sort_index()


# v80o: the analysts' consensus for the coming quarters (Koyfin draws them after the reported bars). Yahoo's earningsTrend
# (the same request as .info: from Render often blocked — the stored copy keeps the last one, carry_over_extras).
def estimates_ahead_from_json(js) -> list:
    """[{"period": "0q"/"+1q", "end": "YYYY-MM-DD", "revenue": float|None, "eps": float|None}] — USD only."""
    try:
        trend = js["quoteSummary"]["result"][0]["earningsTrend"]["trend"]
    except (KeyError, IndexError, TypeError):
        return []
    out = []
    for item in trend or []:
        if item.get("period") not in ("0q", "+1q") or not item.get("endDate"):
            continue
        rev, eps = item.get("revenueEstimate") or {}, item.get("earningsEstimate") or {}
        r = (rev.get("avg") or {}).get("raw") if rev.get("revenueCurrency", "USD") == "USD" else None
        e = (eps.get("avg") or {}).get("raw") if eps.get("earningsCurrency", "USD") == "USD" else None
        if r is None and e is None:
            continue
        out.append({"period": item["period"], "end": str(item["endDate"])[:10],
                    "revenue": round(float(r), 2) if r else None, "eps": round(float(e), 4) if e is not None else None})
    return out


AHEAD_MIN_DAYS_AFTER_LAST = 45   # Yahoo's "0q" ends 31.12 for a quarter SEC dates 27.12: the same quarter, not the next


def ahead_after(ahead: list, last_quarter_end: Optional[str]) -> list:
    """Only quarters after the last reported one (Yahoo rolls 0q a day or two after the report)."""
    if not last_quarter_end:
        return list(ahead)
    last = date.fromisoformat(last_quarter_end)
    return [x for x in ahead if (date.fromisoformat(x["end"]) - last).days >= AHEAD_MIN_DAYS_AFTER_LAST]


def _estimates_ahead(ticker: str) -> list:
    from yfinance.data import YfData
    return estimates_ahead_from_json(YfData().get_raw_json(
        f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{ticker}", params={"modules": "earningsTrend", "symbol": ticker}))


def _analyst_eps(ticker: str):
    """(labels, actual, estimate, surprise %, report times) from Yahoo's earnings dates — SEC has no estimates.
    v82: the 5th list = each row's report time (a Timestamp, Eastern time when Yahoo gives one), for earnings_reactions."""
    labels, actual, estimate, surprise, times = [], [], [], [], []
    ed = yf.Ticker(ticker).get_earnings_dates(limit=ANALYST_EPS_ROWS)
    if ed is not None and not ed.empty:
        ed = analyst_eps_rows(ed, pd.Timestamp.now(tz="UTC"))
        for idx, row in ed.iterrows():
            labels.append(idx.strftime("%b %Y"))
            actual.append(round(float(row.get("Reported EPS")), 2) if pd.notna(row.get("Reported EPS")) else None)
            estimate.append(round(float(row.get("EPS Estimate")), 2) if pd.notna(row.get("EPS Estimate")) else None)
            sp = row.get("Surprise(%)")
            surprise.append(round(float(sp), 1) if pd.notna(sp) else None)
            times.append(idx)
    return labels, actual, estimate, surprise, times


# ------------------------------------------------------------------ v82: how the stock reacted to its past reports
# (owner 7.12.2026). For a swing trader the riskiest question is holding through a report: the options say how big a move
# the market expects (implied_move), this says how big the moves really were. All from what the build already downloads:
# Yahoo's report times (the EPS rows above) and the 10-year price history; SPY once per process (spy_history).
REACTION_ROWS = 12
REACTION_MAX_GAP_DAYS = 5          # the reaction day must follow the report within this many calendar days (a price gap = no row)
ET_ZONE = "America/New_York"


def report_session(ts) -> Optional[str]:
    """'bmo' (before the open, or during the session: the same day's close carries the reaction), 'amc' (after the close:
    the next session), or None when Yahoo gave no time (00:00) — a wrong reaction day is worse than none."""
    try:
        t = pd.Timestamp(ts)
        t = t.tz_convert(ET_ZONE) if t.tzinfo is not None else t
    except Exception:
        return None
    if t.hour == 0 and t.minute == 0:
        return None
    return "amc" if t.hour >= 16 else "bmo"


def _closes_by_day(hist, col="Close") -> Optional[pd.Series]:
    if hist is None or getattr(hist, "empty", True) or col not in hist.columns:
        return None
    s = pd.to_numeric(hist[col], errors="coerce")
    idx = pd.DatetimeIndex(s.index)
    idx = idx.tz_localize(None) if idx.tz is not None else idx
    s.index = idx.normalize()
    return s[~s.index.duplicated(keep="last")].dropna().sort_index()


def earnings_reactions(times, actual, surprise, hist, spy_hist=None) -> list:
    """[{date, session, eps, surprise, move, gap, week, spy}] oldest first, at most REACTION_ROWS reported quarters:
    move = the reaction day's close against the last close before the report reached the market (%), gap = the reaction
    day's open against it, week = the 5th session's close (reaction day included), spy = SPY over the same day.
    Reports with no known time, or with no prices around them, are left out (not guessed)."""
    close, opn = _closes_by_day(hist), _closes_by_day(hist, "Open")
    if close is None or len(close) < 30:
        return []
    spy = _closes_by_day(spy_hist)
    days = close.index
    out = []
    for ts, a, sp in zip(times or [], actual or [], surprise or []):
        if a is None:
            continue
        sess = report_session(ts)
        if sess is None:
            continue
        t = pd.Timestamp(ts)
        d = pd.Timestamp((t.tz_convert(ET_ZONE) if t.tzinfo is not None else t).date())
        i = int(days.searchsorted(d, side="left" if sess == "bmo" else "right"))   # the reaction day's position
        if i <= 0 or i >= len(days) or (days[i] - d).days > REACTION_MAX_GAP_DAYS:
            continue
        base, react = float(close.iloc[i - 1]), float(close.iloc[i])
        if not base or base <= 0:
            continue
        row = {"date": d.date().isoformat(), "session": sess, "eps": a, "surprise": sp,
               "move": round((react / base - 1) * 100, 1)}
        o = opn.get(days[i]) if opn is not None else None
        row["gap"] = round((float(o) / base - 1) * 100, 1) if o is not None and pd.notna(o) and o > 0 else None
        row["week"] = round((float(close.iloc[i + 4]) / base - 1) * 100, 1) if i + 4 < len(days) else None
        row["spy"] = None
        if spy is not None and days[i] in spy.index and days[i - 1] in spy.index and spy[days[i - 1]]:
            row["spy"] = round((float(spy[days[i]]) / float(spy[days[i - 1]]) - 1) * 100, 1)
        out.append(row)
    return out[-REACTION_ROWS:]


_spy_cache: dict = {}


def spy_history():
    """SPY's daily prices for the reactions' market column: one download per process every 6 hours (the nightly warm-up
    builds ~900 stocks — one SPY for all of them)."""
    hit = _spy_cache.get("v")
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    h = yf.Ticker("SPY").history(period="10y", interval="1d", auto_adjust=False)
    if h is not None and not h.empty:
        _spy_cache["v"] = (time.time(), h)
    return h


def price_history(ticker: str):
    """v75: 10 years of daily prices as traded (no dividend adjustment), split-adjusted, with the day of each split."""
    from price_splits import fix_unadjusted_splits
    hist = yf.Ticker(ticker).history(period="10y", interval="1d", auto_adjust=False)
    return None if hist is None or hist.empty else fix_unadjusted_splits(hist)


def splits_of(hist) -> list:
    """[(day, ratio)] from a price history's "Stock Splits" column."""
    if hist is None or "Stock Splits" not in getattr(hist, "columns", ()):
        return []
    s = hist["Stock Splits"]
    return [(idx.strftime("%Y-%m-%d"), float(v)) for idx, v in s[(s > 0) & (s != 1)].items()]


PE_BAND_WEEKS = 262              # five years


def compute_pe_band_sec(ticker: str, dates_sorted: List[str], diluted_eps: List[Optional[float]], hist):
    """Weekly P/E band: price_history() (not called here) against SEC trailing-twelve-month diluted EPS, per today's share."""
    try:
        pairs = [(d, v) for d, v in zip(dates_sorted, diluted_eps) if v is not None]
        # v75: only four quarters in a row make a year (four figures with one missing in between spanned 15 months)
        ttm = [(pairs[i][0], sum(p[1] for p in pairs[i - 3:i + 1])) for i in range(3, len(pairs))
               if consecutive([p[0] for p in pairs[i - 3:i + 1]])]
        if not ttm or hist is None or hist.empty:
            return None

        ttm_df = pd.DataFrame({
            "date": pd.to_datetime([d for d, _ in ttm]).astype("datetime64[ns]"),
            "ttm_eps": [float(v) for _, v in ttm],
        }).sort_values("date")
        ttm_df["eps_date"] = ttm_df["date"]

        close = hist["Close"].dropna()
        if getattr(close.index, "tz", None) is not None:
            close.index = close.index.tz_localize(None)
        weekly = close.resample("W-MON", label="left", closed="left").last().dropna().tail(PE_BAND_WEEKS)
        # merge_asof needs the exact same datetime resolution on both sides (SEC strings vs yfinance index)
        hist2 = pd.DataFrame({"date": weekly.index.astype("datetime64[ns]"), "Close": weekly.values}).sort_values("date")

        merged = pd.merge_asof(hist2, ttm_df, on="date", direction="backward")
        merged["pe"] = merged["Close"] / merged["ttm_eps"]
        merged = merged[(merged["ttm_eps"] > 0) & merged["pe"].notna() & (merged["pe"] < 500) & (merged["pe"] > 0)
                        & ((merged["date"] - merged["eps_date"]).dt.days <= 200)]      # an old year's EPS is not used for years
        if merged.empty:
            return None

        mean = float(merged["pe"].mean())
        std = float(merged["pe"].std() or 0)
        return {
            "dates": merged["date"].dt.strftime("%Y-%m-%d").tolist(),
            "values": merged["pe"].round(2).tolist(),
            "mean": round(mean, 1),
            "std1_upper": round(mean + std, 1),
            "std1_lower": round(max(mean - std, 0), 1),
            "current": round(float(merged["pe"].iloc[-1]), 1),
        }
    except Exception as e:
        print(f"[warn] P/E band calc failed for {ticker}: {e}")
        return None

# ------------------------------------------------------------------ v80o: history of estimates (pipeline_a_scanner stores it)
FORWARD_PE_WEEKS = 110           # estimate_history starts 11.2026 (with 90 days from Yahoo's EPS trend) and grows
FORWARD_EST_MAX_AGE_DAYS = 35    # the trend points are 7/30/60/90 days apart: an estimate holds until the next one
REPORT_MAX_DAYS_AFTER_QUARTER = 100


def weekly_closes(hist, weeks: int):
    """{"dates": [...], "close": [...]} by week, exactly like the P/E band (so the two lines share their dates)."""
    if hist is None or getattr(hist, "empty", True):
        return None
    close = hist["Close"].dropna()
    if getattr(close.index, "tz", None) is not None:
        close.index = close.index.tz_localize(None)
    weekly = close.resample("W-MON", label="left", closed="left").last().dropna().tail(weeks)
    return {"dates": [d.strftime("%Y-%m-%d") for d in weekly.index], "close": [round(float(v), 4) for v in weekly.values]}


def ntm_eps(eps_cur, eps_next, fy_end, day: date) -> Optional[float]:
    """f = days left in the current fiscal year / 365; NTM = f * EPS(current FY) + (1 - f) * EPS(next FY)."""
    if eps_next is None and eps_cur is None:
        return None
    if eps_next is None:
        return float(eps_cur)
    if eps_cur is None:
        return float(eps_next)
    f = min(max((fy_end - day).days, 0), 365) / 365.0 if fy_end else 0.0
    return f * float(eps_cur) + (1 - f) * float(eps_next)


def forward_pe_series(weekly: Optional[dict], est_rows: list, splits: list) -> Optional[dict]:
    """Forward (NTM) P/E per week: the week's close / the newest stored estimate of that week (estimate_history rows
    (day, eps_cur_fy, eps_next_fy, fy_end, source), oldest first). A stored daily figure is per the share of its day: a
    split after it divides it (prices are split-adjusted). Loss or above PE_NM_ABOVE = no point."""
    if not weekly or not est_rows:
        return None
    dates, values = [], []
    j = -1
    for d, c in zip(weekly["dates"], weekly["close"]):
        end = date.fromisoformat(d) + timedelta(days=6)
        while j + 1 < len(est_rows) and est_rows[j + 1][0] <= end:
            j += 1
        if j < 0 or (end - est_rows[j][0]).days > FORWARD_EST_MAX_AGE_DAYS + 6:
            if values:
                dates.append(d)
                values.append(None)
            continue
        day, cur, nxt, fy_end, source = est_rows[j]
        eps = ntm_eps(cur, nxt, fy_end, day)
        if eps is not None and source == "daily":
            for sd, ratio in splits or []:
                if date.fromisoformat(sd) > day and ratio > 0:
                    eps /= ratio
        pe = c / eps if eps and eps > 0 else None
        if not values and pe is None:
            continue
        dates.append(d)
        values.append(round(pe, 2) if pe is not None and pe <= PE_NM_ABOVE else None)
    while values and values[-1] is None:
        dates.pop()
        values.pop()
    return {"dates": dates, "values": values} if any(v is not None for v in values) else None


def revenue_estimates_for(income_dates: list, revenue: list, rows: list) -> list:
    """The estimate before each report (earnings_history rows (report_date, revenue_estimate, revenue_period_end)) on the
    quarter it was for: the last quarter that ended before the report. Another currency or another quarter (the
    estimate not within half to double of what came out) = left out."""
    out = [None] * len(income_dates)
    ends = [date.fromisoformat(d) for d in income_dates]
    for report_date, est, period_end in rows:
        if not est or est <= 0:
            continue
        cands = [i for i, e in enumerate(ends) if 0 <= (report_date - e).days <= REPORT_MAX_DAYS_AFTER_QUARTER]
        if not cands:
            continue
        i = cands[-1]
        if period_end and abs((period_end - ends[i]).days) > 10:
            continue
        a = revenue[i] if i < len(revenue) else None
        if a is None or not (0.5 <= a / est <= 2):
            continue
        out[i] = round(float(est), 2)
    return out


def apply_history(data: dict, ticker: str, cursor_ctx) -> None:
    """v80o: past revenue estimates and the forward P/E line, from the two history tables (~5KB a stock)."""
    dates = data.get("_income_dates") or []
    with cursor_ctx(dict_cursor=True) as (conn, cur):
        cur.execute("SELECT to_regclass('earnings_history') IS NOT NULL AS e, to_regclass('estimate_history') IS NOT NULL AS s")
        have = cur.fetchone()
        rev_rows, est_rows = [], []
        if have["e"] and dates:
            cur.execute("""SELECT report_date, revenue_estimate, revenue_period_end FROM earnings_history
                           WHERE ticker = %s AND revenue_estimate > 0 AND report_date >= %s ORDER BY report_date""",
                        (ticker, dates[0]))
            rev_rows = [(r["report_date"], r["revenue_estimate"], r["revenue_period_end"]) for r in cur.fetchall()]
        if have["s"] and data.get("_weekly"):
            cur.execute("""SELECT day, eps_cur_fy, eps_next_fy, fy_end, source FROM estimate_history
                           WHERE ticker = %s AND day >= %s ORDER BY day""", (ticker, data["_weekly"]["dates"][0]))
            est_rows = [(r["day"], r["eps_cur_fy"], r["eps_next_fy"], r["fy_end"], r["source"]) for r in cur.fetchall()]
    if rev_rows:
        est = revenue_estimates_for(dates, data.get("revenue") or [], rev_rows)
        data["revenue_estimates"] = est if any(v is not None for v in est) else None
    data["forward_pe_hist"] = forward_pe_series(data.get("_weekly"), est_rows, data.get("_splits"))


def _run_side_calls(calls: dict, budget_sec: float) -> dict:
    """Runs {name: zero-arg function} in parallel; returns {name: result} for the ones that finished in time
    without an error. NOT a `with` block: that would wait for a hung Yahoo call after the budget ran out."""
    ex = ThreadPoolExecutor(max_workers=max(1, len(calls)))
    futures = {name: ex.submit(fn) for name, fn in calls.items()}
    deadline = time.time() + budget_sec
    out = {}
    try:
        for name, fut in futures.items():
            try:
                out[name] = fut.result(timeout=max(0.1, deadline - time.time()))
            except FutureTimeoutError:
                print(f"[info] fundamentals: {name} took longer than {budget_sec}s — skipped")
            except Exception as e:
                print(f"[info] fundamentals: {name} unavailable (non-fatal): {type(e).__name__}: {e}")
    finally:
        ex.shutdown(wait=False)
    return out


# ------------------------------------------------------------------ foreign filers (Yahoo statements)
# SEC companyfacts only has quarterly numbers for 10-Q/10-K filers. Foreign private issuers (TSM, NVO, ASML) file
# an annual 20-F + unstructured 6-Ks, often in a local currency. Fallback: Yahoo's quarterly statements converted
# to USD at each quarter-end rate. Not shown for them, on purpose: EPS history, P/E band and share count (they
# depend on the unknown ADR ratio). Trailing P/E = market cap / LTM net income, independent of that ratio.
def _yf_row(df, names: List[str]) -> dict:
    """{date: float} for the first row name that exists with data."""
    if df is None or getattr(df, "empty", True):
        return {}
    for name in names:
        if name in df.index:
            out = {}
            for col, v in df.loc[name].items():
                try:
                    d = pd.Timestamp(col).strftime("%Y-%m-%d")
                    if pd.notna(v):
                        out[d] = float(v)
                except Exception:
                    continue
            if out:
                return out
    return {}


def _sec_reporting_currency(combined: dict) -> Optional[str]:
    """The currency of SEC's own XBRL units for revenue/profit (e.g. 'TWD' for TSMC)."""
    for tag in ("Revenues", "Revenue", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "ProfitLoss", "NetIncomeLoss", "ProfitLossAttributableToOwnersOfParent"):
        node = (combined or {}).get(tag)
        if not node:
            continue
        for unit in node.get("units", {}):
            if re.fullmatch(r"[A-Z]{3}", unit):
                return unit
    return None


def _fx_to_usd_series(cur: str) -> Optional[pd.Series]:
    """Daily 'USD per 1 unit of cur'. None if unavailable — callers then return NO data, not mis-scaled numbers."""
    for sym, invert in ((f"{cur}USD=X", False), (f"USD{cur}=X", True)):
        try:
            h = yf.Ticker(sym).history(period="5y", interval="1d")
            if h is None or h.empty:
                continue
            ser = h["Close"].astype(float)
            ser.index = pd.to_datetime(ser.index).tz_localize(None).normalize()
            ser = ser[~ser.index.duplicated(keep="last")].sort_index()
            ser = ser[ser > 0]
            if ser.empty:
                continue
            return (1.0 / ser) if invert else ser
        except Exception as e:
            print(f"[info] fx {sym} failed: {e}")
    return None


def _build_fundamentals_yf(ticker: str, cik10: Optional[str], sec_currency: Optional[str],
                           info_getter: Optional[Callable]) -> Optional[dict]:
    tk = yf.Ticker(ticker)

    def grab(*attrs):
        for a in attrs:
            try:
                df = getattr(tk, a)
                if df is not None and not df.empty:
                    return df
            except Exception as e:
                print(f"[info] fundamentals({ticker}): yfinance {a} failed: {e}")
        return None

    side = _run_side_calls({
        "income": lambda: grab("quarterly_income_stmt", "quarterly_financials"),
        "cashflow": lambda: grab("quarterly_cashflow", "quarterly_cash_flow"),
        "balance": lambda: grab("quarterly_balance_sheet"),
        "info": lambda: (info_getter(tk, ticker) if info_getter else {}) or {},
        "price": lambda: last_price(ticker),
        "analyst_eps": lambda: _analyst_eps(ticker),
    }, SIDE_CALLS_BUDGET_SEC + 6)
    inc, cf, bs = side.get("income"), side.get("cashflow"), side.get("balance")
    info = side.get("info") or {}
    if inc is None:
        return None

    revenue_s = _yf_row(inc, ["Total Revenue", "Operating Revenue", "Revenue"])
    ni_s = _yf_row(inc, ["Net Income", "Net Income Common Stockholders",
                         "Net Income From Continuing Operation Net Minority Interest"])
    gross_s = _yf_row(inc, ["Gross Profit"])
    if not revenue_s and not ni_s:
        return None
    ocf_s = _yf_row(cf, ["Operating Cash Flow", "Cash Flow From Continuing Operating Activities"])
    fcf_s = _yf_row(cf, ["Free Cash Flow"])
    if not fcf_s and ocf_s:
        capex_s = _yf_row(cf, ["Capital Expenditure", "Purchase Of PPE"])
        fcf_s = {d: v + capex_s[d] for d, v in ocf_s.items() if d in capex_s}  # capex is reported negative
    cash_s = _yf_row(bs, ["Cash And Cash Equivalents", "Cash Cash Equivalents And Short Term Investments"])
    debt_s = _yf_row(bs, ["Long Term Debt", "Total Debt", "Long Term Debt And Capital Lease Obligation"])

    cur = (sec_currency or info.get("financialCurrency") or "").upper() or None
    if not cur:
        print(f"[info] fundamentals({ticker}): reporting currency unknown — refusing to show possibly mis-scaled numbers")
        return None
    fx = None
    if cur != "USD":
        fx = _fx_to_usd_series(cur)
        if fx is None:
            print(f"[info] fundamentals({ticker}): no {cur}->USD rate — refusing to show unconverted numbers")
            return None

    def usd(series: dict) -> dict:
        if fx is None:
            return dict(series)
        out = {}
        for d, v in series.items():
            try:
                rate = fx.asof(pd.Timestamp(d))
                if pd.isna(rate):
                    rate = fx.iloc[0]
                out[d] = v * float(rate)
            except Exception:
                continue
        return out

    revenue_s, ni_s, gross_s, fcf_s, cash_s, debt_s = (usd(x) for x in (revenue_s, ni_s, gross_s, fcf_s, cash_s, debt_s))

    income_dates = sorted(set(revenue_s) | set(ni_s) | set(fcf_s))[-32:]
    fmt = lambda d: dt.strptime(d, "%Y-%m-%d").strftime("%b %Y")
    rnd = lambda x: round(float(x), 2) if x is not None else None
    revenue = [rnd(revenue_s.get(d)) for d in income_dates]
    net_income = [rnd(ni_s.get(d)) for d in income_dates]
    fcf = [rnd(fcf_s.get(d)) for d in income_dates]

    margin_dates = sorted(d for d in gross_s if revenue_s.get(d))[-32:]
    gross_margin_pct = [round(gross_s[d] / revenue_s[d] * 100, 4) for d in margin_dates]

    if debt_s:
        nd = {d: debt_s[d] - cash_s[d] for d in debt_s if d in cash_s}
    else:
        nd = {d: -v for d, v in cash_s.items()}
    nd_dates = sorted(nd)[-32:]

    # analyst EPS vs estimate: already on the ADR/USD basis Yahoo reports it in
    eps_labels, eps_actual, eps_estimate, eps_surprise_pct = (side.get("analyst_eps") or ([], [], [], [], []))[:4]

    price = side.get("price")
    market_cap = info.get("marketCap")
    if not market_cap:
        try:
            market_cap = tk.fast_info.get("market_cap") or tk.fast_info["marketCap"]
        except Exception:
            market_cap = None

    ltm = lambda vals: (round(sum(vals[-4:]), 2) if len(vals) >= 4 and all(v is not None for v in vals[-4:])
                        and consecutive(income_dates[-4:]) else None)
    revenue_ltm, net_income_ltm, fcf_ltm = ltm(revenue), ltm(net_income), ltm(fcf)

    trailing_pe = info.get("trailingPE")
    if trailing_pe is None and market_cap and net_income_ltm and net_income_ltm > 0:
        trailing_pe = round(float(market_cap) / net_income_ltm, 1)  # ADR-ratio independent

    return json_safe({
        "ticker": ticker,
        "has_fundamentals": True,
        "data_source": "yfinance",
        "reporting_currency": cur,
        "fx_converted": cur != "USD",
        "cik": cik10,
        "income_labels": [fmt(d) for d in income_dates],
        "revenue": revenue, "net_income": net_income, "fcf": fcf,
        "revenue_ltm": revenue_ltm, "net_income_ltm": net_income_ltm, "fcf_ltm": fcf_ltm,
        "margin_labels": [fmt(d) for d in margin_dates], "gross_margin_pct": gross_margin_pct,
        "debt_labels": [fmt(d) for d in nd_dates], "net_debt": [round(float(nd[d]), 4) for d in nd_dates],
        "latest_shares_outstanding": None,
        "market_cap": market_cap,
        "price_at_build": price,
        "diluted_eps_labels": [], "diluted_eps": [],
        "eps_labels": eps_labels, "eps_actual": eps_actual,
        "eps_estimate": eps_estimate, "eps_surprise_pct": eps_surprise_pct,
        "pe_band": None,
        "trailing_pe": trailing_pe, "forward_pe": info.get("forwardPE"),
    })


def _fundamentals_fallback(ticker: str, cik10: Optional[str], combined: Optional[dict],
                           info_getter: Optional[Callable]) -> dict:
    """Wherever the SEC path has nothing: Yahoo's statements; else the 'no fundamentals' answer."""
    try:
        res = _build_fundamentals_yf(ticker, cik10, _sec_reporting_currency(combined or {}), info_getter)
    except Exception as e:
        print(f"[warn] fundamentals({ticker}): yfinance fallback failed: {type(e).__name__}: {e}")
        res = None
    if res:
        print(f"[info] fundamentals({ticker}): served from yfinance fallback ({res.get('reporting_currency')})")
        return res
    return {"ticker": ticker, "has_fundamentals": False}


# ------------------------------------------------------------------ the build
def _nearest(series: dict, target: str, tolerance_days: int = 6):
    """Value whose date is within tolerance_days of target (exact match preferred): a balance-sheet or cash-flow
    figure is often filed a few days off the income-statement quarter end."""
    if target in series:
        return series[target]
    try:
        t = date.fromisoformat(target)
    except Exception:
        return None
    best_val, best_diff = None, tolerance_days + 1
    for d_str, v in series.items():
        try:
            d = date.fromisoformat(d_str)
        except Exception:
            continue
        diff = abs((d - t).days)
        if diff <= tolerance_days and diff < best_diff:
            best_val, best_diff = v, diff
    return best_val


def _nearest_pair(series_a: dict, series_b: dict, tolerance_days: int = 6):
    """{date: (a, b)} anchored on series_a's dates (margin = gross+revenue; net debt = debt+cash)."""
    out = {}
    for d, va in series_a.items():
        vb = _nearest(series_b, d, tolerance_days)
        if vb is not None:
            out[d] = (va, vb)
    return out


def _drop_if_stale(series: dict, latest_income: str) -> dict:
    """{} when the series' last date is more than STALE_SERIES_DAYS before latest_income (both 'YYYY-MM-DD')."""
    if not series:
        return {}
    try:
        gap = (date.fromisoformat(latest_income) - date.fromisoformat(max(series))).days
    except Exception:
        return series
    return {} if gap > STALE_SERIES_DAYS else series


PARTIAL_SHARES_BELOW = 0.6     # v34: a share count under this share of the diluted average covers only part of the stock
MCAP_REFERENCE_MAX_RATIO = 1.3 # v34: further than this from the stored market cap = the SEC-based figure is the wrong one
PE_BAND_MIN_CURRENT = 1.0      # v34: a P/E under 1 means the price and the EPS are of different share classes (BRK-B / BRK-A)


def pick_shares(shares_s: dict, diluted_s: dict, latest_income: str) -> Optional[float]:
    """v34: the share count behind the market cap. Companies with several share classes file their cover-page count per
    class, and those rows are not in the SEC's companyfacts — what is left there can be 15 years old or partial, and it
    used to be multiplied by today's price as if current (shown on the site, with a P/E computed from it):
      Visa: 469M shares from 2010 -> $203B instead of $799B, P/E 9. Mastercard: 123M from 2010 -> $82B instead of $576B, P/E 5.
      Fox: "1" share from 2019 -> a market cap of $69. Nike, Comcast, CME: only one class -> 20-60% of the real figure.
    So: a count older than the rest of the data is dropped, and one far below the diluted average gives way to that average.
    None when SEC has nothing usable; apply_stock_estimates then uses the market cap the scanner stored."""
    shares_s = _drop_if_stale(shares_s, latest_income)
    diluted_s = _drop_if_stale(diluted_s, latest_income)
    shares = float(shares_s[max(shares_s)]) if shares_s else None
    diluted = float(diluted_s[max(diluted_s)]) if diluted_s else None
    if diluted and diluted > 0 and (not shares or shares < PARTIAL_SHARES_BELOW * diluted):
        shares = diluted
    return round(shares, 0) if shares and shares > 0 else None


def reconcile_market_cap(data: dict, reference: Optional[float]) -> None:
    """v34: the SEC-based market cap against the one the scanner stored from Yahoo. Still from SEC when the two agree; no
    reference = nothing to compare. When they are far apart (BRK-B: $540M vs $1.2T; a count of Class A shares at the price of
    a Class B share) or SEC has none, the stored figure is used, and the trailing P/E is computed from it."""
    if not reference or reference <= 0:
        return
    current = data.get("market_cap")
    if current and 1 / MCAP_REFERENCE_MAX_RATIO <= float(current) / float(reference) <= MCAP_REFERENCE_MAX_RATIO:
        return
    data["market_cap"] = float(reference)
    data["market_cap_source"] = "stored"
    data["latest_shares_outstanding"] = None
    ni = data.get("net_income_ltm")
    data["trailing_pe"] = round(float(reference) / ni, 1) if ni and ni > 0 else None


def _yf_gross_margin(ticker: str) -> dict:
    """{quarter end: gross margin %} from Yahoo's quarterly income statement (a ratio — currency does not matter)."""
    tk = yf.Ticker(ticker)
    inc = None
    for attr in ("quarterly_income_stmt", "quarterly_financials"):
        try:
            inc = getattr(tk, attr)
            if inc is not None and not inc.empty:
                break
        except Exception:
            inc = None
    gross = _yf_row(inc, ["Gross Profit"])
    rev = _yf_row(inc, ["Total Revenue", "Operating Revenue"])
    return {d: g / rev[d] * 100 for d, g in gross.items() if rev.get(d) and -100 < g / rev[d] * 100 <= 100}


def _to_chart(date_value_pairs: dict):
    """Most recent 32 points sorted by date -> (labels, values)."""
    items = sorted(date_value_pairs.items())[-32:]
    labels = [dt.strptime(d, "%Y-%m-%d").strftime("%b %Y") for d, _ in items]
    values = [round(float(v), 4) if v is not None else None for d, v in items]
    return labels, values


def build_fundamentals(ticker: str, cik_map: dict, info_getter: Optional[Callable] = None) -> dict:
    """Full fundamentals for one ticker. info_getter(tk, ticker) -> dict is Yahoo's .info (the server passes its
    circuit-breaker version; None = skip .info, our own numbers are used)."""
    ticker = canon_ticker(ticker)
    # SEC's ticker file has no separator for class shares (BRK-B is "BRKB" there)
    cik10 = (cik_map or {}).get(ticker) or (cik_map or {}).get(ticker.replace("-", "").replace(".", ""))
    if not cik10:
        print(f"[info] fundamentals({ticker}): no SEC CIK match")
        return _fundamentals_fallback(ticker, None, None, info_getter)

    try:
        facts = sec_company_facts(cik10)
    except Exception as e:
        print(f"[warn] fundamentals({ticker}): SEC companyfacts fetch failed: {e}")
        facts = None
    if facts is None:
        # SEC itself did not answer (not "this company has no data"): Yahoo's statements for now, flagged so the
        # caller prefers a stored SEC copy and never stores this one
        res = _fundamentals_fallback(ticker, cik10, None, info_getter)
        res["sec_unavailable"] = True
        return res

    usgaap = facts.get("facts", {}).get("us-gaap", {})
    deifacts = facts.get("facts", {}).get("dei", {})
    # foreign private issuers often file under IFRS ("ifrs-full"); the IFRS tag names are in every candidate list
    ifrsfacts = facts.get("facts", {}).get("ifrs-full", {})
    combined = {**ifrsfacts, **usgaap}
    del facts, usgaap, ifrsfacts           # the parsed file is the big memory item on Render (512 MB)
    if not combined:
        print(f"[warn] fundamentals({ticker}): SEC companyfacts had no us-gaap or ifrs-full data")
        return _fundamentals_fallback(ticker, cik10, None, info_getter)

    revenue_s = sec_quarterly_series(combined, REVENUE_TAGS, instant=False)
    ni_s      = sec_quarterly_series(combined, NET_INCOME_TAGS, instant=False)
    gross_s   = sec_quarterly_series(combined, ["GrossProfit"], instant=False)
    cost_s    = sec_quarterly_series(combined, COST_OF_REVENUE_TAGS, instant=False)
    eps_facts = {tag: combined[tag] for tag in EPS_TAGS if combined.get(tag)}   # v75: read below, once the splits are known
    ocf_s     = sec_quarterly_series(combined, OCF_TAGS, instant=False)
    capex_s   = sec_quarterly_series(combined, CAPEX_TAGS, instant=False)
    cash_s    = sec_quarterly_series(combined, CASH_TAGS, instant=True)
    debt_s    = sec_quarterly_series(combined, DEBT_TAGS, instant=True)
    shares_s  = sec_quarterly_series(combined, ["CommonStockSharesOutstanding"], instant=True)
    # dei:EntityCommonStockSharesOutstanding is on every 10-Q/10-K cover page — the fallback for market cap
    for d, v in sec_quarterly_series(deifacts, ["EntityCommonStockSharesOutstanding"], instant=True).items():
        shares_s.setdefault(d, v)
    # as filed, not as a flow: a weighted average is never added up or subtracted across quarters
    diluted_s = sec_quarterly_series(combined, ["WeightedAverageNumberOfDilutedSharesOutstanding"], instant=True)

    if not revenue_s and not ni_s:
        print(f"[info] fundamentals({ticker}): SEC facts had no usable quarterly (10-Q/10-K) revenue/net-income — "
              f"typical for foreign filers (20-F/6-K); trying yfinance statements")
        return _fundamentals_fallback(ticker, cik10, combined, info_getter)

    # v27: series the company stopped reporting are dropped instead of drawn up to an old year
    latest_income = max(list(revenue_s) + list(ni_s))
    debt_reported = bool(debt_s)     # a debt tag that went stale (JPM 2014) is not "no debt" -> no net-debt chart
    capex_s, cash_s, debt_s = (_drop_if_stale(s, latest_income) for s in (capex_s, cash_s, debt_s))
    for d, (r, c) in _nearest_pair(revenue_s, cost_s, tolerance_days=0).items():
        if _nearest(gross_s, d) is None:
            gross_s[d] = r - c

    fcf_s = {}
    for d, ov in ocf_s.items():
        cv = _nearest(capex_s, d)
        if cv is not None:
            fcf_s[d] = ov - cv
    if ocf_s and not fcf_s:
        capex_like_tags = [k for k in combined if "Payments" in k and ("Property" in k or "Capital" in k or "Productive" in k or "Equipment" in k)]
        print(f"[warn] fundamentals({ticker}): OCF present but no CapEx match — candidate tags on file: {capex_like_tags}")

    # each chart card gets its own compact date axis (a shared one padded with balance-sheet dates gave blank columns)
    income_dates = sorted(set(revenue_s) | set(ni_s) | set(fcf_s))[-32:]
    income_labels = [dt.strptime(d, "%Y-%m-%d").strftime("%b %Y") for d in income_dates]
    revenue    = [round(float(v), 2) if (v := _nearest(revenue_s, d)) is not None else None for d in income_dates]
    net_income = [round(float(v), 2) if (v := _nearest(ni_s, d)) is not None else None for d in income_dates]
    fcf        = [round(float(v), 2) if (v := _nearest(fcf_s, d)) is not None else None for d in income_dates]

    margin_ratio = _drop_if_stale({d: (g / r * 100) for d, (g, r) in _nearest_pair(gross_s, revenue_s).items()
                                   if r and -100 < g / r * 100 <= 100}, latest_income)
    margin_labels, gross_margin_pct = _to_chart(margin_ratio)
    margin_source = "sec" if margin_ratio else None

    # no debt tag at all (SHOP and many growth names) = nothing to report, not missing: net debt = -cash
    if debt_s:
        net_debt_map = {d: (dv - cv) for d, (dv, cv) in _nearest_pair(debt_s, cash_s).items()}
    elif cash_s and not debt_reported:
        net_debt_map = {d: -cv for d, cv in cash_s.items()}
    else:
        net_debt_map = {}
    debt_labels, net_debt = _to_chart(net_debt_map)

    latest_shares = pick_shares(shares_s, diluted_s, latest_income)
    del combined

    # Yahoo extras, in parallel, within one time budget (each used to run one after the other)
    calls = {
        "prices": lambda: price_history(ticker),
        "analyst_eps": lambda: _analyst_eps(ticker),
        "price": lambda: last_price(ticker),
        "ahead": lambda: _estimates_ahead(ticker),
        "spy": spy_history,                      # v82: cached per process, for the reactions' market column
    }
    if info_getter:
        calls["info"] = lambda: info_getter(yf.Ticker(ticker), ticker) or {}
    if not margin_ratio:
        calls["yf_margin"] = lambda: _yf_gross_margin(ticker)
    side = _run_side_calls(calls, SIDE_CALLS_BUDGET_SEC)
    if not margin_ratio:
        # v27: SEC has no (recent) gross profit or cost of revenue (ORCL, LEN) — Yahoo's quarterly statements
        yf_margin = _drop_if_stale(side.get("yf_margin") or {}, latest_income)
        if yf_margin:
            margin_labels, gross_margin_pct = _to_chart(yf_margin)
            margin_source = "yahoo"
    # v75: per today's share; without the price history (= the splits) the figures stay as filed and no P/E history is drawn
    hist = side.get("prices")
    eps_s = _drop_if_stale(sec_quarterly_series(eps_facts, EPS_TAGS, instant=False, splits=splits_of(hist)), latest_income)
    del eps_facts
    eps_dates = sorted(eps_s)[-32:]
    diluted_eps_labels = [dt.strptime(d, "%Y-%m-%d").strftime("%b %Y") for d in eps_dates]
    diluted_eps = [round(float(v), 4) if (v := eps_s.get(d)) is not None else None for d in eps_dates]
    pe_band = compute_pe_band_sec(ticker, eps_dates, diluted_eps, hist)
    eps_labels, eps_actual, eps_estimate, eps_surprise_pct, eps_times = side.get("analyst_eps") or ([], [], [], [], [])
    try:
        reactions = earnings_reactions(eps_times, eps_actual, eps_surprise_pct, hist, side.get("spy"))
    except Exception as e:  # noqa: BLE001 — never lose the build over this card
        print(f"[warn] fundamentals({ticker}): earnings reactions: {type(e).__name__}: {e}")
        reactions = []
    info = side.get("info") or {}
    price = side.get("price")

    # LTM = sum of the last 4 quarters (how Koyfin and most terminals show it), only when all 4 are there
    def _ltm_sum(values):
        recent = [v for v in values[-4:] if v is not None]
        return round(sum(recent), 2) if len(recent) == 4 and consecutive(income_dates[-4:]) else None    # v75: in a row

    revenue_ltm = _ltm_sum(revenue)
    net_income_ltm = _ltm_sum(net_income)
    fcf_ltm = _ltm_sum(fcf)

    # market cap = SEC shares x last close (.info is usually blocked from Render; its marketCap only as fallback)
    market_cap = round(price * latest_shares, 0) if (price and latest_shares) else None
    if market_cap is None:
        market_cap = info.get("marketCap")

    # trailing P/E: Yahoo's if it came through, else market cap / LTM net income (needs no per-share history),
    # else the P/E band's last point — only if that point is recent (it skips loss weeks, so it can be years old)
    trailing_pe = info.get("trailingPE")
    if trailing_pe is None and market_cap and net_income_ltm is not None:
        if net_income_ltm > 0:
            trailing_pe = round(float(market_cap) / net_income_ltm, 1)
    elif trailing_pe is None and pe_band and pe_band.get("current") and pe_band.get("dates"):
        try:
            if (date.today() - date.fromisoformat(pe_band["dates"][-1])).days <= 21:
                trailing_pe = pe_band["current"]
        except Exception:
            pass

    return json_safe({
        "ticker": ticker,
        "has_fundamentals": True,
        "data_source": "sec_edgar",
        "cik": cik10,
        "income_labels": income_labels,
        "revenue": revenue,
        "net_income": net_income,
        "fcf": fcf,
        "revenue_ltm": revenue_ltm,
        "net_income_ltm": net_income_ltm,
        "fcf_ltm": fcf_ltm,
        "margin_labels": margin_labels,
        "gross_margin_pct": gross_margin_pct,
        "margin_source": margin_source,
        "debt_labels": debt_labels,
        "net_debt": net_debt,
        "latest_shares_outstanding": latest_shares,
        "market_cap": market_cap,
        "price_at_build": price,
        "diluted_eps_labels": diluted_eps_labels,
        "diluted_eps": diluted_eps,
        "eps_per_todays_share": hist is not None,      # v75: False = splits unknown, so no sums or growth from diluted_eps
        "eps_labels": eps_labels,
        "eps_actual": eps_actual,
        "eps_estimate": eps_estimate,
        "eps_surprise_pct": eps_surprise_pct,
        "earnings_reactions": reactions,         # v82
        "pe_band": pe_band,
        "trailing_pe": trailing_pe,
        "forward_pe": info.get("forwardPE"),
        # v80o: the coming quarters' consensus (revenue chart), and what apply_history needs (taken out in finalize)
        "estimates_ahead": ahead_after(side.get("ahead") or [], income_dates[-1] if income_dates else None),
        "_income_dates": income_dates,
        "_weekly": weekly_closes(hist, FORWARD_PE_WEEKS),
        "_splits": splits_of(hist),
    })


# ------------------------------------------------------------------ after the build
_ESTIMATES_MAX_AGE_DAYS = 10


def apply_stock_estimates(data: dict, ticker: str, cursor_ctx) -> None:
    """Forward P/E for the next twelve months (NTM) from the analyst estimates the scanner stores twice a day
    (pipeline_a_scanner.save_stock_estimates — Yahoo's .info works there, not on Render):
        f = days left in the current fiscal year / 365   (0 once it has ended but is not reported yet)
        NTM EPS = f * EPS(current FY) + (1 - f) * EPS(next FY)
    e.g. KO on 26.10.2026: 66 days left -> 0.18*3.31 + 0.82*3.53 = 3.49 -> $92.6 / 3.49 = 26.5. Only when no P/E
    came from elsewhere; the stored trailing P/E / market cap fill gaps too. cursor_ctx(dict_cursor=True) yields
    (conn, cur) — api_server.db_cursor or the warm-up job's own."""
    if not isinstance(data, dict) or not data.get("has_fundamentals"):
        return
    try:
        apply_history(data, ticker, cursor_ctx)
    except Exception as e:
        print(f"[warn] fundamentals({ticker}): estimate history not applied: {type(e).__name__}: {e}")
    with cursor_ctx(dict_cursor=True) as (conn, cur):
        cur.execute("SELECT to_regclass('stock_estimates') IS NOT NULL AS ok")
        if not cur.fetchone()["ok"]:
            return
        cur.execute("""SELECT eps_cur_fy, eps_next_fy, fy_end, trailing_pe, market_cap FROM stock_estimates
                       WHERE ticker = %s AND updated_at > NOW() - make_interval(days => %s)""",
                    (ticker, _ESTIMATES_MAX_AGE_DAYS))
        row = cur.fetchone()
    if not row:
        return
    reconcile_market_cap(data, row["market_cap"])
    if data.get("trailing_pe") is None and row["trailing_pe"] and not (data.get("net_income_ltm") is not None
                                                                       and data["net_income_ltm"] <= 0):
        data["trailing_pe"] = round(float(row["trailing_pe"]), 1)
    if data.get("forward_pe") is not None:
        return
    eps_next = row["eps_next_fy"]
    eps_cur = row["eps_cur_fy"]
    if eps_next is None and eps_cur is None:
        return
    f = 0.0
    if row["fy_end"] and eps_cur is not None:
        f = min(max((row["fy_end"] - date.today()).days, 0), 365) / 365.0
    if eps_next is None:
        eps_ntm = float(eps_cur)
    elif eps_cur is None:
        eps_ntm = float(eps_next)
    else:
        eps_ntm = f * float(eps_cur) + (1 - f) * float(eps_next)
    price = data.get("price_at_build")
    shares = data.get("latest_shares_outstanding")
    if not price and data.get("market_cap") and shares:
        price = float(data["market_cap"]) / float(shares)
    if not price:
        try:
            price = last_price(ticker)
        except Exception:
            price = None
    if price and eps_ntm > 0:
        data["forward_pe"] = round(price / eps_ntm, 1)
        data["forward_pe_basis"] = "ntm"


def mark_pe(data: dict) -> dict:
    """A loss (LTM net income <= 0) or a P/E above PE_NM_ABOVE has no meaningful P/E: the number is dropped and
    trailing_pe_nm says why ("loss" / "high") — the site shows a word instead of a misleading figure (CRWD 4611.7)."""
    data.pop("trailing_pe_nm", None)
    ni = data.get("net_income_ltm")
    pe = data.get("trailing_pe")
    if ni is not None and ni <= 0:
        data["trailing_pe"] = None
        data["trailing_pe_nm"] = "loss"
    elif pe is not None and (pe <= 0 or pe > PE_NM_ABOVE):
        data["trailing_pe"] = None
        data["trailing_pe_nm"] = "high"
    fpe = data.get("forward_pe")
    if fpe is not None and (fpe <= 0 or fpe > PE_NM_ABOVE):
        data["forward_pe"] = None
    band = data.get("pe_band")
    if isinstance(band, dict) and band.get("current") is not None and band["current"] < PE_BAND_MIN_CURRENT:
        data["pe_band"] = None
    data["pe_band"] = clean_pe_band(data.get("pe_band"))
    return data


PE_BAND_MIN_WEEKS = 26          # v86: a mean ± std of a few weeks says nothing (TEAM 12.2026: 5 weeks at P/E ~440)


def clean_pe_band(band):
    """v86 (owner, TEAM 7.12.2026): the history line follows the same rule as the P/E card — a week above PE_NM_ABOVE
    (earnings near zero) is not a point; under PE_BAND_MIN_WEEKS weeks left = no chart. Mean / std / current are taken
    again from what is left. Runs in finalize, so a carried-over old band is cleaned too."""
    if not isinstance(band, dict):
        return None
    pts = [(d, v) for d, v in zip(band.get("dates") or [], band.get("values") or [])
           if v is not None and 0 < v <= PE_NM_ABOVE]
    if len(pts) < PE_BAND_MIN_WEEKS:
        return None
    if len(pts) == len(band.get("values") or []):
        return band
    vals = [v for _, v in pts]
    mean = sum(vals) / len(vals)
    std = (sum((v - mean) ** 2 for v in vals) / (len(vals) - 1)) ** 0.5
    return {"dates": [d for d, _ in pts], "values": vals, "mean": round(mean, 1),
            "std1_upper": round(mean + std, 1), "std1_lower": round(max(mean - std, 0), 1),
            "current": round(vals[-1], 1)}


def carry_over_extras(new: dict, old: Optional[dict]) -> None:
    """A Yahoo extra that failed this time (rate limit, slow) is taken from the previous good copy instead of
    disappearing until the next rebuild. The SEC numbers themselves are never carried over."""
    if not old or not old.get("has_fundamentals") or not new.get("has_fundamentals"):
        return
    if not new.get("eps_labels") and old.get("eps_labels"):
        for k in ("eps_labels", "eps_actual", "eps_estimate", "eps_surprise_pct"):
            new[k] = old.get(k) or []
    if not new.get("pe_band") and old.get("pe_band") and new.get("data_source") == "sec_edgar":
        new["pe_band"] = old["pe_band"]
    if not new.get("estimates_ahead") and old.get("estimates_ahead"):          # v80o: blocked from Render
        last = (new.get("_income_dates") or [None])[-1]
        new["estimates_ahead"] = ahead_after(old["estimates_ahead"], last)
    if not new.get("earnings_reactions") and old.get("earnings_reactions"):    # v82: Yahoo's dates or prices failed this time
        new["earnings_reactions"] = old["earnings_reactions"]


def finalize(data: dict) -> dict:
    """Stamp + P/E sanity. Call after apply_stock_estimates."""
    for k in PRIVATE_KEYS:
        data.pop(k, None)
    if data.get("has_fundamentals"):
        mark_pe(data)
        data["built_at"] = dt.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        data["built_ts"] = time.time()
        data["cache_version"] = CACHE_VERSION
    return data


def rescale_to_price(data: dict, price: Optional[float]) -> dict:
    """A stored copy's market cap and P/Es move with the price (shares and earnings do not): scaled by
    price now / price_at_build. Returns a new dict; the stored one is left alone."""
    base = data.get("price_at_build") if isinstance(data, dict) else None
    if not price or not base or base <= 0:
        return data
    r = float(price) / float(base)
    if abs(r - 1) < 0.0005:
        return data
    out = dict(data)
    if out.get("market_cap"):
        out["market_cap"] = round(float(out["market_cap"]) * r, 0)
    for k in ("trailing_pe", "forward_pe"):
        if out.get(k):
            out[k] = round(float(out[k]) * r, 1)
    out["price_now"] = round(float(price), 4)
    if out.get("trailing_pe") is not None and out["trailing_pe"] > PE_NM_ABOVE:
        out["trailing_pe"] = None
        out["trailing_pe_nm"] = "high"
    if out.get("forward_pe") is not None and out["forward_pe"] > PE_NM_ABOVE:
        out["forward_pe"] = None
    return out


# ------------------------------------------------------------------ Postgres cache
def ensure_table(cur) -> None:
    cur.execute("""CREATE TABLE IF NOT EXISTS fundamentals_cache (
        ticker TEXT PRIMARY KEY,
        data JSONB NOT NULL,
        version INTEGER NOT NULL DEFAULT 0,
        built_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")


def db_save(cur, ticker: str, data: dict) -> None:
    """Only real SEC-or-foreign-filer results are stored; a 'no data' answer is often a passing hiccup, and a
    Yahoo stand-in built while SEC was down must not replace the SEC copy."""
    if not data.get("has_fundamentals") or data.get("sec_unavailable"):
        return
    cur.execute("""INSERT INTO fundamentals_cache (ticker, data, version, built_at) VALUES (%s, %s::jsonb, %s, NOW())
                   ON CONFLICT (ticker) DO UPDATE SET data = EXCLUDED.data, version = EXCLUDED.version,
                                                      built_at = EXCLUDED.built_at""",
                (ticker, json.dumps(json_safe(data), allow_nan=False), CACHE_VERSION))


def db_load(cur, ticker: str):
    """(data, age in seconds) of the stored copy of THIS logic version, or (None, None)."""
    cur.execute("""SELECT data, EXTRACT(EPOCH FROM (NOW() - built_at)) AS age FROM fundamentals_cache
                   WHERE ticker = %s AND version = %s""", (ticker, CACHE_VERSION))
    row = cur.fetchone()
    if not row:
        return None, None
    data, age = (row["data"], row["age"]) if isinstance(row, dict) else (row[0], row[1])
    if isinstance(data, str):
        data = json.loads(data)
    return data, float(age)


_CARRIED_KEYS = ("has_fundamentals", "eps_labels", "eps_actual", "eps_estimate", "eps_surprise_pct", "pe_band",
                 "estimates_ahead", "earnings_reactions")
PRIVATE_KEYS = ("_income_dates", "_weekly", "_splits")     # only for apply_history, never stored or sent


def db_load_extras(cur, ticker: str):
    """v48: only what carry_over_extras can take from the stored copy — the database cuts the fields out, the whole
    document (several KB a stock, ~860 stocks a night) is not sent."""
    pairs = ", ".join(f"'{k}', data->'{k}'" for k in _CARRIED_KEYS)
    cur.execute(f"SELECT jsonb_build_object({pairs}) AS data FROM fundamentals_cache WHERE ticker = %s AND version = %s",
                (ticker, CACHE_VERSION))
    row = cur.fetchone()
    if not row:
        return None
    data = row["data"] if isinstance(row, dict) else row[0]
    return json.loads(data) if isinstance(data, str) else data


# ------------------------------------------------------------------ nightly warm-up (GitHub Actions)
WARM_SKIP_IF_YOUNGER_H = 18     # built more recently than this -> skipped (a re-run the same day is cheap)
WARM_MAX_TICKERS = 1500
WARM_WORKERS = 4                # SEC allows 10 requests/s; each build makes one SEC call + a few Yahoo calls
WARM_BUDGET_MIN = 45            # stop starting new tickers after this (the workflow times out at 60)


def _csv_tickers(url: str, col_names=("Symbol", "Ticker", "symbol", "ticker")) -> List[str]:
    try:
        resp = requests.get(url, timeout=15)
        resp.raise_for_status()
        df = pd.read_csv(io.StringIO(resp.text))
        for c in col_names:
            if c in df.columns:
                return [canon_ticker(str(x)) for x in df[c].dropna()]
    except Exception as e:
        print(f"[warn] warm-up: ticker list {url} failed: {e}")
    return []


def _warm_tickers(cursor_ctx) -> List[str]:
    """Priority order: watchlists, recent scanner hits, S&P 500, Nasdaq 100, the scanner's estimate universe."""
    ordered: List[str] = []
    queries = [
        "SELECT DISTINCT ticker FROM watchlist",
        "SELECT ticker FROM scanned_stocks WHERE timestamp > NOW() - INTERVAL '60 days' GROUP BY ticker ORDER BY MAX(timestamp) DESC",
    ]
    for q in queries:
        try:
            with cursor_ctx() as (conn, cur):
                cur.execute(q)
                ordered += [canon_ticker(r[0]) for r in cur.fetchall() if r[0]]
        except Exception as e:
            print(f"[warn] warm-up: {q[:40]}... failed: {e}")
    ordered += _csv_tickers("https://raw.githubusercontent.com/datasets/s-and-p-500-companies/master/data/constituents.csv")
    ordered += _csv_tickers("https://yfiua.github.io/index-constituents/constituents-nasdaq100.csv")
    try:
        with cursor_ctx() as (conn, cur):
            cur.execute("SELECT to_regclass('stock_estimates') IS NOT NULL")
            if cur.fetchone()[0]:
                cur.execute("SELECT ticker FROM stock_estimates ORDER BY market_cap DESC NULLS LAST")
                ordered += [canon_ticker(r[0]) for r in cur.fetchall() if r[0]]
    except Exception as e:
        print(f"[warn] warm-up: stock_estimates list failed: {e}")
    seen, out = set(), []
    for t in ordered:
        if t and re.fullmatch(r"[A-Z]{1,5}(-[A-Z])?", t) and t not in seen:
            seen.add(t)
            out.append(t)
    return out[:WARM_MAX_TICKERS]


def warm_main() -> int:
    import psycopg2
    import psycopg2.extras
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("DATABASE_URL is not set")
        return 1

    # v48 (usage.db of 10.11.2026: "fundamentals 17.2 MB, 2192 connections" — the largest reader of the day, on a month
    # that has ~30 MB a day left). Every ticker opened three connections (estimates, the old copy, the save), and each
    # connection costs ~5 KB of Neon's network quota before a single row moves. The four workers query the whole time,
    # so the database is awake for the run anyway: ONE connection, shared under a lock, reopened if it drops.
    import threading
    lock = threading.Lock()
    shared = {"conn": None}

    @contextmanager
    def cursor_ctx(dict_cursor: bool = False):
        with lock:
            conn = shared["conn"]
            if conn is None or conn.closed:
                conn = shared["conn"] = psycopg2.connect(db_url)
            cur = None
            try:
                cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) if dict_cursor else conn.cursor()
                yield conn, cur
                conn.commit()                   # no transaction is left open between tickers
            except Exception:
                try:
                    conn.close()                # a dropped or broken connection: the next use opens a new one
                except Exception:  # noqa: BLE001
                    pass
                shared["conn"] = None
                raise
            finally:
                try:
                    if cur is not None:
                        cur.close()
                except Exception:  # noqa: BLE001
                    pass

    started = time.time()
    with cursor_ctx() as (conn, cur):
        ensure_table(cur)
        conn.commit()
    tickers = _warm_tickers(cursor_ctx)
    with cursor_ctx() as (conn, cur):
        cur.execute("""SELECT ticker FROM fundamentals_cache WHERE version = %s
                       AND built_at > NOW() - make_interval(hours => %s)""", (CACHE_VERSION, WARM_SKIP_IF_YOUNGER_H))
        fresh = {r[0] for r in cur.fetchall()}
    todo = [t for t in tickers if t not in fresh]
    print(f"fundamentals warm-up: {len(tickers)} tickers, {len(fresh & set(tickers))} already fresh, {len(todo)} to build")
    cik_map = fetch_cik_map()
    stats = {"saved": 0, "no_data": 0, "failed": 0, "skipped_time": 0}

    def one(t: str):
        if time.time() - started > WARM_BUDGET_MIN * 60:
            stats["skipped_time"] += 1
            return
        try:
            data = build_fundamentals(t, cik_map, info_getter=None)
            if data.get("sec_unavailable"):
                stats["failed"] += 1
                print(f"[warn] warm-up {t}: SEC did not answer — not stored")
                return
            if not data.get("has_fundamentals"):
                stats["no_data"] += 1
                return
            apply_stock_estimates(data, t, cursor_ctx)
            old = None
            # (v80o: not for estimates_ahead — Yahoo answers here at night, so an empty one = a company with no estimates)
            if not data.get("eps_labels") or not data.get("pe_band"):   # v48: the old copy only when something is missing,
                with cursor_ctx(dict_cursor=True) as (conn, cur):       # and only the fields that can be carried over
                    old = db_load_extras(cur, t)
            carry_over_extras(data, old)
            finalize(data)
            with cursor_ctx() as (conn, cur):
                db_save(cur, t, data)
                conn.commit()
            stats["saved"] += 1
        except Exception as e:
            stats["failed"] += 1
            print(f"[warn] warm-up {t}: {type(e).__name__}: {e}")

    with ThreadPoolExecutor(max_workers=WARM_WORKERS) as ex:
        list(ex.map(one, todo))
    if shared["conn"] is not None:
        try:
            shared["conn"].close()
        except Exception:  # noqa: BLE001
            pass
    print(f"fundamentals warm-up: saved {stats['saved']}, no data {stats['no_data']}, failed {stats['failed']}, "
          f"not reached (time budget) {stats['skipped_time']}, {int(time.time() - started)}s")
    return 0


if __name__ == "__main__":
    import db_meter                       # v38: what this run reads from the database (data_health.py reports it)
    db_meter.install()
    sys.exit(warm_main())
