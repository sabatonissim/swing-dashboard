"""Built-in scheduler — starts the GitHub Actions workflows at the right moments, without any
extra service or sign-up.

WHY: GitHub's own `schedule` trigger ran this repo's jobs 3-12 hours late (CLAUDE.md 19.6). A
`workflow_dispatch` call, however, starts a run within seconds. The API server on Render is already
running 24/7, so it makes the call itself, at exact America/New_York times (daylight saving is
handled by the time zone, no twice-a-year edits).

HOW IT STAYS AWAKE: Render's free web service sleeps after 15 minutes without traffic. While the
scheduler is enabled the server pings its own public URL (/api/ping, which does not touch the
database) every 10 minutes. A restart of the Render instance while nobody visits can still leave it
asleep — the existing GitHub "Keep Render Awake" workflow (slow but eventually fires) or any visitor
wakes it, and on wake-up the scheduler CATCHES UP on a slot it missed (see `grace_min`).

EXACTLY ONCE: every slot is claimed in Postgres (table scheduler_runs) before it is dispatched, so a
restart, two overlapping instances during a deploy, or a catch-up never starts the same slot twice.

SETUP (once): create a fine-grained GitHub token for THIS repository only with
"Actions: Read and write" and put it in Render as the environment variable GITHUB_DISPATCH_TOKEN.
Without it the scheduler stays off and the server behaves exactly as before.
Optional env vars: GITHUB_REPO (default sabatonissim/swing-dashboard), SCHEDULER_GIT_REF (default
main), SCHEDULER_KEEPALIVE=0 (turn the self-ping off).
"""
import os
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
UTC = timezone.utc

GITHUB_REPO = os.environ.get("GITHUB_REPO", "sabatonissim/swing-dashboard")
GIT_REF = os.environ.get("SCHEDULER_GIT_REF", "main")
TOKEN_ENV = "GITHUB_DISPATCH_TOKEN"
TICK_SECONDS = 30
KEEPALIVE_EVERY = 600          # seconds
MAX_ATTEMPTS = 3

