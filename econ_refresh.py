"""Economic-data refresh — runs in GitHub Actions (econ-refresh.yml), NOT on Render.

WHY: from Render the FRED download host times out and the keyless BLS API quota is shared with other Render
customers, so the "actual"/"previous" numbers of the economic calendar never arrived. This job downloads the series
the calendar needs from a different network and stores them in Postgres (table econ_snapshots, key
"series-<id>"); the server reads them from there (econ_calendar.fred_csv).

Order of work (fast and bounded — a hanging source can never stall the run):
  1. ONE request to the BLS public API for all BLS-owned series (CPI, core CPI, PPI, jobs, unemployment, JOLTS).
  2. FRED for everything that is still missing (PCE, GDP, retail, claims, Fed rate), in parallel, one short attempt
     per URL form, hard time limit for the whole step.
  3. Keyless stand-ins for what FRED did not deliver: NY Fed (Fed rate), DBnomics (PCE, core PCE, GDP), the Labor
     Department (jobless claims) and the Census release page (retail sales).
A series that cannot be downloaded keeps its previous stored copy. The run fails (red) only if NOTHING refreshed.
Needs only the DATABASE_URL secret (FRED_API_KEY / BLS_API_KEY optional).     Manual run: python -u econ_refresh.py
"""
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone

import psycopg2

import econ_calendar as ec

FRED_STEP_BUDGET_S = 150        # whole FRED step
FRED_ATTEMPT_TIMEOUT_S = 20     # per HTTP attempt


def log(msg):
    print(f"[econ_refresh] {msg}", flush=True)


def get_conn():
    return psycopg2.connect(os.environ["DATABASE_URL"])


def fred_download(series):
    """Tries the official API (if a key exists), then the CSV download in two URL forms. Short timeouts."""
    cosd = (date.today() - timedelta(days=900)).isoformat()
    last = None
    if (os.environ.get("FRED_API_KEY") or "").strip():
        try:
            return ec._fred_api_rows(series, cosd)
        except Exception as e:  # noqa: BLE001
            last = e
    for url in (f"{ec.FRED_CSV}?id={series}&cosd={cosd}",
                f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}"):
        try:
            return ec._parse_fred_csv(ec._http_text(url, timeout=FRED_ATTEMPT_TIMEOUT_S), series)
        except Exception as e:  # noqa: BLE001
            last = e
    # Third form: FRED's static data file. It is a plain file (not generated per request like the CSV download), so it can
    # answer when the CSV host times out. Only the last ~900 days are kept, like the CSV.
    try:
        rows = ec._parse_fred_txt(ec._http_text(ec.FRED_TXT.format(series=series), timeout=FRED_ATTEMPT_TIMEOUT_S), series)
        keep = [r for r in rows if r[0].isoformat() >= cosd]
        if keep:
            return keep
    except Exception as e:  # noqa: BLE001
        last = e
    raise last


# --------------------------------------------------------------------------
# Keyless stand-ins for FRED (v18, 26.10.2026). fred.stlouisfed.org did not answer from Render, from GitHub, nor from the
# owner's home PC (every URL timed out) — so 6 series never arrived. These official-data sources answered at once, with
# no key and no sign-up. Used only for series FRED did not deliver.
#   * New York Fed rates API: the Fed's target range (upper bound) published with every daily EFFR rate = DFEDTARU.
#   * DBnomics: a public mirror of BEA's NIPA tables (same index base and numbers as FRED). It re-reads BEA once a day
#     (~01:30 UTC), so a new PCE/GDP "actual" shows up about a day after the release, not within minutes.
#   * Labor Department (jobless claims) and the Census release page (retail sales) — see dol_claims / census_retail below.
# --------------------------------------------------------------------------
NYFED_EFFR = "https://markets.newyorkfed.org/api/rates/unsecured/effr/search.json?startDate={start}&endDate={end}"
DBNOMICS = "https://api.db.nomics.world/v22/series/{code}?observations=1&format=json"
DBNOMICS_SERIES = {                         # FRED id -> DBnomics series (BEA table / line)
    "PCEPI": "BEA/NIPA-T20804/DPCERG-M",                # PCE price index, Table 2.8.4 line 1
    "PCEPILFE": "BEA/NIPA-T20804/DPCCRG-M",             # PCE excluding food and energy, line 25
    "A191RL1Q225SBEA": "BEA/NIPA-T10101/A191RL-Q",      # real GDP, % change at annual rate, Table 1.1.1 line 1
}


