"""
Data health check (v32) — is what the site shows actually right?
================================================================
Runs in GitHub Actions (data-health.yml), started by scheduler.py once a weekday at 07:30 ET. The site does not use it.
READ ONLY on every existing table; the only thing it writes is its own report (table data_health, one row per day,
60 days kept), which /api/data-health serves, and (v38) db_meter.py adds this run's own reads to db_usage, like every
job's. So the first step of a work session: read that report.

Why: tests/ checks the CODE. Nothing checked the DATA, so wrong numbers stayed on the site until someone compared by hand
(3.11.2026: 498 of 503 stocks, EQR showing a figure from August as today's, ALGN lost to a failed download).

The checks (a problem found = a line in the report, never a stop; a check that crashes is reported as fail):
  * freshness: when each table last changed, counted in weekdays so a weekend or a holiday is not a false alarm
  * counts: how many stocks the site really shows per index, and which list members have no fresh data
  * arithmetic: numbers that must add up (breadth: up + down + unchanged = counted, above 50d <= with a 50d average ...)
  * values: impossible figures (a price of 0, a NaN, a one-day move of 50% or more)
  * earnings: the last trading day's reports that still have no result
  * market cap (v34): the stock page's SEC-based figure against the scanner's (BRK-B showed $540M, Visa's P/E was 9)
  * size (v34): how much of the database's storage is used, and by which tables
  * company profiles (v35): an impossible staff count, an encyclopedia text that does not name the company (KO's said
    400 employees, MSFT's described a court case)
  * database reads (v38): yesterday's estimate from db_meter.py, by source (the free Neon plan stops at 5 GB a month)

status: ok / info (worth knowing, nothing to fix: KVUE still on the free list) / warn (look at it) / fail (wrong or stopped).
Exit code 0 even when problems are found (a red run would email the owner, the report is where this is read).
Each new "wrong number" found on the site should become a new rule here.
"""

import csv
import io
import json
import math
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Set
from zoneinfo import ZoneInfo

import psycopg2
import psycopg2.extras
import requests

ET = ZoneInfo("America/New_York")
SP500_URL = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/master/data/constituents.csv"
NASDAQ100_URL = "https://yfiua.github.io/index-constituents/constituents-nasdaq100.csv"

MOVERS_MAX_AGE_DAYS = 4         # same rule as api_server.py (a test keeps the two equal)
SP500_RANGE = (495, 510)        # 503 shares of ~500 companies; the free list can lag by a few
NASDAQ100_RANGE = (97, 105)
MAX_ABSENT_INFO = 5             # up to this many list members without fresh data = probably delisted, more = a problem
BREADTH_MAX_NO_CHANGE = 5       # stocks counted without a change figure (first trading day, a gap in yesterday's bar)
BREADTH_MIN_PRICED = 0.98       # share of the list with a price on the latest day
BIG_MOVE_PCT = 50               # a one-day move this big is rare enough to be looked at
NEWS_MAX_HOURS = 6              # the news job runs every 30 minutes, every day
MAX_BLANK_REPORTS = 3           # yesterday's reports with no result at all: a few can be a moved date, more = a problem
FUND_MCAP_MAX_RATIO = 1.5       # wider than the 1.3 fundamentals.py corrects at: the two are built at different prices
DB_SIZE_WARN_MB, DB_SIZE_FAIL_MB = 700, 900   # the free Neon plan: 1 GB per project (its pricing page, 4.11.2026)
BIG_COMPANY_CAP = 10e9          # a company this large with under PROFILE_MIN_STAFF employees: the figure is wrong
PROFILE_MIN_STAFF = 500
# read in the annual reports, really this few: Royal Gold owns royalties, 39 (6.11.2026); Healthpeak 411 and Host Hotels 162 own
# buildings others run, Spyre 102 has no product yet (28.12.2026); Krystal Biotech 295, one product (1.1.2027)
PROFILE_STAFF_CHECKED = {"RGLD", "DOC", "HST", "SYRE", "KRYS"}
KEEP_DAYS = 60
# v38: db_meter.py counts what each part reads; a connection's handshake is not counted there (~5 KB, an estimate: the
# server certificates + login). 5 GB a month = ~160 MB a day; a day over 100 = more than 3 GB a month at that pace.
CONN_OVERHEAD_BYTES = 5000
DB_DAY_WARN_MB = 100

# (table, time column, most weekdays since the last change, status when older). Normal = 1 at 07:30 ET (yesterday's
# evening job), 2 = one market holiday in between, so 2 is the limit for what runs every trading day.
FRESHNESS = [
    ("universe_movers", "timestamp", 2, "fail"),
    ("earnings_calendar", "updated_at", 2, "fail"),
    ("market_breadth", "updated_at", 2, "fail"),
    ("market_regime", "updated_at", 2, "fail"),
    ("treasury_yields", "day", 3, "warn"),          # bond-market holidays, and the curve is published with a lag
    ("stock_estimates", "updated_at", 2, "fail"),
    ("stock_leaders", "updated_at", 2, "fail"),
    ("fundamentals_cache", "built_at", 2, "warn"),
    ("insider_filings_seen", "seen_at", 2, "warn"),
    ("ai_daily_digests", "updated_at", 2, "warn"),
    ("ai_stock_notes", "created_at", 2, "warn"),
    ("econ_snapshots", "updated_at", 2, "warn"),
    ("scanned_stocks", "timestamp", 3, "warn"),     # the quality gate can leave a quiet day with no row at all
    ("analyst_ratings", "seen_at", 2, "warn"),      # v39: every run writes its own row, also on a day with no change
    ("theme_snapshots", "updated_at", 2, "warn"),   # v80: hot market themes (themes.py), once after every market day
]
_RANK = {"ok": 0, "info": 0, "warn": 1, "fail": 2}


# ------------------------------------------------------------------ pure rules (tests/test_core.py)
def weekdays_since(day: date, today: date) -> int:
    """Weekdays after `day`, up to and including `today`: Friday -> Monday = 1, Saturday -> Monday = 1, same day = 0."""
    n = 0
    while day < today:
        day += timedelta(days=1)
        if day.weekday() < 5:
            n += 1
    return n


def breadth_problems(r: dict) -> List[str]:
    """What does not add up in one market_breadth row (empty = fine)."""
    out = []
    n = r["n"] or 0
    moved = (r["advancers"] or 0) + (r["decliners"] or 0) + (r.get("unchanged") or 0)
    if moved > n:
        out.append(f"up+down+unchanged {moved} > counted {n}")
    elif n - moved > BREADTH_MAX_NO_CHANGE:
        out.append(f"{n - moved} of {n} stocks are neither up, down nor unchanged")
    for part, whole in (("above50", "n50"), ("above200", "n200"), ("new_highs", "n_hl"), ("new_lows", "n_hl")):
        if (r[part] or 0) > (r[whole] or 0):
            out.append(f"{part} {r[part]} > {whole} {r[whole]}")
    for whole in ("n50", "n200", "n_hl"):
        if (r[whole] or 0) > n:
            out.append(f"{whole} {r[whole]} > counted {n}")
    total = r.get("total")
    if total and n > total:
        out.append(f"counted {n} > list {total}")
    return out


MOVERS_MAX_GAP = 60             # stocks. The two are computed apart, and a real gap of a few comes from timing


def movers_gap(up, down, advancers, decliners) -> int:
    """v37e: the heatmap against the breadth of the last session. A wide gap = the heatmap holds another day's moves, with a fresh
    time on its rows (7.11.2026: 73 up and 430 down from Thursday, on a Friday with 184 up and 318 down)."""
    return max(abs((up or 0) - (advancers or 0)), abs((down or 0) - (decliners or 0)))


