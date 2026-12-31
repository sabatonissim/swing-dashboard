"""The chart's levels, and the scan's two states: READY and HAPPENED (v120, the owner, 1.1.2027).

The owner went over 12 charts of one scan: every one was interesting, and nearly every one still needed one more move ("has to
break line 4, or bounce off line 2"). So a scan result can now be
  ready    - an uptrend, a strong stock, not stretched, a support close under the price, and a named resistance above it:
             "waits for a close above $178.54, support $170.50";
  broke    - a session CLOSED above that level (the move happened);
  bounced  - it is still waiting, and a session came down to the support and closed off it.
A close under the support takes it off. Only finished sessions count, never the price in the middle of the day.
Measured on 2019-2026 before it was built (HISTORY 27.3, the section of 1.1.2027): it finds the charts the owner looks for,
it is NOT proven to earn more than the average stock. The site states the levels as facts, never as an entry or a stop.

Pure functions: no network and no database. Used by pipeline_a_scanner.py (keeps the list, econ_snapshots 'setups') and by
api_server.py (the stock page draws the same lines). WITHOUT THIS FILE neither the server nor the scanner starts.
"""
from typing import List, Optional

import numpy as np
import pandas as pd

# the trendline rules (the same numbers as _TL_* in api_server.py and TRENDLINE_* in the scanner: a test compares them)
_TL_TOLERANCE = 0.005
_TL_TOUCH_TOL = 0.01
_TL_MIN_SPAN_BARS = 15
_TL_MIN_TOUCHES = 3
_TL_WICK_BARS = 3


def _find_swing_points(values, mode="low", span=2):
    """[(bar, value)]: a bar strictly higher/lower than each of its `span` neighbours on both sides. The scanner's twin is`n    find_swing_points (tests/test_core.py compares them)."""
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


def _fmt_date(ts) -> str:
    return pd.Timestamp(ts).strftime("%Y-%m-%d")


def _crossings(closes, lo: float, hi: float) -> int:
    """How many times the closes moved from one side of the band lo..hi to the other. A level the price keeps slicing
    through is not support or resistance (v55, owner on AVGO: lines drawn through the middle of months of chop)."""
    side = np.where(closes > hi, 1, np.where(closes < lo, -1, 0))
    side = side[side != 0]
    return int((side[1:] != side[:-1]).sum()) if len(side) > 1 else 0


_ZONE_MAX_WIDTH = 0.008     # a zone is at most 0.8% tall
_LEVEL_MIN_TESTS = 3
_LEVEL_MAX_DIST = 0.12       # like _ZONE_MAX_DIST
# crossed by the closes at most this many times per touch. Measured 21.12.2026: TXN ~$298 = 9 crossings / 5 touches
# (the owner's line), SNOW $279-285 = 7 / 4 (his line); TXN $285.58 = 19 / 6 (he called it wrong). AVGO's $339-343
# (9 / 6) passes too, but there the breakout line at $341.10 is drawn and keeps the place (_chart_marks).
_LEVEL_MAX_CROSS = 2
_FALLING_HIGHS_SPAN = 10     # a "high" for the two-point line = the highest high 10 sessions either side
_CHART_MAX_DIST = 0.12       # nothing further than this from the price is drawn (the headline pattern always is)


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
    if broken_falling_line(window, i1, i2):             # v120 (OLLI): already broken once; this is a flatter line over the break
        return None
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


_SAME_TOP = 0.03             # BTSG 31.12.2026: highs of $73.8 in July and $73.5 in November - the owner's own line


def broken_falling_line(window: pd.DataFrame, i1: int, last: int) -> Optional[dict]:
    """The steeper falling line from the SAME high (bar i1) that a close already broke, before the high at bar `last` was
    made - or None. OLLI 31.12.2026: the line from the 12.1 high through 14.12 broke on 28.12 (close $101.80 over
    $100.33); two days later the page drew a new, flatter line from the same high through the 28.12 high and called it
    "not broken yet". It had done so after every one of five breaks since October.
    -> {first, value (at the break), bar, slope, touches}: the most recent break."""
    highs = window["High"].values.astype(float)
    closes = window["Close"].values.astype(float)
    n = len(highs)
    v1 = highs[i1]
    if highs[last] >= v1 * (1 - _SAME_TOP):
        return None                                     # back at the old high: a top the stock keeps meeting, not a flatter line
    pts = [(i, v) for i, v in _find_swing_points(highs, mode="high") if i >= i1]
    if not any(i == i1 for i, _ in pts):
        pts.insert(0, (i1, float(v1)))
    best = None
    for i2, v2 in pts:
        if i2 - i1 < _TL_MIN_SPAN_BARS or i2 >= last or v2 >= v1:
            continue
        slope = (v2 - v1) / (i2 - i1)
        line = v1 + slope * (np.arange(i1, n) - i1)
        over = np.where(closes[i2 + 1:] > line[i2 + 1 - i1:])[0]
        if not len(over):
            continue
        b = i2 + 1 + int(over[0])                       # the first close over the line
        body = max(1, b - i1 - _TL_WICK_BARS)
        if float(((highs[i1:i1 + body] - line[:body]) / line[:body]).max()) > _TL_TOLERANCE:
            continue                                    # it was never a line of falling highs
        touches = [(i, v) for i, v in pts if i < b and abs(v / line[i - i1] - 1) <= _TL_TOUCH_TOL]
        if len(touches) < _TL_MIN_TOUCHES:
            continue
        if best is None or b > best["bar"]:
            best = {"first": i1, "first_val": float(v1), "bar": b, "slope": float(slope), "touches": touches}
    return best


