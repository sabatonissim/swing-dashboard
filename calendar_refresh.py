"""v82 (owner 7.12.2026): the yearly economic-calendar upkeep, done by itself.

Until now the official release dates for the next year (BLS: CPI, jobs, PPI, JOLTS; BEA: GDP, PCE; Census: retail sales;
the Fed's meeting days) were copied by hand every December into econ_calendar.py (BLS_STATIC, BEA_STATIC, CENSUS_STATIC,
FOMC_DECISIONS), and the site's calendar went empty if nobody remembered. This job reads the same official pages by
itself and stores what it found in ONE row of econ_snapshots ('official-schedule'); the server and the health check add
it to the built-in tables (econ_calendar.apply_collected).

Runs as a second step of econ-refresh.yml (the evening run included), but does the work only every COLLECT_EVERY_DAYS
(one small row read otherwise). ~9 requests to the official sites per collection.

What can go wrong, and what happens then (thought through before the first run — CLAUDE.md "think ahead"):
  1. A site refuses GitHub's servers (BLS refuses Render with 403). The request identifies itself honestly (no browser
     disguise — BLS answers that; a refusal is respected). A refused source = its types keep the dates already known
     (built-in + earlier collections); the health check names the source after REFUSED_WARN_RUNS refusals in a row, and
     calendar.tables warns 45 days before the known dates run out, as before.
  2. A page changes its layout: the parser finds nothing -> the source is "no rows" (not an empty calendar). A page
     that parses but gives wrong-looking dates is stopped by validate(): weekday, not a federal holiday, the release
     after its reference month by a believable lag (per type), one date per reference month, release dates rising.
     A type that fails validation keeps its old dates; the reason is stored and shown by the health check.
  3. The next year is published only in part (the Fed lists one 2028 meeting; Census "to be announced"): partial years
     are fine — each type's last known date is what calendar.tables watches.
  4. A date moves (a government shutdown moved CPI and the jobs report in 2025): a newer collection replaces FUTURE
     dates by reference month; past dates are never changed (they are history, /api/event-history uses them). Every
     move is listed ('moved') and shown in the health check.
  5. A release time changes (BLS lists 08:30 / 10:00): a time that differs from econ_calendar.CATALOG is reported.
  6. Market holidays are computed by rule (api_server._nyse_holidays). The NYSE's own holiday page is read too, and any
     difference from the rule (a one-off closure, a new holiday) is reported — the rule itself is not changed here.
  7. The database is down: nothing is stored, the run says so; the built-in tables keep the calendar going.
  8. Not automated, on purpose: the Fed chair's name in ai_digest.py (a person, not a schedule).
"""
import html as _html
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import requests

import econ_calendar as ec

SKEY = "official-schedule"
COLLECT_EVERY_DAYS = 3
REFUSED_WARN_RUNS = 3
UA = {"User-Agent": "SwingDesk/1.0 release-calendar reader (+https://swing-desk-tau.vercel.app)"}
GAP_SEC = 1.0
KEEP_PAST_DAYS = 120          # collected dates older than this are not added (the built-in history covers the past)

BLS_PAGES = {"cpi": "cpi", "nfp": "empsit", "ppi": "ppi", "jolts": "jolts"}
URLS = {
    **{f"bls_{k}": f"https://www.bls.gov/schedule/news_release/{p}.htm" for k, p in BLS_PAGES.items()},
    "bea_this": "https://www.bea.gov/news/schedule",
    "bea_next": "https://www.bea.gov/news/schedule/next-year",
    "census": "https://www.census.gov/retail/release_schedule.html",
    "fomc": "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
    "nyse": "https://www.nyse.com/markets/hours-calendars",
}
# days from the first day of the reference month (quarter for GDP) to the release — wide enough for a shutdown year
LAG_DAYS = {"cpi": (25, 110), "ppi": (25, 110), "nfp": (25, 110), "jolts": (40, 130), "retail": (30, 110),
            "pce": (35, 130), "gdp": (95, 190)}