def digest_problems(payload: dict) -> List[str]:
    """v37: the day's AI summary against the day's real numbers, written by ai_digest.py. A large move the overview does not name
    = the summary missed the main story (5.11.2026: S&P 500 -4.36%, and the overview spoke of "technology and earnings")."""
    market = payload.get("market") or {}
    overview = payload.get("overview_en") or ""
    sp = next((i["change_pct"] for i in market.get("indices") or [] if i.get("symbol") == "^GSPC"), None)
    if market and market.get("same_day") is False:
        # v93: 16.12.2026, Tuesday had no close at Yahoo: it was written as a holiday, and both days told Monday
        from datetime import date as _date
        from ai_digest import nyse_holidays, prev_session
        day = _date.fromisoformat(market["day"]) if market.get("day") else None
        if day and market.get("status") == "holiday" and day.weekday() < 5 and day not in nyse_holidays(day.year):
            return [f"a trading day written as a day off, with the numbers of {market.get('session_day')}"]
        if day and market.get("session_day") and market["session_day"] < prev_session(day).isoformat():
            return [f"the last session told is {market['session_day']}, and {prev_session(day)} came after it"]
        # v38b: 7-9.11.2026, a weekend and a Monday morning told with Friday's +0.31% / +1.09% / -0.46%.
        # v67: a sentence that names its day or the week ("On Friday the S&P 500 fell 3.70%") is the last session told right.
        undated = " ".join(s for s in re.split(r"(?<=[.!?])\s+", overview)
                           if not re.search(r"\b(monday|tuesday|wednesday|thursday|friday|week)\b", s, re.I))
        told = [f"{i['name_en']} {i['change_pct']}%" for i in market.get("indices") or []
                if i.get("symbol") in ("^GSPC", "^IXIC", "^DJI") and f"{abs(i['change_pct']):.2f}%" in undated]
        if told:
            return [f"no session that day, and the overview tells the last one: {', '.join(told)}"]
        if market.get("last_move") in ("extreme", "notable") and not payload.get("why_en"):
            return [f"the last session was {market['last_move']} (S&P 500 {sp}%) and the summary gives no reason (why)"]
        return []
    out = []
    if market.get("move") == "extreme" and not re.search(r"S&P|Nasdaq|Dow\b|Wall Street", overview):
        out.append(f"S&P 500 {sp}% and the overview names no index")
    # v67: 20.11.2026, S&P 500 -3.7%: the reason was in the topics, not stated as the reason
    if market.get("move") in ("extreme", "notable") and not payload.get("why_en"):
        out.append(f"{market['move']} day (S&P 500 {sp}%) and the summary gives no reason (why)")
    # v79: 25.11.2026, down 3.21% during the day and -0.25% at the close, told as "the S&P 500 fell 0.25%"
    if market.get("shape"):
        from ai_digest import tells_shape
        if not tells_shape(overview, market):
            out.append(f"a turnaround day ({market['shape']}) and the overview does not tell the turn")
    return out


def profile_problems(r: dict) -> List[str]:
    """What is wrong in one company_profiles row, read with its market cap (empty = fine)."""
    out = []
    words =[w for w in re.split(r"[^A-Za-z]+", r["name"] or "") if len(w) >= 3
             and w.lower() not in ("inc", "corp", "corporation", "company", "the", "ltd", "limited", "plc", "holdings", "group")]
    summary = (r["summary"] or "").lower()
    if r["source"] == "wikipedia" and words and summary and not any(w.lower() in summary for w in words):
        out.append("the summary does not name the company")     # the wrong article
    staff, cap = r["employees"], r["market_cap"]
    if staff is not None and staff < PROFILE_MIN_STAFF and (cap or 0) >= BIG_COMPANY_CAP and r.get("ticker") not in PROFILE_STAFF_CHECKED:
        out.append(f"{staff} employees at a market cap of ${cap / 1e9:.0f}B")
    return out


def usage_mb(nbytes, connections) -> float:
    return (float(nbytes or 0) + float(connections or 0) * CONN_OVERHEAD_BYTES) / 1e6   # SUM(bigint) = Decimal


def usage_line(day: date, days: List[dict], top: List[dict]) -> dict:
    """days: [{day, bytes, connections}] newest first (the last week); top: yesterday's sources, largest first."""
    if not days:
        return _line("usage.db", "info", "no counts yet (db_meter.py: from the first run after v38)")
    by_day = {d["day"]: usage_mb(d["bytes"], d["connections"]) for d in days}
    mb = by_day.get(day)
    week = ", ".join(f"{d['day'].strftime('%d.%m')} {usage_mb(d['bytes'], d['connections']):.1f}" for d in days)
    if mb is None:
        return _line("usage.db", "info", f"nothing counted on {day} (MB a day, estimate: {week})")
    parts = ", ".join(f"{t['source']} {usage_mb(t['bytes'], t['connections']):.1f} ({t['connections']} conn.)" for t in top)
    return _line("usage.db", "warn" if mb > DB_DAY_WARN_MB else "ok",
                 f"{day}: ~{mb:.1f} MB read from the database (estimate; largest: {parts}). MB a day: {week}", round(mb, 1))


def overall_status(results: List[dict]) -> str:
    worst = max((_RANK.get(x["status"], 2) for x in results), default=0)
    return {0: "ok", 1: "warn", 2: "fail"}[worst]


def _line(check: str, status: str, detail: str, value=None) -> dict:
    return {"check": check, "status": status, "value": value, "detail": detail}


def _as_et_date(v) -> date:
    return v.astimezone(ET).date() if isinstance(v, datetime) else v


# ------------------------------------------------------------------ the checks
def check_freshness(cur, now: datetime) -> List[dict]:
    today, out = now.astimezone(ET).date(), []
    for table, col, limit, bad in FRESHNESS:
        check = f"fresh.{table}"
        try:                      # names come from the list above, never from outside
            cur.execute(f'SELECT MAX("{col}") AS v FROM {table}')
            last = cur.fetchone()["v"]
        except Exception as e:
            out.append(_line(check, "fail", f"could not read: {type(e).__name__}: {e}"))
            continue
        if last is None:
            out.append(_line(check, "fail", "the table is empty"))
            continue
        age = weekdays_since(_as_et_date(last), today)
        out.append(_line(check, "ok" if age <= limit else bad, f"last change {last}, {age} weekday(s) ago (limit {limit})", age))
    try:
        cur.execute('SELECT MAX("timestamp") AS v FROM macro_news')
        last = cur.fetchone()["v"]
        hours = round((now - last).total_seconds() / 3600, 1) if last else None
        ok = hours is not None and hours <= NEWS_MAX_HOURS
        out.append(_line("fresh.macro_news", "ok" if ok else "fail", f"last item {last}, {hours} hour(s) ago (limit {NEWS_MAX_HOURS})", hours))
    except Exception as e:
        out.append(_line("fresh.macro_news", "fail", f"could not read: {type(e).__name__}: {e}"))
    return out


def fetch_members(url: str) -> Optional[Set[str]]:
    """Today's members from the same free list the scanner uses; None = unavailable (the check says so, no false alarm)."""
    try:
        resp = requests.get(url, timeout=15)
        resp.raise_for_status()
        reader = csv.DictReader(io.StringIO(resp.text))
        col = "Symbol" if "Symbol" in (reader.fieldnames or []) else reader.fieldnames[0]
        return {row[col].strip().upper().replace(".", "-") for row in reader if (row.get(col) or "").strip()}
    except Exception as e:
        print(f"[warn] data health: member list {url}: {type(e).__name__}: {e}")
        return None


def check_counts(cur, members: Dict[str, Optional[Set[str]]]) -> List[dict]:
    """The same rows /api/heatmap serves — so this is the number of stocks the site really shows."""
    cur.execute("""SELECT ticker, in_sp500, in_nasdaq100 FROM universe_movers
                   WHERE change_pct IS NOT NULL AND change_pct <> 'NaN'
                     AND "timestamp" >= (SELECT MAX("timestamp") FROM universe_movers) - make_interval(days => %s)""",
                (MOVERS_MAX_AGE_DAYS,))
    rows = cur.fetchall()
    fresh = {r["ticker"] for r in rows}
    out = []
    counts = {}
    for name, flag, (lo, hi) in (("sp500", "in_sp500", SP500_RANGE), ("nasdaq100", "in_nasdaq100", NASDAQ100_RANGE)):
        n = counts[name] = sum(1 for r in rows if r[flag])
        out.append(_line(f"count.{name}", "ok" if lo <= n <= hi else "fail", f"{n} stocks shown (expected {lo}-{hi})", n))
        listed = members.get(name)
        if listed is None:
            out.append(_line(f"absent.{name}", "info", "member list unavailable, not checked"))
            continue
        absent = sorted(listed - fresh)
        status = "ok" if not absent else ("info" if len(absent) <= MAX_ABSENT_INFO else "warn")
        out.append(_line(f"absent.{name}", status, f"{len(absent)} of {len(listed)} list members have no fresh data: "
                                                   f"{', '.join(absent[:30]) or 'none'}", len(absent)))
    cur.execute("SELECT day, total FROM market_breadth ORDER BY day DESC LIMIT 1")
    r = cur.fetchone()
    if r and r["total"]:
        gap = abs(r["total"] - counts["sp500"])
        out.append(_line("count.breadth_vs_heatmap", "ok" if gap <= 5 else "warn",
                         f"breadth counts {r['total']} stocks, the heatmap {counts['sp500']}", gap))
    return out


def check_arithmetic(cur) -> List[dict]:
    cur.execute("SELECT * FROM market_breadth ORDER BY day DESC LIMIT 5")
    rows = cur.fetchall()
    if not rows:
        return [_line("sum.breadth", "fail", "no breadth rows")]
    problems = [f"{r['day']}: {p}" for r in rows for p in breadth_problems(r)]
    out = [_line("sum.breadth", "fail" if problems else "ok", "; ".join(problems) or f"last {len(rows)} days add up")]
    last = rows[0]
    if last.get("total"):
        share = (last["n"] or 0) / last["total"]
        out.append(_line("sum.breadth_priced", "ok" if share >= BREADTH_MIN_PRICED else "warn",
                         f"{last['n']} of {last['total']} stocks had a price on {last['day']}", round(share * 100, 1)))
    return out