def redrawn_falling_line(window: pd.DataFrame, fit: Optional[dict]) -> Optional[dict]:
    """For a falling line found by fit_trendline: the broken line it replaces (broken_falling_line), or None = a real one."""
    if not fit or not fit.get("touches"):
        return None
    return broken_falling_line(window, fit["first_idx"], fit["touches"][-1][0])


# ------------------------------------------------------------------
# READY: which stock, which level, which support
# ------------------------------------------------------------------
READY_MIN_RS = 80
READY_MAX_ATR_OVER_MA50 = 3.0     # further above the 50-day average = stretched (RBRK on 31.12.2026: 5.6)
READY_MAX_ATR_TO_SUPPORT = 1.5
READY_NO_REPORT_DAYS = 7
READY_RANGE_BARS = 20             # with no line or zone nearer, the level is the highest price of the last 20 sessions
READY_MAX_LEVEL_DIST = 0.12       # a level further than this is not "the next move"
WAIT_BARS = 20                    # sessions a stock may wait
BREAK_ATR = 0.5                   # a close this far (in ATR) under the support ends it
BOUNCE_ATR = 0.25                 # the low came within this of the support
BOUNCE_CLOSE_POS = 0.4            # ...and the close is at least this far up the day's range (= the scanner's bounce rule)
SHOW_BROKE_BARS = 5               # sessions a stock that made the move stays marked
VOLUME_PCT = 20.0                 # "on volume" = this much over the 20-day average


def atr14(hist: pd.DataFrame) -> Optional[float]:
    h, l, c = (hist[k].values.astype(float) for k in ("High", "Low", "Close"))
    if len(c) < 16:
        return None
    tr = np.maximum(h[1:] - l[1:], np.maximum(abs(h[1:] - c[:-1]), abs(l[1:] - c[:-1])))
    v = float(tr[-14:].mean())
    return v if v > 0 else None


def not_stretched(hist: pd.DataFrame, atr: Optional[float] = None) -> bool:
    atr = atr or atr14(hist)
    if not atr or len(hist) < 60:
        return False
    c = hist["Close"].values.astype(float)
    return 0 <= (c[-1] - c[-50:].mean()) / atr <= READY_MAX_ATR_OVER_MA50