TYPES = list(LAG_DAYS) + ["fomc"]

_MON = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _month(word: str) -> Optional[int]:
    return _MON.get((word or "").strip(". ").lower()[:3])


def _text(html_s: str) -> str:
    t = re.sub(r"<[^>]+>", " ", html_s)
    return re.sub(r"\s+", " ", _html.unescape(t).replace("\xa0", " ")).strip()


# ------------------------------------------------------------------ parsers (pure: text in, rows out — tested on saved pages)
def parse_bls_page(page: str) -> Tuple[List[Tuple[str, str]], List[str]]:
    """BLS 'Schedule of Releases for ...' table -> ([(release yyyy-mm-dd, reference yyyy-mm)], [release times seen])."""
    rows, times = [], []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S | re.I):
        cells = [_text(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S | re.I)]
        if len(cells) < 2:
            continue
        m1 = re.fullmatch(r"([A-Za-z]+)\s+(\d{4})", cells[0])
        m2 = re.fullmatch(r"([A-Za-z]+)\.?\s+(\d{1,2}),\s*(\d{4})", cells[1])
        if not (m1 and m2 and _month(m1.group(1)) and _month(m2.group(1))):
            continue
        try:
            d = date(int(m2.group(3)), _month(m2.group(1)), int(m2.group(2)))
        except ValueError:
            continue
        rows.append((d.isoformat(), f"{int(m1.group(2)):04d}-{_month(m1.group(1)):02d}"))
        if len(cells) > 2 and cells[2]:
            times.append(cells[2])
    return rows, times


def parse_bea_page(page: str) -> Dict[str, List[Tuple[str, str]]]:
    """BEA release schedule (this year / next year): GDP advance estimates and Personal Income and Outlays (= PCE). The page
    gives 'January 28' without a year: the year is the one that puts the release after its reference period."""
    out = {"gdp": [], "pce": []}
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S | re.I):
        dm = re.search(r'release-date">\s*([A-Za-z]+)\s+(\d{1,2})\s*<', tr)
        tm = re.search(r'release-title[^>]*>(.*?)</td>', tr, re.S)
        if not dm or not tm or not _month(dm.group(1)):
            continue
        title = _text(tm.group(1))
        kind, ref = None, None
        g = re.match(r"GDP \(Advance Estimate\),\s*(\d)(?:st|nd|rd|th) Quarter(?: and Year)? (\d{4})", title)
        p = re.match(r"Personal Income and Outlays,\s*([A-Za-z]+)\s+(\d{4})", title)
        if g:
            kind, ref = "gdp", date(int(g.group(2)), (int(g.group(1)) - 1) * 3 + 1, 1)
        elif p and _month(p.group(1)):
            kind, ref = "pce", date(int(p.group(2)), _month(p.group(1)), 1)
        if not kind:
            continue
        for y in (ref.year, ref.year + 1):
            try:
                d = date(y, _month(dm.group(1)), int(dm.group(2)))
            except ValueError:
                continue
            if d > ref:
                out[kind].append((d.isoformat(), ref.strftime("%Y-%m")))
                break
    return out


def parse_census_page(page: str) -> List[Tuple[str, str]]:
    """Census 'Advance Monthly Retail Trade Report': data month -> release date ('To be announced' rows are skipped)."""
    text = _text(page)
    i = text.find("Advance Monthly Retail Trade Report")
    if i < 0:
        return []
    j = text.find("Monthly Retail Trade Report", i + 40)
    section = text[i:j if j > i else i + 3000]
    rows = []
    for mon, yr, mon2, day2, yr2 in re.findall(r"([A-Z][a-z]+) (\d{4})\s*[·|\-–:]?\s*([A-Z][a-z]+) (\d{1,2}), (\d{4})", section):
        if _month(mon) and _month(mon2):
            try:
                rows.append((date(int(yr2), _month(mon2), int(day2)).isoformat(), f"{int(yr):04d}-{_month(mon):02d}"))
            except ValueError:
                continue
    return rows


