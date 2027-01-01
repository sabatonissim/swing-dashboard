"""AI daily digest — ONE summary per DAY, written again as the day's news arrives.

How it works (v37, 6.11.2026; the day the S&P 500 fell 4.36% its digest opened with "technology and earnings dominated" and
listed Philippine inflation next to it. The model had no market numbers, and got 80 of 1,564 headlines picked at even
spacing, two thirds of them small-company earnings):
  * The "day" is a calendar day in DIGEST_TZ (default America/New_York = the US market day; change with the
    DIGEST_TZ variable, e.g. Asia/Jerusalem).
  * market_facts(): the real numbers of the session (indices, VIX, oil, how many stocks rose and fell, the big movers).
    They go to the model and into the payload, and the site shows them as they are, not through the AI.
  * rank_items(): the same story from many outlets becomes one item, and items are ranked for a US-market reader.
    Only the titles of the whole day are read from the database, then the details of those chosen.
  * Every update is written from the whole day. On an extreme day the overview must open with the move and its number.
  * v94 (owner, 16.12.2026): on a trading day it is written at fixed times (update_points): just before the open, every half
    hour while the market trades, right after the close, again when the close's own numbers are in, and at 18:00 with the
    evening's results. At night and on days off: every AI_DIGEST_MIN_HOURS (3) with new headlines.
  * When the day ends, one last update closes it ("final") and it stays in the history table, so earlier days
    can be read later (api_server.py -> /api/daily-digest?day=YYYY-MM-DD and /api/daily-digest/days).

Runs at the end of pipeline_b (GitHub Actions) — NEVER per website visit. The website only READS the stored result.

Safe by design:
  * no LLM_API_KEY            -> does nothing (the site keeps the rule-based digest)
  * AI call fails / bad JSON  -> nothing is saved, the previous digest stays, pipeline_b is unaffected
  * facts only                -> the model sees ONLY the numbered headlines and the market numbers. Every topic must cite
                                 sources, every number must appear in what it was given, and a rejected answer goes back
                                 to it with the reason. Output that reads like investment advice is rejected.
  * English first, then the model writes the Hebrew; if that fails, the project's free translator (passed in by the caller).

Manual:  python ai_digest.py --force                   (write today's digest now)
         python ai_digest.py --force --day 2026-11-05  (write one earlier day again)
         python ai_digest.py                           (normal update, same as the pipeline does)
         python ai_digest.py --backfill 7              (create summaries for the last 7 days that have none)
         python ai_digest.py --probe                   (which AI models work for my key right now?)
"""
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

import llm_provider
from news_links import is_unwanted_headline, LOCAL_RE, GLOBAL_RE
from news_links import is_advice_outlet, FOREIGN_INDEX_RE          # v51
import news_links as _nl                                             # v78: headline_score
from price_splits import fill_missing_close, install_close_fix       # v93: a daily bar Yahoo sends without its close
from price_splits import FUTURES_ROOTS, futures_contract             # v102: a futures change inside one contract
from translation_fixes import fix_he

MAX_ITEMS = 70          # stories sent to the model
MAX_EARNINGS = 15       # of them, about one company's results
MIN_ITEMS = 5           # a day needs at least this many headlines before its first digest
MIN_NEW = 5             # a normal update needs at least this many new headlines
MAX_TOPICS = 5
BODY_CHARS = 240
MAX_SOURCES = 4
KEEP_DAYS = 90
CLOSE_LOOKBACK_DAYS = 3  # past days that are still closed with one last AI update (older ones are just marked final)
ATTEMPTS = 3            # a rejected answer goes back to the model with the reason, this many times in all
UPDATE_BUDGET_SEC = 480  # one update (the news job stops at 20 minutes and has done its own work by then)
# v37c: a larger model only for this text, read by everyone. The other jobs make dozens of requests a run and keep LLM_MODELS.
DIGEST_CALL_TIMEOUT_SEC, DIGEST_CALL_BUDGET_SEC = "120", "240"
BIG_CAP = 50e9          # "large company" for the movers
MOVERS_SHOWN = 5
# How big the session was. Extreme: the overview must open with it. Fixed rule, the same one data_health.py checks.
EXTREME_SP500, EXTREME_NASDAQ = 2.0, 2.5
NOTABLE_SP500, NOTABLE_NASDAQ = 1.0, 1.5

_ET = ZoneInfo("America/New_York")
PRE_OPEN_POINT = dtime(9, 10)                # the news run of 09:15 (scheduler.py "news_preopen") writes it; on the site by ~09:22
CLOSE_FIRST_MIN, CLOSE_FULL_MIN = 5, 20      # after the close: the first summary, and the one with the close's own breadth and movers
EVENING_POINT = dtime(18, 0)                 # most of the evening's company results are in

MARKET_SYMBOLS = [("^GSPC", "S&P 500", "S&P 500"), ("^IXIC", "Nasdaq", 'נאסד"ק'), ("^DJI", "Dow Jones", "דאו ג'ונס"),
                  ("^SOX", "Chip stocks (SOX)", "מניות השבבים (SOX)"), ("^VIX", "VIX", "VIX"),
                  ("CL=F", "Oil (WTI)", "נפט (WTI)"), ("GC=F", "Gold", "זהב"),
                  ("^TNX", "10-year Treasury yield", "תשואת אג\"ח ל-10 שנים"), ("BTC-USD", "Bitcoin", "ביטקוין")]


# ------------------------------------------------------------------ the "day"
def _tz():
    name = (os.environ.get("DIGEST_TZ") or "").strip() or "America/New_York"
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001
        return ZoneInfo("America/New_York")


def today_local(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(_tz()).date()


def day_bounds(day):
    """[start, end) of a calendar day in DIGEST_TZ, as UTC datetimes."""
    tz = _tz()
    start = datetime.combine(day, dtime.min, tzinfo=tz)
    end = datetime.combine(day + timedelta(days=1), dtime.min, tzinfo=tz)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


# ------------------------------------------------------------------ the market's own numbers
def bars_from_chart(data):
    """[(UTC date, close)] from Yahoo's chart answer: one bar a date, in order, without an empty last bar."""
    r = data["chart"]["result"][0]
    bars = {}
    for ts, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]):
        if c is not None:
            bars[datetime.fromtimestamp(ts, tz=timezone.utc).date()] = float(c)
    return sorted(bars.items())


def ohlc_from_chart(data):
    """v79: {UTC date: (open, high, low, close)} from Yahoo's chart answer; bars with a missing price are left out."""
    r = data["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    out = {}
    for ts, o, h, l, c in zip(r["timestamp"], q.get("open") or [], q.get("high") or [], q.get("low") or [], q.get("close") or []):
        if None not in (o, h, l, c):
            out[datetime.fromtimestamp(ts, tz=timezone.utc).date()] = (float(o), float(h), float(l), float(c))
    return out


_OHLC = {}      # v79: symbol -> {date: (open, high, low, close)} of the last _history() answer (the session's path)
_YAHOO_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0 Safari/537.36"}


def _chart(symbol):
    """Yahoo's chart answer: the daily bars of the last month."""
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol, safe='')}", params={"range": "1mo", "interval": "1d"},
                     headers=_YAHOO_HEADERS, timeout=20)
    r.raise_for_status()
    data = r.json()
    fill_missing_close(data["chart"]["result"][0])     # v93: the last day without its close
    return data


def _futures_history(symbol):
    """v102: the daily closes of the contract that `symbol` shows now, never of two contracts (price_splits.futures_contract).
    Raises when the contract is not known: the callers leave the number out, a wrong one is worse."""
    name = (_chart(symbol)["chart"]["result"][0].get("meta") or {}).get("shortName")
    contract = futures_contract(symbol, name)
    if not contract:
        raise RuntimeError(f"the contract is not known from the name {name!r}")
    data = _chart(contract)
    _OHLC[symbol] = ohlc_from_chart(data)
    return bars_from_chart(data)


def _history(symbol):
    """[(date, close)] of the last month. v37e: the chart answer itself first: for Bitcoin, yfinance's history gave Thursday's
    -5.55% as Friday's move (the real one: -0.26%). yfinance only if that fails, as the jobs in GitHub Actions already call it.
    v79: the open, high and low of each day are kept in _OHLC (how the day went, not only where it ended)."""
    if symbol in FUTURES_ROOTS:
        return _futures_history(symbol)
    try:
        data = _chart(symbol)
        bars = bars_from_chart(data)
        if len(bars) >= 2:
            try:
                _OHLC[symbol] = ohlc_from_chart(data)
            except Exception:  # noqa: BLE001 — the closes are what matters; the path is extra
                _OHLC.pop(symbol, None)
            return bars
    except Exception as e:  # noqa: BLE001
        print(f"[warn] {symbol}: chart answer failed ({type(e).__name__}), using yfinance")
    import yfinance as yf
    install_close_fix()
    h = yf.Ticker(symbol).history(period="1mo", interval="1d", auto_adjust=False)
    _OHLC[symbol] = {i.date(): (float(o), float(hi), float(lo), float(c))
                     for i, o, hi, lo, c in zip(h.index, h["Open"], h["High"], h["Low"], h["Close"]) if c == c and o == o}
    return [(i.date(), float(c)) for i, c in zip(h.index, h["Close"]) if c == c]


def _intraday(symbol):
    """v79: [(New York time, price)] of the last 5 days in 15-minute bars, before the open and after the close included."""
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol, safe='')}",
                     params={"range": "5d", "interval": "15m", "includePrePost": "true"}, headers=_YAHOO_HEADERS, timeout=20)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    return [(datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(_ET), float(c))
            for ts, c in zip(res.get("timestamp") or [], res["indicators"]["quote"][0].get("close") or []) if c is not None]


# ------------------------------------------------------------------ v79: how the session went (owner, 26.11.2026)
# 25.11.2026: the S&P 500 opened 1.96% lower, was down 3.21%, and closed 0.25% lower (+1.74% from its open; the Nasdaq +2.78%).
# The digest said "the S&P 500 fell 0.25%" and nothing about the turn. The day's open/low/high now go to the model, and a day
# whose index moved at least the "notable" size from its open, after being that far the other way, is a turnaround it must tell.
SHAPE_INDICES = (("^GSPC", NOTABLE_SP500), ("^IXIC", NOTABLE_NASDAQ))


def session_path(prev_close, bar):
    """Where the index opened, its low and high, and where it is now / closed, in % from the previous close; and from its open."""
    o, h, l, c = bar
    pct = lambda x: round((x / prev_close - 1) * 100, 2)
    return {"open_pct": pct(o), "low_pct": pct(l), "high_pct": pct(h), "close_pct": pct(c), "from_open_pct": round((c / o - 1) * 100, 2)}


def day_shape(paths):
    """rebound (fell hard, came back) / fade (rose hard, gave it back) / None. paths: {symbol: session_path}."""
    for symbol, size in SHAPE_INDICES:
        p = paths.get(symbol)
        if not p:
            continue
        if p["from_open_pct"] >= size and p["low_pct"] <= -size:
            return "rebound"
        if p["from_open_pct"] <= -size and p["high_pct"] >= size:
            return "fade"
    return None


def shape_index(market):
    """The path of the index that made the day a turnaround (the S&P 500 first)."""
    paths = {p["symbol"]: p for p in market.get("path") or []}
    for symbol, size in SHAPE_INDICES:
        p = paths.get(symbol)
        if p and day_shape({symbol: p}) == market.get("shape"):
            return p
    return None


_TOLD_REBOUND = re.compile(r"\b(?:recover\w*|rebound\w*|bounc\w*|pared|erased|came back|clawed|reversed?|reversal|turn(?:ed|ing)? "
                           r"(?:higher|positive|up)|turnaround|off (?:its|the) lows?|from (?:its|their|the|session|the day's) lows?)\b", re.I)
_TOLD_FADE = re.compile(r"\b(?:gave (?:up|back)|giving (?:up|back)|fad\w+|reversed?|reversal|erased|turn(?:ed|ing)? (?:lower|negative|down)|"
                        r"turnaround|off (?:its|the) highs?|from (?:its|their|the|session|the day's) highs?)\b", re.I)


def tells_shape(text, market):
    """On a turnaround day: does the text tell the turn (the fall and the recovery, or the rise and the fade)?"""
    shape = (market or {}).get("shape")
    if not shape:
        return True
    return bool((_TOLD_REBOUND if shape == "rebound" else _TOLD_FADE).search(text or ""))


def _shape_lead(market):
    """'The S&P 500 fell as much as 3.21% during the session and recovered to close 0.25% lower.'"""
    p = shape_index(market)
    if not p:
        return ""
    end = "is now" if market.get("intraday") else "closed"
    where = "higher" if p["close_pct"] > 0 else "lower"
    if market["shape"] == "rebound":
        return (f"The {p['name_en']} fell as much as {abs(p['low_pct']):.2f}% during the session and then recovered: it {end} "
                f"{abs(p['close_pct']):.2f}% {where}, {p['from_open_pct']:.2f}% above its open.")
    return (f"The {p['name_en']} rose as much as {p['high_pct']:.2f}% during the session and then gave it back: it {end} "
            f"{abs(p['close_pct']):.2f}% {where}, {abs(p['from_open_pct']):.2f}% below its open.")


# ------------------------------------------------------------------ v79: before the open (owner: "the morning summary only told yesterday")
FUTURES = (("ES=F", "S&P 500 futures", "חוזי S&P 500"), ("NQ=F", "Nasdaq 100 futures", 'חוזי נאסד"ק 100'))
CALENDAR_SNAPSHOTS = "list-21-14"      # the economic calendar the server keeps (econ_calendar.build_calendar's default)


def futures_now(day):
    """US index futures now against their last settlement. Futures trade through the night: the bar of `day` is the price now."""
    out = []
    for symbol, en, he in FUTURES:
        try:
            bars = _history(symbol)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] {symbol}: {type(e).__name__}: {e}")
            continue
        if len(bars) >= 2 and bars[-1][0] == day and bars[-2][1]:
            out.append({"symbol": symbol, "name_en": en, "name_he": he, "change_pct": round((bars[-1][1] / bars[-2][1] - 1) * 100, 2)})
    return out


def events_of_day(conn, day, now=None):
    """The day's US data from the calendar the server stored (econ_snapshots): the list, and this month's view if someone opened
    it. The database picks the rows, so a few hundred bytes come back. [] when there is no recent copy.
    v95: `released` = its time has passed. 16.12.2026, 09:21: "retail sales will be published at 08:30" - the stored calendar is
    built when someone opens it, so it did not have the result yet; the result is taken from the stored series."""
    cur = conn.cursor()
    try:
        cur.execute("""SELECT DISTINCT ON (e->>'id') e->>'time_et', e->>'name_en', e->>'name_he', e->>'impact', e->>'actual',
                              e->>'forecast', e->>'previous', e->>'type'
                       FROM econ_snapshots s, json_array_elements(s.payload::json->'events') e
                       WHERE s.skey IN (%s, %s) AND s.updated_at > NOW() - INTERVAL '3 days'
                         AND e->>'date_et' = %s AND e->>'impact' IN ('high', 'medium')
                       ORDER BY e->>'id', s.updated_at DESC""",
                    (CALENDAR_SNAPSHOTS, f"month-{day.year:04d}-{day.month:02d}", day.isoformat()))
        rows = cur.fetchall()
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print(f"[ai_digest] no calendar for the morning ({type(e).__name__}: {e})")
        rows = []
    finally:
        cur.close()
    out = [{"time_et": r[0] or "", "name_en": r[1] or "", "name_he": r[2] or "", "impact": r[3], "actual": r[4],
            "forecast": r[5], "previous": r[6], "type": r[7]} for r in rows if r[1]]
    et = (now or datetime.now(timezone.utc)).astimezone(_ET)
    for e in out:
        e["released"] = bool(e["actual"]) or et.date() > day or (et.date() == day and bool(e["time_et"]) and e["time_et"] <= et.strftime("%H:%M"))
        if e["released"] and not e["actual"]:
            e.update(_stored_result(conn, e["type"], day))
    return sorted(out, key=lambda e: e["time_et"])


def _stored_result(conn, etype, day):
    """v95: {"actual", "previous"} of a release of `day` from the series econ_refresh.py stores every half hour in the morning.
    {} when the series does not have the new number yet, or the event has no free source (ISM, UMich)."""
    cur = conn.cursor()
    try:
        import econ_calendar as ec
        spec = (ec.CATALOG.get(etype) or {}).get("fred")
        if not spec:
            return {}
        cur.execute("""SELECT (SELECT period FROM econ_events WHERE event_key = %s), (SELECT payload FROM econ_snapshots WHERE skey = %s)""",
                    (f"{etype}-{day.isoformat()}", f"series-{spec['series']}"))
        period, payload = cur.fetchone() or (None, None)
        if not payload:
            return {}
        got = ec.actual_from_rows(etype, day, period, [(date.fromisoformat(d), float(v)) for d, v in json.loads(payload)]) or {}
        return {k: v for k, v in got.items() if v}
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print(f"[ai_digest] no stored result for {etype} ({type(e).__name__}: {e})")
        return {}
    finally:
        cur.close()


# ------------------------------------------------------------------ v110: the week ahead, on a weekend
# The owner, 27.12.2026, liked that Sunday's summary closed the week and told the next one. That depended on the day's headlines:
# on 19.12 nothing was ahead, and on 26.12 "Fed minutes show inflation..." told minutes due on 30.12 as published. Now the real
# calendar is given. The model may use it; an answer without it is not rejected.
WEEK_AHEAD_CAP = 50e9
WEEK_AHEAD_REPORTS = 8
FED_MINUTES_AFTER_DAYS = 21        # the Fed publishes the minutes three weeks after the decision, at 14:00


def coming_week(day):
    """Monday to Friday after a Saturday or a Sunday."""
    monday = day + timedelta(days=7 - day.weekday())
    return [monday + timedelta(days=i) for i in range(5)]


def fed_minutes_in(days, decisions):
    """The day of `days` on which the Fed's minutes come out, or None. decisions = econ_calendar.FOMC_DECISIONS."""
    out = {date.fromisoformat(d) + timedelta(days=FED_MINUTES_AFTER_DAYS) for d, tentative in decisions if not tentative}
    return next((d for d in days if d in out), None)