def check_values(cur) -> List[dict]:
    cur.execute("""SELECT ticker, change_pct, close_price FROM universe_movers
                   WHERE "timestamp" >= (SELECT MAX("timestamp") FROM universe_movers) - make_interval(days => %s)
                     AND (close_price IS NULL OR close_price <= 0 OR close_price = 'NaN'
                          OR change_pct = 'NaN' OR ABS(change_pct) >= %s)""", (MOVERS_MAX_AGE_DAYS, BIG_MOVE_PCT))
    odd = cur.fetchall()
    detail = ", ".join(f"{r['ticker']} ({r['change_pct']}%, ${r['close_price']})" for r in odd[:20])
    out = [_line("value.movers", "warn" if odd else "ok", detail or f"no price of 0, no NaN, no move of {BIG_MOVE_PCT}%+", len(odd))]
    cur.execute("""SELECT COUNT(*) FILTER (WHERE change_pct > 0) AS up, COUNT(*) FILTER (WHERE change_pct < 0) AS down
                   FROM universe_movers WHERE in_sp500 AND change_pct <> 'NaN'""")
    m = cur.fetchone()
    cur.execute("SELECT day, advancers, decliners FROM market_breadth ORDER BY day DESC LIMIT 1")
    b = cur.fetchone()
    if b:
        gap = movers_gap(m["up"], m["down"], b["advancers"], b["decliners"])
        out.append(_line("value.movers_session", "warn" if gap > MOVERS_MAX_GAP else "ok",
                         f"heatmap {m['up']} up, {m['down']} down; breadth of {b['day']} {b['advancers']} up, {b['decliners']} down", gap))
    cur.execute("SELECT day, spy_close, spy_sma50, spy_sma200, vix FROM market_regime ORDER BY day DESC LIMIT 1")
    r = cur.fetchone()
    if r:
        bad = [k for k in ("spy_close", "spy_sma50", "spy_sma200", "vix")
               if r[k] is None or not math.isfinite(r[k]) or r[k] <= 0]
        out.append(_line("value.regime", "fail" if bad else "ok", f"{r['day']}: " + (f"missing or impossible: {', '.join(bad)}" if bad
                         else f"SPY {r['spy_close']}, VIX {r['vix']}")))
    return out


def check_earnings(cur, now: datetime) -> List[dict]:
    """v33: the last trading day's reports should all have a result by the next morning."""
    day = now.astimezone(ET).date() - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    # v38c: revenue_estimate in [0, 10 x market cap] = a real estimate (api_server._usable_revenue): 0 = none, above = another currency
    cur.execute("""SELECT ticker, eps_actual, revenue_actual, COALESCE(eps_from_release, FALSE) AS rel, session,
                          (eps_estimate IS NOT NULL OR (revenue_estimate > 0 AND (market_cap IS NULL OR revenue_estimate <= 10 * market_cap)))
                          AS covered
                   FROM earnings_calendar WHERE report_date = %s""", (day,))
    rows = cur.fetchall()
    if not rows:
        return [_line("earnings.results", "info", f"no reports on {day}")]
    empty = [r for r in rows if r["eps_actual"] is None and r["revenue_actual"] is None]
    # v38c: no estimate at all = no analyst follows it, and Yahoo has no results for it either (6.11.2026: NHC, FRHC, BH, and
    # Honda / KT in their own currency). Listed, not counted: only a covered company without results is a missing result.
    blank = [r["ticker"] for r in empty if r["covered"]]
    uncovered = [r["ticker"] for r in empty if not r["covered"]]
    no_eps = sum(1 for r in rows if r["eps_actual"] is None)
    rel = sum(1 for r in rows if r["rel"])
    status = "ok" if not blank else ("info" if len(blank) <= MAX_BLANK_REPORTS else "warn")
    # v68: 16-19.11.2026 showed 17-19 of ~22 reports a day with no time (Nasdaq drops it after the day, and each run wrote
    # "unknown" over it). After the report the SEC filing gives it (pipeline_a_scanner.confirm_earnings_times).
    no_time = [r["ticker"] for r in rows if r.get("session") not in ("bmo", "amc")]
    share = len(no_time) / len(rows)
    # v73: a company twice in two weeks = its report moved and the old day's row stayed
    cur.execute("""SELECT ticker FROM earnings_calendar WHERE report_date BETWEEN %s AND %s
                   GROUP BY ticker HAVING COUNT(*) > 1 ORDER BY ticker""", (day - timedelta(days=5), day + timedelta(days=7)))
    twice = [r["ticker"] for r in cur.fetchall()]
    return [_line("earnings.results", status, f"{day}: {len(rows)} reports, no EPS: {no_eps}, EPS still from the release: {rel}, "
                                              f"nothing at all: {', '.join(blank[:20]) or 'none'}"
                                              + (f"; no estimate and no results (not counted): {', '.join(uncovered[:20])}" if uncovered else ""),
                  len(blank)),
            _line("earnings.twice", "warn" if len(twice) > EARNINGS_TWICE_MAX else ("info" if twice else "ok"),
                  f"{len(twice)} companies on two days of the earnings calendar: {', '.join(twice[:20]) or 'none'}", len(twice)),
            _line("earnings.time", "warn" if share > EARNINGS_NO_TIME_SHARE else ("info" if no_time else "ok"),
                  f"{day}: {len(no_time)} of {len(rows)} reports without a before-open / after-close time: {', '.join(no_time[:20]) or 'none'}",
                  len(no_time))]


EARNINGS_TWICE_MAX = 2            # v73: a move between two scans is normal for hours; more = moved rows are not dropped
EARNINGS_NO_TIME_SHARE = 0.25     # v68: more than this share of a day's reports with no time = the SEC confirmation is not working


GUIDANCE_MISSING_SHARE = 0.3       # v40: more than this share of a day's reports without an answer = the job is not working
GUIDANCE_ODD_PCT = 40              # a guidance this far from the consensus = most likely another period or unit


def guidance_problems(rows: List[dict]) -> List[str]:
    """rows: {ticker, status, items} of one day's reported companies (status None = never read)."""
    out = []
    unread = [r["ticker"] for r in rows if r["status"] in (None, "failed")]
    if len(rows) >= 5 and len(unread) > GUIDANCE_MISSING_SHARE * len(rows):
        out.append(f"{len(unread)} of {len(rows)} reports without an answer: {', '.join(unread[:12])}")
    odd = [f"{r['ticker']} {x.get('metric')} {x['vs_pct']:+.0f}%" for r in rows for x in (r["items"] or [])
           if x.get("vs_pct") is not None and abs(x["vs_pct"]) > GUIDANCE_ODD_PCT]
    if odd:
        out.append("far from the consensus (check the period / unit): " + ", ".join(odd[:8]))
    return out


def check_guidance(cur, now: datetime) -> List[dict]:
    """v40: the last trading day's reports should all have been read for guidance by the next morning."""
    day = now.astimezone(ET).date() - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    cur.execute("SELECT to_regclass('earnings_guidance') IS NOT NULL AS ok")
    if not cur.fetchone()["ok"]:
        return [_line("earnings.guidance", "info", "no table yet (earnings_guidance.py: from its first run)")]
    cur.execute("""SELECT c.ticker, g.status, g.items, c.eps_actual, COALESCE(c.eps_from_release, FALSE) AS rel FROM earnings_calendar c
                   LEFT JOIN earnings_guidance g USING (ticker, report_date)
                   WHERE c.report_date = %s AND (c.eps_actual IS NOT NULL OR c.revenue_actual IS NOT NULL)""", (day,))
    rows = cur.fetchall()
    if not rows:
        return [_line("earnings.guidance", "info", f"no reports on {day}")]
    from earnings_guidance import fair_comparisons, is_quarter_as_year
    hidden = [f"{r['ticker']} eps: a quarter's figure read as the year ({x['vs_pct']:+.0f}%)"
              for r in rows for x in (r["items"] or []) if is_quarter_as_year(x) and x.get("vs_pct") is not None]
    rows = [dict(r, items=fair_comparisons(r["items"])) for r in rows]
    hidden += [f"{r['ticker']} {x['metric']}: {x['unfair']}" for r in rows for x in r["items"] if x.get("unfair")]
    odd = guidance_problems(rows)
    # v76b: DELL's EPS of 24.11.2026 on the site was its forecast for the next quarter
    mixed = [r["ticker"] for r in rows if r.get("rel") and r.get("eps_actual") is not None and any(
        x.get("metric") == "eps" and x.get("low") == x.get("high") and abs(x["low"] - float(r["eps_actual"])) < 0.005 for x in r["items"])]
    if mixed:
        odd.append("the EPS result equals the forecast (read from the wrong place?): " + ", ".join(mixed))
    found = sum(1 for r in rows if r["status"] == "found")
    none = sum(1 for r in rows if r["status"] == "none")
    return [_line("earnings.guidance", "warn" if odd else "ok",
                  f"{day}: {len(rows)} reports, {found} with guidance, {none} without" + (f"; {'; '.join(odd)}" if odd else "")
                  + (f"; comparison not shown: {', '.join(hidden[:8])}" if hidden else ""), len(odd))]