def find_ready(hist: pd.DataFrame, rising: Optional[dict] = None, falling: Optional[dict] = None,
               swing_support: Optional[float] = None, atr: Optional[float] = None) -> Optional[dict]:
    """The level a stock waits for and the support under it, from its finished daily bars, or None. rising / falling = the
    lines of fit_trendline on the last 250 bars; swing_support = the nearest swing low (compute_support_resistance); atr = the
    scanner's. The caller checks the trend stage, the RS rating and the report date.
    The level is the nearest of: an unbroken falling line, the top of a resistance zone, the top of the last 20 sessions. No
    level within READY_MAX_LEVEL_DIST = kind "open", level None: it sits on its support with nothing close above (KYMR, DOCU
    on 31.12.2026, the two the owner would already look at)."""
    atr = atr or atr14(hist)
    if not not_stretched(hist, atr):
        return None
    window = hist.tail(250)
    close = float(window["Close"].iloc[-1])
    n = len(window)
    zones = _key_levels(window)

    ups = [{"level": float(window["High"].iloc[-READY_RANGE_BARS:].max()), "slope": 0.0, "kind": "range"}]
    ups += [{"level": float(z["hi"]), "slope": 0.0, "kind": "zone"} for z in zones if z["lo"] > close]
    fh = _falling_highs_line(window)
    if fh:
        (_, v0), (_, v1) = fh["points"]
        k = [i for i, d in enumerate(window.index) if _fmt_date(d) == fh["points"][0][0]][0]
        ups.append({"level": float(v1), "slope": (v1 - v0) / max(n - 1 - k, 1), "kind": "falling"})
    if falling and falling["value_today"] > close and not redrawn_falling_line(window, falling):
        ups.append({"level": float(falling["value_today"]), "slope": float(falling["slope"]), "kind": "falling"})
    ups = [u for u in ups if close < u["level"] <= close * (1 + READY_MAX_LEVEL_DIST)]
    up = min(ups, key=lambda u: u["level"]) if ups else {"level": None, "slope": 0.0, "kind": "open"}

    downs = [{"support": float(z["lo"]), "s_slope": 0.0, "s_kind": "zone"} for z in zones if z["lo"] <= close]
    if rising and 0 < rising["value_today"] <= close:
        downs.append({"support": float(rising["value_today"]), "s_slope": float(rising["slope"]), "s_kind": "rising"})
    if len(hist) >= 150:
        ma = float(hist["Close"].iloc[-150:].mean())
        if ma <= close:
            downs.append({"support": ma, "s_slope": 0.0, "s_kind": "ma150"})
    if swing_support and swing_support <= close:
        downs.append({"support": float(swing_support), "s_slope": 0.0, "s_kind": "low"})
    downs = [d for d in downs if (close - d["support"]) / atr <= READY_MAX_ATR_TO_SUPPORT]
    if not downs:
        return None
    down = max(downs, key=lambda d: d["support"])
    return {"since": _fmt_date(window.index[-1]), "level": round(up["level"], 2) if up["level"] else None, "slope": round(up["slope"], 4), "kind": up["kind"],
            "support": round(down["support"], 2), "s_slope": round(down["s_slope"], 4), "s_kind": down["s_kind"], "atr": round(atr, 3)}


# ------------------------------------------------------------------
# what happened since
# ------------------------------------------------------------------
def follow(row: dict, hist: pd.DataFrame, split: float = 1.0) -> Optional[dict]:
    """The state of a ready stock after the finished bars of `hist`, always worked out again from the day it was found (so
    a price Yahoo corrected later corrects the state too). split = shares today per share on that day. None = that day is
    not in hist. -> {state: ready / broke / broke_down / expired, bars, day, close, level, support, happened, volume_pct,
    bounced}; level and support are today's values (a sloping line moves)."""
    days = [_fmt_date(d) for d in hist.index]
    if row["since"] not in days:
        return None
    k0 = days.index(row["since"])
    h, l, c, v = (hist[k].values.astype(float) for k in ("High", "Low", "Close", "Volume"))
    f = 1.0 / split if split and split > 0 else 1.0
    atr = row["atr"] * f
    out = {"state": "ready", "happened": None, "volume_pct": None, "bounced": None}
    level = support = None
    end = len(c) - 1
    for k in range(k0, len(c)):
        level = (row["level"] + row["slope"] * (k - k0)) * f if row.get("level") else None
        support = (row["support"] + row["s_slope"] * (k - k0)) * f
        if k == k0 or not np.isfinite(c[k]):
            continue
        if level is not None and c[k] > level:
            avg = v[max(0, k - 20):k].mean() if k else 0
            out.update(state="broke", happened=days[k], volume_pct=round((v[k] / avg - 1) * 100) if avg > 0 else None)
            end = k
            break
        if c[k] < support - BREAK_ATR * atr:
            out.update(state="broke_down", happened=days[k])
            end = k
            break
        rng = h[k] - l[k]
        if l[k] <= support + BOUNCE_ATR * atr and c[k] > support and c[k] > c[k - 1] and rng > 0 and (c[k] - l[k]) / rng >= BOUNCE_CLOSE_POS:
            out["bounced"] = days[k]
        if k - k0 >= WAIT_BARS:
            out.update(state="expired", happened=days[k])
            end = k
            break
    out.update(bars=len(c) - 1 - end if out["happened"] else end - k0, day=days[-1], close=round(float(c[-1]), 2),
               level=round(float(level), 2) if level is not None else None, support=round(float(support), 2))
    return out


def shown(state: Optional[dict]) -> bool:
    """Is it still on the site: waiting, or made the move in the last SHOW_BROKE_BARS sessions."""
    return bool(state) and (state["state"] == "ready" or (state["state"] == "broke" and state["bars"] < SHOW_BROKE_BARS))


def merge_setups(old: List[dict], found: List[dict]) -> List[dict]:
    """The stored rows still shown + the ones found now. A stock already waiting keeps its first day and level (a level that
    moves every day is one nobody can follow); one that broke out stays that until it leaves the list."""
    have = {r["ticker"] for r in old}
    return old + [r for r in found if r["ticker"] not in have]