def week_ahead(conn, day):
    """{"from", "to", "closed", "events", "reports"} of the coming week: the stored calendar, the Fed's minutes, the reports of
    the largest companies, and the days without trading. Two small reads (under ~3 KB). A part that fails is left out."""
    days = coming_week(day)
    first, last = days[0], days[-1]
    events, reports = [], []
    cur = conn.cursor()
    try:
        months = sorted({f"month-{d.year:04d}-{d.month:02d}" for d in days})
        cur.execute("""SELECT DISTINCT ON (e->>'id') e->>'date_et', e->>'time_et', e->>'name_en', e->>'type', e->>'estimated'
                       FROM econ_snapshots s, json_array_elements(s.payload::json->'events') e
                       WHERE s.skey = ANY(%s) AND s.updated_at > NOW() - INTERVAL '3 days'
                         AND e->>'date_et' BETWEEN %s AND %s AND e->>'impact' IN ('high', 'medium')
                       ORDER BY e->>'id', s.updated_at DESC""",
                    ([CALENDAR_SNAPSHOTS] + months, first.isoformat(), last.isoformat()))
        events = [{"date": r[0], "time_et": r[1] or "", "name_en": r[2], "type": r[3], "estimated": r[4] == "true"}
                  for r in cur.fetchall() if r[0] and r[2]]
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print(f"[ai_digest] no calendar for the week ahead ({type(e).__name__}: {e})")
    try:
        cur.execute("""SELECT ticker, company_name, report_date, COALESCE(session, 'unknown') FROM earnings_calendar
                       WHERE report_date BETWEEN %s AND %s AND market_cap >= %s ORDER BY market_cap DESC LIMIT %s""",
                    (first, last, WEEK_AHEAD_CAP, WEEK_AHEAD_REPORTS))
        reports = [{"ticker": r[0], "name": short_name(r[1], r[0]), "date": r[2].isoformat(), "session": r[3]} for r in cur.fetchall()]
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print(f"[ai_digest] no reports for the week ahead ({type(e).__name__}: {e})")
    finally:
        cur.close()
    try:
        import econ_calendar as ec
        minutes = fed_minutes_in(days, ec.FOMC_DECISIONS)
        if minutes:
            events.append({"date": minutes.isoformat(), "time_et": "14:00", "name_en": "Minutes of the Fed's last meeting", "type": "fed_minutes",
                           "estimated": False})
    except Exception as e:  # noqa: BLE001
        print(f"[ai_digest] the Fed's minutes not checked ({type(e).__name__}: {e})")
    return {"from": first.isoformat(), "to": last.isoformat(), "closed": [d.isoformat() for d in days if d in nyse_holidays(d.year)],
            "events": sorted(events, key=lambda e: (e["date"], e["time_et"])), "reports": sorted(reports, key=lambda r: r["date"])}


def _week_ahead_lines(market):
    wa = market.get("week_ahead") or {}
    events, reports, closed = wa.get("events") or [], wa.get("reports") or [], wa.get("closed") or []
    if not (events or reports or closed):
        return []
    lines = [f"THE COMING WEEK ({_weekday(wa['from'])} {wa['from']} to {_weekday(wa['to'])} {wa['to']}), from the official calendars:"]
    fixed = [e for e in events if not e["estimated"]]
    if fixed:
        lines.append("Scheduled (New York time): " + "; ".join(f"{_weekday(e['date'])} {e['time_et']} {e['name_en']}" for e in fixed))
    loose = [e["name_en"] for e in events if e["estimated"]]
    if loose:
        lines.append("Expected in that week, the day is not confirmed (do not name a day): " + "; ".join(loose))
    if reports:
        when = {"bmo": " before the open", "amc": " after the close"}
        lines.append("Large companies due to report: " + "; ".join(
            f"{r['name']} ({r['ticker']}) {_weekday(r['date'])}{when.get(r['session'], '')}" for r in reports))
    if closed:
        lines.append("No US trading, market holiday: " + ", ".join(_weekday(d) for d in closed))
    lines.append("NONE of these has happened yet: never tell them as published, also when a headline sounds like it. The last sentence of "
                 "the overview may name the one or two that matter most for US stocks, as 'in the coming week'. Do not list them all, "
                 "do not say what they will show, and leave them out if none matters. A topic about the coming week needs an item that tells it.")
    return lines


_MINUTES_TOLD = re.compile(r"\bminutes\b.{0,60}?\b(?:show(?:s|ed|ing)?|reveal(?:s|ed)?|provid(?:es?|ed|ing)|said|says|signal(?:s|ed|ing)?|"
                           r"indicat(?:es?|ed)|confirm(?:s|ed)?|were (?:released|published)|gave)\b", re.I)
_MINUTES_AHEAD = re.compile(r"\b(?:will|due|coming|ahead|upcoming|await\w*|expected|scheduled|may|could|next|to be|focus|watch\w*)\b", re.I)


def minutes_told_early(text, market):
    """The first sentence that tells the Fed's minutes as published, on a weekend before they come out (26.12.2026)."""
    if not any(e["type"] == "fed_minutes" for e in ((market or {}).get("week_ahead") or {}).get("events") or []):
        return None
    return next((s for s in re.split(r"(?<=[.!?])\s+", text or "")
                 if re.search(r"\b(?:Fed|FOMC|Federal Reserve)\b", s) and _MINUTES_TOLD.search(s) and not _MINUTES_AHEAD.search(s)), None)


# ------------------------------------------------------------------ v79: the day's notable earnings (data, not the AI)
EARN_MIN_CAP = 10e9
EARN_SHOWN = 6
REV_MCAP_MAX = 10       # revenue above 10x the market cap is in another currency: TWIN of api_server._REV_MCAP_MAX
_NAME_TAIL = re.compile(r",?\s+(?:inc\.?|incorporated|corp\.?|corporation|company|co\.|plc|ltd\.?|limited|n\.v\.|s\.a\.|holdings?|group)\s*$", re.I)


def prev_session(day):
    d = day - timedelta(days=1)
    while d.weekday() >= 5 or d in nyse_holidays(d.year):
        d -= timedelta(days=1)
    return d


def short_name(name, ticker):
    name = (name or "").strip()
    for _ in range(2):
        name = _NAME_TAIL.sub("", name).strip().rstrip(",&").strip()
    return name or ticker


def report_row(r):
    """One earnings_calendar row as the digest shows it. Revenue surprise only when both numbers are usable (as the calendar)."""
    ticker, rd, session, cap, name, eps, eps_est, eps_surp, rev, rev_est, rev_surp = r
    usable = lambda v: v is not None and v > 0 and not (cap and v > REV_MCAP_MAX * cap)
    out = {"ticker": ticker, "name": short_name(name, ticker), "report_date": rd.isoformat(), "session": session or "unknown",
           "market_cap": cap, "eps": round(eps, 2) if eps is not None else None,
           "eps_estimate": round(eps_est, 2) if eps_est is not None and eps is not None else None,
           "eps_surprise_pct": round(eps_surp, 1) if eps_surp is not None and eps is not None and eps_est is not None else None,
           "revenue_surprise_pct": round(rev_surp, 1) if rev_surp is not None and usable(rev) and usable(rev_est) else None}
    return out


def earnings_rows(conn, day):
    """Reports with results of companies of $10B+ whose shares react on `day`: before the open (or at an unknown time) on `day`,
    and after the close of the session before it; and the ones after `day`'s close. ~40 short rows at most."""
    prev = prev_session(day)
    cur = conn.cursor()
    try:
        cur.execute("""SELECT ticker, report_date, COALESCE(session, 'unknown'), market_cap, company_name, eps_actual, eps_estimate,
                              surprise_pct, revenue_actual, revenue_estimate, revenue_surprise_pct
                       FROM earnings_calendar
                       WHERE market_cap >= %s AND (eps_actual IS NOT NULL OR revenue_actual IS NOT NULL)
                         AND (report_date = %s OR (report_date = %s AND session = 'amc'))
                       ORDER BY market_cap DESC LIMIT 40""", (EARN_MIN_CAP, day, prev))
        rows = cur.fetchall()
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print(f"[ai_digest] no earnings for the digest ({type(e).__name__}: {e})")
        rows = []
    finally:
        cur.close()
    reacted, tonight = [], []
    for r in rows:
        row = report_row(r)
        (tonight if r[1] == day and row["session"] == "amc" else reacted).append(row)
    return {"reacted": reacted, "tonight": tonight}


def reaction(closes, intra, base_day, react_day, now_et):
    """The shares against the last close before the report: on the day of the reaction (so far / at the close), or before the
    open / after the close when that day has not traded yet. None when there is no price to say it with."""
    base = dict(closes).get(base_day)
    if not base:
        return None
    pct = lambda x: round((x / base - 1) * 100, 2)
    day_close = dict(closes).get(react_day)
    if day_close and (now_et.date() > react_day or now_et.time() >= MARKET_OPEN):
        live = now_et.date() == react_day and now_et.time() < dtime(16, 5)
        return {"state": "live" if live else "closed", "pct": pct(day_close)}
    after = datetime.combine(base_day, dtime(16, 0), tzinfo=_ET)
    ext = [(t, c) for t, c in intra or [] if t >= after and not (MARKET_OPEN <= t.time() < dtime(16, 0))]
    if not ext:
        return None
    t, c = ext[-1]
    return {"state": "post" if t.time() >= dtime(16, 0) else "pre", "pct": pct(c)}


def add_reactions(earn, day, now=None):
    """The share moves, from Yahoo (no database): one daily chart per company, and the 15-minute one only when needed."""
    now_et = (now or datetime.now(timezone.utc)).astimezone(_ET)
    prev = prev_session(day)
    for side, base_day, react_day in (("reacted", prev, day), ("tonight", day, None)):
        for row in earn.get(side) or []:
            try:
                closes = _history(row["ticker"])
                rd = react_day or next((d for d, _ in closes if d > day), day + timedelta(days=1))
                traded = dict(closes).get(rd) and (now_et.date() > rd or now_et.time() >= MARKET_OPEN)
                intra = [] if traded else _intraday(row["ticker"])
                row["move"] = reaction(closes, intra, base_day, rd, now_et)
            except Exception as e:  # noqa: BLE001
                print(f"[ai_digest] {row['ticker']}: no share move ({type(e).__name__})")
                row["move"] = None
    return earn


def notable_earnings(earn):
    """What the digest keeps: the largest companies first, EARN_SHOWN of each side, and how many more there were. None if empty."""
    if not earn or not (earn.get("reacted") or earn.get("tonight")):
        return None
    out = {}
    for side in ("reacted", "tonight"):
        rows = earn.get(side) or []
        out[side] = rows[:EARN_SHOWN]
        out[side + "_more"] = max(0, len(rows) - EARN_SHOWN)
    return out


def move_size(indices, same_day):
    """extreme / notable / normal, from the S&P 500 and the Nasdaq; closed = the market did not trade that day."""
    if not same_day:
        return "closed"
    pct = {i["symbol"]: abs(i["change_pct"]) for i in indices}
    sp, nq = pct.get("^GSPC", 0), pct.get("^IXIC", 0)
    if sp >= EXTREME_SP500 or nq >= EXTREME_NASDAQ:
        return "extreme"
    return "notable" if sp >= NOTABLE_SP500 or nq >= NOTABLE_NASDAQ else "normal"


BREADTH_MIN_MOVED = 250       # of the S&P 500's ~503 stocks: fewer that rose or fell = the prices are missing, not a quiet day


def _market_from_db(conn, session_day):
    """How many stocks rose and fell, and the big movers. Under 1 KB. universe_movers holds only the latest session, so an
    earlier day written again has no movers, never another day's. v37f: not by the row's date. A refresh on Saturday stamps the
    rows of Friday's prices with Saturday, and a filter on the date left only the stocks it does not refresh: no AMD (+11%)."""
    out = {}
    cur = conn.cursor()
    try:
        cur.execute("SELECT advancers, decliners, new_highs, new_lows FROM market_breadth WHERE day = %s", (session_day,))
        r = cur.fetchone()
        if r and (r[0] or 0) + (r[1] or 0) >= BREADTH_MIN_MOVED:       # v106: 23.12.2026, "1 stock rose, 0 fell" (Yahoo lost a day's prices)
            out["breadth"] = {"advancers": r[0], "decliners": r[1], "new_highs": r[2], "new_lows": r[3]}
        cur.execute("SELECT MAX(day) FROM market_breadth")
        if cur.fetchone()[0] == session_day:
            start = datetime.combine(session_day, dtime.min, tzinfo=_ET)
            movers = {}
            for side, order in (("down", "ASC"), ("up", "DESC")):
                cur.execute(f"""SELECT ticker, change_pct FROM universe_movers
                                WHERE market_cap >= %s AND timestamp >= %s AND change_pct <> 'NaN'
                                ORDER BY change_pct {order} LIMIT %s""",   # fixed words, not input
                            (BIG_CAP, start, MOVERS_SHOWN))
                movers[side] = [{"ticker": t, "change_pct": round(float(c), 2)} for t, c in cur.fetchall()]
            movers["down"] = [m for m in movers["down"] if m["change_pct"] < 0]
            movers["up"] = [m for m in movers["up"] if m["change_pct"] > 0]
            if movers["down"] or movers["up"]:
                out["movers"] = movers
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print(f"[ai_digest] breadth / movers skipped ({type(e).__name__}: {e})")
    finally:
        cur.close()
    return out


MARKET_OPEN = dtime(9, 30)
FIRST_BAR_BY = dtime(10, 0)   # Yahoo has the day's bar by then; no bar after it on a weekday = no trading that day


def nyse_holidays(year):
    """The days the US stock market is closed by its regular rules. TWIN of api_server._nyse_holidays (a test keeps them equal):
    the server is not imported by the jobs."""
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


def no_session_reason(day, now):
    """Why `day` has no session of its own: weekend / holiday / pre_open (later today). v38b: on Saturday, Sunday and Monday
    morning (7-9.11.2026) the digest told Friday's moves as the day's, and Monday's gave AMD's +11.04% to Nvidia.
    v38c: the holidays by the calendar first; before that, Thanksgiving morning read as "opens at 9:30"."""
    if day.weekday() >= 5:
        return "weekend"
    if day in nyse_holidays(day.year):
        return "holiday"
    et = now.astimezone(_ET)
    if et.date() < day or (et.date() == day and et.time() < FIRST_BAR_BY):
        return "pre_open"
    return "holiday"


WEEK_SYMBOLS = ("^GSPC", "^IXIC", "^DJI", "^SOX")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def week_change(bars, session_day):
    """v67: % change of the trading week up to `session_day` (last close before its Monday -> `session_day`'s close).
    None on a Monday (= the day's own move) or without a close before the week."""
    if session_day.weekday() == 0:
        return None
    monday = session_day - timedelta(days=session_day.weekday())
    before = [b for b in bars if b[0] < monday]
    upto = [b for b in bars if b[0] <= session_day]
    if not before or not upto or not before[-1][1] or upto[-1][0] < monday:
        return None
    return round((upto[-1][1] / before[-1][1] - 1) * 100, 2)


def _bar_of(bars, day):
    """(change %, close) of `day`'s own bar, or None."""
    for k in range(1, len(bars)):
        if bars[k][0] == day and bars[k - 1][1]:
            return round((bars[k][1] / bars[k - 1][1] - 1) * 100, 2), round(bars[k][1], 2)
    return None


def close_time(day):
    """v94: 16:00, or 13:00 on the early closes: the day after Thanksgiving, and 3.7 / 24.12 on a Monday to Thursday. The same
    days as nyseSpecialDays in index.html."""
    first = date(day.year, 11, 1)
    thanksgiving = first + timedelta(days=(3 - first.weekday()) % 7 + 21)
    early = day == thanksgiving + timedelta(days=1) or ((day.month, day.day) in ((7, 3), (12, 24)) and day.weekday() <= 3)
    return dtime(13, 0) if early and day not in nyse_holidays(day.year) else dtime(16, 0)


def _plus(t, minutes):
    m = t.hour * 60 + t.minute + minutes
    return dtime(m // 60, m % 60)


def update_points(day):
    """v94: the New York times of a trading day after which the summary must have been written again (the next news run does it,
    the runs are at :00 and :30, and at 09:15 and 16:10). [] on a day without trading."""
    if day.weekday() >= 5 or day in nyse_holidays(day.year):
        return []
    close = close_time(day)
    points, t = [PRE_OPEN_POINT], FIRST_BAR_BY
    while t < close:
        points.append(t)
        t = _plus(t, 30)
    return points + [_plus(close, CLOSE_FIRST_MIN), _plus(close, CLOSE_FULL_MIN), EVENING_POINT]


def update_due(row, day, now=None):
    """v94: has one of the day's update points passed since the summary was last saved? A run that failed leaves it due, so the
    next news run tries again."""
    et = (now or datetime.now(timezone.utc)).astimezone(_ET)
    if et.date() != day:
        return False
    passed = [p for p in update_points(day) if p <= et.time()]
    return bool(passed) and row["updated_at"].astimezone(_ET) < datetime.combine(day, passed[-1], tzinfo=_ET)


def expected_session(day, now):
    """v93: the last session that must have prices by now: `day` itself from FIRST_BAR_BY on, or the trading day before it."""
    et = now.astimezone(_ET)
    trades = day.weekday() < 5 and day not in nyse_holidays(day.year)
    return day if trades and (et.date() > day or (et.date() == day and et.time() >= FIRST_BAR_BY)) else prev_session(day)


def kept_market(row, day):
    """v93: no market numbers now, but an earlier update of the same day had that day's own: they are better than none."""
    market = ((row or {}).get("payload") or {}).get("market") or {}
    over = market.get("intraday") and day < today_local()              # prices of mid-session do not close a day
    return market if market.get("same_day") and market.get("session_day") == day.isoformat() and not over else None


def market_facts(conn, day, now=None):
    """The session of `day` (or the last one before it). None when there are no prices: the digest is still written.
    No session that day: `status` says why, the last session's numbers stay in the payload for the site (with its date), and
    the model is not given them (_market_text). Bitcoin trades every day, so its own move of the day is in `today`."""
    now = now or datetime.now(timezone.utc)
    try:
        anchor = [b for b in _history("^GSPC") if b[0] <= day]
    except Exception as e:  # noqa: BLE001
        print(f"[ai_digest] no market numbers ({type(e).__name__}: {e})")
        return None
    if len(anchor) < 2:
        print("[ai_digest] no market numbers: too few S&P 500 prices came back")
        return None
    session_day = anchor[-1][0]
    # v93: 16.12.2026, the bar of Tuesday came without its close: Tuesday was called a holiday, and the summaries of Tuesday
    # and Wednesday told Monday. An older session than the one that must be there = prices are missing, not a day off.
    if session_day < expected_session(day, now):
        print(f"[ai_digest] no market numbers: the last S&P 500 price is of {session_day}, expected {expected_session(day, now)}")
        return None
    same_day = session_day == day
    indices, today, week = [], [], []
    for symbol, name_en, name_he in MARKET_SYMBOLS:
        try:
            full = anchor if symbol == "^GSPC" else _history(symbol)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] {symbol}: {type(e).__name__}: {e}")
            continue
        bars = [b for b in full if b[0] <= session_day]
        if len(bars) >= 2 and bars[-2][1] and bars[-1][0] == session_day:     # v93: never another day's move
            close, prev = bars[-1][1], bars[-2][1]
            indices.append({"symbol": symbol, "name_en": name_en, "name_he": name_he, "close": round(close, 2),
                            "change_pct": round((close / prev - 1) * 100, 2), "change_points": round(close - prev, 2)})
        own = None if same_day or symbol != "BTC-USD" else _bar_of(full, day)
        if own:
            today.append({"symbol": symbol, "name_en": name_en, "name_he": name_he, "change_pct": own[0], "close": own[1]})
        if symbol in WEEK_SYMBOLS:
            wk = week_change(bars, session_day)
            if wk is not None:
                week.append({"symbol": symbol, "name_en": name_en, "name_he": name_he, "change_pct": wk})
    et = now.astimezone(_ET)
    intraday = same_day and et.date() == day and MARKET_OPEN <= et.time() < close_time(day)
    market = {"day": day.isoformat(), "session_day": session_day.isoformat(), "same_day": same_day, "indices": indices, "intraday": intraday,
              "status": ("open" if intraday else "traded") if same_day else no_session_reason(day, now),
              "move": move_size(indices, same_day)}
    if not same_day:                      # v67: how big the last session was, so a weekend after a crash opens with it
        market["last_move"] = move_size(indices, True)
    else:                                 # v79: how the session went, not only where it ended
        path = []
        for i in indices:
            bar = (_OHLC.get(i["symbol"]) or {}).get(session_day)
            prev = i["close"] - i["change_points"]
            if i["symbol"] in dict(SHAPE_INDICES) and bar and prev > 0:
                path.append(dict({"symbol": i["symbol"], "name_en": i["name_en"], "name_he": i["name_he"]}, **session_path(prev, bar)))
        if path:
            market["path"] = path
            shape = day_shape({p["symbol"]: p for p in path})
            if shape:
                market["shape"] = shape
    if market["status"] == "pre_open":    # v79: what is ahead for the session that is about to open
        market["before_open"] = {"futures": futures_now(day), "events": events_of_day(conn, day, now)}
    elif market["status"] == "open":      # v106: 23.12.2026, 10:06: "as the PCE data release looms", an hour and a half after it came out
        market["events"] = events_of_day(conn, day, now)
    elif market["status"] == "weekend":   # v110
        market["week_ahead"] = week_ahead(conn, day)
    if week:
        market["week"] = week
    if today:
        market["today"] = today
    market.update(_market_from_db(conn, session_day))
    return market