def nyfed_target_upper():
    import json
    end = date.today()
    start = end - timedelta(days=900)
    js = json.loads(ec._http_text(NYFED_EFFR.format(start=start.isoformat(), end=end.isoformat()), timeout=20))
    rows = {}
    for r in js.get("refRates", []):
        try:
            rows[date.fromisoformat(r["effectiveDate"])] = float(r["targetRateTo"])
        except (KeyError, TypeError, ValueError):
            continue
    if not rows:
        raise RuntimeError("NY Fed API returned no target-rate rows")
    return sorted(rows.items())


def dbnomics_rows(series):
    import json
    js = json.loads(ec._http_text(DBNOMICS.format(code=DBNOMICS_SERIES[series]), timeout=20))
    doc = js["series"]["docs"][0]
    cosd = date.today() - timedelta(days=900)
    rows = []
    for start, value in zip(doc.get("period_start_day", []), doc.get("value", [])):
        try:
            d, v = date.fromisoformat(start), float(value)       # "NA" = no value -> skipped
        except (TypeError, ValueError):
            continue
        if d >= cosd:
            rows.append((d, v))
    if not rows:
        raise RuntimeError(f"DBnomics returned no data for {series}")
    return rows


# Jobless claims (ICSA): the Labor Department's own weekly-claims report, national, as XML (the form on
# oui.doleta.gov/unemploy/claims.asp). "SA" = seasonally adjusted initial claims, the figure FRED's ICSA carries; the week
# date is the Saturday the week ended, like FRED. Weeks not yet published come back as &#160; and are skipped.
DOL_CLAIMS = "https://oui.doleta.gov/unemploy/wkclaims/report.asp"


def dol_claims():
    import re
    import requests
    year = date.today().year
    r = requests.post(DOL_CLAIMS, data={"level": "us", "final_yr": str(year + 1), "strtdate": str(year - 2),
                                        "enddate": str(year), "filetype": "xml", "submit": "Submit"},
                      headers=ec.HTTP_HEADERS_ALT, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code} for oui.doleta.gov")
    rows = []
    for wk in re.findall(r"(?s)<week>(.*?)</week>", r.text):
        m_d = re.search(r"<weekEnded>(\d\d)/(\d\d)/(\d{4})</weekEnded>", wk)
        block = re.search(r"(?s)<InitialClaims>(.*?)</InitialClaims>", wk)     # not the ContinuedClaims <SA>
        m_v = re.search(r"<SA>([\d,]+)</SA>", block.group(1)) if block else None
        if m_d and m_v:
            rows.append((date(int(m_d.group(3)), int(m_d.group(1)), int(m_d.group(2))), float(m_v.group(1).replace(",", ""))))
    if not rows:
        raise RuntimeError("DOL claims report had no seasonally adjusted rows")
    return sorted(rows)


# v98 (17.12.2026): the claims number of the day. The XML above is the Labor Department's database, which runs 3-4 weeks
# behind (on 17.12 its newest week was 21.11), so on the release morning the calendar and the daily summary never had the
# number. The weekly news release itself (www.dol.gov/ui/data.pdf, replaced every Thursday at 08:30 ET; it answered from
# home with our User-Agent, while the HTML pages of dol.gov said 403) carries the advance figure and the previous week as
# revised: "In the week ending December 12, the advance figure for seasonally adjusted initial claims was 181,000 ...
# The previous week's level was revised up by 2,000 from 193,000 to 195,000." Read with zlib only (no PDF library): the
# text streams are deflated and their words sit in (...) Tj / [...] TJ; the PDF breaks words with kerning ("p revious"),
# so the sentence is matched with every space removed.
DOL_WEEKLY_PDF = "https://www.dol.gov/ui/data.pdf"
_MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
                "November", "December"]
_MONTH_ALT = "(" + "|".join(_MONTH_NAMES) + ")"


