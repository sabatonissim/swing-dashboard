"""
Market state (v118) — what the state of the market meant in the past
====================================================================
Part of market_breadth.py (GitHub Actions, every hour of the session and after the close). One small payload (~3 KB) in
econ_snapshots, key "market-state"; the API adds it to /api/market-breadth, so a visitor asks for nothing more.

Owner, 30.12.2026: the first numbers of "Market state" (trend, VIX, yields) did not say what to do with them. Measured on the
S&P 500 since 1990: the VIX level says almost nothing about the DIRECTION of the next month, but a lot about how far the market
swings. So the page shows that, and (his request) events like the death cross with what followed the earlier ones.

  * bands   : by VIX level, how often the S&P 500 was 5% or more lower at some close in the next 20 sessions, and the median
              size of a week's move
  * events  : those of the last EVENT_SHOWN_SESSIONS sessions, each with what followed ALL earlier events of its kind since
              1950, next to `usual` = the same measure from any day at all
  * leaders : a month's change of the 11 sectors, the Nasdaq-100, small companies and the equal-weight S&P 500
  * scans   : the site's own scans on days with each VIX level, next to the S&P 500 over the same days
Everything is a count of what happened, never a forecast or a recommendation.
"""

import math
from datetime import datetime, time as dtime, timezone
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

from price_splits import install_close_fix

install_close_fix()           # v93: a daily bar Yahoo sends without its close

_ET = ZoneInfo("America/New_York")
SNAP_KEY = "market-state"
STUDY_FROM = "1950-01-01"
# the same limits as api_server._vix_label (a test compares them)
VIX_BANDS = (("calm", 0, 15), ("normal", 15, 20), ("elevated", 20, 30), ("high", 30, 10_000))
MONTH, QUARTER = 20, 60          # sessions
DIP_PCT = -5.0
EVENT_SHOWN_SESSIONS = 30
AWAY_SESSIONS = 20               # above / below the 200-day average this long before crossing it counts as an event
HIGH_AFTER_SESSIONS = 60         # a record high is an event only after this long without one
STATS_SINCE = "2026-11-03"       # the scans the site counts (pipeline_a_scanner.STATS_SINCE; a test compares them)
SECTORS = ("XLK", "XLC", "XLY", "XLP", "XLE", "XLF", "XLV", "XLI", "XLB", "XLRE", "XLU")
INDEXES = ("SPY", "QQQ", "IWM", "RSP")


def band_of(vix) -> Optional[str]:
    if vix is None or not math.isfinite(float(vix)):
        return None
    return next(k for k, lo, hi in VIX_BANDS if lo <= float(vix) < hi)


def daily(s: pd.Series) -> pd.Series:
    """One close per calendar day, no time zone."""
    s = pd.to_numeric(s, errors="coerce").dropna()
    idx = pd.to_datetime(s.index)
    s.index = (idx.tz_localize(None) if idx.tz is not None else idx).normalize()
    return s.groupby(level=0).last().sort_index()


def closed(s: pd.Series, now=None) -> pd.Series:
    """Without today's price until the session is over: a cross at 11:00 may be gone by the close."""
    ny = (now or datetime.now(timezone.utc)).astimezone(_ET)
    return s.iloc[:-1] if len(s) and s.index[-1].date() == ny.date() and ny.time() < dtime(16, 5) else s