# ------------------------------------------------------------------ v121: the month, and the year, that just ended
# The owner, 1.1.2027, liked that the summary of 1.1 had a word about the year (a headline of that day told it): "in a new year a
# very short summary, and at a month's end what happened in the month — inside the daily summary, no new screens". Numbers and the
# site's own titles only, put together by the code: the model does not write it, so nothing in it can be invented, and an
# answer is never rejected because of it. It is in the summary of the month's last session (after the close), and in the one of the
# 1st when there is no trading that day. Cost: 15 small Yahoo requests and one read of up to 3 titles, on ~1-2 days a month.
RECAP_SECTORS = (("XLK", "Technology", "טכנולוגיה"), ("XLC", "Communication services", "תקשורת"), ("XLY", "Consumer discretionary", "צריכה מחזורית"),
                 ("XLP", "Consumer staples", "צריכה בסיסית"), ("XLE", "Energy", "אנרגיה"), ("XLF", "Financials", "פיננסים"),
                 ("XLV", "Health care", "בריאות"), ("XLI", "Industrials", "תעשייה"), ("XLB", "Materials", "חומרי גלם"),
                 ("XLRE", "Real estate", 'נדל"ן'), ("XLU", "Utilities", "תשתיות"))
RECAP_DAYS = 3
RECAP_DAY_MIN = 1.0             # a day of the month worth naming: the S&P 500 moved this much (%)


def recap_month(day, status):
    """The first day of the month that the summary of `day` closes, or None."""
    if status == "traded":
        d = day + timedelta(days=1)
        while d.weekday() >= 5 or d in nyse_holidays(d.year):
            d += timedelta(days=1)
        return day.replace(day=1) if d.month != day.month else None
    return (day - timedelta(days=1)).replace(day=1) if day.day == 1 and status in ("weekend", "holiday") else None


def _closes_since(symbol, since):
    """[(date, close)] from a little before `since` until now."""
    start = datetime.combine(since - timedelta(days=12), dtime.min, tzinfo=timezone.utc)
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol, safe='')}",
                     params={"period1": int(start.timestamp()), "period2": int(time.time()), "interval": "1d"}, headers=_YAHOO_HEADERS, timeout=20)
    r.raise_for_status()
    data = r.json()
    fill_missing_close(data["chart"]["result"][0])
    return bars_from_chart(data)


def span_change(bars, first, last):
    """% from the last close before `first` to the last close up to `last`. None when either end is not really there (a start more
    than a week before, an end more than 5 days early): half a month is not a month."""
    before, upto = [b for b in bars if b[0] < first], [b for b in bars if first <= b[0] <= last]
    if not before or not upto or not before[-1][1] or (first - before[-1][0]).days > 7 or (last - upto[-1][0]).days > 5:
        return None
    return round((upto[-1][1] / before[-1][1] - 1) * 100, 2)


def _recap_part(series, first, last):
    """{"from", "to", "indices", "best", "worst"} of one span; None without the S&P 500."""
    names = {s: (en, he) for s, en, he in MARKET_SYMBOLS}
    row = lambda s, en, he: {"symbol": s, "name_en": en, "name_he": he, "change_pct": span_change(series.get(s) or [], first, last)}
    indices = [r for r in (row(s, *names[s]) for s in WEEK_SYMBOLS) if r["change_pct"] is not None]
    if not indices or indices[0]["symbol"] != "^GSPC":
        return None
    out = {"from": first.isoformat(), "to": last.isoformat(), "indices": indices}
    sectors = [r for r in (row(*s) for s in RECAP_SECTORS) if r["change_pct"] is not None]
    if len(sectors) >= 9:                                   # "the best sector" of a few is not the best sector
        sectors.sort(key=lambda r: r["change_pct"])
        out["best"], out["worst"] = sectors[-1], sectors[0]
    return out


def month_days(bars, first, last):
    """The month's largest days of the S&P 500, by date: [{"day", "pct"}]."""
    moves = [(bars[k][0], (bars[k][1] / bars[k - 1][1] - 1) * 100) for k in range(1, len(bars)) if first <= bars[k][0] <= last and bars[k - 1][1]]
    big = sorted((m for m in moves if abs(m[1]) >= RECAP_DAY_MIN), key=lambda m: -abs(m[1]))[:RECAP_DAYS]
    return [{"day": d.isoformat(), "pct": round(p, 2)} for d, p in sorted(big)]


def recap(conn, day, status, closes=None):
    """{"month": {...}, "year": {...} at a year's end} or None. `closes` = _closes_since (given by the tests)."""
    first = recap_month(day, status)
    if not first:
        return None
    closes = closes or _closes_since
    last = (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    year = first.replace(month=1) if first.month == 12 else None
    series = {}
    for s in list(WEEK_SYMBOLS) + [x[0] for x in RECAP_SECTORS]:
        try:
            series[s] = closes(s, year or first)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] month recap, {s}: {type(e).__name__}: {e}")
    month = _recap_part(series, first, last)
    if not month:
        return None
    month["days"] = month_days(series["^GSPC"], first, last)
    titles = {}
    if month["days"]:
        cur = conn.cursor()
        try:                                  # what the site's own summary of that day opened with
            cur.execute("""SELECT day, payload::json -> 'topics' -> 0 ->> 'title_en', payload::json -> 'topics' -> 0 ->> 'title_he'
                           FROM ai_daily_digests WHERE day = ANY(%s)""", ([date.fromisoformat(d["day"]) for d in month["days"]],))
            titles = {r[0].isoformat(): r[1:] for r in cur.fetchall()}
        except Exception as e:  # noqa: BLE001
            conn.rollback()
            print(f"[warn] month recap, titles: {type(e).__name__}: {e}")
        finally:
            cur.close()
    for d in month["days"]:
        en, he = titles.get(d["day"]) or (None, None)
        if en:
            d["title_en"], d["title_he"] = en, he or en
    out = {"month": month}
    if year:
        whole = _recap_part(series, year, last)
        if whole:
            months = [(m, span_change(series["^GSPC"], date(year.year, m, 1), (date(year.year, m, 1) + timedelta(days=32)).replace(day=1) - timedelta(days=1)))
                      for m in range(1, 13)]
            if all(p is not None for _, p in months):
                best, worst = max(months, key=lambda x: x[1]), min(months, key=lambda x: x[1])
                whole["best_month"], whole["worst_month"] = ({"month": m, "pct": p} for m, p in (best, worst))
            out["year"] = whole
    return out


def _signed(x):
    return f"{x:+.2f}"


_NO_SESSION_TEXT = {
    "weekend": "It is the weekend: the US stock market does not trade today.",
    "holiday": "It is a US market holiday: the US stock market does not trade today.",
    "pre_open": "The US stock market has not opened yet today (it opens at 9:30 New York time).",
}


def _weekday(iso):
    return WEEKDAYS[date.fromisoformat(str(iso)[:10]).weekday()]


def _week_line(market):
    week = market.get("week") or []
    return ", ".join(f"{w['name_en']} {_signed(w['change_pct'])}%" for w in week)


def last_session_large(market):
    """v67: no session today, and the last one was large (21.11.2026: Saturday after Friday's -3.7%)."""
    return bool(market) and not market.get("same_day") and market.get("last_move") in ("extreme", "notable")


def _no_session_text(market, day):
    """v38b: no session that day. Saturday 7.11.2026 told Friday's numbers as the day's, so they were taken away.
    v67: Saturday 21.11.2026, after Friday's -3.7% (S&P) / -5.3% (Nasdaq), opened with "the inflation data in focus this week"
    and put the crash third. The last session's index numbers are given again, labelled with their day, and session_told()
    still rejects any sentence that tells them without that day."""
    wd = _weekday(market["session_day"])
    lines = [f"MARKET: {_NO_SESSION_TEXT.get(market.get('status'), _NO_SESSION_TEXT['holiday'])} Today is "
             f"{_weekday(day)} {day.isoformat()}. So TODAY there are NO index moves, no VIX, no biggest movers and no count of "
             "stocks that rose or fell. Do not write that the market, an index or a stock rose, fell, closed or ended today."]
    main = [i for i in market.get("indices") or [] if i["symbol"] in WEEK_SYMBOLS]
    if main:
        lines.append(f"LAST SESSION: {wd} {market['session_day']} (NOT today). Tell these only as {wd}'s, always naming the day "
                     f"(\"on {wd}\"): " + ", ".join(f"{i['name_en']} {_signed(i['change_pct'])}%" for i in main))
    if market.get("week"):
        lines.append(f"THE TRADING WEEK that ended on {wd}: {_week_line(market)}. "
                     + ("Call it 'this past week' or 'the week', never 'last week'." if market.get("status") == "weekend" else ""))
    pre = market.get("status") == "pre_open"
    if last_session_large(market) and pre:
        lines.append(f"SIZE OF THE LAST SESSION: {'EXTREME' if market['last_move'] == 'extreme' else 'LARGE'}. The overview tells it "
                     f"right after what is ahead today (below), naming the day ('on {wd}') and the index with its number. "
                     "'why' gives its reason from the items.")
    elif last_session_large(market):
        lines.append(f"SIZE OF THE LAST SESSION: {'EXTREME' if market['last_move'] == 'extreme' else 'LARGE'}. The overview opens "
                     f"with it: what the US market did on {wd} (and in the week), naming the day and the index with its number. "
                     "'why' gives its reason from the items. Then the most important news for when trading resumes.")
    else:
        lines.append("The last session was ordinary: do not retell it. Write about the news of this day: what happened and what "
                     "may matter for US stocks when trading resumes. 'why' stays empty.")
    for a in market.get("today") or []:
        lines.append(f"{a['name_en']}, which trades every day: {_signed(a['change_pct'])}% on this day so far")
    if pre:
        lines += _before_open_lines(market, day)
    lines += _week_ahead_lines(market)          # v110: only a weekend has it
    return "\n".join(lines)


def _event_line(e):
    bits = [x for x in (f"actual {e['actual']}" if e.get("actual") else "", f"forecast {e['forecast']}" if e.get("forecast") else "",
                        f"previous {e['previous']}" if e.get("previous") else "") if x]
    return f"{e['time_et']} {e['name_en']}" + (f" ({', '.join(bits)})" if bits else "")


def _is_out(e):
    return bool(e.get("actual") or e.get("released"))


_STILL_AHEAD = re.compile(r"\b(?:(?:will|to) be (?:released|published|reported|announced|out)|(?:is|are) (?:due|scheduled|set|expected at|coming)|"
                          r"due (?:at|out|today|later|this)|scheduled|upcoming|await\w*|waiting for|ahead of|comes? out|later today|looms?|looming)\b", re.I)
# v106: how the news calls a release (the calendar's name is "PCE Price Index")
_INFLATION_DATA = r"inflation (?:data|figures?|numbers?|report|reading|gauge|print)"
_EVENT_WORDS = {"pce": rf"\bPCE\b|\b{_INFLATION_DATA}\b", "core_pce": rf"\bPCE\b|\b{_INFLATION_DATA}\b",
                "cpi": rf"\bCPI\b|\bconsumer prices?\b|\b{_INFLATION_DATA}\b", "core_cpi": rf"\bCPI\b|\b{_INFLATION_DATA}\b",
                "ppi": r"\bPPI\b|\bproducer prices?\b", "nfp": r"\b(?:payrolls?|jobs report|jobs data)\b", "unemployment": r"\b(?:jobs report|unemployment rate)\b",
                "claims": r"\bjobless claims\b", "retail": r"\bretail sales\b", "gdp": r"\bGDP\b"}

_NOT_US_DATA = re.compile(r"\b(?:UK|U\.K\.|Brit\w+|euro\w*|German\w*|French|Japan\w*|Tokyo|Chin(?:a|ese)|Canad\w+|Australian?|India\w*)\b", re.I)


def _event_named(e, text):
    name = re.sub(r"\s*\(.*?\)|,.*$", "", e.get("name_en") or "").strip()
    words = None if _NOT_US_DATA.search(text) else _EVENT_WORDS.get(e.get("type") or "")
    return bool(name) and bool(re.search(rf"\b{re.escape(name)}\b" + (f"|{words}" if words else ""), text, re.I))


def _day_events(market):
    """The day's US data the model was told about: before the open, or (v106) while the market trades."""
    market = market or {}
    return (market.get("before_open") or {}).get("events") or market.get("events") or []


def told_as_ahead(text, market):
    """v95: the first sentence that says data already published is still to come. A sentence that also names data which really is
    still to come is left alone."""
    evs = _day_events(market)
    for s in re.split(r"(?<=[.!?])\s+", text or ""):
        if _STILL_AHEAD.search(s) and not any(_event_named(e, s) for e in evs if not _is_out(e)):
            hit = next((e for e in evs if _is_out(e) and _event_named(e, s)), None)
            if hit:
                return hit["name_en"]
    return None


def today_first(overview, market):
    """v95, 16.12.2026 before the open: the overview opened with Tuesday's fall, and the futures came after it. The sentences
    about the last session go to the end; when there is nothing else, the futures are put in front."""
    if not market or market.get("status") != "pre_open":
        return overview
    wd = _weekday(market["session_day"])
    old = lambda s: bool(re.search(rf"\b{wd}\b", s) and _SESSION_MOVE.search(s)
                         and not re.search(r"\b(?:futures|pre-?market|before the open)\b", s, re.I))
    parts = [s for s in re.split(r"(?<=[.!?])\s+", overview or "") if s]
    n = 0
    while n < len(parts) and old(parts[n]):
        n += 1
    if not n:
        return overview
    if n == len(parts):
        fut = (market.get("before_open") or {}).get("futures") or []
        if not fut:
            return overview
        lead = " and ".join(f"{f['name_en']} {'rose' if f['change_pct'] > 0 else 'fell'} {abs(f['change_pct']):.2f}%" for f in fut)
        return f"{lead} before the open. {overview}"
    return " ".join(parts[n:] + parts[:n])


_MOVE_WORDS = {"pre": "before the open", "post": "after the close", "live": "today so far", "closed": "at the close"}


def report_line(r):
    """'Deere (DE): EPS 4.10 against a forecast of 3.90, revenue 3.1% above the forecast, shares +4.10% before the open'."""
    bits = []
    if r.get("eps") is not None:
        bits.append(f"EPS {r['eps']:.2f}" + (f" against a forecast of {r['eps_estimate']:.2f}" if r.get("eps_estimate") is not None else ""))
    if r.get("revenue_surprise_pct") is not None:
        bits.append(f"revenue {abs(r['revenue_surprise_pct']):.1f}% {'above' if r['revenue_surprise_pct'] >= 0 else 'below'} the forecast")
    mv = r.get("move")
    if mv:
        bits.append(f"shares {_signed(mv['pct'])}% {_MOVE_WORDS.get(mv['state'], '')}".strip())
    return f"{r['name']} ({r['ticker']}): " + ", ".join(bits)


def _event_lines(evs):
    out, ahead, lines = [e for e in evs if _is_out(e)], [e for e in evs if not _is_out(e)], []
    if out:          # v95
        lines.append("US economic data ALREADY PUBLISHED this morning (New York time). Tell it as published, never as something that will "
                     "be published: " + "; ".join(_event_line(e) + ("" if e.get("actual") else " [published, but its result is not in "
                     "our data: give a result only if an item tells it]") for e in out)
                     + ". An item saved before it came out may still say that investors wait for it: do not repeat that.")
    if ahead:
        lines.append("US economic data still to come today (New York time): " + "; ".join(_event_line(e) for e in ahead))
    return lines


def _before_open_lines(market, day):
    """v79, the owner: 'before the open there can be interesting news, and the summary only told yesterday's moves'."""
    bo = market.get("before_open") or {}
    lines = [f"BEFORE TODAY'S OPEN ({_weekday(day)}), real data:"]
    fut = bo.get("futures") or []
    if fut:
        lines.append("Futures now, against their last settlement: " + ", ".join(f"{f['name_en']} {_signed(f['change_pct'])}%" for f in fut))
    lines += _event_lines(bo.get("events") or [])
    reps = bo.get("reports") or []
    if reps:
        lines.append("Results of large companies since the last close: " + "; ".join(report_line(r) for r in reps))
    lines.append("TODAY COMES FIRST: the overview opens with what is ahead for today's US session: the futures, the data and the "
                 "results above, and the most important news of the morning. Futures are futures: never write that the market or an "
                 "index rose or fell today. Do not say what the data or the futures mean for the market. A topic may be about a company's "
                 "results only if an item tells them.")
    return lines