def market_cap_detail(r: dict) -> str:
    def when(t):
        return t.strftime("%d.%m %H:%MZ") if t else "?"
    return (f"{r['ticker']} ({r['fund'] / r['ref']:.2f}x: page ${r['fund'] / 1e9:.1f}B {r.get('src') or 'sec'} built {when(r.get('built_at'))}, "
            f"scanner ${r['ref'] / 1e9:.1f}B stored {when(r.get('updated_at'))})")


def check_market_caps(cur) -> List[dict]:
    """v34: the market cap on the stock page (fundamentals_cache, from SEC share counts) next to the scanner's (Yahoo).
    Far apart = a wrong share count got through, and the P/E computed from it is wrong too."""
    cur.execute("""SELECT f.ticker, (f.data->>'market_cap')::float8 AS fund, e.market_cap AS ref,
                          f.data->>'market_cap_source' AS src, f.built_at, e.updated_at
                   FROM fundamentals_cache f JOIN stock_estimates e ON e.ticker = f.ticker
                   WHERE f.data->>'market_cap' IS NOT NULL AND e.market_cap > 0
                     AND f.built_at > NOW() - INTERVAL '3 days' AND e.updated_at > NOW() - INTERVAL '3 days'
                     AND (f.data->>'market_cap')::float8 / e.market_cap NOT BETWEEN %s AND %s""",
                (1 / FUND_MCAP_MAX_RATIO, FUND_MCAP_MAX_RATIO))
    odd = cur.fetchall()
    # v80n: CVNA 27.11.2026 said only "2.20x", and by the next look both had changed: which side was wrong was lost. So both
    # figures, where the page's came from (SEC count or the stored one) and when each was written.
    detail = ", ".join(market_cap_detail(r) for r in odd[:20])
    return [_line("value.market_cap", "warn" if odd else "ok", detail or "the stock page's market caps agree with the scanner's", len(odd))]


EPS_SPLIT_RATIO = 5        # v75: net income / EPS = the share count behind it; this far apart over the stored years = a split was missed
EPS_SPLIT_WARN = 8         # a few companies really issued that many shares, so only more than this is a warning


def check_eps_splits(cur) -> List[dict]:
    """v75: EPS per today's share all through the stored quarters? (Until 24.11.2026 old figures were as filed: after a split the
    P/E history of NVDA, NFLX, WMT, AVGO, CMG, ORLY was wrong, and nothing checked it.) The database compares, only odd rows come."""
    cur.execute("""SELECT ticker, a / b AS ratio FROM (
                     SELECT ticker,
                            (data->'net_income'->>0)::float8 / NULLIF((data->'diluted_eps'->>0)::float8, 0) AS a,
                            (data->'net_income'->>-1)::float8 / NULLIF((data->'diluted_eps'->>-1)::float8, 0) AS b
                     FROM fundamentals_cache
                     WHERE (data->>'eps_per_todays_share')::boolean
                       AND data->'income_labels'->>0 = data->'diluted_eps_labels'->>0
                       AND data->'income_labels'->>-1 = data->'diluted_eps_labels'->>-1
                       AND (data->'diluted_eps'->>0)::float8 > 0.05 AND (data->'diluted_eps'->>-1)::float8 > 0.05) q
                   WHERE a > 0 AND b > 0 AND a / b NOT BETWEEN %s AND %s ORDER BY ticker""", (1 / EPS_SPLIT_RATIO, EPS_SPLIT_RATIO))
    odd = cur.fetchall()
    detail = ", ".join(f"{r['ticker']} ({r['ratio']:.2f}x)" for r in odd[:20])
    return [_line("value.eps_splits", "warn" if len(odd) > EPS_SPLIT_WARN else "info" if odd else "ok",
                  f"share count behind the oldest EPS against the newest: {detail}" if odd else "EPS is per today's share in all stored quarters", len(odd))]


def check_ratings(cur, now: datetime) -> List[dict]:
    """v39: the last trading day's analyst changes. Every trading day has some (AMD alone had 8 on 4.11.2026); none at all =
    Yahoo's answer changed shape or the job did not read it."""
    from ai_digest import nyse_holidays
    day = now.astimezone(ET).date() - timedelta(days=1)
    while day.weekday() >= 5 or day in nyse_holidays(day.year):
        day -= timedelta(days=1)
    cur.execute("SELECT to_regclass('analyst_ratings') IS NOT NULL AS ok")
    if not cur.fetchone()["ok"]:
        return [_line("value.analyst_ratings", "info", "no table yet (analyst_ratings.py: from its first run)")]
    cur.execute("""SELECT COUNT(*) FILTER (WHERE action IN ('up', 'down', 'init')) AS ratings,
                          COUNT(*) FILTER (WHERE action <> 'run') AS all_changes
                   FROM analyst_ratings WHERE day = %s""", (day,))
    r = cur.fetchone()
    # v57: what the last run read (analyst_ratings.save): the newest change of all histories and the counts — an empty
    # day then says whether Yahoo answered at all, answered old data (13.11.2026), or the rows were filtered out
    cur.execute("""SELECT from_grade, to_grade FROM analyst_ratings WHERE ticker = '_run' AND from_grade IS NOT NULL
                   ORDER BY graded_at DESC LIMIT 1""")
    last = cur.fetchone()
    run = f"; last run: newest change {last['from_grade']}, {last['to_grade']}" if last else ""
    return [_line("value.analyst_ratings", "ok" if r["all_changes"] else "warn",
                  f"{day}: {r['ratings']} rating changes, {r['all_changes'] - r['ratings']} target changes{run}", r["all_changes"])]


DIGEST_MIN_UPDATES = 10       # v94: a trading day has ~20 (ai_digest.update_points), a day with an early close ~14


def digest_updates_low(payload: dict) -> Optional[str]:
    """v94: a trading day whose summary was rarely written again = the AI refused most of the day, or the runs did not come."""
    market, n = payload.get("market") or {}, payload.get("updates")
    if not market.get("same_day") or not isinstance(n, int) or (market.get("day") or "") < "2026-12-17" or n >= DIGEST_MIN_UPDATES:
        return None
    return f"the summary was written only {n} time(s) that day (expected ~20)"


def digest_futures_missing(payload: dict) -> Optional[str]:
    """v102: oil and gold are left out when Yahoo's name does not tell the contract (price_splits.futures_contract)."""
    market = payload.get("market") or {}
    have = {i.get("symbol") for i in market.get("indices") or []}
    gone = [s for s in ("CL=F", "GC=F") if s not in have]
    return f"no price for {', '.join(gone)} (did Yahoo change the contract's name?)" if market.get("same_day") and gone else None


def check_digest(cur) -> List[dict]:
    """The last closed summary. ~10 KB, once a day."""
    cur.execute("SELECT day, payload FROM ai_daily_digests WHERE is_final ORDER BY day DESC LIMIT 1")
    r = cur.fetchone()
    if not r:
        return [_line("digest.main_story", "warn", "no closed daily summary")]
    p = json.loads(r["payload"])
    odd = digest_problems(p)
    if not p.get("market"):                # v37c: the market prices did not come back, or the old code is still running
        odd.append("the summary was written without market numbers")
    odd += [x for x in (digest_updates_low(p), digest_futures_missing(p)) if x]
    move = (p.get("market") or {}).get("move") or "no numbers saved"
    return [_line("digest.main_story", "warn" if odd else "ok", f"{r['day']}: {'; '.join(odd) or 'market move: ' + move}", len(odd)),
            hebrew_line(r["day"], p)]


def hebrew_line(day, p: dict) -> dict:
    """v99: 19-20.12.2026 the daily summary stayed in English on the Hebrew site for two days, and nothing said so."""
    if not re.search(r"[א-ת]", p.get("overview_he") or ""):
        return _line("digest.hebrew", "fail", f"{day}: the Hebrew summary is in English — "
                     f"{p.get('he_error') or 'the model and the translator both failed'} (ai_digest.py translates it again every hour)")
    s = p.get("he_steps") or {}      # v103: how it was written, and how much of it the second reading changed
    how = (f"; numbers by the code: {'yes' if s.get('numbers') else 'no'}, fields changed in the second reading: {s.get('edited')}, "
           f"filled by the translator: {s.get('translator')}; written by {s.get('by')}, second reading: {s.get('second')}"
           + (f"; did not answer: {', '.join(s['silent'])}" if s.get("silent") else "")) if s and p.get("he_by") == "model" else ""
    return _line("digest.hebrew", "ok", f"{day}: Hebrew by the {p.get('he_by') or 'model'}{how}")