def pdf_text(raw: bytes) -> str:
    """The words of a PDF's deflated text streams, in order, joined by spaces (enough for one sentence)."""
    import re
    import zlib
    out = []
    for m in re.finditer(rb"stream\r?\n", raw):
        start = m.end()
        end = raw.find(b"endstream", start)
        if end < 0:
            continue
        try:
            data = zlib.decompressobj().decompress(raw[start:end])
        except zlib.error:
            continue                                   # an image or another filter
        for t in re.finditer(rb"\(((?:\\.|[^\\)])*)\)\s*Tj|\[(.*?)\]\s*TJ", data, re.S):
            if t.group(1) is not None:
                out.append(t.group(1))
            else:
                out.append(b"".join(re.findall(rb"\(((?:\\.|[^\\)])*)\)", t.group(2), re.S)))
    txt = b" ".join(out).decode("latin-1")
    txt = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), txt)
    txt = re.sub(r"\\(.)", r"\1", txt)
    return re.sub(r"\s+", " ", txt)


def claims_from_release(text: str, today: date):
    """[(previous week, its revised level), (week, advance figure)] from the weekly release's text, or [] when the text is
    not a release of the last 10 days or does not read as expected (a wrong number is worse than none)."""
    import re
    t = re.sub(r"\s+", "", text)
    rel = re.search(r"EMBARGOED.{0,80}?" + _MONTH_ALT + r"(\d{1,2}),(20\d\d)", t, re.I)
    adv = re.search(r"weekending" + _MONTH_ALT + r"(\d{1,2}),theadvancefigureforseasonallyadjustedinitialclaimswas([\d,]+)",
                    t, re.I)
    if not rel or not adv:
        return []
    try:
        released = date(int(rel.group(3)), _MONTH_NAMES.index(rel.group(1).capitalize()) + 1, int(rel.group(2)))
        month = _MONTH_NAMES.index(adv.group(1).capitalize()) + 1
        week = date(released.year - (1 if month > released.month else 0), month, int(adv.group(2)))
        value = float(adv.group(3).replace(",", ""))
    except ValueError:
        return []
    if not (0 <= (today - released).days <= 10 and week.weekday() == 5 and 4 <= (released - week).days <= 7
            and 100_000 <= value <= 3_000_000):
        return []
    rows = [(week, value)]
    # v110: only the sentences about initial claims. On 23.12.2026 they said "unchanged from the previous week's unrevised level
    # of 181,000"; that wording was not known, so the search went on to the insured unemployment and saved its 1,671,000.
    own = t[adv.end():]
    own = own[:own.lower().find("insuredunemployment")] if "insuredunemployment" in own.lower() else own[:600]
    prev = (re.search(r"previousweek.{0,3}slevelwasrevised(?:up|down)by[\d,]+from[\d,]+to([\d,]+)", own, re.I)
            or re.search(r"previousweek.{0,3}s(?:unrevisedlevelof|levelwasunrevisedat)([\d,]+)", own, re.I))
    if prev:
        p = float(prev.group(1).replace(",", ""))
        if 100_000 <= p <= 3_000_000 and not ec.claims_far_apart(p, value):
            rows.insert(0, (week - timedelta(days=7), p))
    return rows


def without_spikes(rows):
    """v110: the stored weeks without one that is far from both its neighbours (1,671K between 195K and 181K): that is
    another figure, not claims. The spring of 2020 stays: there the week after was as high."""
    return [r for i, r in enumerate(rows)
            if not (0 < i < len(rows) - 1 and ec.claims_far_apart(r[1], rows[i - 1][1]) and ec.claims_far_apart(r[1], rows[i + 1][1]))]


# v101 (21.12.2026): dol.gov answers from home but not GitHub's computers: from 17.12 every run failed, and the calendar's
# "previous" stayed at the database's 191K (its newest week, 21.11) while the release said 181K. The same file through
# our Vercel server (api/claims.js), when dol.gov itself refuses. Which way worked, or why both failed, is saved in
# econ_snapshots 'claims-release' and shown by the health check (econ.claims).
DOL_WEEKLY_VIA = "https://swing-desk-tau.vercel.app/api/claims"
CLAIMS_DUE_DAYS = 11       # newest stored week this old = a new release is due (Thursday covers the Saturday 5 days before;
                           # a holiday week moves it to Wednesday, 11 days after the previous week)


def claims_release_due(rows, today: date) -> bool:
    return not rows or (today - rows[-1][0]).days >= CLAIMS_DUE_DAYS