def _market_text(market, day):
    if not market:
        return "MARKET NUMBERS: not available. Do not state any index level or move that is not in the news items."
    if not market["same_day"]:
        return _no_session_text(market, day)
    head = (f"MARKET NUMBERS, real data for the US session of {market['session_day']}"
            + (" (TRADING IS STILL OPEN: numbers so far. Do not write that the market closed or ended)" if market["intraday"] else "") + ":")
    lines = [head]
    for i in market["indices"]:
        if i["symbol"] == "^TNX":
            lines.append(f"{i['name_en']}: {i['close']:.2f}% (change {_signed(i['change_points'])} points)")
        elif i["symbol"] == "^VIX":
            lines.append(f"{i['name_en']}: {_signed(i['change_pct'])}% (at {i['close']})")
        else:                                              # v37b: with the levels, the overview became a list of "fell 4.36% to 7353.73"
            lines.append(f"{i['name_en']}: {_signed(i['change_pct'])}%")
    now_word = "now" if market["intraday"] else "close"
    for p in market.get("path") or []:          # v79: how the session went
        lines.append(f"{p['name_en']} during the session, from the previous close: opened {_signed(p['open_pct'])}%, low "
                     f"{_signed(p['low_pct'])}%, high {_signed(p['high_pct'])}%, {now_word} {_signed(p['close_pct'])}%; "
                     f"{_signed(p['from_open_pct'])}% from its open")
    b = market.get("breadth")
    if b:
        lines.append(f"S&P 500 stocks that rose / fell: {b['advancers']} / {b['decliners']}")
    if market.get("week"):
        lines.append(f"This week, Monday to {_weekday(market['session_day'])}: {_week_line(market)}")
    mv = market.get("movers") or {}
    for side, label in (("down", "Biggest falls"), ("up", "Biggest rises")):
        if mv.get(side):
            lines.append(f"{label} among large companies: " + ", ".join(f"{m['ticker']} {_signed(m['change_pct'])}%" for m in mv[side]))
    shape = market.get("shape")
    if not (shape and market["move"] == "normal"):
        lines.append({"extreme": "SIZE OF THE DAY: EXTREME. This is the main story of the day. The overview must open with it, name the index "
                                 "and give its number, and 'why' must give its reason.",
                      "notable": "SIZE OF THE DAY: a clearly large move. The overview must mention it, and 'why' must give its reason.",
                      "normal": "SIZE OF THE DAY: ordinary. 'why' may stay empty.", "closed": "SIZE OF THE DAY: no session today."}[market["move"]])
    if shape == "rebound":
        lines.append("SHAPE OF THE DAY: A TURNAROUND UP. The index fell hard during the session and then recovered (see 'during the "
                     "session'). This is the main story of the day, more than where it ended: the overview opens with both parts, the fall "
                     "and the recovery, with their numbers (\"The S&P 500 fell as much as X% and then recovered to close Y% lower\"). "
                     "Never tell it simply as a down day. 'why' gives the reasons the items give for the fall and for the recovery.")
    elif shape == "fade":
        lines.append("SHAPE OF THE DAY: A TURNAROUND DOWN. The index rose strongly during the session and then gave it back (see 'during "
                     "the session'). This is the main story of the day, more than where it ended: the overview opens with both parts, the "
                     "rise and the fade, with their numbers. Never tell it simply as an up day. 'why' gives the reasons the items give.")
    lines += _event_lines(market.get("events") or [])
    for i in big_asset_moves(market):           # v96: oil +3.58% on 16.12.2026 and no word of it
        lines.append(f"{i['name_en']} moved {_signed(i['change_pct'])}% today, a large move: if an item tells why, one topic tells that story.")
    for a in market.get("alerts") or []:        # v96: the site's own market-moving alert of that day was not in its summary
        lines.append(f"Today the site sent its readers a market-moving alert about: \"{a['titles'][0]}\". If an item tells this story, "
                     "one topic tells it.")
    if not market["intraday"]:                  # v94: the owner wants a real closing summary
        lines.append("THE SESSION IS OVER. This is the closing summary, for a reader who did not follow the day: the overview tells how the "
                     "day went and ended, the first topic is the main story of the US session, and the others are what else moved US "
                     "stocks in it. How Asia or Europe traded is at most the last topic.")
        reps = market.get("after_close") or []
        if reps:
            lines.append("Results of large companies published after the close: " + "; ".join(report_line(r) for r in reps)
                         + ". They are not a reason for the day's move. A topic may tell them only if an item does.")
    return "\n".join(lines)


# ------------------------------------------------------------------ which headlines the model sees
# v78: the score moved to news_links.py (the home page uses it too); the old names stay for the code below
_MAJOR, _MARKET_RE, _US_MACRO_RE, _WORLD_RE, _BIG_NAME_RE, _EARNINGS_TAG = (
    _nl.MAJOR_OUTLETS, _nl.MARKET_RE, _nl.US_MACRO_RE, _nl.WORLD_RE, _nl.BIG_NAME_RE, _nl.EARNINGS_TAG)
_STOP = {"after", "amid", "with", "from", "that", "this", "than", "into", "over", "what", "when", "will", "says", "said", "have",
         "their", "they", "more", "about", "stock", "stocks", "shares", "market", "markets", "news", "today", "report",
         # the same words in the results of any company: two companies' reports are not one story
         "earnings", "results", "revenue", "revenues", "quarter", "quarterly", "third", "fiscal", "estimates", "miss", "misses",
         "beat", "beats", "profit", "profits", "forecast", "forecasts", "outlook", "sales", "raises", "cuts", "guidance", "reports"}


def _words(title):
    return {w for w in re.findall(r"[a-z0-9&']{4,}", title.lower()) if w not in _STOP}


def item_score(it):
    """How much one story matters to someone who follows the US market. Fixed rules, so a choice can be explained."""
    return _nl.headline_score(it["title"], it.get("source") or "", it.get("tag") or "", it.get("outlets", 1))


# v94: the summary of 15.12.2026 (S&P 500 -1.3%) opened its topics with "Asian markets follow Wall Street lower": the night's
# headlines about Asia, in many outlets, outranked the US session they came after.
_ABROAD_SESSION = re.compile(r"^\W*(?:(?:mainland|most|major)\s+)?(?:asian?|asia[- ]pacific|european?|japan(?:ese)?|chin(?:a|ese)|hong kong|"
                             r"(?:south )?korean?|indian?|uk|u\.k\.|british|german|french|australian?)\b.{0,25}?\b(?:stocks?|shares|markets?|equities|bourses)\b", re.I)
ABROAD_MINUS = 6
# v96: the closing summary of 16.12.2026 (S&P 500 +1.17%, chips +6%) opened its topics with "UK inflation holds steady" (4 outlets
# outranked the US session) and put the chip rally that moved the market last. Another country's own data or central bank, with
# no word of the US in the headline, goes down like the other markets' sessions. Moved down, never dropped (BOJ can still lead).
_ABROAD_MACRO = re.compile(r"^\W*(?:the\s+)?(?:uk|u\.k\.|britain|british|japan(?:ese)?|euro[- ]?zone|europe(?:an)?|german[y]?|france|french|"
                           r"china|chinese|canada|canadian|australian?|swiss|switzerland|indian?|(?:south )?korean?|bank of england|boe|"
                           r"ecb|boj|bank of japan|bank of canada|rba|snb|pound|sterling|yen|euro)\b.{0,60}?\b(?:inflation|cpi|gdp|growth|"
                           r"jobs|unemployment|wages|retail sales|rates?|central bank)\b", re.I)
_US_TIE = re.compile(r"\b(?:fed|federal reserve|wall street|u\.s\.?|us|america\w*|dollar|treasur\w*|s&p|nasdaq|dow)\b", re.I)


def abroad_story(title):
    """v96: how another market traded, or another country's own data / central bank, with no word of the US."""
    return bool(_ABROAD_SESSION.search(title or "") or (_ABROAD_MACRO.search(title or "") and not _US_TIE.search(title or "")))


def rank_items(items, cap=MAX_ITEMS, us_session=False):
    """One entry per story, the most important first. `outlets` = how many different outlets ran it.
    us_session: the US market has traded on that day, so how other markets traded comes after it."""
    clusters = []
    for it in items:
        if is_unwanted_headline(it["title"]) or is_advice_outlet(it.get("source") or ""):
            continue
        words = _words(it["title"])
        home = None
        if len(words) >= 3:
            for c in clusters:
                shared = len(words & c["words"])
                if shared >= 3 and shared >= 0.6 * min(len(words), len(c["words"])):
                    home = c
                    break
        if home is None:
            home = {"words": words, "members": []}
            clusters.append(home)
        home["members"].append(it)
    ranked = []
    for c in clusters:
        outlets = len({_nl.outlet_key(m["source"]) for m in c["members"] if m.get("source")}) or 1      # v115
        best = max((dict(m, outlets=outlets) for m in c["members"]), key=lambda m: (item_score(m), m["id"]))
        ranked.append((item_score(best) - (ABROAD_MINUS if us_session and abroad_story(best["title"]) else 0), best))
    ranked.sort(key=lambda p: (-p[0], -p[1]["id"]))
    out, earnings = [], 0
    for score, it in ranked:
        if it["tag"] == _EARNINGS_TAG:
            if earnings >= MAX_EARNINGS:
                continue
            earnings += 1
        out.append(it)
        if len(out) >= cap:
            break
    return out


# ------------------------------------------------------------------ prompts
SYSTEM = """You are the markets editor of a website for people who follow the US stock market. You write the day's summary. A reader who opens only this must understand what happened to the market today and why.

ORDER OF IMPORTANCE:
1. What the US market did: the indices, how big the move was, how the session went (a deep fall that turned into a recovery is a different day from a quiet one, even when both end flat), which stocks and sectors led it. If the MARKET NUMBERS say the day was extreme or a turnaround, this is the first thing in the overview and the first topic, with the numbers.
2. Why it happened, as far as the items say: this goes in "why" (below). A reader must never be left with a large move and no reason.
3. What else can move US stocks: the Fed and rates, US data (inflation, jobs), oil and war, trade and tariffs, US politics, the largest companies.
On a weekend or holiday (the MARKET part says the US market does not trade today): if the LAST SESSION was large, the overview opens with it, naming its day ("On Friday the S&P 500 fell 3.7%"), "why" gives its reason, and the first topic is that story. Otherwise there is no point 1: the overview opens with the most important news of the day. Never tell a move as if it happened today.
Before the open (the MARKET part says so): the reader is getting ready for today's session. The overview opens with what is ahead today, from BEFORE TODAY'S OPEN and the morning's items; the last session comes after that, and only if it was large.
4. Other countries only if the item ties them to US stocks, oil, the dollar or world markets. The domestic news of a smaller country (its local inflation or local interest rate) is not a topic and is not in the overview. Results of one smaller company are not a topic unless they moved the market.

STRICT RULES:
- Base every statement on the MARKET NUMBERS and the items. Never add numbers, names, causes, dates or background that are not there. Every number you write must appear in what you were given. You may round (4.36% to 4.4%).
- The numbers say what happened; do not let a headline contradict them. Headlines saved today can tell yesterday's move: if a headline says oil tumbled and the numbers say oil rose today, that is yesterday's story, so do not tell it as today's.
- One story per topic: do not attach an unrelated story (a central bank's decision does not belong in a topic about Asian stocks). "(N outlets)" = how many outlets ran that story; many outlets usually means it matters, and the items come most important first.
- Never explain a number yourself. A reason comes only from an item. Do not write "suggests", "possibly", "reflecting", "investors sought" or "investors fled" of your own.
- The chair of the Fed is Kevin Warsh. Write a person's office as the items do; never "potential", "possible" or "nominee" unless an item says it.
- Keep who did what exactly as the item says. "The Magnificent 7 lost $1 trillion" is not "Nvidia lost $1 trillion".
- The overview tells what happened: the main move and 2 or 3 of the most important numbers (how many stocks fell, which group led). The reason does NOT go in the overview: it goes in "why", which the site shows right after it. The site shows all the numbers next to it, so do not list them, and do not write index levels or dates.
- "why" is ONE plain sentence that answers "why did the market move like this?" with the reason the items give, saying who did or said what. Example: "Chip stocks fell after Anthropic's first days of trading disappointed AI investors, and a Fed governor said rates may have to rise to bring inflation down." If the items give two reasons, give both. If no item explains the move, write exactly: "The news does not give a clear reason for the move." Never your own guess, and never "despite" or "as" to tie two stories that no item ties. "why_items" = the numbers of the items it comes from. Empty "why" (and why_items) on an ordinary day.
- The lists of biggest falls and rises give tickers and numbers only. They do not say what a company does or why it moved: do not call them "AI names" or anything else unless an item says so, and do not read a pattern into them. A ticker from those lists may be in a topic only if one of that topic's items names that company; never use them as examples of a group ("defensive stocks rose, with HDB up 4.5%": HDB is an Indian bank).
- A topic is a news story told by the items. Never a topic that only repeats the market numbers ("gold rose, the VIX rose"). "items" = only items that are about that story.
- Say "430 of the S&P 500 stocks fell", not "trading was broad".
- "impact" says why this matters for US stocks, specific to this story, in words such as "may", "could" or "tends to". It is context, NOT a forecast: never predict a price level or a direction. Empty if you have nothing specific to say. Never a sentence that would fit any story.
- No investment advice: never say or imply that anyone should buy, sell or hold anything.
- The first topic is the story behind the day's main move, built on item [1] when the day was large.
- Plain everyday words (write "sell-off", never "rout"), one idea per sentence, numbers whenever you have them. No market jargon ("beat", "guidance", "print", "risk-on", "hawkish", "bid"): say what happened ("results were better than forecast"). No filler such as "markets digested", "investors weighed", "mixed picture", "dominated the day". No "territory" ("in correction territory": write "more than 10% below its high"), and stocks are "stocks" or "shares", never "names". On a weekend the week that just ended is "this past week", never "last week". Company names exactly as in the items.

Reply with ONLY a valid JSON object (no markdown, no commentary). Use straight double quotes, no trailing commas, and never put a double quote character inside a text value.
Exact shape:
{"overview": "2 or 3 short sentences, max 380 characters: what the market did",
 "why": "one sentence, max 240 characters: the reason for the move, from the items; or empty",
 "why_items": [numbers of the items "why" comes from],
 "topics": [{"title": "max 60 characters", "summary": "1 or 2 sentences: what happened, with numbers, max 300 characters", "impact": "one sentence, max 180 characters, or empty", "items": [numbers of the supporting items]}]}
3 to 5 topics, the most important first. Every topic lists the items it comes from."""

SYSTEM_HE = """Translate this market summary from English into natural, simple Israeli Hebrew, as a financial newspaper would write it.
Keep the meaning exactly: who did what must not change, and add nothing. Never leave an ordinary English word in the Hebrew.
Glossary: stocks = מניות; session = יום מסחר (never "מפגש"); sell-off or rout = גל מכירות (never "מסלול"); safe haven = נכס מפלט; crypto = קריפטו; 10-year Treasury yield = תשואת אג"ח ממשלתי ל-10 שנים; index = מדד; chip stocks = מניות השבבים; interest rate = ריבית; rate hike = העלאת ריבית; yield = תשואה; Treasury bond = אג"ח ממשלתי; inflation = אינפלציה; results / earnings = דוחות או רווחים; forecast / outlook = תחזית; oil = נפט; tariffs = מכסים; sanctions = סנקציות; midterm elections = בחירות אמצע הקדנציה; the news is dominated by = הכותרות עוסקות בעיקר ב (never "מודגמות"); has not opened yet = עוד לא נפתח; the Fed = הפד; Wall Street = וול סטריט; AI = בינה מלאכותית.
More (v67, words that came out as a word-for-word translation on 20-21.11.2026): correction territory / in correction = בתיקון (ירידה של יותר מ-10% מהשיא), never "טריטוריה"; names (meaning stocks) = מניות, never "שמות"; turned negative for the year / wiped out its gains for the year = מחק את כל העליות מתחילת השנה; will be watched closely = יעמדו במוקד, never "יעקבו"; this past week = השבוע שהסתיים, never "השבוע שעבר"; the sell-off accelerated = הירידות התגברו; a rebound / bounce / recovery after a fall = התאוששות (never "תיקון", which in Hebrew means a fall); a weekly rout = ירידה שבועית חדה; military strikes = תקיפות (never "שביתות"); safe-haven flows = מעבר לנכסי מפלט; IPO debut = ההנפקה / היום הראשון למסחר; a sentence that starts with "Why:" starts with "הסיבה:".
More (v79): opened lower = נפתח בירידה; fell as much as X% = ירד עד X% במהלך המסחר; recovered / pared its losses = התאושש / צמצם את הירידה; above its open = מעל מחיר הפתיחה; gave back its gains = מחק את העליות; a turnaround = תפנית; a push for controls / a tougher law = מהלך ל..., never "דחייה" (which means the opposite); a YouTuber-turned-boxer = יוטיובר שהפך למתאגרף; fell broadly = ירדו באופן רוחבי; Iran war tensions = המתיחות סביב המלחמה עם איראן; futures = החוזים העתידיים; before the open = לפני הפתיחה; results above the forecast = תוצאות טובות מהצפי.
More (v105): Monday = יום שני; Tuesday = יום שלישי; Wednesday = יום רביעי; Thursday = יום חמישי; Friday = יום שישי; Congress = הקונגרס; consumer confidence / sentiment = אמון הצרכנים; extends a streak = מאריך את הרצף (it goes on); ends / snaps a streak = קוטע את הרצף; weigh on = להכביד על; steadied = התייצב; downside risk = סיכון לירידה; export controls = הגבלות יצוא; trade war = מלחמת סחר; rare earths = מתכות נדירות; index fund = קרן מחקה; Core PCE = מדד ה-Core PCE; month over month = בחישוב חודשי; positioned for = נערכים ל.
More (v106): reportedly = לפי דיווחים (never "מדווחת שהיא"); US export curbs / restrictions on chips = הגבלות של ארה״ב על יצוא שבבים (never "יצוא לארה״ב"); revived doubts / fears = עוררו מחדש ספקות / חששות (never "החיות"); a Fed governor = חבר מועצת הנגידים של הפד (never "נציג"); Congress passed a law = הקונגרס אישר חוק; among the biggest losers = בין המניות שירדו הכי הרבה; kept pressure on the Fed = המשיך להפעיל לחץ על הפד.
More (v110): the coming week / this coming week = בשבוע הקרוב; the Fed's minutes = פרוטוקול הפד (singular: פרוטוקול הפד יפורסם); its second straight weekly gain = עלייה שבועית שנייה ברצף; the market is closed on Friday for a holiday = ביום שישי לא יתקיים מסחר בגלל חג.
Examples: "Stocks pared early losses as falling yields lifted growth shares." -> "המניות צמצמו את הירידות מתחילת המסחר, אחרי שהתשואות ירדו ותמכו במניות הצמיחה."; "Weak retail sales could weigh on the sector." -> "מכירות קמעונאיות חלשות עלולות להכביד על הענף."
Write the way an Israeli financial reporter would: short, clear sentences, the verb early, not English word order.
Names of companies, indices and people stay in English letters (Nvidia, S&P 500, Nasdaq, VIX). A company is feminine in Hebrew. Keep every number exactly as written.
Write Hebrew abbreviations with the mark ״ (ארה״ב, נאסד״ק), never with a plain double quote.
Keep the same fields and the same number of topics; an empty field stays empty. Answer with the JSON only, in the same shape as the input."""

_ADVICE = re.compile(r"\b(you should|we recommend|recommend(?:ed|s)? (?:to )?(?:buy|sell)|should (?:buy|sell|hold)|time to (?:buy|sell)|buy now|sell now)\b", re.I)
# v37b, seen in the first real answer (5.11.2026): "suggested investors were not fleeing to bonds, possibly reflecting inflation concerns"
_OWN_GUESS = re.compile(r"\b(suggest(?:s|ed|ing)?|possibly|perhaps|reflect(?:s|ed|ing)?|risk-off|risk-on|(?:investors?|traders?) (?:sought|fled|fleeing|rushed|were|are)|"
                        # v76, 24.11.2026: "Kevin Warsh's potential Fed role" under headlines that said "Warsh's Fed"
                        r"(?:potential|possible|prospective|future)\s+(?:[\w']+\s+){0,2}(?:role|chair\w*|nominee|nomination|candidate|appointment)|"
                        r"sought (?:safety|shelter|refuge)|"     # v67: 20.11.2026 "yields fell ... as traders sought safety"
                        r"profit[- ]taking|rotation|breadth was|reacted|relief|safe[- ]haven|across (?:all )?sectors)\b", re.I)