def theme_sources_problems(p: dict) -> List[str]:
    """v80d: which outside source of the hot-themes table came back empty (Wikipedia, Reddit, headlines, S&P groups)."""
    themes = p.get("themes") or []
    odd = []
    if len(themes) < 15:
        odd.append(f"only {len(themes)} themes")
    no_wiki = [t["key"] for t in themes if not t.get("wiki")]
    if len(no_wiki) > len(themes) // 2:
        odd.append(f"no Wikipedia views for {len(no_wiki)} themes")
    if not any(t.get("reddit") for t in themes):
        odd.append("no Reddit counts (ApeWisdom)")
    if not any(t.get("news") for t in themes):
        odd.append("no headline counts")
    if not p.get("subind"):
        odd.append("no S&P 500 sub-industries")
    return odd


HISTORY_MAX_WEEKDAYS = 2     # the estimates snapshot is written by every full scan


def history_line(r: dict, today: date) -> dict:
    """v80o: earnings_history (reports, never trimmed) and estimate_history (the day's consensus, for the forward P/E)."""
    text = (f"reports kept {r['reports']} ({r['companies']} companies, {r['first_report']} .. {r['last_report']}); "
            f"estimates: last day {r['last_day']}, {r['last_day_n']} stocks, {r['trend_n']} filled from the 90-day trend")
    if not r["last_day"]:
        return _line("value.history", "warn", "estimate_history has no row — " + text)
    age = weekdays_since(r["last_day"], today)
    return _line("value.history", "ok" if age <= HISTORY_MAX_WEEKDAYS else "warn", text, age)


def check_history(cur, today: date) -> List[dict]:
    cur.execute("SELECT to_regclass('earnings_history') IS NOT NULL AS e, to_regclass('estimate_history') IS NOT NULL AS s")
    have = cur.fetchone()
    if not (have["e"] and have["s"]):
        return [_line("value.history", "info", "no table yet (pipeline_a_scanner.py: from its first run)")]
    cur.execute("""SELECT (SELECT COUNT(*) FROM earnings_history) AS reports,
                          (SELECT COUNT(DISTINCT ticker) FROM earnings_history) AS companies,
                          (SELECT MIN(report_date) FROM earnings_history) AS first_report,
                          (SELECT MAX(report_date) FROM earnings_history) AS last_report,
                          (SELECT MAX(day) FROM estimate_history WHERE source = 'daily') AS last_day,
                          (SELECT COUNT(DISTINCT ticker) FROM estimate_history WHERE source = 'trend') AS trend_n""")
    r = dict(cur.fetchone())
    cur.execute("SELECT COUNT(*) AS n FROM estimate_history WHERE day = %s", (r["last_day"],))
    r["last_day_n"] = cur.fetchone()["n"]
    return [history_line(r, today)]


def check_themes(cur) -> List[dict]:
    """v80d: the last stored day of themes.py, ~70 KB once a day."""
    cur.execute("SELECT to_regclass('theme_snapshots') IS NOT NULL AS ok")
    if not cur.fetchone()["ok"]:
        return [_line("value.themes", "warn", "theme_snapshots does not exist yet")]
    cur.execute("SELECT day, payload FROM theme_snapshots ORDER BY day DESC LIMIT 1")
    r = cur.fetchone()
    if not r:
        return [_line("value.themes", "warn", "no stored day")]
    p = json.loads(r["payload"])
    odd = theme_sources_problems(p)
    return [_line("value.themes", "warn" if odd else "ok",
                  f"{r['day']}: {'; '.join(odd) or str(len(p.get('themes') or [])) + ' themes, all sources answered'}", len(odd))]


def check_theme_timeline(cur) -> List[dict]:
    """v82: themes.py's one-year timeline (one row of theme_timeline) must be of the same day as the themes table."""
    cur.execute("SELECT to_regclass('theme_timeline') IS NOT NULL AS ok")
    if not cur.fetchone()["ok"]:
        return [_line("value.themes_timeline", "info", "not built yet (themes.py v82 runs after the close)")]
    cur.execute("SELECT day, length(payload) AS size FROM theme_timeline WHERE id = 1")
    r = cur.fetchone()
    cur.execute("SELECT MAX(day) AS day FROM theme_snapshots")
    last = cur.fetchone()["day"]
    if not r:
        return [_line("value.themes_timeline", "warn", "the table exists but has no row")]
    if last and r["day"] < last:
        return [_line("value.themes_timeline", "warn", f"timeline of {r['day']}, the themes table of {last} — the timeline step failed (themes.py log: 'timeline')")]
    return [_line("value.themes_timeline", "ok", f"{r['day']}, {int(r['size']) // 1024} KB")]


REACTIONS_MIN_SHARE = 0.5      # v82: of the stocks rebuilt in the last 2 days, at least this share should have the card
REACTION_EXTREME = 60.0


def reactions_line(n: int, with_rx: int, extremes: list) -> dict:
    """v82: fundamentals.earnings_reactions — how many fresh builds have it, and moves so large they are worth a look
    (a takeover can be real; a price gap or a wrong report day is not)."""
    if not with_rx:
        return _line("value.reactions", "info", f"no stock has the past-reactions card yet ({n} rebuilt in 2 days) — fills after the nightly rebuild")
    share = with_rx / n if n else 0
    ex = ", ".join(f"{t} {d} {m:+.0f}%" for t, d, m in extremes[:10])
    status = "warn" if share < REACTIONS_MIN_SHARE else "info" if extremes else "ok"
    return _line("value.reactions", status, f"{with_rx} of {n} rebuilt stocks have past reactions"
                 + (f"; moves of {REACTION_EXTREME:.0f}%+ to check: {ex}" if ex else ""), with_rx)


def check_reactions(cur) -> List[dict]:
    cur.execute("""SELECT COUNT(*) AS n, COUNT(*) FILTER (WHERE jsonb_typeof(data->'earnings_reactions') = 'array'
                          AND jsonb_array_length(data->'earnings_reactions') > 0) AS with_rx
                   FROM fundamentals_cache WHERE built_at > NOW() - INTERVAL '2 days'""")
    r = cur.fetchone()
    cur.execute("""SELECT f.ticker, x->>'date' AS d, (x->>'move')::float AS m FROM fundamentals_cache f,
                          jsonb_array_elements(CASE WHEN jsonb_typeof(f.data->'earnings_reactions') = 'array'
                                                    THEN f.data->'earnings_reactions' ELSE '[]'::jsonb END) x
                   WHERE abs((x->>'move')::float) >= %s ORDER BY abs((x->>'move')::float) DESC LIMIT 10""", (REACTION_EXTREME,))
    return [reactions_line(int(r["n"] or 0), int(r["with_rx"] or 0), [(e["ticker"], e["d"], e["m"]) for e in cur.fetchall()])]


COLLECTOR_STALE_DAYS = 10


def collector_line(info: Optional[dict], today: date) -> dict:
    """v82: calendar_refresh.py — the yearly official dates, collected by itself. What it could not read or did not trust."""
    if not info:
        return _line("calendar.collector", "info", "the collector has not stored anything yet (calendar_refresh.py, a step of econ-refresh.yml)")
    import calendar_refresh as cr
    warn, note = [], []
    age = (info.get("age_s") or 0) / 86400
    if age > COLLECTOR_STALE_DAYS:
        warn.append(f"last collection {age:.0f} days ago — the step did not run")
    for src, st in sorted((info.get("status") or {}).items()):
        if not st.get("ok") and (st.get("refused_runs") or 0) >= cr.REFUSED_WARN_RUNS:
            warn.append(f"{src} not read {st['refused_runs']} times in a row ({st.get('error')})")
        elif st.get("error") and st.get("ok"):
            warn.append(f"{src}: {st['error']}")
    warn += [f"{k} not used: {why}" for k, why in sorted((info.get("rejected") or {}).items())]
    warn += list(info.get("notes") or [])
    note += [f"{m['type']} {m['ref']} moved {m['from']} -> {m['to']}" for m in info.get("new_moves") or []]
    until = info.get("until") or {}
    base = f"collected {str(info.get('collected_at', ''))[:10]}; known until " + ", ".join(f"{k} {v}" for k, v in sorted(until.items()))
    if warn:
        return _line("calendar.collector", "warn", "; ".join(warn + note)[:600], len(warn))
    return _line("calendar.collector", "info" if note else "ok", (base + ("; " + "; ".join(note) if note else ""))[:600], 0)


def check_profiles(cur) -> List[dict]:
    """v35: the text a stock page opens with, and what search engines read. Only rows the job has already redone (facts->>'fv' = 2):
    until its first run after v35, every older row would be reported."""
    cur.execute("""SELECT p.ticker, p.name, p.source, p.filing_date, p.profile->'en'->>'summary' AS summary,
                          (p.facts->>'employees')::float8 AS employees, l.market_cap
                   FROM company_profiles p LEFT JOIN stock_leaders l ON l.ticker = p.ticker
                   WHERE p.source = 'wikipedia' OR COALESCE((p.facts->>'fv')::int, 1) >= 2""")
    rows = cur.fetchall()
    odd = [f"{r['ticker']} ({'; '.join(p)})" for r in rows for p in [profile_problems(r)] if p]
    # not an error: GE's 10-K, for one, has only a cross-reference table where the business section would be
    wiki = sorted(r["ticker"] for r in rows if r["source"] == "wikipedia" and r["filing_date"])
    return [_line("value.profiles", "warn" if odd else "ok", ", ".join(odd[:15]) or f"{len(rows)} profiles checked", len(odd)),
            _line("info.profile_source", "info" if wiki else "ok", f"{len(wiki)} files annual reports with no business section found, "
                                                                   f"encyclopedia text used: {', '.join(wiki[:30]) or 'none'}", len(wiki))]


