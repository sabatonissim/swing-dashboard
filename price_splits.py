"""
Stock splits that Yahoo has not applied yet (v65, 18.11.2026).
=================================================================
Yahoo's daily prices are split-adjusted: after a 4-for-1 split every older price is divided by 4, so the chart has no
jump. But for a day or so after the split it can send the OLD prices with the split already marked: EMBJ split 4:1 on
17.11.2026, Yahoo still had 78.73 for 13.11 and 18.90 for 17.11, and the site showed EMBJ "-75.99%" in the movers, the
heatmap and the daily summary; the scanner saw the same false crash.

fix_unadjusted_splits(df) finds each day Yahoo marks a split on ("Stock Splits" column: 4.0 = 4-for-1, 0.1 = 1-for-10)
and looks at the prices around it. The last close before the split / the first price from that day is about the split
ratio -> the older rows were not adjusted yet: their prices are divided by the ratio and their volume multiplied by it.
About 1 -> Yahoo already adjusted them: nothing changes (dividing again would make a false jump the other way).

Used by the scanner (pipeline_a_scanner.py) and the API server (api_server.py), so the scan and the stock page agree.
Needs the "Stock Splits" column: Ticker.history() has it by default, yf.download only with actions=True.

v93 (16.12.2026) - a daily bar without its close: see fill_missing_close() at the end. install_close_fix() makes every
yfinance call of the process use it: call it once after `import yfinance`.
"""
import math
import re
from datetime import datetime, timezone

PRICE_COLUMNS = ("Open", "High", "Low", "Close", "Adj Close")
SPLIT_COLUMN = "Stock Splits"


def _first_valid(values):
    for v in values:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f) and f > 0:
            return f
    return None


def split_not_applied(prev_close: float, first_after: float, ratio: float) -> bool:
    """True when the jump between the two prices looks like the split itself (closer to the ratio than to no change)."""
    if not prev_close or not first_after or not ratio or ratio <= 0 or ratio == 1:
        return False
    jump = math.log(prev_close / first_after)
    return abs(jump - math.log(ratio)) < abs(jump)


def fix_unadjusted_splits(df):
    """The same DataFrame with the not-yet-adjusted rows corrected (a copy when anything changes). Never raises."""
    try:
        if df is None or len(df) < 2 or SPLIT_COLUMN not in df.columns or "Close" not in df.columns:
            return df
        splits = [(i, float(s)) for i, s in enumerate(df[SPLIT_COLUMN].tolist())
                  if s is not None and isinstance(s, (int, float)) and math.isfinite(s) and s > 0 and s != 1]
        if not splits:
            return df
        out = df.copy()
        cols = [c for c in PRICE_COLUMNS if c in out.columns]
        for i, ratio in splits:
            if i == 0:
                continue
            closes = out["Close"].tolist()
            prev = _first_valid(reversed(closes[:i]))
            after = []
            for j in range(i, len(out)):
                if "Open" in out.columns:
                    after.append(out["Open"].iloc[j])
                after.append(out["Close"].iloc[j])
            first = _first_valid(after)
            if not split_not_applied(prev, first, ratio):
                continue
            for c in cols:
                k = out.columns.get_loc(c)
                out.iloc[:i, k] = out.iloc[:i, k] / ratio
            if "Volume" in out.columns:
                out["Volume"] = out["Volume"].astype(float)
                k = out.columns.get_loc("Volume")
                out.iloc[:i, k] = out.iloc[:i, k] * ratio
            print(f"[info] split {ratio:g}:1 on {out.index[i]} not applied by Yahoo yet — older prices divided by {ratio:g}")
        return out
    except Exception as e:  # noqa: BLE001 — a failed correction must never stop a scan or a page
        print(f"[warn] split check skipped: {type(e).__name__}: {e}")
        return df

# ---------------------------------------------------------------- v93: a daily bar that Yahoo sends without its close
# 16.12.2026: from the night on, the daily bar of Tuesday 15.12 came with open, high and low and close = null, for every
# symbol. The bar was dropped as "no price", so the last session was Monday: the daily summary told Monday's fall on
# Wednesday, the ticker tape showed Monday's closes, and the stock page had no price. The same answer has the price in
# its "meta" (regularMarketPrice, its time and the change in % from the close before it).
CLOSE_RANGE_SLACK = 0.01      # a filled close must be inside the day's low-high, give or take 1%