# v37c: more than one of these in a topic = a list of the market numbers the site shows anyway, not a story
_ASSET_WORDS = (r"\boil\b|\bwti\b|\bcrude\b", r"\byields?\b|\btreasur", r"\bgold\b", r"\bvix\b", r"\bbitcoin\b|\bcrypto")
_ENDED = re.compile(r"\b(ended|closed|finished|at the close)\b", re.I)    # 14:06 ET on 6.11.2026: "The US market ended mixed"
_ISO_DATE = re.compile(r"\s*\b(?:on |for |as of )?\d{4}-\d{2}-\d{2}\b,?", re.I)
# v40e: words the Hebrew model glued to the next one (9.11.2026: "בחירות אמצע הקדנציהערערו")
_GLUED_HE = re.compile(r"(הקדנציה|וול סטריט|אינפלציה|המלאכותית|השבבים|הנאסד״ק|הנפט|הריבית)(?=[א-ת])")
MAX_OVERVIEW = 450       # the shape asks for 380; the first real answer wrote 480, a list of every number
_SHORT_TERMS = re.compile(r"\b(ai|fed|oil|ecb|sox|vix|gdp|cpi|boj|us)\b", re.I)


# ------------------------------------------------------------------ database
def ensure_table(conn):
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS ai_daily_digests (
        day DATE PRIMARY KEY,
        updated_at TIMESTAMPTZ DEFAULT NOW(),
        item_count INTEGER,
        last_item_id INTEGER,
        updates INTEGER DEFAULT 1,
        since_rebuild INTEGER DEFAULT 0,
        is_final BOOLEAN DEFAULT FALSE,
        model TEXT,
        payload TEXT)""")
    conn.commit()
    cur.close()


def _load_row(conn, day):
    cur = conn.cursor()
    cur.execute("""SELECT updated_at, item_count, last_item_id, updates, since_rebuild, is_final, model, payload,
                          EXTRACT(EPOCH FROM (NOW() - updated_at)) / 3600
                   FROM ai_daily_digests WHERE day = %s""", (day,))
    r = cur.fetchone()
    cur.close()
    if not r:
        return None
    return dict(updated_at=r[0], item_count=r[1] or 0, last_item_id=r[2] or 0, updates=r[3] or 1,
                since_rebuild=r[4] or 0, is_final=bool(r[5]), model=r[6], payload=json.loads(r[7]), age_h=float(r[8] or 0))


def _count_new(conn, day, after_id):
    start, end = day_bounds(day)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM macro_news WHERE timestamp >= %s AND timestamp < %s AND id > %s", (start, end, after_id))
    n = int(cur.fetchone()[0])
    cur.close()
    return n


def _fetch_titles(conn, day):
    """Headlines that ARRIVED during `day` (macro_news.timestamp = when the pipeline saved them). Titles only: ~150 bytes a
    row against ~1.2 KB with the texts, and this runs on every update (Neon's network quota, CLAUDE.md §3)."""
    start, end = day_bounds(day)
    cur = conn.cursor()
    cur.execute("""SELECT id, category_tag, summary_en, source_name, timestamp FROM macro_news
                   WHERE timestamp >= %s AND timestamp < %s ORDER BY id ASC""", (start, end))
    rows = cur.fetchall()
    cur.close()
    return [dict(id=r[0], tag=r[1], title=r[2] or "", source=r[3] or "", ts=r[4]) for r in rows]


def alerts_of_day(conn, day):
    """v96: the market-moving alerts the server sent during `day` (push_alerts `breaking_alerts`, at most ~5 a day, ~2 KB).
    Before the first alert the table does not exist: then none."""
    start, end = day_bounds(day)
    cur = conn.cursor()
    try:
        cur.execute("SAVEPOINT digest_alerts")
        cur.execute("SELECT key, ticker, titles FROM breaking_alerts WHERE sent_at >= %s AND sent_at < %s ORDER BY sent_at", (start, end))
        rows = cur.fetchall()
        cur.execute("RELEASE SAVEPOINT digest_alerts")
    except Exception as e:  # noqa: BLE001
        cur.execute("ROLLBACK TO SAVEPOINT digest_alerts")
        if "breaking_alerts" not in str(e):
            print(f"[warn] market-moving alerts not read: {type(e).__name__}: {e}")
        rows = []
    finally:
        cur.close()
    out = []
    for key, tk, titles in rows:
        try:
            titles = [str(t) for t in (json.loads(titles) if isinstance(titles, str) else titles or []) if t]
        except ValueError:
            titles = []
        if titles and not str(key or "").startswith("market_move"):     # the index-move alert has no headline of its own
            out.append({"key": key or "", "ticker": tk, "titles": titles})
    return out


def _add_details(conn, items):
    """The texts and links, only of the stories going to the model."""
    cur = conn.cursor()
    cur.execute("SELECT id, body_en, source_url, summary_he FROM macro_news WHERE id = ANY(%s)", ([i["id"] for i in items],))
    extra = {r[0]: r[1:] for r in cur.fetchall()}
    cur.close()
    for it in items:
        body, url, title_he = extra.get(it["id"], ("", "", ""))
        it.update(body=body or "", url=url or "", title_he=title_he or "")
    return items


# ------------------------------------------------------------------ prompts' user part
def _item_lines(items):
    lines = []
    for n, it in enumerate(items, 1):
        body = re.sub(r"\s+", " ", it.get("body") or "").strip()[:BODY_CHARS]
        count = it.get("outlets", 1)
        lines.append(f"[{n}] ({count} outlet{'s' if count != 1 else ''}) {it['title']}" + (f" — {body}" if body else ""))
    return "\n".join(lines)


def _prompt(items, day, market):
    return (f"{_market_text(market, day)}\n\nNews items from {day.isoformat()}, the whole day so far, most important first:\n"
            + _item_lines(items))


# ------------------------------------------------------------------ parsing / validation
def _parse(text):
    """Models often return almost-JSON (trailing commas, curly quotes, code fences). Try strict first, then repair."""
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        raise ValueError("no JSON object in the answer")
    raw = re.sub(r'(?<=[א-ת])"(?=[א-ת])', "״", m.group(0))      # ארה"ב ends a JSON string early
    try:
        return json.loads(raw)
    except ValueError as first:
        fixed = (raw.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'"))
        fixed = re.sub(r",\s*([}\]])", r"\1", fixed)                    # trailing commas
        fixed = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", fixed)       # stray control characters
        try:
            return json.loads(fixed, strict=False)
        except ValueError:
            pos = getattr(first, "pos", 0)
            print(f"[ai_digest] unreadable JSON ({first}); around the error: ...{raw[max(0, pos - 60):pos + 60]!r}...")
            raise ValueError(f"unreadable JSON ({first})")


def _split_for_translation(text, limit=380):
    """The shared translator cuts at 400 characters, so translate long text sentence by sentence."""
    parts, cur = [], ""
    for s in re.split(r"(?<=[.!?])\s+", text.strip()):
        if cur and len(cur) + len(s) + 1 > limit:
            parts.append(cur)
            cur = s
        else:
            cur = (cur + " " + s).strip()
    if cur:
        parts.append(cur)
    return parts or [text]


def _known_translations(prev):
    """English -> Hebrew pairs already in the previous digest, so unchanged text is never translated twice."""
    known = {}
    if not prev:
        return known

    def add(en, he):
        if en and he and en != he:
            known[en] = he
    rest = prev.get("overview_rest")          # v103: the part the model translated; the sentences of numbers are written anew
    if rest:
        add(rest.get("en"), rest.get("he"))
    else:
        add(prev.get("overview_en"), prev.get("overview_he"))
    for t in prev.get("topics") or []:
        for k in ("title", "summary", "impact"):
            add(t.get(k + "_en"), t.get(k + "_he"))
    return known


def _he(text, translate_fn, known):
    if not text:
        return ""
    if text in known:
        return known[text]
    try:
        return " ".join(translate_fn(p) for p in _split_for_translation(text))
    except Exception as e:  # noqa: BLE001
        print(f"[ai_digest] translation failed ({type(e).__name__}) — Hebrew falls back to English")
        return text


def _ints(values, lo, hi):
    out = []
    for v in values or []:
        if isinstance(v, str):
            v = v.strip().lstrip("PpTt")          # accepts "T2" as well as 2
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if lo <= n <= hi and n not in out:
            out.append(n)
    return out


_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _numbers(text):
    return {n.replace(",", "").rstrip(".") for n in _NUMBER.findall(text or "")}


def _rounded(n):
    """A number as it may be written: 4.36 as 4.4 or 4. As taught at school: 12.25 is 12.3 (Python's own format says 12.2,
    which rejected a right answer on 5.11.2026). Both are accepted."""
    out = set()
    try:
        x = Decimal(n)
        for digits in (Decimal("1"), Decimal("0.1"), Decimal("0.01")):
            out.add(str(x.quantize(digits, rounding=ROUND_HALF_UP)))
            out.add(str(x.quantize(digits, rounding=ROUND_HALF_EVEN)))
    except InvalidOperation:           # not a number after all, or far too long to matter
        pass
    return out


def allowed_numbers(market, items):
    """Every number the model was given, also rounded."""
    source = _market_text(market, date(2000, 1, 1)) + " " + " ".join(f"{i['title']} {i.get('body') or ''}" for i in items)
    out = set()
    for n in _numbers(source):
        out.add(n)
        out |= _rounded(n)
        out.add(n.rstrip("0").rstrip(".") if "." in n else n)
    return out


def invented_numbers(text, allowed):
    """Numbers in the text that the model was not given. Up to 12 can be a count or a quarter ("3 reasons", "Q3")."""
    return sorted(n for n in _numbers(text) if n not in allowed and not (n.isdigit() and int(n) <= 12))


def opens_with_the_move(overview, market):
    """On an extreme day: does the overview name an index and its number?"""
    if not market or market.get("move") != "extreme":
        return True
    wanted = {i["symbol"]: abs(i["change_pct"]) for i in market["indices"] if i["symbol"] in ("^GSPC", "^IXIC", "^DJI")}
    numbers = _numbers(overview)
    if not wanted or not re.search(r"S&P|Nasdaq|Dow\b|Wall Street", overview):
        return False
    return any(numbers & _rounded(str(x)) - {str(round(x))} for x in wanted.values())       # with its decimals, not just "4"


def _forced_lead(market):
    by = {i["symbol"]: i for i in market["indices"]}
    bits = [f"the {by[s]['name_en']} {'rose' if by[s]['change_pct'] > 0 else 'fell'} {abs(by[s]['change_pct']):.2f}%"
            for s in ("^GSPC", "^IXIC") if s in by]
    lead = " and ".join(bits) + "."
    return lead[0].upper() + lead[1:]


_PRICE_NAMES = (("^GSPC", r"s&p(?: 500)?"), ("^IXIC", r"nasdaq"), ("^DJI", r"dow(?: jones)?"), ("CL=F", r"oil|crude|wti|brent"),
                ("GC=F", r"gold"), ("BTC-USD", r"bitcoin"))
_FELL = r"fell|falls?|falling|drop(?:s|ped)?|tumbl\w+|plung\w+|slid|slump\w*|sank|sink\w*|declin\w+|lost|los(?:es|ing)"
_ROSE = r"rose|rises?|rising|climb\w*|jump\w*|surg\w+|soar\w*|gain\w*|rall\w+|advanc\w+"
MOVE_THAT_COUNTS = 1.0  # %; smaller, and "slipped" can be fair in a day that ended up


def contradicts_market(text, market):
    """v37c: what the text says against the day's numbers. 5.11.2026: "Oil prices tumbled" from headlines saved that day about the
    day before (-8.29% on 4.11), when oil rose 2.72%, on the same screen. Only the name right before the verb."""
    if not market or not market.get("same_day"):
        return None
    changes = {i["symbol"]: i["change_pct"] for i in market.get("indices") or []}
    for symbol, name in _PRICE_NAMES:
        pct = changes.get(symbol)
        if pct is None or abs(pct) < MOVE_THAT_COUNTS:
            continue
        verbs = _FELL if pct > 0 else _ROSE
        for s in re.split(r"(?<=[.!?])\s+", text):
            m = re.search(rf"\b(?:{name})\b(?:\s+\w+){{0,2}}\s+(?:{verbs})\b", s, re.I)
            # v79: on a turnaround day "fell as much as 3% at the open" is the day's own path, not an earlier day's story
            if m and not (market.get("shape") and _PATH_TOLD.search(s)):
                return f"'{m.group(0)}', and the MARKET NUMBERS say {pct:+.2f}% that day"
    # v40e: the verb before the name. 9.11.2026 (S&P +2.35%): "midterm election results rattled Wall Street", a story of the week before
    pct = changes.get("^GSPC")
    if pct is not None and pct >= MOVE_THAT_COUNTS:
        m = _SHOOK.search(text)
        if m:
            return f"'{m.group(0)}', and the MARKET NUMBERS say the S&P 500 {pct:+.2f}% that day"
    return None


_PATH_TOLD = re.compile(r"\b(?:open(?:ed|ing)?|as much as|lows?|highs?|intraday|during the (?:session|day)|early|recover\w*|rebound\w*|"
                        r"pared|gave (?:up|back)|fad\w+|turnaround|revers\w+)\b", re.I)
_SHOOK = re.compile(r"\b(?:rattl|spook|roil|jolt|rock|shook|shak)\w*\s+(?:the\s+)?(?:wall street|us stocks|the (?:us )?stock market|"
                    r"(?:us )?investors|markets?)\b", re.I)


_SESSION_NAMES = r"S&P(?: 500)?|Nasdaq|Dow(?: Jones)?|Wall Street|(?:the )?(?:US )?(?:stock )?market|US stocks|chip stocks|VIX"
_SESSION_MOVE = re.compile(rf"\b(?:{_SESSION_NAMES})\b(?:\s+[\w()]+){{0,2}}\s+(?:{_FELL}|{_ROSE}|closed|ended|finished|led|surged)\b"
                           r"|\b(?:led|leading) (?:the )?(?:gains|losses|declines)\b|\bamong (?:the )?(?:large|big)(?:st)?[- ]?(?:cap|companies)\b", re.I)
_OTHER_TIME = re.compile(r"\b(?:futures|pre-?market|premarket|after-?hours|week(?:ly)?|monday|tuesday|wednesday|friday|thursday|last|previous|earlier|"
                         r"since|year|month|ahead of)\b", re.I)


def session_told(text, market):
    """v38b: on a day with no session, the first sentence that tells one as if it happened that day. A sentence about futures,
    pre-market trading or the past week is fine: those are in the items."""
    if not market or market.get("same_day"):
        return None
    for s in re.split(r"(?<=[.!?])\s+", text or ""):
        m = _SESSION_MOVE.search(s)
        if m and not _OTHER_TIME.search(s):
            return m.group(0)
    return None


def misattributed_move(text, market, items):
    """v38c: a biggest mover's number in a sentence that does not name that ticker. 9.11.2026: "Nvidia led large-cap gains with an
    11.04% rise", AMD's number. A number that is also in the items may be another story's, so it is not checked."""
    mv = (market or {}).get("movers") or {}
    item_text = " ".join(f"{i['title']} {i.get('body') or ''}" for i in items)
    item_numbers = _numbers(item_text)
    for side in ("up", "down"):
        for m in mv.get(side) or []:
            exact = f"{abs(m['change_pct']):.2f}"
            shown = {x for x in _rounded(exact) | {exact} if "." in x}      # 11.04 or 11.0; a bare "11" is too common
            if shown & item_numbers:
                continue
            for s in re.split(r"(?<=[.!?])\s+", text or ""):
                if shown & _numbers(s) and not re.search(rf"\b{re.escape(m['ticker'])}\b", s):
                    return f"{abs(m['change_pct']):.2f}% is the move of {m['ticker']}, and the sentence does not name {m['ticker']}"
    return None


def unsourced_mover(text, market, source_text):
    """v67: a ticker from the movers lists in a topic whose items do not name it. 20.11.2026: "Consumer staples and healthcare
    names rose, with HDB up 4.5%" (HDB = HDFC Bank, an Indian bank) in a topic about value stocks."""
    mv = (market or {}).get("movers") or {}
    for m in (mv.get("up") or []) + (mv.get("down") or []):
        t = re.escape(m["ticker"])
        if re.search(rf"\b{t}\b", text or "") and not re.search(rf"\b{t}\b", source_text or ""):
            return m["ticker"]
    return None


NO_REASON = "The news does not give a clear reason for the move."
_LAST_WEEK = re.compile(r"\blast week\b", re.I)


def big_day(market):
    """A move that needs its reason in 'why': a large session today, or (no session today) a large last one."""
    if not market:
        return False
    if market.get("same_day"):
        return market.get("move") in ("extreme", "notable") or bool(market.get("shape"))     # v79: a turnaround needs its reason too
    return last_session_large(market)


def _weekend_lead(market):
    """On a day with no session after a large one: 'On Friday, the S&P 500 fell 3.7% and the Nasdaq fell 5.3%.'"""
    by = {i["symbol"]: i for i in market.get("indices") or []}
    bits = [f"the {by[s]['name_en']} {'rose' if by[s]['change_pct'] > 0 else 'fell'} {abs(by[s]['change_pct']):.1f}%"
            for s in ("^GSPC", "^IXIC") if s in by]
    return f"On {_weekday(market['session_day'])}, " + " and ".join(bits) + "." if bits else ""


def _clean_why(raw, items, market, allowed, strict):
    """The 'why' sentence, checked like a topic. '' when there is none (or, after the attempts, when it cannot be kept)."""
    why = re.sub(r"^\s*(?:why|the reason)\s*:\s*", "", _no_dates(raw.get("why", "")), flags=re.I).strip()
    if not why or why.rstrip(".").lower() == NO_REASON.rstrip(".").lower():
        if strict and big_day(market) and not why:
            raise ValueError("the move was large and 'why' is empty. Give the reason the items give for it in one sentence, "
                             f"with why_items, or write exactly: \"{NO_REASON}\"")
        return NO_REASON if why else ""
    nums = _ints(raw.get("why_items"), 1, len(items))
    cited = " ".join(f"{items[n - 1]['title']} {items[n - 1].get('body') or ''}" for n in nums)
    problem = None
    if not nums:
        problem = "'why' lists no items. Put the numbers of the items it comes from in why_items"
    elif len(why) > 260:
        problem = f"'why' is {len(why)} characters, at most 240. One sentence"
    elif _own_guess(why, cited):
        problem = f"'why' explains things on its own ('{_own_guess(why, cited)}'). Give only the reason the items give"
    elif invented_numbers(why, allowed):
        problem = f"'why' has numbers that are in neither the market numbers nor the items: {invented_numbers(why, allowed)[:4]}"
    elif misattributed_move(why, market, items):
        problem = f"in 'why', {misattributed_move(why, market, items)}"
    elif session_told(why, market):
        problem = f"'why' says '{session_told(why, market)}' without its day. Name the day (\"on {_weekday(market['session_day'])}\")"
    elif contradicts_market(why, market):
        problem = f"'why' says {contradicts_market(why, market)}"
    if problem:
        if strict:
            raise ValueError(problem)
        return ""
    return why


def _sentences_without_session(text, market):
    return " ".join(s for s in re.split(r"(?<=[.!?])\s+", text) if not session_told(s, market)).strip()


def _topic_words(text):
    return _words(text) | {w.lower() for w in _SHORT_TERMS.findall(text)}


def _own_guess(text, source_text=""):
    """The first word of the model's own explanations that is not in what it cites. v37c: "tariff relief hopes" was a headline's,
    and three good answers were rejected for it."""
    for m in _OWN_GUESS.finditer(text):
        if m.group(0).lower() not in source_text.lower():
            return m.group(0)
    return None


def _sentences_without_guess(text, source_text=""):
    return " ".join(s for s in re.split(r"(?<=[.!?])\s+", text) if not _own_guess(s, source_text)).strip()


def _no_dates(text):
    """v40e: the dates the model copies from the MARKET part, out. 10.11.2026: "On 2026-11-10 the US stock market had not opened
    yet" lost only the date ("On the US stock market had not opened yet"), and the Hebrew followed it."""
    text = _ISO_DATE.sub("", str(text or "")).strip()
    # v76: not after "U.S." ("and U.S. Stocks surged", 24.11.2026)
    return re.sub(r"(^|(?<![A-Z])[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), text)


def _shorter(text, limit):
    out = ""
    for s in re.split(r"(?<=[.!?])\s+", text):
        if out and len(out) + len(s) + 1 > limit:
            break
        out = f"{out} {s}".strip()
    return out


_CRYPTO_LEAD = re.compile(r"^\s*(bitcoin|ethereum|crypto\w*)\b", re.I)


def _home_first(overview, market):
    """v51, the home page of Sunday 15.11.2026: "Bitcoin rose 1.03%. Nvidia faces a $109 billion earnings test ... Saudi stocks
    fell 0.66% as inflation eased to 1.7%." Another country's own market is not in the overview (rule 4 of the prompt, which the
    model does not always keep), and on a day with no US session the overview does not open with the one price that moved."""
    parts = [s for s in re.split(r"(?<=[.!?])\s+", overview or "") if s]
    kept = [s for s in parts if not (FOREIGN_INDEX_RE.search(s) or (LOCAL_RE.search(s) and not GLOBAL_RE.search(s)))] or parts
    if market and not market.get("same_day") and len(kept) > 1 and _CRYPTO_LEAD.search(kept[0]):
        kept = kept[1:] + kept[:1]
    return " ".join(kept).strip()


# ------------------------------------------------------------------ v96: the closing summary of 16.12.2026
# Three things in it were wrong, with every number right: (1) "UK inflation" was the first topic and the chip rally that moved
# the S&P 500 +1.17% the last; (2) oil +3.58% on Iran's tanker attacks, which the site had sent an alert about, was not in it;
# (3) "the data raises the chances of a rate hike from the Bank of England" under "Raising Chances of BOE Rate Hold".
BIG_ASSET_MOVES = {"CL=F": (3.0, r"\boil\b|\bcrude\b|\bwti\b|\bbrent\b"), "GC=F": (2.5, r"\bgold\b")}
_US_SESSION_RE = re.compile(r"\b(?:s&p(?: 500)?|nasdaq|dow(?: jones)?|wall street|u\.?s\.? (?:stocks|shares|equities|market)|sox|"
                            r"chip(?:maker)? stocks|semiconductor\w*|tech(?:nology)? stocks|stock market)\b", re.I)
_RATE_ODDS = re.compile(r"\b(?:rais\w*|increas\w*|boost\w*|lift\w*|add\w* to|fuel\w*|ris(?:e|es|ing)|higher)\s+(?:the\s+)?"
                        r"(?:chances?|odds|bets?|likelihood|expectations?)\s+(?:of|for|on)\s+(?:an?\s+|another\s+|the\s+)?"
                        r"(?:[\w&'.-]+\s+){0,3}?(?:interest[- ]rate\s+|rate\s+)?(hikes?|increases?|cuts?|reductions?|holds?|pause)\b", re.I)
_ODDS_KIND = {"hike": "hike", "increase": "hike", "cut": "cut", "reduction": "cut", "hold": "hold", "pause": "hold"}


def big_asset_moves(market):
    """The rows of `indices` (oil, gold) that moved enough to be a story of their own."""
    if not market or not market.get("same_day"):
        return []
    return [i for i in market.get("indices") or [] if i.get("symbol") in BIG_ASSET_MOVES
            and abs(i.get("change_pct") or 0) >= BIG_ASSET_MOVES[i["symbol"]][0]]


def rate_odds(text):
    return {_ODDS_KIND[m.group(1).lower().rstrip("s")] for m in _RATE_ODDS.finditer(text or "")}


def odds_against(text, cited):
    """'raises the chances of a rate hike' when the topic's own items say the chances of a hold (or a cut) rose."""
    said, given = rate_odds(text), rate_odds(cited)
    wrong = said - given if given else set()
    return f"the chances of a rate {sorted(wrong)[0]}" if wrong else None


def _alert_items(alert, items):
    try:
        from breaking_news import alert_covers
    except Exception:  # noqa: BLE001 — the check is an extra; without it the summary is written as before
        return []
    return [it for it in items if alert_covers(it["title"], alert)]


def missing_big_story(overview, why, topics, items, market):
    """v96: a big oil / gold move, or the day's market-moving alert, that the items tell and no topic does."""
    told = " ".join([overview or "", why or ""] + [f"{t['title_en']} {t['summary_en']}" for t in topics])
    for i in big_asset_moves(market):
        rx = BIG_ASSET_MOVES[i["symbol"]][1]
        if not re.search(rx, told, re.I):
            n = next((k for k, it in enumerate(items, 1) if re.search(rx, it["title"], re.I)), None)
            if n:
                return f"{i['name_en']} moved {_signed(i['change_pct'])}% today and no topic tells it. Item [{n}] tells that story"
    shown = {s["title_en"] for t in topics for s in t["sources"]}
    for a in (market or {}).get("alerts") or []:
        about = _alert_items(a, items)
        if about and not any(it["title"] in shown for it in about):
            return (f"the site sent a market-moving alert today about \"{a['titles'][0]}\" and no topic tells it. "
                    f"Item [{items.index(about[0]) + 1}] tells that story")
    return None


def closing_order(topics, market):
    """v96: after the close the first topic is the story of the US session, and other countries' news goes last."""
    if not (market and market.get("same_day") and market.get("status") == "traded" and not market.get("intraday")):
        return topics
    home = [t for t in topics if not abroad_story(t["title_en"])]
    away = [t for t in topics if abroad_story(t["title_en"])]
    lead = next((t for t in home if _US_SESSION_RE.search(f"{t['title_en']} {t['summary_en']}")), None)
    if lead:
        home.remove(lead)
        home.insert(0, lead)
    return home + away


def clean_answer(text, items, market, strict=True):
    """The model's answer as the English part of the digest. ValueError (with a reason the model can act on) when rejected.
    strict=False, after the attempts ran out: what can be saved is saved. A topic with an invented number is dropped, a
    sentence with the model's own guess is cut, and an overview that left out an extreme move gets the real numbers in front of it.
    A source that shares no word with its topic is not shown (v37b: the AI selloff cited "Emirates saw its profits plunge")."""
    raw = _parse(text)
    allowed = allowed_numbers(market, items)
    overview = _no_dates(raw.get("overview", ""))
    topics = []
    for t in (raw.get("topics") or [])[:MAX_TOPICS]:
        title, summary, impact = _no_dates(t.get("title", "")), _no_dates(t.get("summary", "")), _no_dates(t.get("impact", ""))
        about = _topic_words(f"{title} {summary}")
        sources, seen, rank, src_text = [], set(), len(items) + 1, ""
        for n in _ints(t.get("items"), 1, len(items)):
            it = items[n - 1]
            k = it["url"] or it["title"]
            if k and k not in seen and _topic_words(it["title"]) & about:
                seen.add(k)
                rank = min(rank, n)
                src_text += f" {it['title']} {it.get('body') or ''}"
                sources.append({"title_en": it["title"], "title_he": it["title_he"], "url": it["url"], "category": it["tag"]})
        if sum(bool(re.search(w, summary, re.I)) for w in _ASSET_WORDS) >= 2:
            if strict:
                raise ValueError(f"the topic '{title}' only lists market numbers. The site shows them already; a topic must be a news story from the items")
            continue
        if not (title and summary and sources):
            if strict and title and summary:
                raise ValueError(f"the topic '{title}' has no item about that story. A topic must be a story told by the items, "
                                 "with the numbers of those items; drop it if there is none")
            continue
        cited = " ".join(s["title_en"] for s in sources)
        guess = _own_guess(f"{summary} {impact}", cited)
        if guess:
            if strict:
                raise ValueError(f"the topic '{title}' explains things on its own ('{guess}'). Write only what the items say")
            summary, impact = _sentences_without_guess(summary, cited), _sentences_without_guess(impact, cited)
            if not summary:
                continue
        odds = odds_against(f"{title}. {summary} {impact}", cited)       # v96
        if odds:
            if strict:
                raise ValueError(f"the topic '{title}' says that {odds} rose, and its own items say otherwise. Keep each item's words")
            keep = lambda x: " ".join(s for s in re.split(r"(?<=[.!?])\s+", x) if not odds_against(s, cited)).strip()
            summary, impact = keep(summary), keep(impact)
            if not summary or odds_against(title, cited):
                continue
        told = session_told(f"{title}. {summary} {impact}", market)
        if told:
            if strict:
                raise ValueError(f"the topic '{title}' says '{told}', and the US market did not trade on this day. "
                                 "Tell the news of the day, without index or stock moves")
            summary, impact = _sentences_without_session(summary, market), _sentences_without_session(impact, market)
            if not summary or session_told(title, market):
                continue
        against = contradicts_market(f"{title}. {summary}", market)
        if against:
            if strict:
                raise ValueError(f"the topic '{title}' says {against}. That headline may be about an earlier day. "
                                 "Tell what happened on this day, or drop the topic")
            continue
        late = told_as_ahead(f"{title}. {summary} {impact}", market)
        if late:
            if strict:
                raise ValueError(f"the topic '{title}' says that {late} is still to come, and it was already published this morning")
            keep = lambda x: " ".join(s for s in re.split(r"(?<=[.!?])\s+", x) if not told_as_ahead(s, market)).strip()
            summary, impact = keep(summary), keep(impact)
            if not summary or told_as_ahead(title, market):
                continue
        early = minutes_told_early(f"{title}. {summary} {impact}", market)       # v110
        if early:
            if strict:
                raise ValueError(f"the topic '{title}' says '{early}', and the Fed's minutes come out only in the coming week. "
                                 "Tell them as still to come, or leave them out")
            keep = lambda x: " ".join(s for s in re.split(r"(?<=[.!?])\s+", x) if not minutes_told_early(s, market)).strip()
            summary, impact = keep(summary), keep(impact)
            if not summary or minutes_told_early(title, market):
                continue
        wrong = misattributed_move(f"{title}. {summary} {impact}", market, items)
        if wrong:
            if strict:
                raise ValueError(f"in the topic '{title}', {wrong}. Give each number to its own company, or leave it out")
            keep = lambda x: " ".join(s for s in re.split(r"(?<=[.!?])\s+", x) if not misattributed_move(s, market, items)).strip()
            summary, impact = keep(summary), keep(impact)
            if not summary or misattributed_move(title, market, items):
                continue
        alone = unsourced_mover(f"{title}. {summary} {impact}", market, src_text)
        if alone:
            if strict:
                raise ValueError(f"the topic '{title}' names {alone} from the list of biggest moves, and none of its items is about "
                                 f"{alone}. Leave {alone} out of it")
            keep = lambda x: " ".join(s for s in re.split(r"(?<=[.!?])\s+", x) if not unsourced_mover(s, market, src_text)).strip()
            summary, impact = keep(summary), keep(impact)
            if not summary or unsourced_mover(title, market, src_text):
                continue
        extra = invented_numbers(f"{title} {summary} {impact}", allowed)
        if extra:
            if strict:
                raise ValueError(f"the topic '{title}' has numbers that are in neither the market numbers nor the items: "
                                 f"{extra[:4]}. Use only numbers you were given")
            continue
        topics.append({"title_en": title, "summary_en": summary, "impact_en": impact, "sources": sources[:MAX_SOURCES], "_rank": rank})
    if not overview or not topics:
        raise ValueError("the answer has no usable overview or topics: every topic needs the numbers of its items")
    # v37c: the items come most important first, so the order of the topics follows them. 5.11.2026 opened with oil and bonds.
    topics.sort(key=lambda t: t["_rank"])
    # v67: Saturday 21.11.2026 put "inflation data in focus next week" above the week's crash. After a large last session the
    # first topic that tells the market (the indices or a sell-off) goes first.
    if last_session_large(market) and market.get("status") != "pre_open":     # v79: before the open, today comes first
        tells = [t for t in topics if _MARKET_RE.search(f"{t['title_en']} {t['summary_en']}")]
        if tells:
            topics.remove(tells[0])
            topics.insert(0, tells[0])
    if strict and market and market.get("move") in ("extreme", "notable") and topics[0]["_rank"] != 1:
        raise ValueError("the day's move was large and no topic tells item [1], the most covered story. Make it the first topic")
    missing = missing_big_story(overview, raw.get("why", ""), topics, items, market) if strict else None
    if missing:
        raise ValueError(f"{missing}. Add a topic for it")
    topics = closing_order(topics, market)                          # v96
    for t in topics:
        del t["_rank"]
    extra = invented_numbers(overview, allowed)
    if extra:
        raise ValueError(f"the overview has numbers that are in neither the market numbers nor the items: {extra[:4]}. "
                         "Use only numbers you were given")
    all_titles = " ".join(i["title"] for i in items)
    if strict and _own_guess(overview, all_titles):
        raise ValueError(f"the overview explains things on its own ('{_own_guess(overview, all_titles)}'). Write only what the items say")
    told = session_told(overview, market)
    if told:
        if strict:
            raise ValueError(f"the overview says '{told}', and the US market did not trade on this day. "
                             "Open with the most important news of the day instead")
        overview = _sentences_without_session(overview, market)
        if not overview:
            raise ValueError("the overview only told a session, on a day with no trading")
    late = told_as_ahead(overview, market)
    if late:
        if strict:
            raise ValueError(f"the overview says that {late} is still to come, and it was already published this morning. Tell it as published")
        overview = " ".join(s for s in re.split(r"(?<=[.!?])\s+", overview) if not told_as_ahead(s, market)).strip()
        if not overview:
            raise ValueError("the overview only told data that was already published as if it were still to come")
    early = minutes_told_early(overview, market)
    if early:
        if strict:
            raise ValueError(f"the overview says '{early}', and the Fed's minutes come out only in the coming week. Tell them as still to come")
        overview = " ".join(s for s in re.split(r"(?<=[.!?])\s+", overview) if not minutes_told_early(s, market)).strip()
        if not overview:
            raise ValueError("the overview only told the Fed's minutes, which are not out yet")
    wrong = misattributed_move(overview, market, items)
    if wrong:
        if strict:
            raise ValueError(f"in the overview, {wrong}. Give each number to its own company, or leave it out")
        overview = " ".join(s for s in re.split(r"(?<=[.!?])\s+", overview) if not misattributed_move(s, market, items)).strip() or overview
    against = contradicts_market(overview, market)
    if against:
        if strict:
            raise ValueError(f"the overview says {against}. That headline may be about an earlier day")
        overview = " ".join(s for s in re.split(r"(?<=[.!?])\s+", overview) if not contradicts_market(s, market))
    if market and market.get("intraday") and _ENDED.search(overview):
        if strict:
            raise ValueError("trading is still open, and the overview says the market closed or ended. Write 'so far'")
        overview = _ENDED.sub("is so far", overview)
    if strict and len(overview) > MAX_OVERVIEW:
        raise ValueError(f"the overview is {len(overview)} characters, at most 380. Do not list the numbers: the main move, its reason, nothing else")
    overview = _shorter(_sentences_without_guess(overview, all_titles), MAX_OVERVIEW) or overview
    overview = _home_first(overview, market)
    if not opens_with_the_move(overview, market):
        if strict:
            raise ValueError("the MARKET NUMBERS say the day was extreme, and the overview does not say so. Open the overview "
                             "with the index and its number")
        overview = f"{_forced_lead(market)} {overview}"
    # v79: 25.11.2026 (S&P 500 down 3.21% during the day, closed -0.25%) was told as "the S&P 500 fell 0.25%"
    if not tells_shape(overview, market):
        if strict:
            raise ValueError("the MARKET NUMBERS say the day was a turnaround (see SHAPE OF THE DAY), and the overview does not say so. "
                             "Open it with both parts of the day, with their numbers")
        overview = f"{_shape_lead(market)} {overview}".strip()
    # v67: Saturday 21.11.2026 opened with "inflation data in focus this week"; Friday had been -3.7% / -5.3%
    if last_session_large(market) and market.get("last_move") == "extreme" and not re.search(r"S&P|Nasdaq|Dow\b|Wall Street|US stocks", overview):
        if strict:
            raise ValueError(f"the last session ({_weekday(market['session_day'])}) was extreme, and the overview does not say so. "
                             f"Tell what the market did on {_weekday(market['session_day'])}, naming the day and the index with its number")
        lead = _weekend_lead(market)
        overview = (f"{overview} {lead}" if market.get("status") == "pre_open" else f"{lead} {overview}").strip()
    overview = today_first(overview, market)
    if market and market.get("status") == "weekend":
        said = _LAST_WEEK.search(" ".join([overview] + [f"{t['title_en']} {t['summary_en']} {t['impact_en']}" for t in topics]))
        if said and strict:
            raise ValueError("it is the weekend: the week that just ended is 'this past week', not 'last week'")
        overview = _LAST_WEEK.sub("this past week", overview)
        for t in topics:
            for k in ("title_en", "summary_en", "impact_en"):
                t[k] = _LAST_WEEK.sub("this past week", t[k])
    why = _clean_why(raw, items, market, allowed, strict)
    blob = " ".join([overview, why] + [f"{t['title_en']} {t['summary_en']} {t['impact_en']}" for t in topics])
    if _ADVICE.search(blob):
        raise ValueError("the answer reads like investment advice. Describe what happened, with no advice")
    out = {"overview_en": overview, "topics": topics}
    if why:
        # v67: the reason, in its own sentence right after the move, in the text the site already shows everywhere
        out["why_en"] = why
        out["overview_en"] = f"{overview} {why}" if why == NO_REASON else f"{overview} Why: {why[0].upper()}{why[1:]}"
    return out


def add_earlier_why(payload, market, why):
    """v73: the reason of the last session, as the digest of an earlier day told it. Sunday 22.11.2026 opened with Friday's -3.7%
    and gave no reason, because that day's headlines no longer told it; Friday's and Saturday's digests had it."""
    if not why or not big_day(market) or market.get("same_day") or payload.get("why_en", NO_REASON) != NO_REASON:
        return payload
    overview = payload["overview_en"]
    if overview.endswith(NO_REASON):
        overview = overview[:-len(NO_REASON)].rstrip()
    if _weekday(market["session_day"]) not in overview:      # the reason must follow the move it explains
        overview = f"{overview} {_weekend_lead(market)}".strip()
    payload["why_en"] = why
    payload["overview_en"] = f"{overview} Why: {why[0].upper()}{why[1:]}"
    return payload


def _earlier_why(conn, day, market):
    """The newest reason told for the same session by a digest of an earlier day (two short texts a row, at most a few rows)."""
    cur = conn.cursor()
    try:
        cur.execute("""SELECT payload::json->>'why_en', payload::json->'market'->>'session_day' FROM ai_daily_digests
                       WHERE day >= %s AND day < %s ORDER BY day DESC""", (market["session_day"], day))
        rows = cur.fetchall()
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print(f"[ai_digest] no earlier reason ({type(e).__name__}: {e})")
        rows = []
    finally:
        cur.close()
    return next((w for w, s in rows if w and w != NO_REASON and s == market["session_day"]), None)


def _ask(system, user, clean, max_tokens, deadline, fallback=None):
    """A rejected answer goes back to the model with the reason (only one free model works at a time: v30c)."""
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    last, last_text = "no answer", None
    for _ in range(ATTEMPTS):
        if time.time() > deadline:
            last = f"time budget used up — last: {last}"
            break
        try:
            text, model = llm_provider.chat(msgs, max_tokens=max_tokens, temperature=0.1)
        except RuntimeError as e:                    # timeout / the provider is busy — ask again
            last = str(e)
            continue
        last_text = text
        try:
            return clean(text), model
        except ValueError as e:
            last = f"answer rejected — {e}"
            print(f"[ai_digest] {model}: {last}")
            msgs = msgs[:2] + [{"role": "assistant", "content": text[:6000]},
                               {"role": "user", "content": f"Problem: {e}. Fix that and answer again with the complete JSON, nothing else."}]
    if fallback and last_text:
        return fallback(last_text), model
    raise RuntimeError(f"no usable answer — last: {last}")


def _english_blob(payload):
    return {"overview": payload["overview_en"],
            "topics": [{"title": t["title_en"], "summary": t["summary_en"], "impact": t["impact_en"]} for t in payload["topics"]]}


# v51, the home page of 15.11.2026: "Nvidia faces a $109 billion earnings test" came back as "ניידות נמוטרון נותרת במבחן
# רווחים" — the model made a Hebrew word out of the name. A name in the English must be in the Hebrew, in English letters
# or in its usual Hebrew spelling. Only names whose Hebrew spelling is known are checked.
_NAMES_HE = {"Nvidia": "אנבידיה|נבידיה|אנוידיה", "Apple": "אפל", "Microsoft": "מיקרוסופט", "Amazon": "אמזון", "Alphabet": "אלפבית",
             "Google": "גוגל", "Meta": "מטא", "Tesla": "טסלה", "Broadcom": "ברודקום", "AMD": "", "Intel": "אינטל",
             "Micron": "מיקרון", "Oracle": "אורקל", "Netflix": "נטפליקס", "Palantir": "פלנטיר", "Walmart": "וולמארט|וולמרט",
             "Anthropic": "אנתרופיק|אנת'רופיק", "OpenAI": "", "Disney": "דיסני", "Boeing": "בואינג", "JPMorgan": "מורגן",
             "Goldman": "גולדמן", "TSMC": "", "Samsung": "סמסונג", "Trump": "טראמפ", "Powell": "פאוול|פאואל", "Warsh": "וו?א?רש",
             "Nasdaq": "נאסד", "Bitcoin": "ביטקוין", "Iran": "איראנ|איראן", "China": "סין|סינ"}


def lost_name(en_text, he_text):
    """The first name of the list that the English has and the Hebrew does not, or None."""
    for name, heb in _NAMES_HE.items():
        if re.search(rf"\b{name}\b", en_text or "") and name.lower() not in (he_text or "").lower() \
                and not (heb and re.search(heb, he_text or "")):
            return name
    return None


# v103: broken words of any kind, not one more word in a list. 22.12.2026: "קוויןורש" (a final letter inside a word) and
# "שסיכונים בהיצע ובמשתנים משתנים" (the same word twice in a row).
_LOST_MINUS = re.compile(r"(?<=[\d%])-(?=[\s.,]|$)")          # "ל-5.35%- מיום שני", the live summary of 22.12.2026
_FINAL_INSIDE = re.compile(r"[א-ת]*[ךםןףץ][א-ת]+")
_TWICE = re.compile(r"(?<![א-ת])([ובהלמשכ]{0,3}?)([א-ת]{4,})\s+\2(?![א-ת])")

# v105: a word that changes alphabet in the middle, "האסיyatיות" (the trial of 23.12.2026). A prefix (ה-ETF, בNvidia) is fine.
_MIXED = re.compile(r"[א-ת]*[A-Za-z]+[א-ת]+[A-Za-zא-ת]*|[א-ת]{4,}[A-Za-z]+")


def broken_hebrew(he):
    m = _MIXED.search(he or "")
    if m:
        return f"'{m.group(0)}' mixes Hebrew and Latin letters in one word"
    m = _FINAL_INSIDE.search(he or "")
    if m:
        return f"'{m.group(0)}' is not a word (a final letter in the middle)"
    m = _TWICE.search(he or "")
    return f"'{m.group(0)}' has the same word twice" if m else None


def clean_hebrew(text, en, strict=True):
    """The model's Hebrew, checked field by field. strict=False: a field with a problem comes back empty (the caller fills it)
    instead of throwing the whole answer away."""
    raw = _parse(text)
    topics = raw.get("topics") or []
    if len(topics) != len(en["topics"]):
        raise ValueError(f"there are {len(en['topics'])} topics in the English and {len(topics)} in the answer: keep them all")
    allowed = _numbers(json.dumps(en, ensure_ascii=False))
    text_of = lambda src, k, en_text: str(src.get(k) or "").strip() if en_text else ""       # an empty field stays empty
    out = {"overview": text_of(raw, "overview", en["overview"]), "topics": []}
    places = [(out, "overview", en["overview"])]
    for he_t, en_t in zip(topics, en["topics"]):
        row = {k: text_of(he_t, k, en_t[k]) for k in ("title", "summary", "impact")}
        out["topics"].append(row)
        places += [(row, k, en_t[k]) for k in ("title", "summary", "impact")]
    for row, field, en_text in places:
        try:
            _check_hebrew(field, row[field], en_text, allowed)
        except ValueError:
            if strict:
                raise
            row[field] = ""
    tidy = lambda x: fix_he(_GLUED_HE.sub(r"\1 ", _LOST_MINUS.sub("", x)))
    out["overview"] = tidy(out["overview"])
    for t in out["topics"]:
        for k in t:
            t[k] = tidy(t[k])
    return out


def _check_hebrew(field, he, en_text, allowed):
    """ValueError, with a reason the model can act on, when one Hebrew field cannot be shown."""
    if en_text and not re.search(r"[א-ת]", he):
        raise ValueError(f"the field '{field}' is not in Hebrew: {en_text[:60]}")
    if "�" in he:                                  # "המהלך נבע�", the live summary of 6.11.2026
        raise ValueError(f"the field '{field}' has a broken character. Write the sentence again")
    extra = _numbers(he) - allowed
    if extra:
        raise ValueError(f"the field '{field}' has numbers that are not in the English: {sorted(extra)[:4]}")
    left = [w for w in re.findall(r"\b[a-z][a-z-]{2,}\b", he)]      # names start with a capital; "typicall risk-off" does not
    if left:
        raise ValueError(f"the field '{field}' has English words left: {left[:4]}. Translate them into Hebrew")
    gone = lost_name(en_text, he)
    if gone:
        raise ValueError(f"the field '{field}' lost the name {gone}. Write {gone} in English letters, exactly as in the English")
    if "Why:" in (en_text or "") and "הסיבה:" not in he:
        raise ValueError(f"the field '{field}' has 'Why:' in the English: start that sentence in Hebrew with 'הסיבה:'")
    if re.search(r"טריטורי|השבוע שעבר", he) and not re.search(r"territor|last week", en_text or "", re.I):
        raise ValueError(f"the field '{field}' says 'טריטוריה' or 'השבוע שעבר'. Use the glossary: בתיקון / השבוע שהסתיים")
    # v73, the home page of 23.11.2026: the S&P 500's 4.7% jump, "an extreme rebound", became "תיקון חד", a sharp fall
    if re.search(r"\b(rebound|bounce|recover)", en_text or "", re.I) and re.search(r"(?<![א-ת])ב?תיקון(?![א-ת])", he) \
            and not re.search(r"correction", en_text or "", re.I):
        raise ValueError(f"the field '{field}' says 'תיקון' for a rebound. Write 'התאוששות'")
    if re.search(r"\b(rout|sell-?off)", en_text or "", re.I) and re.search(r"(?<![א-ת])[הבלמ]?מסלול(?![א-ת])", he):
        raise ValueError(f"the field '{field}' says 'מסלול' for a rout. Write 'גל מכירות' or 'ירידה חדה'")
    # v102, 21.12.2026: "after export control push" -> "לאחר דחיית הגבלות היצוא" (rejected), the opposite of the story
    if re.search(r"(?<![א-ת])[ובהלמש]{0,2}דחי(?:ית|יה|ות)(?![א-ת])", he) and not re.search(
            r"\b(?:reject|delay|postpon|defer|dismiss|den(?:y|ie)|refus|turn(?:s|ed)? down|put(?:s|ting)? off|push(?:es|ed|ing)? back|vot(?:es?|ed) down)",
            en_text or "", re.I):
        raise ValueError(f"the field '{field}' says 'דחייה' (rejection or delay), which is not in the English. A push = מהלך or לחץ")
    # v76, 24.11.2026: "jumped on a Q3 beat" -> "קפצה על הכאה ברבעון השלישי"
    if re.search(r"\bbeat", en_text or "", re.I) and re.search(r"(?<![א-ת])[בל]?הכאה(?![א-ת])", he):
        raise ValueError(f"the field '{field}' says 'הכאה' for results above the forecast. Write 'תוצאות טובות מהצפוי'")
    # v106, 23.12.2026: "US chip export restrictions" -> "הגבלות ייצוא שבבים לארה״ב" (the opposite country); "China is reportedly
    # weighing" -> "סין מדווחת שהיא שוקלת" (nobody reported but the press)
    if re.search(r"י?יצוא(?: ה?[א-ת]+){0,2} לארה|י?יצוא(?: ה?[א-ת]+){0,2} לארצות", he) and re.search(r"\bexport", en_text or "", re.I) \
            and not re.search(r"\b(?:to|into) (?:the )?(?:US\b|U\.S\.|United States|America)", en_text or "", re.I):
        raise ValueError(f"the field '{field}' says exports TO the US, and in the English the US limits its own exports. Write 'הגבלות של ארה״ב על יצוא'")
    if re.search(r"\breportedly\b", en_text or "", re.I) and re.search(r"מדווח(?:ת|ים|ות)? (?:ש|כי )(?:היא|הוא|הם|הן)", he):
        raise ValueError(f"the field '{field}' says that the company or country itself reports. 'reportedly' = 'לפי דיווחים'")
    if re.search(r"(?<![א-ת])ש?החיות (?:ספק|חשש|תקוו)", he):
        raise ValueError(f"the field '{field}' says 'החיות' for revived. Write 'עוררו מחדש'")
    broken = broken_hebrew(_GLUED_HE.sub(r"\1 ", he))
    if broken:
        raise ValueError(f"in the field '{field}', {broken}. Write that sentence again in simple Hebrew")


# ------------------------------------------------------------------ v103: better Hebrew (owner, 22.12.2026: "a general solution, not
# one more word"). Three layers: (1) the sentences of the overview that only tell the market's numbers are not translated at
# all: the code writes them in Hebrew from the numbers themselves; (2) the model goes over its own Hebrew once more, next to
# the English (SYSTEM_HE_EDIT); (3) a field that still has a problem is filled by the free translator, only that field.
_HE_ASSETS = (      # symbol, how the English names it, the Hebrew name, (rose, fell, is rising, is falling)
    ("^GSPC", r"S&P(?: 500)?", "S&P 500", "m"), ("^IXIC", r"Nasdaq(?: Composite)?", "נאסד״ק", "m"), ("^DJI", r"Dow(?: Jones)?", "דאו ג׳ונס", "m"),
    ("^SOX", r"chip ?(?:maker)? stocks|semiconductor stocks|SOX", "מניות השבבים", "p"), ("CL=F", r"oil|crude|WTI", "הנפט", "m"),
    ("GC=F", r"gold", "הזהב", "m"), ("BTC-USD", r"bitcoin", "הביטקוין", "m"))
_HE_FUTURES = (("ES=F", r"S&P 500 futures", "S&P 500"), ("NQ=F", r"Nasdaq(?: 100)? futures", "נאסד״ק 100"))
_HE_VERBS = {("m", False): ("עלה", "ירד"), ("p", False): ("עלו", "ירדו"), ("m", True): ("עולה", "יורד"), ("p", True): ("עולות", "יורדות")}
_BREADTH_EN = re.compile(r"\bstocks?\b.{0,40}\b(?:rose|rising|gained|advanc\w+|fell|falling|declin\w+)\b|\b(?:rose|rising|gained|advanc\w+|fell|falling|"
                         r"declin\w+)\b.{0,30}\bstocks\b|\bagainst \d+ that\b", re.I)
_S_AND_P_STOCKS = re.compile(r"(?:of )?(?:the )?S&P 500(?:'s)? stocks", re.I)
# anything more than today's numbers: a streak, a week, a record, how the session went, another day. The model translates it
_MORE_THAN_NUMBERS = re.compile(r"\b(?:weeks?|weekly|months?|years?|since|streak|records?|row|straight|consecutive|best|worst|longest|largest|biggest|highs?|lows?|"
                                r"open(?:ed|ing)?|session|earlier|recover\w*|rebound\w*|pared|erased|gave|as much as|yields?|treasur\w+|vix|"
                                r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|asian?|europe\w*|japan\w*|"
                                r"\w+-day|will|expected|set to|ahead)\b", re.I)
_CAUSE_EN = re.compile(r"\b(?:after|because|amid|following|due to|driven by|on (?:hopes|fears|news|concerns)|as)\b", re.I)


def _he_pct(x):
    return f"{abs(x):.1f}".removesuffix(".0") + "%"


def _facts_in(sentence, market, has_why):
    """What one English sentence tells, when it is only the market's own numbers: ([asset rows], [futures rows], breadth or
    None). None = it says more than that, or something the numbers do not cover: the model translates it."""
    pre = market.get("status") == "pre_open"
    if not (market.get("same_day") or pre) or _MORE_THAN_NUMBERS.search(sentence) or (_CAUSE_EN.search(sentence) and not has_why):
        return None
    if any(re.search(rf"\b{n}\b", sentence) for n in _NAMES_HE if n not in ("Nasdaq", "Bitcoin")) and not has_why:
        return None
    left, assets, futures, breadth, allowed = sentence, [], [], None, set()
    if pre:
        rows = {f["symbol"]: f for f in (market.get("before_open") or {}).get("futures") or []}
        for symbol, rx, _ in _HE_FUTURES:
            if re.search(rx, left, re.I):
                if symbol not in rows:
                    return None
                futures.append(rows[symbol])
                left = re.sub(rx, " ", left, flags=re.I)
    else:
        b = market.get("breadth") or {}
        if b.get("advancers") and b.get("decliners") and _BREADTH_EN.search(left) and _numbers(_S_AND_P_STOCKS.sub(" ", left)) & {str(b["advancers"]), str(b["decliners"])}:
            breadth = b
            allowed |= {str(b["advancers"]), str(b["decliners"])}
        left = _S_AND_P_STOCKS.sub(" stocks ", left)
        rows = {i["symbol"]: i for i in market.get("indices") or []}
        for symbol, rx, _, _ in _HE_ASSETS:
            if re.search(rf"\b(?:{rx})\b", left, re.I):
                if symbol not in rows:
                    return None
                assets.append(rows[symbol])
                left = re.sub(rf"\b(?:{rx})\b", " ", left, flags=re.I)
    for r in assets + futures:
        exact = f"{abs(r['change_pct']):.2f}"
        allowed |= {exact, _he_pct(r["change_pct"])[:-1]} | _rounded(exact)
    said = _numbers(left)
    return (assets, futures, breadth) if said and said <= allowed and (assets or futures or breadth) else None


def _he_list(parts):
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + (" ו-" if re.match(r"[A-Z]", parts[-1]) else " ו") + parts[-1]


def _he_moves(rows, live):
    """[(name, gender, change)] -> 'S&P 500 ירד ב-0.7%, נאסד״ק ב-1.4% ודאו ג׳ונס ב-0.1%': the verb again only when it changes."""
    parts, last = [], None
    for name, gender, change in rows:
        if abs(change) < 0.05:
            parts.append(f"{name} כמעט ללא שינוי")
            last = None
            continue
        verb = _HE_VERBS[(gender, live)][0 if change > 0 else 1]
        parts.append(f"{name} " + ("" if verb == last else f"{verb} ") + f"ב-{_he_pct(change)}")
        last = verb
    return _he_list(parts)


def hebrew_numbers(facts, market):
    """The Hebrew sentences of the market's numbers, from the numbers. facts: what _facts_in gave for each sentence replaced."""
    live, out = bool(market.get("intraday")), []
    has = {r["symbol"]: r["change_pct"] for f in facts for r in f[0] + f[1]}
    futures = [(he, has[s]) for s, _, he in _HE_FUTURES if s in has]
    if futures:
        up = futures[0][1] > 0
        if all((c > 0) == up and abs(c) >= 0.05 for _, c in futures):
            out.append(f"לפני הפתיחה החוזים העתידיים {'עולים' if up else 'יורדים'}: " + _he_list([f"{n} ב-{_he_pct(c)}" for n, c in futures]) + ".")
        else:
            out.append("לפני הפתיחה, החוזים העתידיים: " + _he_moves([(n, "m", c) for n, c in futures], True) + ".")
    rows = [(s, he, g, has[s]) for s, _, he, g in _HE_ASSETS if s in has]
    main = [r[1:] for r in rows if r[0] in ("^GSPC", "^IXIC", "^DJI")]
    rest = [r[1:] for r in rows if r[0] not in ("^GSPC", "^IXIC", "^DJI")]
    if main:
        out.append(("במהלך המסחר " if live else "בסיום המסחר ") + _he_moves(main, live) + ".")
    if rest:
        out.append(_he_moves(rest, live) + ".")
    b = next((f[2] for f in facts if f[2]), None)
    if b:
        out.append(f"{b['advancers']} ממניות S&P 500 {'עולות' if live else 'עלו'} ו-{b['decliners']} {'יורדות' if live else 'ירדו'}.")
    return " ".join(out)


def split_overview(overview, market):
    """(the English left for the model, the Hebrew of the market's numbers, does that Hebrew come first?)"""
    if not market:
        return overview, "", False
    body, sep, why = (overview or "").partition(" Why: ")
    keep, facts, first = [], [], False
    for n, s in enumerate(x for x in re.split(r"(?<=[.!?])\s+", body) if x):
        got = None if s == NO_REASON else _facts_in(s, market, bool(sep))
        if got:
            facts.append(got)
            first = first or n == 0
        else:
            keep.append(s)
    if not facts:
        return overview, "", False
    return " ".join(keep + ([f"Why: {why}"] if sep else [])), hebrew_numbers(facts, market), first


def join_overview(rest_he, numbers_he, first):
    if not numbers_he or not rest_he:
        return rest_he or numbers_he
    if first:
        return f"{numbers_he} {rest_he}"
    at = rest_he.find("הסיבה:")
    return f"{rest_he} {numbers_he}" if at < 0 else f"{rest_he[:at]}{numbers_he} {rest_he[at:]}"


SYSTEM_HE_EDIT = """You are the language editor of an Israeli financial newspaper. You get a market summary in English and a draft of its Hebrew translation, made by a machine. Correct the Hebrew.
Read every Hebrew sentence on its own, as a reader who does not see the English. If an Israeli reporter would not write it that way, write that sentence again from its meaning in the English, not word by word. If it is good, copy it unchanged.
Look for: a phrase translated word for word that means nothing in Hebrew; a wrong or invented word; wrong gender, number or tense (מניות ירדו, החברה הודיעה); a wrong preposition; a missing ה of "the" (המוניטין של הפד); a missing or doubled word; a long English-style sentence that should be two short ones.
Examples of such mistakes: "לרבעה ימי מסחר רצופים" -> "ארבעה ימי מסחר ברציפות"; "הפוזיציות נגד בקרני ה-ETF" -> "הפוזיציות נגד השוק בקרנות הסל"; "לנתק רצף של ארבעה ימים" -> "לקטוע רצף של ארבעה ימים"; "מכירת השבבים לוחצת על אינדקסים כבדי טכנולוגיה" -> "הירידות במניות השבבים מכבידות על מדדים עתירי טכנולוגיה"; "מניות סמיקונדקטור" -> "מניות השבבים"; "הימר על המוניטין" -> "העמיד למבחן את האמינות".
Do not change what is said: the same facts, names, numbers and who did what. Add nothing and leave nothing out. Names of companies, indices and people stay in English letters. A sentence that starts with "הסיבה:" keeps that word. Hebrew abbreviations with ״, never a plain double quote.
Answer with ONLY the JSON of the corrected Hebrew, in the shape of the draft, with the same number of topics. An empty field stays empty."""


def _edit_hebrew(en, draft, deadline):
    """The second reading. A corrected field that fails the checks, or that grew or shrank too much to be an edit, is not
    taken: the draft stays. Returns (hebrew, how many fields changed, which model read it or why it was skipped). Never raises RuntimeError: the draft is usable."""
    if time.time() > deadline:
        return draft, 0, "skipped: no time left"
    try:
        got, model = _ask(SYSTEM_HE_EDIT, json.dumps({"english": en, "draft": draft}, ensure_ascii=False), lambda t: clean_hebrew(t, en, strict=False), 3000, deadline)
    except (RuntimeError, ValueError) as e:
        print(f"[ai_digest] the second reading of the Hebrew was skipped ({e})")
        return draft, 0, f"skipped: {str(e)[:160]}"
    changed = 0

    def better(new, old):
        nonlocal changed
        if not new or new == old or (old and not 0.6 <= len(new) / len(old) <= 1.6):
            return old
        changed += 1
        return new
    out = {"overview": better(got["overview"], draft["overview"]),
           "topics": [{k: better(g[k], d[k]) for k in ("title", "summary", "impact")} for g, d in zip(got["topics"], draft["topics"])]}
    return out, changed, model


def _add_hebrew(payload, translate_fn, cache_from, deadline):
    """The model writes the Hebrew; the translator made "מכירת מניות שבבי לחץ" of a sell-off and "תעריפים" of rates.
    Same English as the last update -> no request. v103: the market's numbers by the code, a second reading by the model,
    and the free translator for a field that failed (all of them, when the model gave no answer)."""
    known = _known_translations(cache_from)
    en = _english_blob(payload)
    en["overview"], numbers_he, first = split_overview(payload["overview_en"], payload.get("market"))
    texts = [x for x in [en["overview"]] + [t[k] for t in en["topics"] for k in ("title", "summary", "impact")] if x]
    he, edited, filled, wrote, read = None, 0, 0, None, None
    payload.pop("he_error", None)
    same = bool(texts) and all(x in known for x in texts)
    if texts and not same:
        ask = json.dumps(en, ensure_ascii=False)
        try:
            he, wrote = _ask(SYSTEM_HE, ask, lambda t: clean_hebrew(t, en), 3000, deadline, fallback=lambda t: clean_hebrew(t, en, strict=False))
        except (RuntimeError, ValueError) as e:
            print(f"[ai_digest] the Hebrew falls back to the translator ({e})")
            payload["he_error"] = str(e)[:300]   # v99: 19-20.12 the whole summary stayed English; the log is not readable
    by_model = bool(he)
    if he:
        he, edited, read = _edit_hebrew(en, he, deadline)
    else:
        he = {"overview": "", "topics": [dict(title="", summary="", impact="") for _ in en["topics"]]}

    def fill(row, k, en_text):
        nonlocal filled
        if en_text and not row[k]:
            row[k] = re.sub(r"(?:למה|מדוע|מַדוּעַ)\s*:", "הסיבה:", _he(en_text, translate_fn, known))
            filled += 1
    fill(he, "overview", en["overview"])
    for h, t in zip(he["topics"], en["topics"]):
        for k in ("title", "summary", "impact"):
            fill(h, k, t[k])
    payload["overview_he"] = join_overview(he["overview"], numbers_he, first)
    for t, h in zip(payload["topics"], he["topics"]):
        t["title_he"], t["summary_he"], t["impact_he"] = h["title"], h["summary"], h["impact"]
    payload["overview_rest"] = {"en": en["overview"], "he": he["overview"]} if numbers_he else None
    payload["he_by"] = "none" if not has_hebrew(payload) else "model" if by_model else "translator"
    payload["he_steps"] = {"numbers": bool(numbers_he), "edited": edited, "translator": filled if by_model else None,
                           "by": wrote, "second": read, "silent": sorted(set(llm_provider.FAILURES))[:4]}
    if same and cache_from.get("he_by"):            # nothing was translated now: who wrote it, as saved with it
        payload["he_by"] = cache_from["he_by"]
        payload["he_steps"] = dict(cache_from.get("he_steps") or {}, numbers=bool(numbers_he))
    return payload


def has_hebrew(payload):
    """v99: the overview and every topic title have Hebrew letters (else the Hebrew site shows English)."""
    texts = [payload.get("overview_he") or ""] + [t.get("title_he") or "" for t in payload.get("topics") or []]
    return all(re.search(r"[א-ת]", x) for x in texts if x is not None) and bool(texts[0])


# ------------------------------------------------------------------ one day
@contextmanager
def _digest_models():
    """LLM_MODELS_DIGEST (a GitHub variable), if set, and a longer wait: a large model can take more than the usual minute."""
    names = {"LLM_TIMEOUT_SECONDS": DIGEST_CALL_TIMEOUT_SEC, "LLM_BUDGET_SECONDS": DIGEST_CALL_BUDGET_SEC}
    models = (os.environ.get("LLM_MODELS_DIGEST") or "").strip()
    if models:
        names["LLM_MODELS"] = models
    saved = {k: os.environ.get(k) for k in names}
    os.environ.update(names)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v



@contextmanager
def _connected(get_conn):
    conn = get_conn()
    try:
        yield conn
    finally:
        conn.close()


def _update_day(get_conn, day, translate_fn, force=False, final=False):
    """Create / update / close the digest of one day. Returns True if a new AI digest was saved.
    v37c: a connection for the reads and another for the write. The AI takes minutes and Neon suspends after 5 quiet ones:
    "SSL connection has been closed unexpectedly" at the INSERT threw the finished digest away (5.11.2026, manual run)."""
    min_hours = float(os.environ.get("AI_DIGEST_MIN_HOURS") or 3)
    with _connected(get_conn) as conn:
        row = _load_row(conn, day)
        if row and row["is_final"] and not force:
            return False
        due = bool(row) and update_due(row, day)
        if row and not force and not final and not due and row["age_h"] < min_hours:
            print(f"[ai_digest] {day}: last update is {row['age_h']:.1f}h old (< {min_hours}h) — skipping")
            return False
        if row and not force and not due:
            new = _count_new(conn, day, row["last_item_id"])
            if new < (1 if final else MIN_NEW):
                if final:
                    _mark_final(conn, day)
                    print(f"[ai_digest] {day}: closed (no new headlines since the last update)")
                else:
                    print(f"[ai_digest] {day}: only {new} new headlines (< {MIN_NEW}) — skipping")
                return False

        fetched = _fetch_titles(conn, day)
        if len(fetched) < MIN_ITEMS:
            print(f"[ai_digest] {day}: only {len(fetched)} headlines — too few for a digest")
            return False
        sel = _add_details(conn, rank_items(fetched, us_session=expected_session(day, datetime.now(timezone.utc)) == day))
        if not sel:
            print(f"[ai_digest] {day}: no headline left after the filters")
            return False
        market = market_facts(conn, day) or kept_market(row, day)
        if market and market.get("same_day"):
            market["alerts"] = alerts_of_day(conn, day)             # v96: told to the model, not saved with the market
        if market:
            try:
                ended = recap(conn, day, market.get("status"))      # v121
                if ended:
                    market["recap"] = ended
            except Exception as e:  # noqa: BLE001 — never at the price of the summary
                print(f"[warn] month recap: {type(e).__name__}: {e}")
        # v79: the day's notable earnings (shown by the site as data; before the open the model is told them too)
        earn = notable_earnings(earnings_rows(conn, day)) if market and market.get("status") in ("pre_open", "open", "traded") else None
    if earn:
        earn = add_reactions(earn, day)
        if market.get("status") == "pre_open":
            market.setdefault("before_open", {})["reports"] = earn["reacted"]
        elif market.get("status") == "traded":
            market["after_close"] = earn["tonight"]
    print(f"[ai_digest] {day}: {len(fetched)} headlines, sending {len(sel)} stories, market move: "
          f"{market['move'] if market else 'no numbers'}; first: {sel[0]['title'][:80]}")

    deadline = time.time() + UPDATE_BUDGET_SEC
    llm_provider.FAILURES.clear()        # v106: before the English too: on 23.12.2026 the first model was silent there, and nothing said it
    with _digest_models():
        payload, model = _ask(SYSTEM, _prompt(sel, day, market), lambda t: clean_answer(t, sel, market), 3000, deadline,
                              fallback=lambda t: clean_answer(t, sel, market, strict=False))
        if big_day(market) and not market.get("same_day") and payload.get("why_en", NO_REASON) == NO_REASON:
            with _connected(get_conn) as conn:
                payload = add_earlier_why(payload, market, _earlier_why(conn, day, market))
        payload["market"] = market          # v103: _add_hebrew writes the numbers from it
        payload = _add_hebrew(payload, translate_fn, row["payload"] if row else None, deadline + 120)
    if market:
        market.pop("alerts", None)
        market.pop("events", None)
    payload["market"] = market
    if earn:
        payload["earnings"] = earn

    stamps =[it["ts"] for it in fetched if it.get("ts")]
    if stamps:
        payload["covers_from"], payload["covers_to"] = min(stamps).isoformat(), max(stamps).isoformat()
    payload["day"] = day.isoformat()
    item_count = len(fetched)
    last_id = max(it["id"] for it in fetched)
    updates = row["updates"] + 1 if row else 1
    payload["item_count"] = item_count
    payload["updates"] = updates

    with _connected(get_conn) as conn:
        cur = conn.cursor()
        cur.execute("""INSERT INTO ai_daily_digests (day, updated_at, item_count, last_item_id, updates, since_rebuild, is_final, model, payload)
                       VALUES (%s, NOW(), %s, %s, %s, 0, %s, %s, %s)
                       ON CONFLICT (day) DO UPDATE SET updated_at = NOW(), item_count = EXCLUDED.item_count,
                           last_item_id = EXCLUDED.last_item_id, updates = EXCLUDED.updates,
                           since_rebuild = EXCLUDED.since_rebuild, is_final = EXCLUDED.is_final,
                           model = EXCLUDED.model, payload = EXCLUDED.payload""",
                    (day, item_count, last_id, updates, bool(final), model, json.dumps(payload, ensure_ascii=False)))
        conn.commit()
        cur.close()
    print(f"[ai_digest] {day}: saved{' (FINAL)' if final else ''} — {item_count} headlines, {len(payload['topics'])} topics, "
          f"update #{updates}, model {model}")
    print(f"[ai_digest] overview: {payload['overview_en']}")
    return True


def repair_hebrew(get_conn, translate_fn, days):
    """v99 (19-20.12.2026: the summaries of both days stayed in English on the Hebrew site): a day whose saved summary
    has no Hebrew gets only its Hebrew again — one model call, nothing else is rewritten. True if one was fixed."""
    fixed = False
    for day in days:
        try:
            with _connected(get_conn) as conn:
                cur = conn.cursor()
                cur.execute("SELECT payload FROM ai_daily_digests WHERE day = %s", (day,))
                r = cur.fetchone()
                cur.close()
            if not r:
                continue
            payload = json.loads(r[0])
            if has_hebrew(payload) or not payload.get("overview_en"):
                continue
            print(f"[ai_digest] {day}: the saved summary has no Hebrew — translating it again")
            llm_provider.FAILURES.clear()
            with _digest_models():
                payload = _add_hebrew(payload, translate_fn, None, time.time() + UPDATE_BUDGET_SEC)
            if not has_hebrew(payload):
                print(f"[ai_digest] {day}: still no Hebrew ({payload.get('he_error') or 'translator failed'})")
            with _connected(get_conn) as conn:     # also when it failed: he_error tells why (/api/daily-digest)
                cur = conn.cursor()
                cur.execute("UPDATE ai_daily_digests SET payload = %s WHERE day = %s", (json.dumps(payload, ensure_ascii=False), day))
                conn.commit()
                cur.close()
            fixed |= has_hebrew(payload)
        except Exception as e:  # noqa: BLE001
            print(f"[ai_digest] {day}: Hebrew repair failed (non-fatal): {type(e).__name__}: {e}")
    return fixed


def _mark_final(conn, day):
    cur = conn.cursor()
    cur.execute("UPDATE ai_daily_digests SET is_final = TRUE WHERE day = %s", (day,))
    conn.commit()
    cur.close()


# ------------------------------------------------------------------ entry points
def maybe_generate(get_conn, translate_fn, force=False):
    """Close finished days, then update today's digest if it is due. Never raises. True if something was saved."""
    try:
        if not llm_provider.is_configured():
            print("[ai_digest] off (LLM_API_KEY is not set)")
            return False
        saved = False
        today = today_local()
        with _connected(get_conn) as conn:
            ensure_table(conn)
            # 1) finish earlier days that were still open (normally just yesterday, once, right after midnight)
            cur = conn.cursor()
            cur.execute("SELECT day FROM ai_daily_digests WHERE NOT is_final AND day < %s ORDER BY day", (today,))
            open_days = [r[0] for r in cur.fetchall()]
            cur.close()
        for d in open_days:
            if (today - d).days <= CLOSE_LOOKBACK_DAYS:
                saved |= _update_day(get_conn, d, translate_fn, final=True)
            with _connected(get_conn) as conn:
                _mark_final(conn, d)
        # 2) today
        saved |= _update_day(get_conn, today, translate_fn, force=force)
        # 3) v99: a summary saved without its Hebrew (model and translator both failed) is translated again
        saved |= repair_hebrew(get_conn, translate_fn, [today - timedelta(days=1), today])
        with _connected(get_conn) as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM ai_daily_digests WHERE day < %s", (today - timedelta(days=KEEP_DAYS),))
            conn.commit()
            cur.close()
        return saved
    except llm_provider.LLMAuthError as e:
        print(f"[ai_digest] KEY REJECTED — check LLM_API_KEY ({e})")
    except Exception as e:  # noqa: BLE001
        print(f"[ai_digest] not generated (non-fatal): {type(e).__name__}: {e}")
    return False


def one_day(get_conn, translate_fn, day):
    """Write one earlier day again (manual, to see a change on a day that already happened). Closed again when done."""
    if not llm_provider.is_configured():
        print("[ai_digest] off (LLM_API_KEY is not set)")
        return False
    with _connected(get_conn) as conn:
        ensure_table(conn)
    return _update_day(get_conn, day, translate_fn, force=True, final=day < today_local())


def backfill(get_conn, translate_fn, days=7):
    """Create a (final) digest for each of the last `days` days that has headlines but no digest yet."""
    if not llm_provider.is_configured():
        print("[ai_digest] off (LLM_API_KEY is not set)")
        return False
    made = 0
    today = today_local()
    with _connected(get_conn) as conn:
        ensure_table(conn)
    for k in range(days, 0, -1):
        d = today - timedelta(days=k)
        with _connected(get_conn) as conn:
            exists = _load_row(conn, d)
        if exists:
            print(f"[ai_digest] {d}: already has a digest — skipped")
            continue
        try:
            if _update_day(get_conn, d, translate_fn, force=True, final=True):
                made += 1
        except llm_provider.LLMAuthError:
            raise
        except Exception as e:  # noqa: BLE001
            print(f"[ai_digest] {d}: failed (non-fatal): {type(e).__name__}: {e}")
    print(f"[ai_digest] backfill done — {made} day(s) created")
    return made > 0


if __name__ == "__main__":
    import db_meter                       # v38: what this run reads from the database (data_health.py reports it)
    db_meter.install()
    if "--probe" in sys.argv:
        names = llm_provider.probe()
        if llm_provider.LAST_PROBE and os.environ.get("DATABASE_URL"):
            # v99: the result is kept (econ_snapshots 'llm-probe') and read by data_health.py — the log is not readable
            import psycopg2
            import econ_calendar
            econ_calendar.snap_save(lambda: psycopg2.connect(os.environ["DATABASE_URL"]), "llm-probe", llm_provider.LAST_PROBE)
            print("[probe] result stored (econ_snapshots 'llm-probe') — /api/data-health shows it after its next run")
        sys.exit(0 if names else 1)
    import pipeline_b_news_aggregator as pb
    if "--backfill" in sys.argv:
        i = sys.argv.index("--backfill")
        n = int(sys.argv[i + 1]) if len(sys.argv) > i + 1 and sys.argv[i + 1].isdigit() else 7
        sys.exit(0 if backfill(pb.get_conn, pb.translate_to_hebrew, n) else 1)
    if "--day" in sys.argv and len(sys.argv) > sys.argv.index("--day") + 1 and sys.argv[sys.argv.index("--day") + 1]:
        sys.exit(0 if one_day(pb.get_conn, pb.translate_to_hebrew, date.fromisoformat(sys.argv[sys.argv.index("--day") + 1])) else 1)
    ok = maybe_generate(pb.get_conn, pb.translate_to_hebrew, force="--force" in sys.argv)
    sys.exit(0 if ok else 1)