def find_events(spx: pd.Series, vix: pd.Series) -> Dict[str, List[int]]:
    """{kind: positions in spx}, by closes."""
    p, n = spx.to_numpy(float), len(spx)
    gap = (spx.rolling(50).mean() - spx.rolling(200).mean()).to_numpy(float)
    ma200 = spx.rolling(200).mean().to_numpy(float)
    v = vix.reindex(spx.index).to_numpy(float)
    out: Dict[str, List[int]] = {k: [] for k in ("death_cross", "golden_cross", "below_200", "above_200", "down_10", "down_20",
                                                  "record_high", "vix_30")}
    high, high_at, side, held, fell10, fell20, vix_at = 0.0, 0, 0, 0, False, False, -10_000
    for i in range(n):
        if p[i] > high:
            if i - high_at >= HIGH_AFTER_SESSIONS and i > 250:
                out["record_high"].append(i)
            high, high_at, fell10, fell20 = p[i], i, False, False
        drop = p[i] / high - 1
        if drop <= -0.10 and not fell10:
            fell10 = True
            out["down_10"].append(i)
        if drop <= -0.20 and not fell20:
            fell20 = True
            out["down_20"].append(i)
        if i >= 200:
            if gap[i] < 0 <= gap[i - 1]:
                out["death_cross"].append(i)
            if gap[i] > 0 >= gap[i - 1]:
                out["golden_cross"].append(i)
            now_side = 1 if p[i] > ma200[i] else -1
            if now_side != side:
                if side and held >= AWAY_SESSIONS:
                    out["above_200" if now_side > 0 else "below_200"].append(i)
                side, held = now_side, 0
            held += 1
        if v[i] >= 30:                              # NaN (before 1990) is never >= 30
            if i - vix_at > AWAY_SESSIONS:
                out["vix_30"].append(i)
            vix_at = i
    return out


def after(p, where: List[int]) -> dict:
    """What followed these days: {n, up20, avg20, n20, up60, avg60, n60}; only days whose month / quarter is over."""
    out = {"n": len(where)}
    for name, h in (("20", MONTH), ("60", QUARTER)):
        r = [(p[i + h] / p[i] - 1) * 100 for i in where if i + h < len(p)]
        out["n" + name] = len(r)
        out["up" + name] = round(100 * sum(x > 0 for x in r) / len(r)) if r else None
        out["avg" + name] = round(sum(r) / len(r), 1) if r else None
    return out


def events_part(spx: pd.Series, vix: pd.Series) -> dict:
    p, n = spx.to_numpy(float), len(spx)
    start = max(200, int(spx.index.searchsorted(pd.Timestamp(STUDY_FROM))))
    shown = []
    for kind, where in find_events(spx, vix).items():
        where = [i for i in where if i >= start]
        recent = [i for i in where if i >= n - EVENT_SHOWN_SESSIONS]
        if recent:
            shown.append({"kind": kind, "day": spx.index[recent[-1]].date().isoformat(),
                          **after(p, [i for i in where if i < recent[-1]])})
    shown.sort(key=lambda e: e["day"], reverse=True)
    return {"events": shown, "usual": after(p, list(range(start, n)))}


def bands_part(spx: pd.Series, vix: pd.Series) -> List[dict]:
    p = spx.to_numpy(float)
    v = vix.reindex(spx.index).to_numpy(float)
    got: Dict[str, list] = {k: [] for k, _, _ in VIX_BANDS}
    for i in range(len(p) - MONTH):
        k = band_of(v[i])
        if k:
            got[k].append((min(p[i:i + MONTH + 1]) / p[i] - 1, abs(p[i + 5] / p[i] - 1)))
    out = []
    for k, _, _ in VIX_BANDS:
        rows = got[k]
        if len(rows) < 100:
            continue
        out.append({"k": k, "n": len(rows), "dip5": round(100 * sum(d * 100 <= DIP_PCT for d, _ in rows) / len(rows)),
                    "week": round(100 * float(pd.Series([w for _, w in rows]).median()), 1)})
    return out


def place_part(spx: pd.Series) -> dict:
    """Where the index is: from its record high, and from the lowest close since that high."""
    top = spx.idxmax()
    since = spx.loc[top:]
    low = since.idxmin()
    last = float(spx.iloc[-1])
    return {"high_day": top.date().isoformat(), "from_high": round((last / float(spx[top]) - 1) * 100, 1),
            "low_day": low.date().isoformat(), "from_low": round((last / float(since[low]) - 1) * 100, 1)}


def leaders_part(closes: Dict[str, pd.Series]) -> Optional[dict]:
    """A month's change, from the first session on or after the same day of last month (the "1M" of the sectors chart)."""
    spy = closes.get("SPY")
    if spy is None or not len(spy):
        return None
    base = spy.index[spy.index.searchsorted(spy.index[-1] - pd.DateOffset(months=1))]
    out = {}
    for t, s in closes.items():
        if base in s.index and s.index[-1] == spy.index[-1]:       # a fund without today's price is left out, not shown old
            out[t] = round((float(s.iloc[-1]) / float(s[base]) - 1) * 100, 1)
    sectors = sorted(((t, c) for t, c in out.items() if t in SECTORS), key=lambda x: -x[1])
    return {"since": base.date().isoformat(), "sectors": [{"t": t, "c": c} for t, c in sectors],
            "index": {t: out[t] for t in INDEXES if t in out}}