# kind "daily": fires once at `at` (ET). kind "interval": every `every_min` minutes, aligned to the
# clock, optionally only inside `window` = (start_minute_of_day, end_minute_of_day) ET (inclusive).
# `grace_min`: how late a missed slot may still be fired (catch-up after the server woke up late).
# `market_days_only`: not on a day the stock market is closed (v73). Thanksgiving would have been the first holiday since the
# statistics start: two full scans of Wednesday's bars, saved as Thursday's scans. Those days get the weekend's hourly news.
JOBS = [
    dict(name="scan_open",  workflow="stock-scanner.yml",   kind="daily",    at=(9, 45),  market_days_only=True, grace_min=300),
    dict(name="scan_close", workflow="stock-scanner.yml",   kind="daily",    at=(16, 10), market_days_only=True, grace_min=300),
    # v33: 30 minutes, on the same minutes as news and insider (was 20): each separate wake-up of the database costs its
    # run + 5 idle minutes, and the free Neon plan has 100 CU-hours a month (28 were gone by 3.11)
    dict(name="quick",      workflow="earnings-refresh.yml", kind="interval", every_min=30, window=(6 * 60, 20 * 60), market_days_only=True, grace_min=25),
    # v33: today's earnings results within minutes — only while companies are actually reporting; a missed slot is not caught up
    dict(name="earn_am",    workflow="earnings-fast.yml",   kind="interval", every_min=5, window=(6 * 60 + 45, 9 * 60), market_days_only=True, grace_min=3),
    dict(name="earn_pm",    workflow="earnings-fast.yml",   kind="interval", every_min=5, window=(16 * 60 + 5, 18 * 60), market_days_only=True, grace_min=3),
    # v34: every 30 minutes around the market's day, hourly at night and on weekends — each run keeps the database awake for
    # ~10 minutes, and at 0.25 CU the night and weekend runs alone were ~20 of the 100 free compute-hours a month
    dict(name="news",       workflow="news-aggregator.yml", kind="interval", every_min=30, window=(6 * 60, 22 * 60),  market_days_only=True, grace_min=25),
    # v94 (owner, 16.12.2026): the daily summary just before the open and right after the close (ai_digest.update_points). Two
    # more runs a day: at 16:10 the database is awake anyway, at 09:15 it costs ~10 minutes (~1 CU-hour a month)
    dict(name="news_preopen", workflow="news-aggregator.yml", kind="daily",  at=(9, 15),  market_days_only=True, grace_min=8),
    dict(name="news_close",  workflow="news-aggregator.yml", kind="daily",   at=(16, 10), market_days_only=True, grace_min=12),
    dict(name="news_quiet", workflow="news-aggregator.yml", kind="interval", every_min=60, window=None,               weekdays_only=False, grace_min=50,
         not_in_weekday_window=(6 * 60, 22 * 60)),
    # economic-calendar numbers (BLS API/FRED -> Postgres): every 30 min 08:00-10:30 ET (08:30 CPI/PPI/jobs, 10:00 JOLTS), plus once in the evening.
    # Kept sparse on purpose: the keyless BLS API allows 25 requests/day per IP.
    dict(name="econ",       workflow="econ-refresh.yml",    kind="interval", every_min=30, window=(8 * 60, 10 * 60 + 30), weekdays_only=True,  grace_min=35),
    dict(name="econ_eve",   workflow="econ-refresh.yml",    kind="daily",    at=(18, 30), weekdays_only=False, grace_min=300),
    # v21: company fundamentals built in advance (fundamentals.py -> fundamentals_cache), after the evening scan
    # saved the analyst estimates and before the next morning
    dict(name="fundamentals", workflow="fundamentals-refresh.yml", kind="daily", at=(5, 0), weekdays_only=False, grace_min=300),
    # v22: market breadth (S&P 500 above 50/200-day, new highs/lows) hourly while the market is open + after the close
    dict(name="breadth",     workflow="market-breadth.yml",  kind="interval", every_min=60, window=(10 * 60, 16 * 60), market_days_only=True, grace_min=40),
    dict(name="breadth_eod", workflow="market-breadth.yml",  kind="daily",    at=(16, 25), market_days_only=True, grace_min=300),
    # v80: hot market themes (themes.py), once after the close, while the evening scan keeps the database awake anyway
    dict(name="themes",      workflow="themes.yml",          kind="daily",    at=(16, 40), market_days_only=True, grace_min=300),
    # v22: insider trades (SEC Form 4) every 30 min on weekdays; each run also sweeps part of the companies (backfill)
    dict(name="insider",     workflow="insider-refresh.yml", kind="interval", every_min=30, window=(6 * 60, 22 * 60), market_days_only=True, grace_min=25),
    # v25: AI summary per stock, after the evening scan (16:10) has saved the day's signals and leaders
    dict(name="ai_notes",    workflow="ai-stock-notes.yml",  kind="daily",    at=(17, 30), market_days_only=True, grace_min=240),
    # v25: big-fund 13F holdings — a quick check every morning; funds are re-read only after a new quarterly filing
    dict(name="funds",       workflow="fund-holdings.yml",   kind="daily",    at=(6, 15),  weekdays_only=True,  grace_min=300),
    # v30: company profiles from the annual report (company_profiles.py) — ~70 companies a run until all are written,
    # then only newly opened stocks and new annual reports; at quiet hours (no scan / AI-notes run at the same time)
    dict(name="profiles",    workflow="company-profiles.yml", kind="daily",   at=(2, 30),  weekdays_only=False, grace_min=300),
    dict(name="profiles_day", workflow="company-profiles.yml", kind="daily",  at=(13, 0),  weekdays_only=False, grace_min=180),
    # v39: analyst rating changes (analyst_ratings.py) for the daily summary — most come out before the open, the rest
    # during the day; both on minutes when the news job keeps the database awake anyway
    # v57 (owner, 16.11.2026): ready half an hour before the open — 09:00 ET (the run takes ~4 min, the summary's stored
    # answer is renewed at :07, so on the site by ~09:07); the database is awake then anyway (news, quick, econ, insider)
    # v88 (owner, 9.12.2026: the 09:00 run failed and the owner had to start it by hand after GitHub's e-mail):
    # retry_failed = the run's end is checked on GitHub, and a failed run is started once more (see _check_watched)
    dict(name="ratings_am",  workflow="analyst-ratings.yml", kind="daily",    at=(9, 0),   market_days_only=True, grace_min=120, retry_failed=True),
    dict(name="ratings_pm",  workflow="analyst-ratings.yml", kind="daily",    at=(17, 40), market_days_only=True, grace_min=180, retry_failed=True),
    # v32: read-only data check (data_health.py) — after the evening jobs and the first quick refresh of the morning
    dict(name="data_health", workflow="data-health.yml",     kind="daily",    at=(7, 30),  weekdays_only=True,  grace_min=300),
    # v35c: encrypted copy of the personal data, under 1 MB, right after other morning jobs so it wakes nothing up
    dict(name="backup",      workflow="backup-personal.yml", kind="daily",    at=(7, 32),  weekdays_only=True,  grace_min=300),
]