CALENDAR_WARN_DAYS = 45        # v80u: this long before the last official date in a table runs out


def calendar_line(today: date) -> dict:
    """v80u (1.12.2026): the economic calendar's built-in official dates (econ_calendar.py) are copied by hand once a year.
    Without the copy the calendar quietly empties in January. Warns a few weeks before any table runs out."""
    import econ_calendar as ec
    tables = {"BLS (CPI, jobs, PPI)": ec.BLS_STATIC["cpi"] + ec.BLS_STATIC["nfp"] + ec.BLS_STATIC["ppi"],
              "BLS JOLTS": ec.BLS_STATIC["jolts"], "BEA (PCE, GDP)": ec.BEA_STATIC["pce"], "Census (retail sales)": ec.CENSUS_STATIC}
    ends = {name: max(date.fromisoformat(d) for d, _ in rows) for name, rows in tables.items()}
    ends["Fed (FOMC)"] = max(date.fromisoformat(d) for d, tentative in ec.FOMC_DECISIONS if not tentative)
    soon = sorted((end, name) for name, end in ends.items() if (end - today).days <= CALENDAR_WARN_DAYS)
    first = min(ends.values())
    if soon:
        text = "; ".join(f"{name} ends {end}" for end, name in soon) + (" — the collector (calendar_refresh.py) has not found the"
                " next year: see calendar.collector; if the agency has published it, copy it into econ_calendar.py by hand")
        return _line("calendar.tables", "warn", text, (first - today).days)
    return _line("calendar.tables", "ok", f"official dates until {first} (earliest table end)", (first - today).days)


def calendar_lines(get_conn, today: date) -> List[dict]:
    """v82: the collected official dates are added first, so calendar.tables counts them (a December with the collector
    working = no warning and no hand copy)."""
    import econ_calendar as ec
    info = ec.apply_collected(get_conn, force=True)
    return [calendar_line(today), collector_line(info, today)]


LLM_PROBE_STALE_DAYS = 45


def llm_probe_line(probe: Optional[dict], age_days: Optional[float]) -> dict:
    """v99: the last 'AI Digest (manual test)' probe (llm_provider.probe): which models pass the Hebrew test, how fast,
    and whether a model in LLM_MODELS / LLM_MODELS_DIGEST no longer answers. The Actions log is not readable — this is."""
    if not probe:
        return _line("ai.models", "info", "no probe stored yet — Actions → AI Digest (manual test) → mode probe")
    models = probe.get("models") or []
    passed = [m for m in models if m.get("ok")]
    configured = list(dict.fromkeys((probe.get("configured") or []) + (probe.get("configured_digest") or [])))
    dead = [m for m in configured if m in (probe.get("dead") or [])]
    failed_he = [m["model"] for m in models if not m.get("ok") and m["model"] in configured]
    new = [m["model"] for m in passed if m["model"] not in configured]
    text = (f"probe {str(probe.get('at', ''))[:10]}: Hebrew test passed by "
            + (", ".join(f"{m['model']} {m['sec']}s" for m in passed[:8]) or "none")
            + (f"; not in use yet: {', '.join(new[:5])}" if new else "")
            + (f"; in use but NOT answering: {', '.join(dead)}" if dead else "")
            + (f"; in use but failed the Hebrew test: {', '.join(failed_he)}" if failed_he else ""))
    if age_days is not None and age_days > LLM_PROBE_STALE_DAYS:
        text += f"; the probe is {int(age_days)} days old — run it again (new models come out often)"
    status = "warn" if dead or failed_he else "info"
    return _line("ai.models", status, text, len(passed))


def check_llm_probe(cur) -> List[dict]:
    cur.execute("SELECT to_regclass('econ_snapshots') IS NOT NULL AS ok")
    if not cur.fetchone()["ok"]:
        return [llm_probe_line(None, None)]
    cur.execute("""SELECT payload, EXTRACT(EPOCH FROM (NOW() - updated_at)) / 86400 AS days
                   FROM econ_snapshots WHERE skey = 'llm-probe'""")
    row = cur.fetchone()
    if not row:
        return [llm_probe_line(None, None)]
    return [llm_probe_line(json.loads(row["payload"]), float(row["days"]))]


CLAIMS_STALE_DAYS = 12     # Thursday's release covers the Saturday 5 days before: 12 days = the last one did not arrive


def claims_spike(weeks: Optional[list]) -> Optional[str]:
    """v110: two neighbouring stored weeks more than 3 times apart = one is another figure (27.12.2026: 1,671K, the insured
    unemployment, was saved as the claims of 12.12 and shown as "previous")."""
    rows = sorted((str(d), float(v)) for d, v in (w for w in weeks or [] if w) if v)
    for a, b in zip(rows, rows[1:]):
        if max(a[1], b[1]) > 3 * min(a[1], b[1]):
            return f"impossible jump: {a[0]} = {a[1]:,.0f}, {b[0]} = {b[1]:,.0f}"
    return None


def claims_line(newest_week: Optional[date], status: Optional[dict], today: date, spike: Optional[str] = None) -> dict:
    """v101: jobless claims. From 17.12.2026 the weekly release did not reach the job (dol.gov refuses GitHub), and the
    calendar showed the database's 21.11 figure (191K) as "previous" for days with nothing to notice it."""
    if newest_week is None:
        return _line("econ.claims", "warn", "no stored jobless-claims series (series-ICSA)")
    age = (today - newest_week).days
    how = ""
    if status:
        how = (f"; last release read {str(status.get('at', ''))[:16]} via {status.get('via')}" if status.get("ok")
               else f"; last try {str(status.get('at', ''))[:16]} failed: {'; '.join(status.get('errors') or [])}")
        if status.get("ok") and status.get("errors"):
            how += f" (before it: {'; '.join(status['errors'])})"
    text = ((f"{spike}; " if spike else "") + f"newest week {newest_week} ({age} days ago)" + how)[:600]
    return _line("econ.claims", "warn" if spike or age > CLAIMS_STALE_DAYS else "ok", text, age)


def check_claims(cur) -> List[dict]:
    cur.execute("SELECT to_regclass('econ_snapshots') IS NOT NULL AS ok")
    if not cur.fetchone()["ok"]:
        return [claims_line(None, None, date.today())]
    cur.execute("""SELECT skey, CASE WHEN skey = 'series-ICSA' THEN jsonb_build_array(payload::jsonb -> -1, payload::jsonb -> -2,
                          payload::jsonb -> -3, payload::jsonb -> -4, payload::jsonb -> -5)::text ELSE payload END AS v
                   FROM econ_snapshots WHERE skey IN ('series-ICSA', 'claims-release')""")
    got = {r["skey"]: r["v"] for r in cur.fetchall()}
    weeks = [w for w in json.loads(got.get("series-ICSA") or "[]") if w]
    week = date.fromisoformat(weeks[0][0]) if weeks else None
    status = json.loads(got["claims-release"]) if got.get("claims-release") else None
    return [claims_line(week, status, date.today(), claims_spike(weeks))]


ACTUALS_LATE_DAYS = 4          # the surveys' dates are estimates, and a mirror needs a day


def actuals_line(newest: dict, sources: Optional[dict], today: date) -> dict:
    """v121: releases whose number never came (1.1.2027: PCE of 23.12, and every ISM, UMich and Conference Board release, for
    weeks, with nothing to notice it). newest = {event type: the newest stored period}."""
    import econ_calendar as ec
    due = ec.expected_periods(today - timedelta(days=ACTUALS_LATE_DAYS))
    late = [f"{k}: {v:%Y-%m-%d} is out, newest here {newest.get(k) or 'none'}" for k, v in sorted(due.items())
            if not newest.get(k) or newest[k] < v]
    said = [f"{k} ({str(v.get('at', ''))[:10]}): {v.get('error')}" for k, v in sorted((sources or {}).items()) if not v.get("ok")]
    text = "; ".join(late + [f"last try failed, {s}" for s in said]) or f"{len(due)} kinds of releases have their latest number"
    return _line("econ.actuals", "warn" if late else "info" if said else "ok", text[:600], len(late))