def parse_fomc_page(page: str) -> List[Tuple[str, bool]]:
    """The Fed's meeting calendar -> [(decision day = the meeting's last day, False)]. Notation votes and unscheduled
    meetings are not meetings with a statement at 14:00 and are left out."""
    out = []
    for sec in re.split(r"(?=\d{4} FOMC Meetings</a>)", page):
        ym = re.match(r"(\d{4}) FOMC Meetings", sec)
        if not ym:
            continue
        year = int(ym.group(1))
        for mon, days in re.findall(r'fomc-meeting__month[^>]*>\s*<strong>([^<]+)</strong>\s*</div>\s*'
                                    r'<div class="fomc-meeting__date[^"]*">([^<]+)</div>', sec):
            if re.search(r"notation|unscheduled|conference call", days, re.I):
                continue
            dm = re.match(r"\s*(\d{1,2})(?:\s*-\s*(\d{1,2}))?", days)
            if not dm:
                continue
            months = [m for m in (_month(x) for x in mon.split("/")) if m]
            if not months:
                continue
            last_day = int(dm.group(2) or dm.group(1))
            month = months[-1]                       # "Apr/May 30-1": the decision day is May 1
            try:
                out.append((date(year, month, last_day).isoformat(), False))
            except ValueError:
                continue
    return sorted(set(out))


# regexes: "Independence Day" also appears inside "Juneteenth National Independence Day" and in "(... observed)" notes
NYSE_HOLIDAYS = ["New Year", "Martin Luther King", "Washington", "Good Friday", "Memorial Day", "Juneteenth",
                 r"(?<!National )(?<!\()Independence Day(?!\s*observed)", "Labor Day", "Thanksgiving", "Christmas"]


def parse_nyse_page(page: str) -> Dict[int, List[str]]:
    """The NYSE's holiday table (3 years side by side) -> {year: [yyyy-mm-dd, ...]}. A '—' = no holiday that year."""
    text = _text(page)
    hm = re.search(r"Holiday\s*\d?\s*(\d{4})\s+(\d{4})\s+(\d{4})", text)
    if not hm:
        return {}
    years = [int(hm.group(k)) for k in (1, 2, 3)]
    body = text[hm.end():]
    pos = [((m.start() if m else -1), n) for n in NYSE_HOLIDAYS for m in [re.search(n, body)]]
    if any(p < 0 for p, _ in pos):
        return {}
    pos.sort()
    out: Dict[int, List[str]] = {y: [] for y in years}
    for k, (p, name) in enumerate(pos):
        seg = body[p:pos[k + 1][0] if k + 1 < len(pos) else p + 400]
        # v111b: "--" since the page moved to 2027-2029 (28.12.2026); it was "—"
        cells = re.findall(r"(Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day,\s+([A-Z][a-z]+)\s+(\d{1,2})|(—|–|--)", seg)[:3]
        if len(cells) != 3:
            return {}
        for y, (wday, mon, day, dash) in zip(years, cells):
            if dash or not _month(mon):
                continue
            try:
                d = date(y, _month(mon), int(day))
            except ValueError:
                return {}
            # v111b: the page itself had "Tuesday, July 5" for 2028, a Wednesday: the day beside it that fits the weekday
            want = ("Mon", "Tues", "Wednes", "Thurs", "Fri", "Satur", "Sun").index(wday)
            d = next((x for x in (d, d - timedelta(days=1), d + timedelta(days=1)) if x.weekday() == want), d)
            out[y].append(d.isoformat())
    return out