def _bar_fits(quote, i, price):
    """True when `price` can be the close of bar i. The bar needs its low and high: without them it is not a session."""
    low, high = _first_valid([(quote.get("low") or [None] * (i + 1))[i]]), _first_valid([(quote.get("high") or [None] * (i + 1))[i]])
    return bool(low and high and low * (1 - CLOSE_RANGE_SLACK) <= price <= high * (1 + CLOSE_RANGE_SLACK))


# v106, 23.12.2026: the bar of Tuesday 22.12 came with nothing at all (open, high, low, close, volume = null), for every stock
# and index. The day was dropped and Wednesday's change was counted from Monday: the site showed the S&P 500 -0.16% (really
# +0.27%), chip stocks -4.3% (+0.1%), and the breadth 0 of 503. The close of such a day is known from the same answer (the
# price now and the day's change); its open, high and low are not, so the bar is flat at the close - never an invented range.
SAME_AS_BEFORE = 2e-5         # a "close" equal to the one before it: an empty row of a holiday, not a session


def _is_empty_bar(quote, i):
    return all(len(quote.get(k) or []) > i and quote[k][i] is None for k in ("open", "high", "low"))


def _own_day_known(quote, closes, stamps, meta, i, k, value, local_day):
    """Can bar i, which has no prices of its own, be filled with `value`? k = the bar of the market price."""
    if i == k:                          # the last session itself: its low and high are in the answer
        low, high = _first_valid([meta.get("regularMarketDayLow")]), _first_valid([meta.get("regularMarketDayHigh")])
        return bool(low and high and low <= value * (1 + CLOSE_RANGE_SLACK) and value <= high * (1 + CLOSE_RANGE_SLACK))
    before = _first_valid(reversed(closes[:i]))
    return bool(before and abs(value / before - 1) > SAME_AS_BEFORE and local_day(stamps[i]).weekday() < 5
                and _bar_fits(quote, k, _first_valid([meta.get("regularMarketPrice")])))


def fill_missing_close(result):
    """Fills, in place, the missing close of the bar of the last market day (= the market price) and of the bar before it
    (= that price without the day's change). `result` = chart.result[0] of Yahoo's chart answer. Returns how many closes
    were filled. Only daily bars; a price outside the bar's own range is not used. Never raises."""
    try:
        meta, stamps = result.get("meta") or {}, result.get("timestamp") or []
        if meta.get("dataGranularity") != "1d" or not stamps:
            return 0
        quote = result["indicators"]["quote"][0]
        closes = quote.get("close") or []
        price, at = _first_valid([meta.get("regularMarketPrice")]), meta.get("regularMarketTime")
        if len(closes) != len(stamps) or None not in closes[-3:] or not price or not at:
            return 0
        local_day = lambda ts: datetime.fromtimestamp(ts + (meta.get("gmtoffset") or 0), tz=timezone.utc).date()
        k = next((i for i in range(len(stamps) - 1, max(-1, len(stamps) - 4), -1) if local_day(stamps[i]) == local_day(at)), None)
        if k is None:
            return 0
        values = {k: price}
        pct = meta.get("regularMarketChangePercent")
        if k > 0 and isinstance(pct, (int, float)) and math.isfinite(pct) and pct > -99:
            values[k - 1] = round(price / (1 + pct / 100), 4)
        adj = ((result["indicators"].get("adjclose") or [{}])[0] or {}).get("adjclose")
        filled = 0
        for i, value in values.items():
            if closes[i] is None and _is_empty_bar(quote, i) and _own_day_known(quote, closes, stamps, meta, i, k, value, local_day):
                low, high = (meta.get("regularMarketDayLow"), meta.get("regularMarketDayHigh")) if i == k else (value, value)
                for name, v in (("open", value), ("low", low), ("high", high)):
                    quote[name][i] = v
            if closes[i] is None and _bar_fits(quote, i, value):
                closes[i] = value
                if adj and len(adj) == len(closes) and adj[i] is None:
                    adj[i] = value
                filled += 1
        return filled
    except Exception as e:  # noqa: BLE001 - the answer is used as it came
        print(f"[warn] missing close check skipped: {type(e).__name__}: {e}")
        return 0