def check_actuals(cur, today: date) -> List[dict]:
    import econ_calendar as ec
    cur.execute("SELECT to_regclass('econ_snapshots') IS NOT NULL AS ok")
    if not cur.fetchone()["ok"]:
        return []
    kinds = {f"series-{ec.CATALOG[k]['fred']['series']}": k for k in ec.expected_periods(today)}
    cur.execute("""SELECT skey, CASE WHEN skey = 'econ-sources' THEN payload ELSE payload::jsonb -> -1 ->> 0 END AS v
                   FROM econ_snapshots WHERE skey = ANY(%s)""", (list(kinds) + ["econ-sources"],))
    got = {r["skey"]: r["v"] for r in cur.fetchall()}
    newest = {k: date.fromisoformat(got[s]) for s, k in kinds.items() if got.get(s)}
    return [actuals_line(newest, json.loads(got["econ-sources"]) if got.get("econ-sources") else None, today)]


DEAL_STOCKS_MANY = 40     # ~10 of the ~2,000 scanned at a time are normal; many more = the rule hides ordinary stocks


def deal_stocks_line(stored: Optional[dict]) -> dict:
    """v103: the stocks the scan sets aside because a cash buyout pins their price (price_splits.price_pinned_by_deal). An
    ordinary company in this list = the rule is wrong."""
    if not stored:
        return _line("scan.deal_stocks", "info", "no list yet (pipeline_a_scanner.py: from its first scan after v103)")
    names = sorted(stored.get("tickers") or {})
    return _line("scan.deal_stocks", "warn" if len(names) > DEAL_STOCKS_MANY else "ok",
                 f"{len(names)} set aside, price pinned by a cash buyout: {', '.join(names[:60]) or 'none'}", len(names))


def check_deal_stocks(cur) -> List[dict]:
    cur.execute("SELECT to_regclass('econ_snapshots') IS NOT NULL AS ok")
    if not cur.fetchone()["ok"]:
        return [deal_stocks_line(None)]
    cur.execute("SELECT payload FROM econ_snapshots WHERE skey = 'deal-stocks'")
    row = cur.fetchone()
    return [deal_stocks_line(json.loads(row["payload"]) if row else None)]


RETURN_SPLIT_LIKE = -70    # a stock that lost this much in 10-20 trading days: a split counted as a loss, far more often than a crash


def scan_returns_line(old_rules: int, low: list, latest: Optional[date], today: date) -> dict:
    """v117: what the scan results earned (the statistics of the site). For two months two splits stood there as -75% and -92%
    and most 20-day results were measured before the close, and nothing showed it."""
    problems = []
    if old_rules:
        problems.append(f"{old_rules} result(s) still computed by older rules (repair_forward_returns runs in the next scan)")
    if low:
        problems.append("a split counted as a loss? " + ", ".join(f"{t} {d} {v:.0f}%" for t, d, v in low[:10]))
    if latest is None or (today - latest).days > 24:       # 10 trading days = 14-16 days; filled at the next scan
        problems.append(f"the newest scan with a 10-day result is of {latest}")
    return _line("scan.returns", "warn" if problems else "ok", "; ".join(problems) or f"filled up to the scans of {latest}, no split-like loss", len(low))


def market_state_line(stored: Optional[dict], today: date) -> dict:
    """v118: "Market state" of the market page (market_state.py)."""
    if not stored:
        return _line("market.state", "info", "no record yet (market_breadth.py: from its first run after v118)")
    problems = []
    if (today - date.fromisoformat(stored["day"])).days > 5:
        problems.append(f"the last closed day is {stored['day']}")
    if [b.get("k") for b in stored.get("bands") or []] != ["calm", "normal", "elevated", "high"]:
        problems.append("a VIX level is missing")
    if not (stored.get("usual") or {}).get("n", 0) > 15_000:
        problems.append("the history since 1950 is short")
    if len((stored.get("leaders") or {}).get("sectors") or []) < 11:
        problems.append("not all 11 sectors have a price")
    if stored.get("scans") is None:
        problems.append("the scans could not be read")
    return _line("market.state", "warn" if problems else "ok", "; ".join(problems)
                 or f"{stored['day']}: {len(stored['events'])} event(s): " + ", ".join(f"{e['kind']} {e['day']}" for e in stored["events"]))


def check_market_state(cur, today: date) -> List[dict]:
    cur.execute("SELECT to_regclass('econ_snapshots') IS NOT NULL AS ok")
    if not cur.fetchone()["ok"]:
        return [market_state_line(None, today)]
    cur.execute("SELECT payload FROM econ_snapshots WHERE skey = 'market-state'")
    row = cur.fetchone()
    return [market_state_line(json.loads(row["payload"]) if row else None, today)]


def check_scan_returns(cur, today: date) -> List[dict]:
    cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name = 'scanned_stocks' AND column_name = 'fwd_rules'")
    if not cur.fetchone():
        return [_line("scan.returns", "info", "no record yet (pipeline_a_scanner.py: from its first scan after v117)")]
    where = "pattern_type IS NOT NULL AND entry_price > 0 AND timestamp >= GREATEST(NOW() - INTERVAL '80 days', TIMESTAMP '2026-11-03')"
    cur.execute(f"""SELECT COUNT(*) FILTER (WHERE COALESCE(fwd_rules, 1) < 2 AND (forward_return_10d IS NOT NULL OR forward_return_20d IS NOT NULL)) AS old,
                           MAX(timestamp) FILTER (WHERE forward_return_10d IS NOT NULL) AS latest FROM scanned_stocks WHERE {where}""")
    r = cur.fetchone()
    cur.execute(f"""SELECT ticker, timestamp, LEAST(forward_return_10d, forward_return_20d) AS v FROM scanned_stocks
                    WHERE {where} AND LEAST(forward_return_10d, forward_return_20d) <= %s ORDER BY timestamp DESC LIMIT 20""", (RETURN_SPLIT_LIKE,))
    low = [(x["ticker"], x["timestamp"].date(), x["v"]) for x in cur.fetchall()]
    return [scan_returns_line(r["old"], low, r["latest"].date() if r["latest"] else None, today)]


SETUPS_MANY = 90           # ~20-35 wait at a time (measured on 2019-2026); many more = the rule lets everything in