def scans_part(rows, spx: pd.Series, vix: pd.Series) -> Dict[str, dict]:
    """rows = [(day, scans, average % after 10 sessions)]. By the VIX level of the scan day; the S&P 500 over the same days,
    weighted by the number of scans, like the scans' own average."""
    p, got = spx.to_numpy(float), {}
    for day, n, avg in rows:
        i = int(spx.index.searchsorted(pd.Timestamp(day)))
        if i + 10 >= len(p) or spx.index[i].date() != day or avg is None:
            continue
        k = band_of(vix.get(spx.index[i]))
        if k:
            g = got.setdefault(k, [0, 0, 0.0, 0.0])
            g[0], g[1], g[2], g[3] = g[0] + n, g[1] + 1, g[2] + n * float(avg), g[3] + n * (p[i + 10] / p[i] - 1) * 100
    return {k: {"n": n, "days": d, "avg": round(a / n, 1), "spx": round(s / n, 1)} for k, (n, d, a, s) in got.items()}


SCANS_SQL = """SELECT (timestamp AT TIME ZONE 'America/New_York')::date AS day, COUNT(*), AVG(forward_return_10d)
               FROM scanned_stocks
               WHERE pattern_type IS NOT NULL AND entry_price > 0 AND timestamp >= %s AND forward_return_10d IS NOT NULL AND fwd_rules >= 2
               GROUP BY 1"""


def _close_of(tickers, **kwargs) -> Dict[str, pd.Series]:
    df = yf.download(list(tickers), interval="1d", group_by="column", auto_adjust=False, threads=False, progress=False, **kwargs)
    if df is None or df.empty:
        return {}
    close = df["Close"]
    if isinstance(close, pd.Series):
        close = close.to_frame(list(tickers)[0])
    out = {t: daily(close[t]) for t in tickers if t in close.columns}
    return {t: s for t, s in out.items() if len(s)}


def build(get_conn, now=None) -> dict:
    """The payload. Raises without the S&P 500 / VIX history; a failure of the leaders or the scans leaves only that part empty."""
    got = {**_close_of(["^GSPC"], period="max"), **_close_of(["^VIX"], period="max")}
    if len(got.get("^GSPC", ())) < 10_000 or len(got.get("^VIX", ())) < 5_000:       # Yahoo sent a part: every count would be wrong
        raise RuntimeError(f"short history: S&P 500 {len(got.get('^GSPC', ()))} days, VIX {len(got.get('^VIX', ()))}")
    live, vix = got["^GSPC"], closed(got["^VIX"], now)
    spx = closed(live, now)
    data = {"day": spx.index[-1].date().isoformat(), "place": place_part(live), "bands": bands_part(spx, vix),
            **events_part(spx, vix), "leaders": None, "scans": None}
    try:
        data["leaders"] = leaders_part(_close_of(INDEXES + SECTORS, period="3mo"))
    except Exception as e:  # noqa: BLE001
        print(f"[warn] market state: leaders failed: {type(e).__name__}: {e}")
    try:
        conn = get_conn()                       # opened after the downloads (Neon)
        try:
            cur = conn.cursor()
            cur.execute(SCANS_SQL, (STATS_SINCE,))
            data["scans"] = scans_part(cur.fetchall(), spx, vix)
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 — before the scanner of v117 ran once there is no fwd_rules column
        print(f"[warn] market state: scans failed: {type(e).__name__}: {e}")
    return data


def update(get_conn) -> None:
    import econ_calendar as ec
    data = build(get_conn)
    ec.snap_save(get_conn, SNAP_KEY, data)
    print(f"market state: {data['day']}, events {[(e['kind'], e['day']) for e in data['events']]}, "
          f"bands {[(b['k'], b['dip5']) for b in data['bands']]}, scans {data['scans']}")