# v88: a job with retry_failed=True is watched after it is dispatched. From WATCH_FIRST_MIN minutes on, every
# WATCH_EVERY_MIN, the server asks GitHub (one small API call, no database) how the run started for the slot ended;
# a failure = the same workflow is started ONCE more (claimed as "<slot>|retry" so two instances never both retry).
# Nothing is known after WATCH_GIVE_UP_MIN or across a restart of the server: then no retry (GitHub's e-mail stays).
WATCH_FIRST_MIN = 6
WATCH_EVERY_MIN = 2
WATCH_GIVE_UP_MIN = 75
_watch = {}       # slot key -> {"workflow", "since" (UTC dispatch time), "next" (UTC next check), "retry" (bool)}
_retries = []     # what the watch did today, for /api/scheduler/status

_done = {}        # slot key -> outcome (this process)
_attempts = {}    # slot key -> failed attempts
_last_prune = {"at": 0.0}
_last_error = {"msg": None, "at": None}
_started = {"thread": None}


def enabled():
    return bool(os.environ.get(TOKEN_ENV)) and os.environ.get("SCHEDULER_ENABLED", "1") != "0"


# ------------------------------------------------------------------ slot arithmetic
@lru_cache(maxsize=8)
def _holidays(year):
    """The stock market's holidays (ai_digest.nyse_holidays, twin of the server's). Unreadable = none: the jobs run as before."""
    try:
        from ai_digest import nyse_holidays
        return frozenset(nyse_holidays(year))
    except Exception as e:  # noqa: BLE001
        print(f"[scheduler] no holiday list ({type(e).__name__}: {e}); holidays are treated as working days")
        return frozenset()


def market_closed(t_et):
    """A weekend or a stock-market holiday, New York time."""
    return t_et.weekday() >= 5 or t_et.date() in _holidays(t_et.year)


def _is_slot(job, t_et):
    """Is this exact ET minute one of the job's scheduled slots?"""
    if job.get("market_days_only"):
        if market_closed(t_et):
            return False
    elif job["weekdays_only"] and t_et.weekday() >= 5:
        return False
    if job["kind"] == "daily":
        return (t_et.hour, t_et.minute) == job["at"]
    mins = t_et.hour * 60 + t_et.minute
    if mins % job["every_min"] != 0:
        return False
    off = job.get("not_in_weekday_window")
    if off and not market_closed(t_et) and off[0] <= mins <= off[1]:
        return False
    w = job.get("window")
    return True if not w else (w[0] <= mins <= w[1])


def _floor_minute(now_utc):
    return now_utc.replace(second=0, microsecond=0)


def latest_due_slot(job, now_utc):
    """The most recent slot at or before `now_utc` that is still inside the grace period, else None."""
    base = _floor_minute(now_utc)
    for i in range(job["grace_min"] + 1):
        t_utc = base - timedelta(minutes=i)
        if _is_slot(job, t_utc.astimezone(ET)):
            return t_utc
    return None


def next_slot(job, now_utc):
    base = _floor_minute(now_utc)
    for i in range(1, 8 * 24 * 60):
        t_utc = base + timedelta(minutes=i)
        if _is_slot(job, t_utc.astimezone(ET)):
            return t_utc
    return None


def slot_key(job, slot_utc):
    return f"{job['name']}|{slot_utc.strftime('%Y-%m-%dT%H:%MZ')}"


# ------------------------------------------------------------------ database claim (exactly once)
# v38: ONE connection per minute that has slots, for all of them: the claims, then (after the dispatches) the results and
# the monthly clean-up. It was two connections per slot (~356 on a weekday, ~5 KB of Neon network each just to connect),
# although news, the quick refresh and insider trades share the same minutes.
_table_ready = {"v": False}