def setups_line(stored: Optional[dict], today: date) -> dict:
    """v120: "ready" / "happened" in the scan list (setups.py, kept by pipeline_a_scanner.py)."""
    if not stored:
        return _line("scan.setups", "info", "no list yet (pipeline_a_scanner.py: from its first closing scan after v120)")
    rows, problems = stored.get("rows") or [], []
    if (today - date.fromisoformat(stored["day"])).days > EXTRAS_STALE_DAYS:
        problems.append(f"the last session worked out is {stored['day']}")
    late = [r["ticker"] for r in rows if r["state"]["day"] < stored["day"]]
    if len(late) > max(5, len(rows) // 4):
        problems.append(f"{len(late)} have no price of the last session: {', '.join(late[:15])}")
    wrong = [r["ticker"] for r in rows if r["state"]["state"] == "ready" and r["state"]["level"] and r["state"]["close"] > r["state"]["level"]]
    if wrong:
        problems.append(f"waiting although the close is over the level: {', '.join(wrong[:15])}")
    if len(rows) > SETUPS_MANY:
        problems.append("too many for the rule to mean anything")
    n = sum(r["state"]["state"] == "ready" for r in rows)
    return _line("scan.setups", "warn" if problems else "ok", "; ".join(problems) or f"{stored['day']}: {n} waiting, {len(rows) - n} made the move", len(rows))


def check_setups(cur, today: date) -> List[dict]:
    cur.execute("SELECT to_regclass('econ_snapshots') IS NOT NULL AS ok")
    if not cur.fetchone()["ok"]:
        return [setups_line(None, today)]
    cur.execute("SELECT payload FROM econ_snapshots WHERE skey = 'setups'")
    row = cur.fetchone()
    return [setups_line(json.loads(row["payload"]) if row else None, today)]


EXTRAS_FEW = 150          # ~400 stocks outside the indexes are scanned normally (v105)
EXTRAS_STALE_DAYS = 5     # the scan runs every trading day; a long weekend is 4


def extras_line(stored: Optional[dict], age_days: Optional[float]) -> dict:
    """v105: from 17.12.2026 the scan ran for a week without any stock outside the indexes (Nasdaq's list did not answer),
    and nothing showed it."""
    if not stored:
        return _line("scan.extras", "info", "no record yet (pipeline_a_scanner.py: from its first scan after v105)")
    n, source = stored.get("scanned") or 0, stored.get("source")
    text = f"{n} stocks outside the indexes scanned, {stored.get('kept')} passed the quality gate; the list came from {source or 'nowhere'}"
    if stored.get("errors"):
        text += f" (before it: {'; '.join(stored['errors'])})" if source else f" ({'; '.join(stored['errors'])})"
    old = age_days is not None and age_days > EXTRAS_STALE_DAYS
    if old:
        text += f"; the record is {int(age_days)} days old"
    return _line("scan.extras", "warn" if old or n < EXTRAS_FEW or source == "saved list" else "ok", text[:600], n)


def nasdaq_earnings_line(stored: Optional[dict]) -> dict:
    """v105: the reports of companies outside the scan's core list come only from Nasdaq's calendar."""
    if not stored:
        return _line("earnings.nasdaq", "info", "no record yet (from the first earnings run after v105)")
    days, failed = stored.get("days") or 0, stored.get("failed") or 0
    text = f"Nasdaq's report calendar: {days - failed} of {days} days answered, {stored.get('reports')} reports"
    text += f"; {stored['error']}" if stored.get("error") else ""
    second = stored.get("yahoo")              # v107: Yahoo filled the days Nasdaq did not answer for
    if second:
        text += (f"; Yahoo's calendar failed too: {second['error']}" if second.get("error")
                 else f"; those days came from Yahoo, {second.get('reports')} more reports")
    covered = second and not second.get("error")
    return _line("earnings.nasdaq", "warn" if failed * 2 >= max(days, 1) and not covered else "ok", text, failed)


IPO_STALE_DAYS = 5        # market_breadth.py runs every trading day; a long weekend is 4


def ipo_line(stored: Optional[dict], age_days: Optional[float]) -> dict:
    """v107: the IPO list stopped growing on 17.12.2026 (Nasdaq's calendar did not answer) and nothing showed it."""
    if not stored:
        return _line("ipo.source", "info", "no record yet (market_breadth.py: from its first run after v107)")
    source, old = stored.get("source"), age_days is not None and age_days > IPO_STALE_DAYS
    text = f"{stored.get('deals')} IPOs, from {source or 'nowhere'}"
    if stored.get("errors"):
        text += f" ({'; '.join(stored['errors'])})"
    if source == "SEC":
        text += "; only priced deals, no expected dates"
    if old:
        text += f"; the record is {int(age_days)} days old"
    return _line("ipo.source", "warn" if old or not source else "ok", text[:600], stored.get("deals"))


def check_extras(cur) -> List[dict]:
    cur.execute("SELECT to_regclass('econ_snapshots') IS NOT NULL AS ok")
    if not cur.fetchone()["ok"]:
        return [extras_line(None, None), nasdaq_earnings_line(None), ipo_line(None, None)]
    cur.execute("""SELECT skey, payload, EXTRACT(EPOCH FROM (NOW() - updated_at)) / 86400 AS days
                   FROM econ_snapshots WHERE skey IN ('extra-scan', 'nasdaq-earnings', 'ipo-source')""")
    got = {r["skey"]: (json.loads(r["payload"]), float(r["days"])) for r in cur.fetchall()}
    return [extras_line(*got.get("extra-scan", (None, None))), nasdaq_earnings_line(got.get("nasdaq-earnings", (None, None))[0]),
            ipo_line(*got.get("ipo-source", (None, None)))]


TRANSLATE_URL = "https://swing-desk-tau.vercel.app/api/translate"


def translate_line(status: Optional[int], body: Optional[dict]) -> dict:
    """v113: the way api_server.py translates when Google refuses its own address (api/translate.js)."""
    he = (body or {}).get("he") or ""
    if status == 200 and re.search(r"[א-ת]", he):
        return _line("translate.vercel", "ok", f"answers ({(body or {}).get('via')}): {he[:80]}")
    return _line("translate.vercel", "warn", f"no translation: HTTP {status}, {(body or {}).get('failed') or (body or {}).get('error')}")


def fetch_translate(today: date) -> dict:
    """A sentence with the date in it: the function keeps its answers, and an old one would hide a failure."""
    try:
        r = requests.get(TRANSLATE_URL, params={"q": f"Stocks rise slightly on {today.strftime('%B %d, %Y')}"}, timeout=20,
                         headers={"User-Agent": "swing-desk-jobs"})
        try:
            body = r.json()
        except ValueError:
            body = None
        return translate_line(r.status_code, body)
    except requests.RequestException as e:
        return translate_line(None, {"error": type(e).__name__})


def check_db_size(cur) -> List[dict]:
    """v34: nothing watched the database's size, and news and scan rows are never deleted."""
    cur.execute("SELECT pg_database_size(current_database()) / 1048576 AS mb")
    mb = int(cur.fetchone()["mb"])
    cur.execute("""SELECT relname, pg_total_relation_size(relid) / 1048576 AS mb FROM pg_stat_user_tables
                   ORDER BY pg_total_relation_size(relid) DESC LIMIT 5""")
    top = ", ".join(f"{r['relname']} {int(r['mb'])}" for r in cur.fetchall())
    status = "fail" if mb >= DB_SIZE_FAIL_MB else "warn" if mb >= DB_SIZE_WARN_MB else "ok"
    return [_line("size.database", status, f"{mb} MB used (largest, MB: {top})", mb)]


def check_db_usage(cur, now: datetime) -> List[dict]:
    """v38: yesterday (UTC, as db_meter.py counts) and the last week. ~20 rows a day, a few KB."""
    cur.execute("SELECT to_regclass('db_usage') IS NOT NULL AS ok")
    if not cur.fetchone()["ok"]:
        return [usage_line(now.date(), [], [])]
    day = now.date() - timedelta(days=1)
    cur.execute("""SELECT day, SUM(bytes) AS bytes, SUM(connections) AS connections FROM db_usage
                   WHERE day >= %s GROUP BY day ORDER BY day DESC""", (day - timedelta(days=6),))
    days = cur.fetchall()
    cur.execute("""SELECT source, bytes, connections FROM db_usage WHERE day = %s
                   ORDER BY bytes + connections * %s DESC LIMIT 6""", (day, CONN_OVERHEAD_BYTES))
    return [usage_line(day, days, cur.fetchall())]


# ------------------------------------------------------------------ report
def save(conn, day: date, status: str, results: List[dict]) -> None:
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS data_health (
        day DATE PRIMARY KEY, checked_at TIMESTAMPTZ DEFAULT NOW(), status TEXT NOT NULL, results JSONB NOT NULL)""")
    cur.execute("""INSERT INTO data_health (day, checked_at, status, results) VALUES (%s, NOW(), %s, %s)
                   ON CONFLICT (day) DO UPDATE SET checked_at=NOW(), status=EXCLUDED.status, results=EXCLUDED.results""",
                (day, status, psycopg2.extras.Json(results)))
    cur.execute("DELETE FROM data_health WHERE day < %s", (day - timedelta(days=KEEP_DAYS),))
    cur.close()


def main() -> int:
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("DATABASE_URL is not set")
        return 1
    members = {"sp500": fetch_members(SP500_URL), "nasdaq100": fetch_members(NASDAQ100_URL)}
    now = datetime.now(timezone.utc)
    translate = fetch_translate(now.date())
    conn = psycopg2.connect(db_url)        # opened only now, after the downloads (Neon auto-suspend)
    conn.autocommit = True                 # a failed query must not block the checks after it
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        results = []
        for name, run in (("freshness", lambda: check_freshness(cur, now)), ("counts", lambda: check_counts(cur, members)),
                          ("arithmetic", lambda: check_arithmetic(cur)), ("values", lambda: check_values(cur)),
                          ("earnings", lambda: check_earnings(cur, now)), ("guidance", lambda: check_guidance(cur, now)),
                          ("market caps", lambda: check_market_caps(cur)),
                          ("eps splits", lambda: check_eps_splits(cur)),
                          ("profiles", lambda: check_profiles(cur)), ("digest", lambda: check_digest(cur)),
                          ("ratings", lambda: check_ratings(cur, now)), ("themes", lambda: check_themes(cur)),
                          ("history", lambda: check_history(cur, now.date())),
                          ("themes timeline", lambda: check_theme_timeline(cur)),
                          ("reactions", lambda: check_reactions(cur)),
                          ("ai models", lambda: check_llm_probe(cur)),
                          ("claims", lambda: check_claims(cur)),
                          ("actuals", lambda: check_actuals(cur, now.astimezone(ET).date())),
                          ("deal_stocks", lambda: check_deal_stocks(cur)),
                          ("extras", lambda: check_extras(cur)),
                          ("scan returns", lambda: check_scan_returns(cur, now.date())),
                          ("setups", lambda: check_setups(cur, now.date())),
                          ("market state", lambda: check_market_state(cur, now.date())),
                          ("translate", lambda: [translate]),
                          ("calendar", lambda: calendar_lines(lambda: psycopg2.connect(db_url), now.date())),
                          ("size", lambda: check_db_size(cur)), ("usage", lambda: check_db_usage(cur, now))):
            try:
                results += run()
            except Exception as e:
                results.append(_line(name, "fail", f"the check crashed: {type(e).__name__}: {e}"))
        cur.close()
        status = overall_status(results)
        save(conn, now.astimezone(ET).date(), status, results)
    finally:
        conn.close()
    for x in results:
        if x["status"] != "ok":
            print(f"[{x['status']}] {x['check']}: {x['detail']}")
    print(f"data health: {status} — {sum(x['status'] == 'ok' for x in results)} of {len(results)} checks ok")
    return 0


if __name__ == "__main__":
    import db_meter                       # v38: its own reads are counted too
    db_meter.install()
    sys.exit(main())