_FILL_LOG = {"n": 0}


def install_close_fix():
    """Every daily history yfinance reads goes through fill_missing_close first (Ticker.history and download both call
    yfinance.utils.parse_quotes). True when it is in place. Safe to call more than once."""
    try:
        from yfinance import utils
        original = utils.parse_quotes
        if getattr(original, "fills_missing_close", False):
            return True

        def parse_quotes(data):
            if fill_missing_close(data):
                _FILL_LOG["n"] += 1
                if _FILL_LOG["n"] == 1:          # once a process, not once a stock
                    print(f"[info] Yahoo sent a daily bar without its close ({(data.get('meta') or {}).get('symbol')}): filled from the market price")
            return original(data)
        parse_quotes.fills_missing_close = True
        utils.parse_quotes = parse_quotes
        return True
    except Exception as e:  # noqa: BLE001 - another yfinance version: prices stay as Yahoo sends them
        print(f"[warn] the missing-close fix is not installed: {type(e).__name__}: {e}")
        return False


# ---------------------------------------------------------------- v102: a futures contract that was replaced
# 21.12.2026: the daily summary said "Nasdaq 100 futures rose 3.18%" (really +0.30%) and the S&P's 2.69% (+0.49%). ES=F and
# the like are not one contract: Yahoo's daily bars of ES=F had the December contract until it expired on Friday 18.12 (its
# last "close" is the settlement of Friday's OPEN, 7215.06) and the March contract from Monday (7408). Oil changes contract
# every month. A change is told only inside one contract: the one ES=F shows now, which its name tells ("... Mar 27").
FUTURES_ROOTS = {"ES=F": ("ES", "CME"), "NQ=F": ("NQ", "CME"), "CL=F": ("CL", "NYM"), "GC=F": ("GC", "CMX")}
_FUTURES_MONTHS = dict(zip(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), "FGHJKMNQUVXZ"))
_CONTRACT_NAME = re.compile(r"\b(" + "|".join(_FUTURES_MONTHS) + r")[a-z]*[ -]*(?:20)?(\d\d)\s*$")


def futures_contract(symbol, name):
    """("ES=F", "E-Mini S&P 500 Mar 27") -> "ESH27.CME", the contract itself. None when the name does not tell it."""
    root, m = FUTURES_ROOTS.get(symbol), _CONTRACT_NAME.search(name or "")
    return f"{root[0]}{_FUTURES_MONTHS[m.group(1)]}{m.group(2)}.{root[1]}" if root and m else None

# ---------------------------------------------------------------- v103: a stock that is being bought for cash
# 22.12.2026, the owner: "the scan gives me stocks like PTC and VRNS that do not really trade any more". Schneider Electric
# pays $205 in cash for PTC and Proofpoint $49.75 for VRNS: from the announcement the price sits just under the offer until
# the deal closes, its "support" always holds and its RS stays high, so it passed the scan every day. Measured on 621 stocks
# over two years (HISTORY 27.3קל): the usual day's range (high - low) of such a stock falls to 4-11% of what it was
# (PTC, VRNS, SYNA, BRZE, BILL, INSM, MOD, RYTM); no other stock went under 24% in any week, holidays included.
DEAL_WINDOW = 7              # trading days; the middle one counts, so 4 quiet days are enough
DEAL_MAX_RANGE_SHARE = 0.20  # of the stock's own busy day (the 75th percentile of its history, up to two years)
DEAL_MIN_BARS = 65


def price_pinned_by_deal(df):
    """True when the stock almost stopped moving next to its own past: the mark of an agreed cash buyout. A deal paid in
    shares is not caught (the price keeps moving with the buyer's), nor the first 3-4 days after the announcement."""
    try:
        if df is None or len(df) < DEAL_MIN_BARS:
            return False
        share = ((df["High"] - df["Low"]) / df["Close"]).dropna()
        if len(share) < DEAL_MIN_BARS:
            return False
        busy = float(share.quantile(0.75))
        return busy > 0 and float(share.tail(DEAL_WINDOW).median()) <= DEAL_MAX_RANGE_SHARE * busy
    except Exception as e:  # noqa: BLE001 - the check is an extra: without it the stock is scanned as before
        print(f"[warn] cash-deal check skipped: {type(e).__name__}: {e}")
        return False