def _claim_all(conn, keys):
    """{key: True = we claimed it, False = somebody already fired it}; None for all = database unreachable."""
    if conn is None:
        return {k: None for k in keys}
    try:
        cur = conn.cursor()
        if not _table_ready["v"]:
            cur.execute("""CREATE TABLE IF NOT EXISTS scheduler_runs (
                slot_key TEXT PRIMARY KEY, fired_at TIMESTAMPTZ DEFAULT NOW(), http_status INTEGER)""")
            _table_ready["v"] = True
        cur.execute("""INSERT INTO scheduler_runs (slot_key) SELECT unnest(%s::text[])
                       ON CONFLICT DO NOTHING RETURNING slot_key""", (list(keys),))
        won = {r[0] for r in cur.fetchall()}
        conn.commit()
        cur.close()
        return {k: k in won for k in keys}
    except Exception as e:  # noqa: BLE001
        print(f"[scheduler] could not claim {', '.join(keys)} in the database ({type(e).__name__}: {e}) — firing anyway")
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return {k: None for k in keys}


def _record(conn, sent, released, prune):
    """After the dispatches: the 204s, the claims given back for a retry, the clean-up. False = not saved."""
    if conn is None:
        return False
    try:
        cur = conn.cursor()
        if sent:
            cur.execute("UPDATE scheduler_runs SET http_status = 204 WHERE slot_key = ANY(%s)", (list(sent),))
        if released:
            cur.execute("DELETE FROM scheduler_runs WHERE slot_key = ANY(%s)", (list(released),))
        if prune:        # v34: scheduler_runs grew forever (~100 rows a day). A month is plenty: a slot is claimed once, within hours.
            cur.execute("DELETE FROM scheduler_runs WHERE fired_at < NOW() - INTERVAL '30 days'")
        conn.commit()
        cur.close()
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[scheduler] bookkeeping for {', '.join(list(sent) + list(released)) or 'clean-up'} failed: {type(e).__name__}: {e}")
        return False


def _release_again(get_conn, released):
    """A failed dispatch whose claim could not be given back would never be retried: one more try on a new connection."""
    try:
        conn = get_conn()
        try:
            _record(conn, [], released, False)
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        print(f"[scheduler] could not give back {', '.join(released)}: {type(e).__name__}: {e}")


def _open(get_conn):
    try:
        return get_conn()
    except Exception as e:  # noqa: BLE001
        print(f"[scheduler] database unreachable ({type(e).__name__}: {e})")
        return None


# ------------------------------------------------------------------ GitHub dispatch
def _gh_headers():
    return {
        "Authorization": f"Bearer {os.environ.get(TOKEN_ENV, '')}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "swing-desk-scheduler",
    }


def _dispatch(workflow):
    r = requests.post(
        f"https://api.github.com/repos/{GITHUB_REPO}/actions/workflows/{workflow}/dispatches",
        headers=_gh_headers(),
        json={"ref": GIT_REF},
        timeout=20,
    )
    return r.status_code, r.text[:200]