# ------------------------------------------------------------------ checks
def validate(kind: str, rows: list) -> Optional[str]:
    """None = fine, else the reason the rows are not used. Checks every row; one bad row stops the whole type."""
    if not rows:
        return "no rows"
    if kind == "fomc":
        ds = sorted(date.fromisoformat(d) for d, _ in rows)
        for d in ds:
            if d.weekday() not in (1, 2, 3):
                return f"{d} is not a Tuesday-Thursday"
        for a, b in zip(ds, ds[1:]):
            if (b - a).days < 21:
                return f"meetings {a} and {b} too close"
        return None
    seen, prev = set(), None
    for d_s, ref_s in sorted(rows):
        d = date.fromisoformat(d_s)
        ref = date.fromisoformat(ref_s + "-01")
        if d.weekday() > 4:
            return f"{d} is a weekend day"
        if d in ec._us_holidays(d.year):
            return f"{d} is a federal holiday"
        lag = (d - ref).days
        lo, hi = LAG_DAYS[kind]
        if not lo <= lag <= hi:
            return f"{d} for {ref_s}: {lag} days after the reference month (expected {lo}-{hi})"
        if ref_s in seen:
            return f"two dates for {ref_s}"
        if prev and ref < prev:
            return f"reference months out of order at {d}"
        seen.add(ref_s)
        prev = ref
    return None


def merge(old: list, new: list, today: date, kind: str) -> Tuple[list, list]:
    """old/new = [(release, ref)] (fomc: [(release, tentative)]). Past releases are kept as they are; a future one is
    replaced by the new collection (by reference month; FOMC by month). -> (merged rows, [moves])."""
    key = (lambda r: r[0][:7]) if kind == "fomc" else (lambda r: r[1])
    merged = {key(r): tuple(r) for r in old}
    moves = []
    for r in new:
        k, r = key(r), tuple(r)
        cur = merged.get(k)
        if cur is None:
            merged[k] = r
        elif cur[0] != r[0]:
            if date.fromisoformat(cur[0]) < today and date.fromisoformat(r[0]) < today:
                continue                                   # history is not rewritten
            moves.append({"type": kind, "ref": k, "from": cur[0], "to": r[0]})
            merged[k] = r
        elif kind == "fomc" and cur[1] != r[1]:
            merged[k] = r
    return sorted(merged.values()), moves


def builtin_tables() -> Dict[str, list]:
    return {"cpi": list(ec.BLS_STATIC["cpi"]), "ppi": list(ec.BLS_STATIC["ppi"]), "nfp": list(ec.BLS_STATIC["nfp"]),
            "jolts": list(ec.BLS_STATIC["jolts"]), "gdp": list(ec.BEA_STATIC["gdp"]), "pce": list(ec.BEA_STATIC["pce"]),
            "retail": list(ec.CENSUS_STATIC), "fomc": list(ec.FOMC_DECISIONS)}


def holiday_differences(nyse: Dict[int, List[str]]) -> List[str]:
    """Days the NYSE page and our rule (ai_digest.nyse_holidays = twin of api_server._nyse_holidays) disagree on."""
    import ai_digest
    out = []
    for y, days in nyse.items():
        ours = {d.isoformat() for d in ai_digest.nyse_holidays(y)}
        theirs = set(days)
        out += [f"{d}: NYSE closed, our rule open" for d in sorted(theirs - ours)]
        out += [f"{d}: our rule closed, not on the NYSE page" for d in sorted(ours - theirs)]
    return out