def dol_weekly_release():
    """-> (rows, which way answered, what failed before it). Raises with every way's error when none gave this week's."""
    import requests
    errors = []
    for via, url in (("dol.gov", DOL_WEEKLY_PDF), ("vercel", DOL_WEEKLY_VIA)):
        try:
            r = requests.get(url, headers=ec.HTTP_HEADERS_ALT, timeout=40)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            if not r.content.startswith(b"%PDF"):
                raise RuntimeError("not a PDF")
            rows = claims_from_release(pdf_text(r.content), date.today())
            if not rows:
                raise RuntimeError("did not read as this week's")
            return rows, via, errors
        except Exception as e:  # noqa: BLE001
            errors.append(f"{via}: {type(e).__name__}: {str(e)[:100]}")
    raise RuntimeError("; ".join(errors))


def merge_rows(base, newer):
    """`base` with the rows of `newer` added or replacing the same dates, oldest first."""
    out = dict(base or [])
    out.update(dict(newer))
    return sorted(out.items())


# Retail sales (RSAFS): the Census release page states the newest month in one sentence — "...for September 2026 ... were
# $745.0 billion, up 0.8 percent ... from the previous month ... The July 2026 to August 2026 percent change was revised
# from up 1.1 percent ... to up 1.3 percent". The calendar shows month-on-month % changes, so three monthly levels are
# rebuilt from the level and the two official % changes (the older two levels are DERIVED, only the % changes are
# official; they reproduce exactly the published figures for "actual" and "previous").
CENSUS_RETAIL = "https://www.census.gov/retail/sales.html"
_MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                       "september", "october", "november", "december"], 1)}


def _census_pct(phrase):
    import re
    if re.match(r"\s*(?:virtually\s+)?unchanged", phrase, re.I):
        return 0.0
    m = re.match(r"\s*(up|down)\s+([\d.]+)\s+percent", phrase, re.I)
    if not m:
        return None
    return float(m.group(2)) * (1 if m.group(1).lower() == "up" else -1)


def census_retail():
    import html
    import re
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", ec._http_text(CENSUS_RETAIL, timeout=25))))
    m = re.search(r"retail and food services sales for (\w+) (\d{4}),.{0,200}?were \$([\d,.]+) billion,"
                  r"((?:\s*(?:virtually\s+)?unchanged|\s*(?:up|down) [\d.]+ percent)).{0,60}?from the previous month", text, re.I)
    if not m or m.group(1).lower() not in _MONTHS:
        raise RuntimeError("Census retail page: headline sentence not found")
    month = date(int(m.group(2)), _MONTHS[m.group(1).lower()], 1)
    level = float(m.group(3).replace(",", "")) * 1000          # millions of dollars, like FRED's RSAFS
    pct = _census_pct(m.group(4))
    if pct is None:
        raise RuntimeError("Census retail page: monthly change not understood")
    prev_month = (month.replace(day=1) - timedelta(days=1)).replace(day=1)
    rows = [(prev_month, level / (1 + pct / 100)), (month, level)]
    r = re.search(r"percent change was (?:revised|unrevised) from (?:(?:virtually\s+)?unchanged|(?:up|down) [\d.]+ percent)"
                  r"(?:\s*\([^)]{0,30}\))?(?:\s+to\b((?:\s*(?:virtually\s+)?unchanged|\s*(?:up|down) [\d.]+ percent)))?", text, re.I)
    if r:
        prev_pct = _census_pct(r.group(1)) if r.group(1) else _census_pct(re.search(
            r"from ((?:virtually\s+)?unchanged|(?:up|down) [\d.]+ percent)", r.group(0), re.I).group(1))
        if prev_pct is not None:
            older = (prev_month - timedelta(days=1)).replace(day=1)
            rows.insert(0, (older, rows[0][1] / (1 + prev_pct / 100)))
    return rows