def _list_runs(workflow, since_utc):
    """GitHub's runs of this workflow started by a dispatch from a minute before `since_utc` on (newest first)."""
    r = requests.get(
        f"https://api.github.com/repos/{GITHUB_REPO}/actions/workflows/{workflow}/runs",
        headers=_gh_headers(),
        params={"event": "workflow_dispatch", "per_page": 10,
                "created": ">=" + (since_utc - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")},
        timeout=20,
    )
    r.raise_for_status()
    return (r.json() or {}).get("workflow_runs") or []


def run_outcome(runs, since_utc):
    """How the run that our dispatch at `since_utc` started has ended: the EARLIEST dispatched run created from a minute
    before it on (a run the owner starts by hand later is a later one). "missing" (not listed yet), "pending",
    "success", "failure" (also timed out / could not start), or "other" (cancelled, skipped...: someone chose that)."""
    floor = since_utc - timedelta(minutes=1)
    mine = []
    for run in runs or []:
        if run.get("event") != "workflow_dispatch":
            continue
        try:
            created = datetime.strptime(run.get("created_at") or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        except ValueError:
            continue
        if created >= floor:
            mine.append((created, run))
    if not mine:
        return "missing"
    run = min(mine, key=lambda x: x[0])[1]
    if run.get("status") != "completed":
        return "pending"
    c = run.get("conclusion")
    if c == "success":
        return "success"
    if c in ("failure", "timed_out", "startup_failure"):
        return "failure"
    return "other"


def _check_watched(get_conn, now):
    """v88: the watched runs whose time to check has come — one GitHub call each; a failure = one more run."""
    for key, w in list(_watch.items()):
        if now < w["next"]:
            continue
        if now - w["since"] > timedelta(minutes=WATCH_GIVE_UP_MIN):
            print(f"[scheduler] {w['workflow']} for {key}: no ending seen in {WATCH_GIVE_UP_MIN} min — stopped watching")
            _watch.pop(key, None)
            continue
        w["next"] = now + timedelta(minutes=WATCH_EVERY_MIN)
        try:
            outcome = run_outcome(_list_runs(w["workflow"], w["since"]), w["since"])
        except Exception as e:  # noqa: BLE001
            print(f"[scheduler] could not ask GitHub how {key} ended ({type(e).__name__}: {e}); asking again later")
            continue
        if outcome in ("missing", "pending"):
            continue
        _watch.pop(key, None)
        if outcome != "failure" or w["retry"]:
            if w["retry"]:
                _retries.append({"slot": key, "at": now.isoformat(), "what": f"the second run ended: {outcome}"})
                print(f"[scheduler] the second run of {w['workflow']} for {key} ended: {outcome}")
            continue
        _retry(get_conn, key, w["workflow"], now)


def _retry(get_conn, key, workflow, now):
    """Start a failed run once more. The claim "<slot>|retry" keeps it to one retry across server instances."""
    rkey = key + "|retry"
    conn = _open(get_conn)
    try:
        claim = _claim_all(conn, [rkey]).get(rkey)
        if claim is False:
            print(f"[scheduler] {workflow} for {key} failed; another instance already started it again")
            return
        try:
            status, body = _dispatch(workflow)
        except Exception as e:  # noqa: BLE001
            status, body = 0, f"{type(e).__name__}: {e}"
        if status == 204:
            if claim:
                _record(conn, [rkey], [], False)
            _watch[rkey] = {"workflow": workflow, "since": now, "next": now + timedelta(minutes=WATCH_FIRST_MIN), "retry": True}
            _retries.append({"slot": key, "at": now.isoformat(), "what": "the run failed — started once more"})
            print(f"[scheduler] {workflow} for {key} FAILED on GitHub — started once more")
        else:
            if claim:
                _record(conn, [], [rkey], False)
            _last_error.update(msg=f"retry of {workflow}: HTTP {status} {body}", at=now.isoformat())
            _retries.append({"slot": key, "at": now.isoformat(), "what": f"the run failed; starting it again failed (HTTP {status})"})
            print(f"[scheduler] {workflow} for {key} failed, and starting it again failed: HTTP {status} {body}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def tick(get_conn, now_utc=None):
    """One scheduler pass. Returns a list of (slot key, outcome) for what it did."""
    now = now_utc or datetime.now(UTC)
    did = []
    due = []
    for job in JOBS:
        slot = latest_due_slot(job, now)
        if slot is None:
            continue
        key = slot_key(job, slot)
        if key not in _done:
            due.append((job, slot, key))
    if due:
        conn = _open(get_conn)
        try:
            did = _fire(get_conn, conn, due, now)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
    if _watch:
        _check_watched(get_conn, now)
    for k in [k for k in _done if k.split("|", 1)[1] < (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%MZ")]:
        _done.pop(k, None)
        _attempts.pop(k, None)
    _retries[:] = [r for r in _retries if r["at"] >= (now - timedelta(days=2)).isoformat()]
    return did


def _fire(get_conn, conn, due, now):
    claims = _claim_all(conn, [key for _, _, key in due])
    did, sent, released = [], [], []
    for job, slot, key in due:
        claim = claims.get(key)
        if claim is False:
            _done[key] = "fired earlier (by another instance or before a restart)"
            continue
        try:
            status, body = _dispatch(job["workflow"])
        except Exception as e:  # noqa: BLE001
            status, body = 0, f"{type(e).__name__}: {e}"
        if status == 204:
            _done[key] = "dispatched"
            if claim:
                sent.append(key)
            late = int((now - slot).total_seconds() // 60)
            print(f"[scheduler] {job['workflow']} dispatched for slot {key}" + (f" ({late} min late — catch-up)" if late >= 3 else ""))
            did.append((key, "dispatched"))
            if job.get("retry_failed"):          # v88: check later how it ended
                _watch[key] = {"workflow": job["workflow"], "since": now,
                               "next": now + timedelta(minutes=WATCH_FIRST_MIN), "retry": False}
        else:
            _attempts[key] = _attempts.get(key, 0) + 1
            _last_error.update(msg=f"{job['workflow']}: HTTP {status} {body}", at=now.isoformat())
            print(f"[scheduler] dispatch of {job['workflow']} FAILED (attempt {_attempts[key]}/{MAX_ATTEMPTS}): HTTP {status} {body}")
            if claim:
                released.append(key)                            # release the claim so the next tick can retry
            if _attempts[key] >= MAX_ATTEMPTS:
                _done[key] = f"gave up after {MAX_ATTEMPTS} failures (HTTP {status})"
            did.append((key, f"failed HTTP {status}"))
    prune = bool(sent) and time.time() - _last_prune["at"] > 86400
    if sent or released or prune:
        if _record(conn, sent, released, prune):
            if prune:
                _last_prune["at"] = time.time()
        elif released:
            _release_again(get_conn, released)
    return did


# ------------------------------------------------------------------ keep-alive + thread
def _self_ping():
    base = os.environ.get("RENDER_EXTERNAL_URL") or "https://swing-dashboard-3btx.onrender.com"
    try:
        requests.get(base.rstrip("/") + "/api/ping", timeout=15)
    except Exception as e:  # noqa: BLE001
        print(f"[scheduler] self-ping failed: {type(e).__name__}: {e}")


def _loop(get_conn):
    time.sleep(20)                       # let the app finish booting
    try:
        import db_meter                  # v38: its connections are counted under their own name
        db_meter.set_source("server scheduler")
    except Exception:  # noqa: BLE001
        pass
    last_ping = 0.0
    while True:
        try:
            tick(get_conn)
        except Exception:  # noqa: BLE001
            print("[scheduler] tick crashed:\n" + traceback.format_exc())
        if os.environ.get("SCHEDULER_KEEPALIVE", "1") != "0" and time.time() - last_ping >= KEEPALIVE_EVERY:
            _self_ping()
            last_ping = time.time()
        time.sleep(TICK_SECONDS)


def start(get_conn):
    """Call once at server start. No token -> nothing happens."""
    if not enabled():
        print(f"[scheduler] off ({TOKEN_ENV} is not set) — workflows are not started from the server.")
        return False
    if _started["thread"] and _started["thread"].is_alive():
        return True
    t = threading.Thread(target=_loop, args=(get_conn,), daemon=True, name="swing-scheduler")
    t.start()
    _started["thread"] = t
    print("[scheduler] on — jobs: " + ", ".join(f"{j['name']}→{j['workflow']}" for j in JOBS))
    return True


def status(get_conn=None):
    now = datetime.now(UTC)
    recent = []
    if get_conn:
        try:
            conn = get_conn()
            try:
                cur = conn.cursor()
                cur.execute("SELECT slot_key, fired_at, http_status FROM scheduler_runs ORDER BY fired_at DESC LIMIT 12")
                recent = [{"slot": r[0], "fired_at": r[1].isoformat() if r[1] else None, "http_status": r[2]} for r in cur.fetchall()]
                cur.close()
            finally:
                conn.close()
        except Exception as e:  # noqa: BLE001
            recent = [{"error": f"{type(e).__name__}: {e}"}]
    return {
        "enabled": enabled(),
        "thread_alive": bool(_started["thread"] and _started["thread"].is_alive()),
        "token_configured": bool(os.environ.get(TOKEN_ENV)),
        "now_et": now.astimezone(ET).strftime("%Y-%m-%d %H:%M %Z"),
        "next_slots": [
            {"job": j["name"], "workflow": j["workflow"],
             "next_et": (next_slot(j, now).astimezone(ET).strftime("%a %Y-%m-%d %H:%M %Z") if next_slot(j, now) else None)}
            for j in JOBS
        ],
        "last_error": _last_error,
        "watching": sorted(_watch),           # v88: dispatched runs whose ending is still being checked
        "retries": list(_retries),            # v88: failed runs started once more (last 2 days, this process)
        "recent_runs": recent,
    }