# ------------------------------------------------------------------ the run
def fetch(url: str) -> str:
    r = requests.get(url, headers=UA, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    return r.text


def collect(prev: Optional[dict], today: date, getter=fetch) -> dict:
    """Read every source, check, merge into what is known. Returns the new stored object (never loses known dates)."""
    prev = prev or {}
    tables = {k: [tuple(r) for r in v] for k, v in (prev.get("tables") or {}).items()}
    for k, v in builtin_tables().items():                  # the built-in dates are known too (merged, not replaced)
        tables[k], _ = merge(v, tables.get(k, []), today, k)
    status, moved, notes = {}, [], []
    found: Dict[str, list] = {k: [] for k in TYPES}
    prev_status = prev.get("status") or {}

    def get(src):
        time.sleep(GAP_SEC)
        try:
            page = getter(URLS[src])
            status[src] = {"ok": True}
            return page
        except Exception as e:  # noqa: BLE001
            refused = (prev_status.get(src) or {}).get("refused_runs", 0) + 1
            status[src] = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:80]}", "refused_runs": refused}
            return None

    for kind, _ in BLS_PAGES.items():
        page = get(f"bls_{kind}")
        if page:
            rows, times = parse_bls_page(page)
            found[kind] += rows
            status[f"bls_{kind}"]["rows"] = len(rows)
            want = ec.CATALOG[kind]["time_et"]
            odd = sorted({t for t in times if not re.match(rf"0?{want[:2].lstrip('0')}:{want[3:]}\s*AM", t, re.I)})
            if odd:
                notes.append(f"BLS {kind}: release time {', '.join(odd)} (the calendar uses {want} ET)")
    for src in ("bea_this", "bea_next"):
        page = get(src)
        if page:
            got = parse_bea_page(page)
            found["gdp"] += got["gdp"]
            found["pce"] += got["pce"]
            status[src]["rows"] = len(got["gdp"]) + len(got["pce"])
    page = get("census")
    if page:
        found["retail"] = parse_census_page(page)
        status["census"]["rows"] = len(found["retail"])
    page = get("fomc")
    if page:
        found["fomc"] = parse_fomc_page(page)
        status["fomc"]["rows"] = len(found["fomc"])
    page = get("nyse")
    if page:
        hol = parse_nyse_page(page)
        status["nyse"]["rows"] = sum(len(v) for v in hol.values())
        if hol:
            notes += holiday_differences(hol)
        else:
            status["nyse"]["error"] = "no holiday table found (layout changed?)"

    rejected = {}
    keep_from = (today - timedelta(days=KEEP_PAST_DAYS)).isoformat()
    for kind in TYPES:
        # the Fed's page lists meetings back to 2021: older dates would lengthen /api/event-history for FOMC only
        rows = sorted(r for r in set(found[kind]) if r[0] >= keep_from)
        if not rows:
            continue
        why = validate(kind, rows)
        if why:
            rejected[kind] = why
            continue
        tables[kind], mv = merge(tables.get(kind, []), rows, today, kind)
        moved += mv
    until = {k: max(r[0] for r in v) for k, v in tables.items() if v}
    return {"collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "tables": tables,
            "until": until, "status": status, "rejected": rejected, "moved": (prev.get("moved") or [])[-20:] + moved,
            "new_moves": moved, "notes": notes}


def _get_conn():
    import psycopg2
    return psycopg2.connect(os.environ["DATABASE_URL"])


def main() -> int:
    force = "--force" in sys.argv
    if not os.environ.get("DATABASE_URL"):
        print("calendar_refresh: no DATABASE_URL")
        return 0
    got = ec.snap_load(_get_conn, SKEY, max_age=10 * 365 * 86400)
    prev = got[0] if got else None
    age_days = got[1] / 86400 if got else None
    if prev and age_days is not None and age_days < COLLECT_EVERY_DAYS and not force:
        print(f"calendar_refresh: last collection {age_days:.1f} days ago — nothing to do (every {COLLECT_EVERY_DAYS} days)")
        return 0
    today = datetime.now(ec.ET).date()
    res = collect(prev, today)
    ec.snap_save(_get_conn, SKEY, res)
    bad = [f"{k} ({v.get('error')})" for k, v in res["status"].items() if not v.get("ok")]
    print(f"calendar_refresh: saved. known until: " + ", ".join(f"{k} {v}" for k, v in sorted(res["until"].items())))
    if bad:
        print(f"[warn] calendar_refresh: sources not read: {'; '.join(bad)}")
    for k, why in res["rejected"].items():
        print(f"[warn] calendar_refresh: {k} not used: {why}")
    for m in res["new_moves"]:
        print(f"calendar_refresh: {m['type']} {m['ref']} moved {m['from']} -> {m['to']}")
    for n in res["notes"]:
        print(f"[warn] calendar_refresh: {n}")
    return 0


if __name__ == "__main__":
    import db_meter                       # v38: what this run reads from the database (data_health.py reports it)
    db_meter.install()
    sys.exit(main())