def main():
    series = sorted({v["fred"]["series"] for v in ec.CATALOG.values() if v.get("fred")})
    stored = {}

    # 1) BLS public API — one request covers every BLS-owned series
    try:
        ec._bls_api_load()
        for s in series:
            if s in ec.BLS_FALLBACK_SERIES and ec._cache.get(("blsapi", s)):
                stored[s] = ("BLS API", ec._cache[("blsapi", s)][1])
        log(f"BLS API: {len(stored)} series")
    except Exception as e:  # noqa: BLE001
        log(f"BLS API failed — {type(e).__name__}: {str(e)[:160]}")

    # 2) FRED for the rest, parallel and time-boxed
    todo = [s for s in series if s not in stored]
    if todo:
        log(f"FRED: trying {len(todo)} series ({', '.join(todo)}) — up to {FRED_STEP_BUDGET_S}s")
        pool = ThreadPoolExecutor(max_workers=6)
        futures = {pool.submit(fred_download, s): s for s in todo}
        deadline = time.time() + FRED_STEP_BUDGET_S
        try:
            for fut in as_completed(futures, timeout=max(1, deadline - time.time())):
                s = futures[fut]
                try:
                    stored[s] = ("FRED", fut.result())
                except Exception as e:  # noqa: BLE001
                    log(f"FRED {s}: failed — {type(e).__name__}: {str(e)[:120]}")
        except Exception:  # noqa: BLE001  (time budget used up)
            log("FRED: time budget used up — the rest keeps its stored copy")
        pool.shutdown(wait=False, cancel_futures=True)

    # 3) keyless stand-ins for whatever FRED did not deliver
    fallbacks = {"DFEDTARU": ("NY Fed", nyfed_target_upper), "ICSA": ("DOL", dol_claims),
                 "RSAFS": ("Census", census_retail)}
    fallbacks.update({s: ("DBnomics (BEA)", lambda s=s: dbnomics_rows(s)) for s in DBNOMICS_SERIES})
    for s, (src, fn) in fallbacks.items():
        if s in series and s not in stored:
            try:
                stored[s] = (src, fn())
            except Exception as e:  # noqa: BLE001
                log(f"{src} {s}: failed — {type(e).__name__}: {str(e)[:120]}")

    # 4) v98: the claims number of the day, from the weekly release, on top of whatever came above (or the stored copy)
    #    v101: the weeks earlier releases added are kept (the database runs weeks behind, and saving only its rows
    #    would drop them), and the release is fetched only when a new one is due.
    if "ICSA" in series:
        src, base = stored.get("ICSA", (None, None))
        try:
            got = ec.snap_load(get_conn, "series-ICSA", max_age=10 ** 9)
            kept = [(date.fromisoformat(d), float(v)) for d, v in got[0]] if got else []
        except Exception as e:  # noqa: BLE001
            kept = []
            log(f"ICSA: stored copy not read — {type(e).__name__}: {str(e)[:120]}")
        clean = without_spikes(kept)
        spoiled = len(clean) < len(kept)       # v110: then the release is read again too, for the right number
        if spoiled:
            log(f"ICSA: dropped impossible weeks: {sorted(set(kept) - set(clean))}")
        kept = clean
        if base is None:
            src, base = "stored", kept
        else:
            base = merge_rows(kept, base)      # the database's own rows win; the stored copy only adds newer weeks
        status = None
        if spoiled or claims_release_due(base, date.today()):
            try:
                fresh, via, errors = dol_weekly_release()
                base = merge_rows(base, fresh)
                src = f"{src} + DOL weekly release ({via})"
                status = {"ok": True, "via": via, "week": fresh[-1][0].isoformat(), "value": fresh[-1][1], "errors": errors}
                log(f"DOL weekly release via {via}: week {fresh[-1][0]} = {fresh[-1][1]:.0f}"
                    + (f" (before it: {'; '.join(errors)})" if errors else ""))
            except Exception as e:  # noqa: BLE001 — the rest of the series is still saved
                status = {"ok": False, "errors": [str(e)[:400]]}
                log(f"DOL weekly release: failed — {type(e).__name__}: {str(e)[:300]}")
        else:
            log(f"DOL weekly release: not due, newest week {base[-1][0]}")
        if base:
            stored["ICSA"] = (src, base)
        if status is not None:
            status["at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            ec.snap_save(get_conn, "claims-release", status)

    for s, (src, rows) in sorted(stored.items()):
        ec.series_to_db(get_conn, s, rows)
        log(f"{s}: saved {len(rows)} points from {src}, latest {rows[-1][0]} = {rows[-1][1]}")
    missing = [s for s in series if s not in stored]
    log(f"refreshed {len(stored)}/{len(series)} series" + (f"; NOT refreshed: {', '.join(missing)}" if missing else ""))
    sys.stdout.flush()
    os._exit(0 if stored else 1)     # don't wait for threads stuck in a slow download


if __name__ == "__main__":
    import db_meter                       # v38: what this run reads from the database (data_health.py reports it)
    db_meter.install()
    main()
