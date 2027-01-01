"""Push notifications ("alerts", v19) — shared by api_server.py (Render) and pipeline_a_scanner.py (GitHub Actions).

What a signed-in user can get, on every device where they turned notifications on (browser or the installed app):
  1. a NEW scanner signal on a stock in their watchlist (sent by the scanner right after it saves the signals);
  2. a price alert they set ("KO above $90") — checked by the quick refresh (~every 20 minutes in market hours);
  3. (v20d) earnings of a watchlist stock: a reminder before the report and the reported figures after it
     (pipeline_a_scanner.earnings_alerts_job, quick refresh). Same on/off switch as 1 (watch_signals);
  4. (v20e) ~40 minutes before a major US economic release (rates, inflation, jobs, GDP) — api_server's macro alert
     thread, from the economic calendar. Its own switch (watch_macro), off until the user turns it on;
  5. (v22b) an insider of a watchlist stock bought, or sold outside a pre-arranged plan, shares in the open market
     (SEC Form 4, insider_trades.py). Its own switch (watch_insider), on by default.
  6. (v23) a morning brief at 08:00 ET on weekdays: today's economic releases, today's reports (watchlist first) and
     the last scan's signals — api_server's alert thread. Its own switch (watch_morning), off until turned on.
     v84: two messages — the market brief (watch_morning) and "your stocks this morning" (watch_morning_list; NULL =
     follows watch_morning), the second only when a watchlist stock has something to tell.
Texts are factual ("JCI: new scanner signal — horizontal resistance breakout"), never advice.

Web Push (the standard behind browser notifications) needs no paid service: the browser vendor (Google / Mozilla /
Apple / Microsoft) delivers the message. Our server signs each message with a VAPID key pair:
  VAPID_PUBLIC_KEY  — given to the browser when it subscribes (public);
  VAPID_PRIVATE_KEY — signs the messages (SECRET: Render env + GitHub secret, never in the repo).
Library: pywebpush (requirements.txt). Without the key or the library everything here quietly does nothing.

Safety: the server only ever POSTs to push-service hosts (PUSH_HOSTS) — a subscription "endpoint" is a URL the browser
gives us, so any other host is refused (the server must not be made to call arbitrary addresses). A subscription the
push service reports as gone (404/410) is deleted.
"""
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlparse

try:
    from pywebpush import webpush, WebPushException
except Exception:  # noqa: BLE001 — library missing -> alerts disabled, nothing else breaks
    webpush, WebPushException = None, Exception

VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "").strip()
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
# "subject" = how a push service can reach the sender: a mailto: or https: address. The site address, no e-mail needed.
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "https://swing-desk-tau.vercel.app").strip()
SITE = "https://swing-desk-tau.vercel.app"

PUSH_HOSTS = ("fcm.googleapis.com", "android.googleapis.com", "updates.push.services.mozilla.com",
              "push.services.mozilla.com", "web.push.apple.com", "api.push.apple.com", "notify.windows.com")
MAX_SUBS_PER_USER = 10
MAX_ALERTS_PER_USER = 50


def ready() -> bool:
    return webpush is not None and bool(VAPID_PRIVATE_KEY)


def endpoint_ok(endpoint: str) -> bool:
    try:
        u = urlparse(endpoint or "")
    except Exception:  # noqa: BLE001
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and len(endpoint) <= 1000 and any(host == h or host.endswith("." + h) for h in PUSH_HOSTS)


def ensure_tables(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL,
            endpoint TEXT UNIQUE NOT NULL,
            p256dh TEXT NOT NULL,
            auth TEXT NOT NULL,
            lang TEXT DEFAULT 'he',
            watch_signals BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            last_ok TIMESTAMPTZ,
            fails INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS push_subscriptions_user ON push_subscriptions (user_id);
        CREATE TABLE IF NOT EXISTS price_alerts (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL,
            ticker TEXT NOT NULL,
            direction TEXT NOT NULL CHECK (direction IN ('above', 'below', 'touch')),
            price REAL NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            triggered_at TIMESTAMPTZ,
            triggered_price REAL
        );
        CREATE INDEX IF NOT EXISTS price_alerts_open ON price_alerts (ticker) WHERE triggered_at IS NULL;
        CREATE TABLE IF NOT EXISTS push_log (
            user_id INTEGER NOT NULL,
            ref TEXT NOT NULL,
            sent_at TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (user_id, ref)
        );
        ALTER TABLE push_subscriptions ADD COLUMN IF NOT EXISTS watch_macro BOOLEAN DEFAULT FALSE;
        ALTER TABLE push_subscriptions ADD COLUMN IF NOT EXISTS watch_insider BOOLEAN DEFAULT TRUE;
        ALTER TABLE push_subscriptions ADD COLUMN IF NOT EXISTS watch_morning BOOLEAN DEFAULT FALSE;
        ALTER TABLE push_subscriptions ADD COLUMN IF NOT EXISTS watch_morning_list BOOLEAN;
        ALTER TABLE push_subscriptions ADD COLUMN IF NOT EXISTS watch_breaking BOOLEAN DEFAULT TRUE;
        ALTER TABLE push_subscriptions ADD COLUMN IF NOT EXISTS watch_setups BOOLEAN DEFAULT TRUE;
        ALTER TABLE price_alerts ADD COLUMN IF NOT EXISTS line_kind TEXT;
        ALTER TABLE price_alerts ADD COLUMN IF NOT EXISTS anchor_date DATE;
        ALTER TABLE price_alerts ADD COLUMN IF NOT EXISTS slope REAL;
        ALTER TABLE price_alerts ADD COLUMN IF NOT EXISTS zone_lo REAL;
        ALTER TABLE price_alerts ADD COLUMN IF NOT EXISTS zone_hi REAL;
        ALTER TABLE price_alerts ADD COLUMN IF NOT EXISTS label_he TEXT;
        ALTER TABLE price_alerts ADD COLUMN IF NOT EXISTS label_en TEXT;
        ALTER TABLE price_alerts ADD COLUMN IF NOT EXISTS ma_days INTEGER;
        CREATE TABLE IF NOT EXISTS push_sent (
            id BIGSERIAL PRIMARY KEY,
            sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            time_il TEXT,
            user_id INTEGER NOT NULL,
            kind TEXT,
            title TEXT,
            body TEXT,
            url TEXT,
            result TEXT,
            devices INTEGER,
            delivered INTEGER,
            ref TEXT
        );
        CREATE INDEX IF NOT EXISTS push_sent_at ON push_sent (sent_at);
        CREATE TABLE IF NOT EXISTS breaking_alerts (
            ref TEXT PRIMARY KEY,
            sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            key TEXT,
            ticker TEXT,
            titles TEXT,
            delivered INTEGER
        );
        CREATE INDEX IF NOT EXISTS breaking_alerts_at ON breaking_alerts (sent_at);
    """)
    # v80s: the owner reads what was sent in Neon, like people_per_day (a view holds no data of its own)
    cur.execute("""CREATE OR REPLACE VIEW notifications_sent AS
        SELECT s.time_il, s.kind, u.email AS person, s.title, s.body, s.result, s.delivered, s.devices, s.url, s.ref
        FROM push_sent s LEFT JOIN users u ON u.id = s.user_id ORDER BY s.sent_at DESC""")
    # v27: a "touch" alert (the price trades AT the level, from either side) — the table made before v27 only allowed
    # above/below; its CHECK is replaced once
    cur.execute("""SELECT pg_get_constraintdef(oid) FROM pg_constraint
                   WHERE conname = 'price_alerts_direction_check' AND conrelid = 'price_alerts'::regclass""")
    row = cur.fetchone()
    if row and "touch" not in row[0]:
        cur.execute("ALTER TABLE price_alerts DROP CONSTRAINT price_alerts_direction_check")
        cur.execute("""ALTER TABLE price_alerts ADD CONSTRAINT price_alerts_direction_check
                       CHECK (direction IN ('above', 'below', 'touch'))""")


RETRY_PAUSE_SEC = 2            # v46: a temporary failure is tried once more after this pause


def _temporary(code) -> bool:
    """A failure that may pass by itself: no answer at all (network, timeout), "too many requests", or a fault on the
    push service's side. A 4xx refusal (bad key, message too large) will be refused again, so it is not retried."""
    return code is None or code == 429 or code >= 500


def _send_one(sub: dict, payload: dict) -> str:
    """'ok' | 'gone' (subscription no longer valid) | 'retry' (temporary failure, twice in a row) | 'error' (refused)."""
    if not ready() or not endpoint_ok(sub["endpoint"]):
        return "error"
    for attempt in (1, 2):
        try:
            webpush(
                subscription_info={"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
                data=json.dumps(payload, ensure_ascii=False),
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims={"sub": VAPID_SUBJECT},
                ttl=6 * 3600,
                timeout=10,
            )
            return "ok"
        except WebPushException as e:  # noqa: PERF203
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code in (404, 410):
                return "gone"
            print(f"[push] send failed ({code}), attempt {attempt}: {str(e)[:160]}")
            if not _temporary(code):
                return "error"
        except Exception as e:  # noqa: BLE001
            print(f"[push] send failed, attempt {attempt}: {type(e).__name__}: {str(e)[:160]}")
        if attempt == 1:
            time.sleep(RETRY_PAUSE_SEC)
    return "retry"


KIND_HE = {"sig": "סריקה על מניה במעקב", "setup": "מניה מוכנה עשתה את המהלך", "earn": "דוח של מניה במעקב", "ins": "בעלי עניין במניה במעקב",
           "macro": "נתון כלכלי", "morning": "תדריך בוקר", "mylist": "הרשימה שלך בבוקר", "brk": "חדשות שמזיזות שוק", "price": "התראת מחיר / קו", "test": "התראת ניסיון"}
RESULT_HE = {"ok": "נשלח", "retry": "נכשל זמנית (ינסו שוב)", "error": "נדחה", "gone": "המכשיר כבר לא רשום"}
SENT_KEEP_DAYS = PUSH_LOG_KEEP_DAYS = 200      # (push_log: the insider sweep goes back 6 months; nothing older comes up again)


def kind_of(ref: str) -> str:
    """"earn-before:KO:2026-11-30" -> "דוח של מניה במעקב"."""
    head = (ref or "").split(":", 1)[0]
    return KIND_HE.get(head.split("-", 1)[0], head)


def _log_sent(cur, user_id: int, kind: str, ref: str, payload: dict, results: list) -> None:
    """v80s (owner, 30.11: "we should know which notifications we send"): one row per notification and person, with the text
    and what happened, read in Neon as the view notifications_sent. Its own savepoint: a problem here never stops a send
    or the job around it."""
    if not results:
        return
    best = next((r for r in ("ok", "retry", "error", "gone") if r in results), results[0])
    try:
        cur.execute("SAVEPOINT push_sent_row")
        cur.execute("""INSERT INTO push_sent (time_il, user_id, kind, title, body, url, result, devices, delivered, ref)
                       VALUES (to_char(NOW() AT TIME ZONE 'Asia/Jerusalem', 'YYYY-MM-DD HH24:MI'), %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (user_id, kind or kind_of(ref), str(payload.get("title") or "")[:300], str(payload.get("body") or "")[:1000],
                     str(payload.get("url") or "")[:300], RESULT_HE.get(best, best), len(results), results.count("ok"), ref or None))
        cur.execute("RELEASE SAVEPOINT push_sent_row")
    except Exception as e:  # noqa: BLE001
        print(f"[push] the log row was not written: {type(e).__name__}: {str(e)[:160]}")
        try:
            cur.execute("ROLLBACK TO SAVEPOINT push_sent_row")
        except Exception:  # noqa: BLE001
            pass


def _send_all(cur, user_id: int, make_payload, only_signals: bool = False, only_macro: bool = False,
              only_insider: bool = False, only_morning: bool = False, ref: str = "", kind: str = "",
              only_morning_list: bool = False, only_breaking: bool = False, only_setups: bool = False) -> tuple:
    """Sends to every device of one user. Returns (delivered, devices that failed temporarily). The caller commits.
    ref / kind = what the row in push_sent says (kind is taken from ref when not given)."""
    cur.execute("""SELECT id, endpoint, p256dh, auth, lang, watch_signals, COALESCE(watch_macro, FALSE),
                          COALESCE(watch_insider, TRUE), COALESCE(watch_morning, FALSE),
                          COALESCE(watch_morning_list, watch_morning, FALSE), COALESCE(watch_breaking, TRUE), COALESCE(watch_setups, TRUE)
                   FROM push_subscriptions WHERE user_id = %s""", (user_id,))
    sent = waiting = 0
    results, shown = [], None
    for (sid, endpoint, p256dh, auth, lang, watch_signals, watch_macro, watch_insider, watch_morning,
         watch_morning_list, watch_breaking, watch_setups) in cur.fetchall():
        if ((only_signals and not watch_signals) or (only_macro and not watch_macro) or (only_insider and not watch_insider)
                or (only_morning and not watch_morning) or (only_morning_list and not watch_morning_list)
                or (only_breaking and not watch_breaking) or (only_setups and not watch_setups)):
            continue
        payload = make_payload(lang or "he")
        if shown is None or (lang or "he") == "he":     # the row keeps the Hebrew text when there is one
            shown = payload
        res = _send_one({"endpoint": endpoint, "p256dh": p256dh, "auth": auth}, payload)
        results.append(res)
        if res == "ok":
            sent += 1
            cur.execute("UPDATE push_subscriptions SET last_ok = NOW(), fails = 0 WHERE id = %s", (sid,))
        elif res == "gone":
            cur.execute("DELETE FROM push_subscriptions WHERE id = %s", (sid,))
        else:
            waiting += res == "retry"
            cur.execute("UPDATE push_subscriptions SET fails = fails + 1 WHERE id = %s", (sid,))
            cur.execute("DELETE FROM push_subscriptions WHERE id = %s AND fails >= 20", (sid,))
    _log_sent(cur, user_id, kind, ref, shown or {}, results)
    return sent, waiting


def send_to_user(cur, user_id: int, make_payload, only_signals: bool = False, only_macro: bool = False,
                 only_insider: bool = False, only_morning: bool = False, kind: str = "") -> int:
    """Sends to every device of one user. make_payload(lang) -> {title, body, url, tag}. Returns the number delivered.
    only_signals / only_macro / only_insider / only_morning = only devices with that switch on. The caller commits."""
    return _send_all(cur, user_id, make_payload, only_signals, only_macro, only_insider, only_morning, kind=kind)[0]


def _first_time(cur, user_id: int, ref: str) -> bool:
    """True once per (user, ref): the same signal is never pushed twice to the same person. The row is written BEFORE
    the send on purpose — a second server instance (during a deploy) waits on it instead of sending the same message."""
    cur.execute("INSERT INTO push_log (user_id, ref) VALUES (%s, %s) ON CONFLICT DO NOTHING", (user_id, ref))
    return cur.rowcount == 1


# v46 (review 10.11, item A3): the notification was written to push_log before it was sent, so one bad minute at the push
# service = the message was lost for good. Now: if NO device got it and at least one failed temporarily, the row is taken
# back, and the next run that brings the same event sends it (macro: every 5 minutes; earnings: every quick refresh;
# morning brief: until 09:25 ET; signals: the next scan of the day). A refusal (4xx) and "no device with this switch
# on" stay logged — trying again would change nothing.
last_unsent = 0                # how many notifications the last notify_* call took back for another try


def _send_or_release(cur, user_id: int, ref: str, make_payload, **only) -> int:
    global last_unsent
    sent, waiting = _send_all(cur, user_id, make_payload, ref=ref, **only)
    if not sent and waiting:
        cur.execute("DELETE FROM push_log WHERE user_id = %s AND ref = %s", (user_id, ref))
        last_unsent += 1
        print(f"[push] {ref}: not delivered (temporary failure) — it will be tried again")
    return sent


def _push_once(cur, user_id: int, ref: str, make_payload, **only) -> int:
    """Once per (user, ref): returns the number of devices that got it (0 = already sent, nobody to send to, or failed)."""
    if not _first_time(cur, user_id, ref):
        return 0
    return _send_or_release(cur, user_id, ref, make_payload, **only)


def prune_log(cur) -> int:
    """push_log was never cleaned (review 10.11, D4). Called once per full scan, on the connection that is open anyway."""
    cur.execute("DELETE FROM push_log WHERE sent_at < NOW() - make_interval(days => %s)", (PUSH_LOG_KEEP_DAYS,))
    n = cur.rowcount
    _prune_sent(cur)
    return n


def _prune_sent(cur) -> None:
    try:
        cur.execute("SAVEPOINT push_sent_prune")
        cur.execute("DELETE FROM push_sent WHERE sent_at < NOW() - make_interval(days => %s)", (SENT_KEEP_DAYS,))
        cur.execute("RELEASE SAVEPOINT push_sent_prune")
    except Exception as e:  # noqa: BLE001 — the table is made by the server; before that there is nothing to clean
        print(f"[push] push_sent not cleaned: {type(e).__name__}")
        try:
            cur.execute("ROLLBACK TO SAVEPOINT push_sent_prune")
        except Exception:  # noqa: BLE001
            pass


def notify_watchlist_signals(conn, signals: list) -> int:
    """signals = [(ticker, trigger_he, trigger_en)] just saved by the scanner. One message per (user, ticker, day)."""
    if not ready() or not signals:
        return 0
    by_ticker = {}
    for tk, he, en in signals:
        by_ticker.setdefault(tk, (he or en or "", en or he or ""))
    day = datetime.now(timezone.utc).date().isoformat()
    global last_unsent
    last_unsent = 0
    cur = conn.cursor()
    ensure_tables(cur)
    prune_log(cur)
    cur.execute("""SELECT DISTINCT w.user_id, w.ticker FROM watchlist w
                   JOIN push_subscriptions p ON p.user_id = w.user_id AND p.watch_signals
                   WHERE w.ticker = ANY(%s)""", (list(by_ticker),))
    pairs = cur.fetchall()
    sent = 0
    for user_id, tk in pairs:
        he, en = by_ticker[tk]

        def payload(lang, tk=tk, he=he, en=en):
            return {"title": f"{tk}: " + ("new scanner signal" if lang == "en" else "סריקה חדשה"),
                    "body": (en if lang == "en" else he)[:200], "url": f"/?ticker={tk}", "tag": f"sig-{tk}"}
        sent += _push_once(cur, user_id, f"sig:{tk}:{day}", payload, only_signals=True)
    conn.commit()
    cur.close()
    print(f"[push] watchlist signals: {len(pairs)} user/ticker match(es), {sent} notification(s) delivered")
    return sent


def watched_tickers(conn) -> list:
    """Tickers on the watchlist of someone who has a device with watchlist notifications on (v20d)."""
    cur = conn.cursor()
    ensure_tables(cur)
    conn.commit()
    cur.execute("""SELECT DISTINCT w.ticker FROM watchlist w
                   JOIN push_subscriptions p ON p.user_id = w.user_id AND p.watch_signals""")
    out = [r[0] for r in cur.fetchall()]
    cur.close()
    return out


def _usd(v) -> str:
    return f"-${abs(v):,.2f}" if v < 0 else f"${v:,.2f}"


def _big(v) -> str:
    a = abs(v)
    s = f"{a / 1e9:,.2f}B" if a >= 1e9 else f"{a / 1e6:,.1f}M"
    return ("-$" if v < 0 else "$") + s


def _pct(v) -> str:
    return f"{'+' if v >= 0 else '-'}{abs(v):.1f}%"


def _earnings_payload(ev: dict, lang: str) -> dict:
    """Factual texts only — what was reported vs the estimate, never "buy/sell"."""
    tk, en = ev["ticker"], lang == "en"
    url, tag = f"/?ticker={tk}", f"earn-{tk}"
    if ev["kind"] == "pre":
        when_en = {"bmo": "before the open", "amc": "after the close"}.get(ev.get("session"), "")
        when_he = {"bmo": "לפני הפתיחה", "amc": "אחרי הסגירה"}.get(ev.get("session"), "")
        # a Monday report announced on Friday is "on Mon Nov 02", not "tomorrow"
        day_en = "today" if ev["is_today"] else "tomorrow" if ev["is_next_day"] else "on " + ev["report_date"].strftime("%a %b %d")
        day_he = "היום" if ev["is_today"] else "מחר" if ev["is_next_day"] else "ב-" + ev["report_date"].strftime("%d.%m")
        est = ev.get("eps_estimate")
        if en:
            body = f"Reports {day_en} {when_en}".strip() + (f". EPS estimate {_usd(est)}." if est is not None else ".")
            return {"title": f"{tk}: earnings {day_en}", "body": body, "url": url, "tag": tag}
        body = f"מדווחת {day_he} {when_he}".strip() + (f". צפי EPS {_usd(est)}." if est is not None else ".")
        return {"title": f"{tk}: דוח רבעוני {day_he}", "body": body, "url": url, "tag": tag}
    # kind == "res": the result is out
    parts_en, parts_he = [], []
    act, est, sur = ev.get("eps_actual"), ev.get("eps_estimate"), ev.get("surprise_pct")
    if act is not None:
        tail = f" ({_pct(sur)})" if sur is not None else ""
        parts_en.append(f"EPS {_usd(act)}" + (f" vs est. {_usd(est)}" if est is not None else "") + tail)
        parts_he.append(f"EPS {_usd(act)}" + (f" מול צפי {_usd(est)}" if est is not None else "") + tail)
    ract, rest, rsur = ev.get("revenue_actual"), ev.get("revenue_estimate"), ev.get("revenue_surprise_pct")
    if ract is not None:
        tail = f" ({_pct(rsur)})" if rsur is not None else ""
        parts_en.append(f"revenue {_big(ract)}" + (f" vs est. {_big(rest)}" if rest is not None else "") + tail)
        parts_he.append(f"הכנסות {_big(ract)}" + (f" מול צפי {_big(rest)}" if rest is not None else "") + tail)
    if en:
        return {"title": f"{tk} reported earnings", "body": "; ".join(parts_en) + ".", "url": url, "tag": tag}
    return {"title": f"{tk} פרסמה דוח רבעוני", "body": "; ".join(parts_he) + ".", "url": url, "tag": tag}


def notify_watchlist_earnings(conn, events: list) -> int:
    """v20d. events = [{ticker, kind: 'pre'|'res', report_date (date), session, eps_estimate, eps_actual, surprise_pct,
    revenue_* (optional), is_today, is_next_day}]. 'pre' = a reminder before the report, 'res' = the reported figures.
    Each (user, ticker, report date, kind) is sent once (push_log); only devices with watchlist notifications on."""
    if not ready() or not events:
        return 0
    global last_unsent
    last_unsent = 0
    cur = conn.cursor()
    ensure_tables(cur)
    by_ticker = {}
    for ev in events:
        by_ticker.setdefault(ev["ticker"], []).append(ev)
    cur.execute("""SELECT DISTINCT w.user_id, w.ticker FROM watchlist w
                   JOIN push_subscriptions p ON p.user_id = w.user_id AND p.watch_signals
                   WHERE w.ticker = ANY(%s)""", (list(by_ticker),))
    pairs = cur.fetchall()
    sent = 0
    for user_id, tk in pairs:
        for ev in by_ticker.get(tk, []):
            sent += _push_once(cur, user_id, f"earn-{ev['kind']}:{tk}:{ev['report_date'].isoformat()}",
                               lambda lang, ev=ev: _earnings_payload(ev, lang), only_signals=True)
    conn.commit()
    cur.close()
    print(f"[push] watchlist earnings: {len(events)} event(s), {len(pairs)} user/ticker match(es), {sent} delivered")
    return sent


INSIDER_MIN_VALUE = 50_000     # smaller insider trades are not pushed (still shown on the stock page)

_ROLE_HE = [("chief executive", 'מנכ"ל'), ("ceo", 'מנכ"ל'), ("chief financial", 'סמנכ"ל כספים'), ("cfo", 'סמנכ"ל כספים'),
            ("chief operating", 'סמנכ"ל תפעול'), ("coo", 'סמנכ"ל תפעול'), ("chief technology", 'סמנכ"ל טכנולוגיה'),
            ("general counsel", "יועץ משפטי"), ("chief legal", "יועץ משפטי"), ("chair", 'יו"ר'),
            ("executive vice president", "סגן נשיא בכיר"), ("evp", "סגן נשיא בכיר"),
            ("senior vice president", "סגן נשיא בכיר"), ("svp", "סגן נשיא בכיר"), ("vice president", "סגן נשיא"),
            ("president", "נשיא")]


def _insider_role(tr: dict, en: bool) -> str:
    title = (tr.get("owner_title") or "").strip()
    if title:
        if en:
            return title
        low = title.lower()
        for key, he in _ROLE_HE:
            if key in low:
                return he
        return title
    if tr.get("is_director"):
        return "Director" if en else "דירקטור"
    if tr.get("is_ten_pct"):
        return "10% owner" if en else "בעל 10%"
    return "Insider" if en else "בעל עניין"


def _insider_payload(tr: dict, lang: str) -> dict:
    """Factual: who, bought/sold, how many shares, at what price, total. Never advice."""
    tk, en, buy = tr["ticker"], lang == "en", tr["code"] == "P"
    role = _insider_role(tr, en)
    shares = f"{tr['shares']:,.0f}"
    price = f" (${tr['price']:,.2f} {'avg' if en else 'בממוצע'})" if tr.get("price") else ""
    v = tr.get("value")
    value = (f", ${v / 1e3:,.0f}K" if v < 1e6 else f", {_big(v)}") if v else ""
    name = (tr.get("owner_name") or "").split(";")[0].strip()
    if en:
        title = f"{tk}: insider {'buy' if buy else 'sale'}"
        body = f"{role} {name} {'bought' if buy else 'sold'} {shares} shares in the open market{value}{price}."
    else:
        title = f"{tk}: {'קנייה' if buy else 'מכירה'} של בעל עניין"
        body = f"{role} {name} {'קנה' if buy else 'מכר'} {shares} מניות בשוק{value}{price}."
    return {"title": title, "body": re.sub(r"\s+", " ", body)[:200], "url": f"/?ticker={tk}", "tag": f"ins-{tk}"}


def notify_watchlist_insider(conn, trades: list) -> int:
    """v22b. trades = new insider rows grouped per filing and direction: {ticker, accession, code 'P'|'S', owner_name,
    owner_title, is_director, is_ten_pct, shares, price (average), value, planned}. Sent once per (user, filing,
    direction) to devices with the insider switch on (watch_insider, on by default). Pushed: every open-market buy, and
    sales that were NOT pre-planned (10b5-1 plan sales are scheduled months ahead and frequent) — each from
    INSIDER_MIN_VALUE up. Everything is still on the stock page."""
    if not ready() or not trades:
        return 0
    wanted = [t for t in trades if (t.get("value") or 0) >= INSIDER_MIN_VALUE
              and (t["code"] == "P" or (t["code"] == "S" and not t.get("planned")))]
    if not wanted:
        return 0
    by_ticker = {}
    for t in wanted:
        by_ticker.setdefault(t["ticker"], []).append(t)
    global last_unsent
    last_unsent = 0
    cur = conn.cursor()
    ensure_tables(cur)
    cur.execute("""SELECT DISTINCT w.user_id, w.ticker FROM watchlist w
                   JOIN push_subscriptions p ON p.user_id = w.user_id AND COALESCE(p.watch_insider, TRUE)
                   WHERE w.ticker = ANY(%s)""", (list(by_ticker),))
    pairs = cur.fetchall()
    sent = 0
    for user_id, tk in pairs:
        for t in by_ticker.get(tk, []):
            sent += _push_once(cur, user_id, f"ins:{t['accession']}:{t['code']}",
                               lambda lang, t=t: _insider_payload(t, lang), only_insider=True)
    conn.commit()
    cur.close()
    print(f"[push] watchlist insider trades: {len(wanted)} filing(s) to push, {len(pairs)} user/ticker match(es), {sent} delivered")
    return sent


MACRO_ALERT_MINUTES = 40       # a major US release this many minutes ahead (or less) triggers the reminder


def notify_macro_events(conn, slot_utc: datetime, events: list) -> int:
    """v20e. One reminder per release time (several releases often share 8:30 ET — GDP + PCE + Core PCE), sent once
    per user (push_log 'macro:<time>') to devices with the economic-events switch on (watch_macro, off by default).
    events = calendar rows ({name_he, name_en}) of high-impact releases at slot_utc. Factual: what and when."""
    if not ready() or not events:
        return 0
    from zoneinfo import ZoneInfo
    mins = max(1, round((slot_utc - datetime.now(timezone.utc)).total_seconds() / 60))
    t_il = slot_utc.astimezone(ZoneInfo("Asia/Jerusalem")).strftime("%H:%M")
    t_et = slot_utc.astimezone(ZoneInfo("America/New_York")).strftime("%H:%M")
    names_he = ", ".join(e.get("name_he") or e.get("name_en") or "" for e in events)
    names_en = ", ".join(e.get("name_en") or "" for e in events)

    def payload(lang):
        if lang == "en":
            return {"title": f"Major US data in {mins} min", "body": f"{t_et} ET: {names_en}"[:200],
                    "url": "/?page=pulse", "tag": "macro"}
        return {"title": f"נתון כלכלי חשוב בעוד {mins} דקות", "body": f"{t_il} (שעון ישראל): {names_he}"[:200],
                "url": "/?page=pulse", "tag": "macro"}

    global last_unsent
    last_unsent = 0
    cur = conn.cursor()
    ensure_tables(cur)
    cur.execute("SELECT DISTINCT user_id FROM push_subscriptions WHERE watch_macro")
    users = [r[0] for r in cur.fetchall()]
    sent = 0
    for user_id in users:
        sent += _push_once(cur, user_id, f"macro:{slot_utc.strftime('%Y-%m-%dT%H:%MZ')}", payload, only_macro=True)
    conn.commit()
    cur.close()
    print(f"[push] macro events at {t_et} ET ({names_en}): {len(users)} user(s), {sent} delivered")
    return sent


SETUP_LINES = 4          # stocks named in one message; the rest are counted


def setup_moves_payload(moves: list, lang: str) -> dict:
    """v121: the text of "a ready stock made its move". moves = [{ticker, close, level, volume_pct}] of one session. Facts from
    the chart only, like the line on the site: never "entry", "stop" or "buy"."""
    en = lang == "en"

    def line(m):
        vol = m.get("volume_pct")
        high = vol is not None and vol >= 20
        if en:
            return f"{m['ticker']} closed at ${m['close']:.2f}, above ${m['level']:.2f}" + (f", volume {vol}% above average" if high else ", without high volume")
        return f"{m['ticker']} נסגרה ב-${m['close']:.2f}, מעל ${m['level']:.2f}" + (f", במחזור גבוה ב-{vol}% מהממוצע" if high else ", בלי מחזור גבוה")
    lines = [line(m) for m in moves[:SETUP_LINES]]
    if len(moves) > SETUP_LINES:
        lines.append(f"and {len(moves) - SETUP_LINES} more" if en else f"ועוד {len(moves) - SETUP_LINES}")
    one = moves[0]["ticker"] if len(moves) == 1 else None
    title = ((f"{one}: the move happened" if one else f"{len(moves)} waiting stocks made their move") if en
             else (f"{one}: המהלך שחיכינו לו קרה" if one else f"{len(moves)} מניות מוכנות עשו את המהלך"))
    return {"title": title, "body": "\n".join(lines), "url": f"/?ticker={one}" if one else "/", "tag": "setup"}


def notify_setup_moves(conn, day: str, moves: list) -> int:
    """v121 (owner, 1.1.2027): one message per user and session, and none on a session without a move. Measured on 2019-2026:
    about one move a session. Called by the closing scan; the next morning's scan sends it only if the evening one did not."""
    if not ready() or not moves:
        return 0
    global last_unsent
    last_unsent = 0
    cur = conn.cursor()
    ensure_tables(cur)
    cur.execute("SELECT DISTINCT user_id FROM push_subscriptions WHERE COALESCE(watch_setups, TRUE)")
    users = [r[0] for r in cur.fetchall()]
    sent = 0
    for user_id in users:
        sent += _push_once(cur, user_id, f"setup:{day}", lambda lang: setup_moves_payload(moves, lang), only_setups=True)
    conn.commit()
    cur.close()
    print(f"[push] ready stocks that made their move on {day}: {', '.join(m['ticker'] for m in moves)}; {len(users)} user(s), {sent} delivered")
    return sent


def notify_breaking(conn, ref: str, make_payload) -> int:
    """v90: market-moving news (breaking_news.py, found by the server). Once per user per event (push_log 'brk:...'),
    to devices whose "market-moving news" switch is on (watch_breaking, on unless turned off). The caller made the text."""
    if not ready():
        return 0
    global last_unsent
    last_unsent = 0
    cur = conn.cursor()
    ensure_tables(cur)
    cur.execute("SELECT DISTINCT user_id FROM push_subscriptions WHERE COALESCE(watch_breaking, TRUE)")
    users = [r[0] for r in cur.fetchall()]
    sent = 0
    for user_id in users:
        sent += _push_once(cur, user_id, ref, make_payload, only_breaking=True)
    conn.commit()
    cur.close()
    print(f"[push] market-moving news {ref}: {len(users)} user(s), {sent} delivered")
    return sent


BREAKING_KEEP_DAYS = 200


def record_breaking(conn, ref: str, key: str, ticker, titles: list, delivered: int) -> None:
    """v91: one row per market-moving alert (not per person) — the daily summary marks its story "(market-moving)"
    (breaking_news.alert_covers). At most 4 a day; in a savepoint, so a failure here never undoes the sending."""
    cur = conn.cursor()
    try:
        cur.execute("SAVEPOINT brk_rec")
        ensure_tables(cur)
        cur.execute("""INSERT INTO breaking_alerts (ref, key, ticker, titles, delivered) VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (ref) DO UPDATE SET delivered = breaking_alerts.delivered + EXCLUDED.delivered""",
                    (ref, key, ticker, json.dumps([str(t)[:240] for t in (titles or []) if t][:15]), int(delivered or 0)))
        cur.execute("DELETE FROM breaking_alerts WHERE sent_at < NOW() - %s * INTERVAL '1 day'", (BREAKING_KEEP_DAYS,))
        cur.execute("RELEASE SAVEPOINT brk_rec")
        conn.commit()
    except Exception as e:  # noqa: BLE001
        try:
            cur.execute("ROLLBACK TO SAVEPOINT brk_rec")
            conn.commit()
        except Exception:  # noqa: BLE001
            conn.rollback()
        print(f"[warn] market-moving alert not recorded: {type(e).__name__}: {e}")
    finally:
        cur.close()


# v80h (owner 28.11.2026: "something more interesting than how many came up in the scans; a stock from the watchlist is
# great"): four lines, each only when it has something — (1) the index futures and the story of the morning (the daily
# summary written before the open), (2) the day's main release with how the S&P 500 moved on its past release days, then
# the big reports, (3) the user's watchlist: the biggest pre-market moves with their known reason (an analyst rating, the
# report), the watchlist's reports today, its stocks in the last scan, (4) a market theme that changed state yesterday or a
# stock jumping on Reddit. All facts, never advice. The phone shows the first lines: the order is the importance.
MORNING_MOVE_MIN = 2.0          # a watchlist pre-market move worth a line, in %
MORNING_BODY_MAX = 480       # a push carries up to 4KB; an open notification on a phone shows ~8 lines
_LABEL_WORDS = {"hot": ("hot", "חם"), "heating": ("heating", "מתחמם"), "cooling": ("cooling", "מתקרר"),
                "weak": ("weak", "חלש"), "quiet": ("quiet", "שקט")}


def _pct(v: float) -> str:
    return f"{'+' if v > 0 else '−' if v < 0 else ''}{abs(v):.1f}%"


def _ltr(s: str) -> str:
    """A number or ticker inside a Hebrew line keeps its sign on the right side (LRM marks around it)."""
    return f"\u200e{s}\u200e"


# v84 (owner 7.12.2026: "very long and not divided — a line break between each thing"; split into several pushes?): two
# messages at most. (1) the market brief — short lines, one fact each: futures, the morning's story only when it is short,
# the day's release with its history, a theme, the big reports; (2) "your stocks this morning" — one line per watchlist
# stock, sent only when one of them has something (a pre-market move, a report today, the last scan). Four pushes a
# morning were rejected on purpose: a burst of notifications gets them turned off.
MORNING_STORY_MAX = 150         # a longer AI sentence is left out (the full brief is on the site)


def _fit_lines(lines: list) -> str:
    body = ""
    for ln in lines:                       # whole lines only: a cut line reads wrong on a lock screen
        if len(body) + len(ln) + 1 > MORNING_BODY_MAX:
            continue                       # a shorter, later line may still fit
        body += ("\n" if body else "") + ln
    return body or lines[0][:MORNING_BODY_MAX]


def _morning_payload(lang: str, brief: dict) -> dict:
    """The market brief: the same for everyone (the watchlist has its own message, _morning_watch_payload)."""
    from zoneinfo import ZoneInfo
    en = lang == "en"
    tz = ZoneInfo("America/New_York" if en else "Asia/Jerusalem")
    L = (lambda e, h: e) if en else (lambda e, h: h)
    num = (lambda s: s) if en else _ltr
    lines = []
    # 1. futures
    fut = brief.get("futures") or {}
    parts = [f"{name} {num(_pct(fut[k]))}" for k, name in (("es", "S&P"), ("nq", L("Nasdaq", "נאסד\"ק"))) if fut.get(k) is not None]
    if parts:
        lines.append(L("Futures: ", "חוזים: ") + " · ".join(parts))
    # 2. the story of the morning, only when it is one short sentence
    story = ((brief.get("story_en") if en else brief.get("story_he")) or "").strip()
    if story and len(story) <= MORNING_STORY_MAX:
        lines.append(story)
    # 3. the day's main release + how the index moved on its past release days
    events = brief.get("events") or []
    if events:
        e = events[0]
        name = e.get("name_en" if en else "name_he") or e.get("name_en") or ""
        line = f"{name} {e['when'].astimezone(tz).strftime('%H:%M')}{' ET' if en else ''}"
        h = e.get("hist")
        if h and h.get("avg_abs") is not None and h.get("normal_abs") is not None:
            avg, normal = f"{h['avg_abs']:.1f}%", f"{h['normal_abs']:.1f}%"
            line += L(f" · past release days: S&P {avg} (normal day {normal})",
                      f" · בימי פרסום קודמים S&P זז {num(avg)} (ביום רגיל {num(normal)})")
        if len(events) > 1:
            line += L(f" (+{len(events) - 1} more)", f" (ועוד {len(events) - 1})")
        lines.append(line)
    # 4. market themes / Reddit
    t = []
    for c in (brief.get("theme_changes") or [])[:2]:
        a, b = _LABEL_WORDS.get(c["from"], (c["from"],) * 2), _LABEL_WORDS.get(c["to"], (c["to"],) * 2)
        t.append(f"{c['en'] if en else c['he']}: {a[0] if en else a[1]} → {b[0] if en else b[1]}")
    talk = brief.get("talked")
    if talk and len(t) < 2:
        t.append(L(f"{talk['ticker']} jumping on Reddit ({talk['ratio']:.0f}x usual)",
                   f"{num(talk['ticker'])} קופצת ברדיט (פי {talk['ratio']:.0f} מהרגיל)"))
    if t:
        lines.append(L("Themes: ", "נושאים: ") + " · ".join(t))
    # 5. the big reports
    big = (brief.get("reports") or [])[:3]
    if big:
        lines.append(L("Reports: ", "דוחות: ") + ", ".join(num(x) for x in big))
    if not lines:
        lines.append(L("No major US data or reports today.", "אין היום נתונים או דוחות גדולים בארה\"ב."))
    return {"title": "Morning brief" if en else "תדריך בוקר", "body": _fit_lines(lines), "url": "/", "tag": "morning"}


def _morning_watch_payload(lang: str, brief: dict) -> Optional[dict]:
    """'Your stocks this morning': one line per stock; None when nothing on the watchlist has anything to tell."""
    en = lang == "en"
    L = (lambda e, h: e) if en else (lambda e, h: h)
    num = (lambda s: s) if en else _ltr
    lines = []
    for tk, pct, why in (brief.get("watch_moves") or [])[:3]:
        reason = {"up": L("upgrade", "העלאת דירוג"), "down": L("downgrade", "הורדת דירוג"), "init": L("new coverage", "התחלת סיקור"),
                  "report": L("after its report", "אחרי הדוח")}.get((why or {}).get("kind"), "")
        firm = (why or {}).get("firm")
        lines.append(f"{num(tk)} {num(_pct(pct))} " + L("before the open", "לפני הפתיחה")
                     + (f" ({reason}{' · ' + firm if firm else ''})" if reason else ""))
    when = {"bmo": L("before the open", "לפני הפתיחה"), "amc": L("after the close", "אחרי הסגירה")}
    moved = {m[0] for m in (brief.get("watch_moves") or [])[:3]}
    for tk, session in (brief.get("watch_reports") or [])[:3]:
        if tk in moved and session == "bmo":
            continue                       # its move line already says "after its report"
        lines.append(f"{num(tk)} " + L("reports today", "מדווחת היום") + (f" {when[session]}" if session in when else ""))
    if brief.get("watch_signals"):
        lines.append(L("In the last scan: ", "בסריקה האחרונה: ") + ", ".join(num(t) for t in brief["watch_signals"][:4]))
    if not lines:
        return None
    return {"title": "Your stocks this morning" if en else "המניות שלך הבוקר", "body": _fit_lines(lines),
            "url": "/", "tag": "morning-list"}


def notify_morning_brief(conn, day, events: list, shared: Optional[dict] = None, quote_fn=None) -> int:
    """v23 / v80h. Once per user per (ET) day (push_log 'morning:<date>'), to devices with the morning-brief switch on
    (watch_morning, off until the user turns it on). events = today's high/medium US releases [{name_he, name_en, impact,
    when, hist}], high first. shared = what is the same for everyone (futures, story_en/he, theme_changes, talked);
    quote_fn(tickers) -> {ticker: pre-market % vs the last close}, called once with every user's watchlist together."""
    if not ready():
        return 0
    global last_unsent
    last_unsent = 0
    shared = shared or {}
    cur = conn.cursor()
    ensure_tables(cur)
    conn.commit()
    cur.execute("""SELECT user_id, BOOL_OR(COALESCE(watch_morning, FALSE)),
                          BOOL_OR(COALESCE(watch_morning_list, watch_morning, FALSE))
                   FROM push_subscriptions GROUP BY user_id
                   HAVING BOOL_OR(COALESCE(watch_morning, FALSE)) OR BOOL_OR(COALESCE(watch_morning_list, watch_morning, FALSE))""")
    switches = {uid: (market, mine) for uid, market, mine in cur.fetchall()}
    users = list(switches)
    if not users:
        cur.close()
        return 0
    cur.execute("""SELECT ticker, session FROM earnings_calendar WHERE report_date = %s
                   ORDER BY market_cap DESC NULLS LAST""", (day,))
    reports = cur.fetchall()
    last_scan = "timestamp > (SELECT MAX(timestamp) FROM scanned_stocks) - INTERVAL '2 hours'"
    cur.execute("SELECT user_id, ticker FROM watchlist WHERE user_id = ANY(%s)", (users,))
    watch_of: dict = {}
    for uid, tk in cur.fetchall():
        watch_of.setdefault(uid, set()).add(tk)
    every = sorted(set().union(*watch_of.values())) if watch_of else []
    moves, why = {}, {}
    if every:
        if quote_fn:
            try:
                moves = quote_fn(every) or {}
            except Exception as e:  # noqa: BLE001 — no prices = the line without moves
                print(f"[warn] [push] morning brief pre-market prices: {type(e).__name__}: {e}")
        # the known reason of a move: an analyst rating since yesterday, or a report last evening / this morning
        try:
            cur.execute("""SELECT ticker, action, firm FROM analyst_ratings WHERE ticker = ANY(%s) AND day >= %s
                           AND action IN ('up', 'down', 'init') ORDER BY day DESC""", (every, day - timedelta(days=1)))
            for tk, action, firm in cur.fetchall():
                why.setdefault(tk, {"kind": action, "firm": firm})
        except Exception:  # noqa: BLE001 — the table is optional
            conn.rollback()
        cur.execute("""SELECT ticker FROM earnings_calendar WHERE ticker = ANY(%s) AND
                       ((report_date = %s AND session = 'amc') OR (report_date = %s AND session = 'bmo'))""",
                    (every, day - timedelta(days=1), day))
        for (tk,) in cur.fetchall():
            why[tk] = {"kind": "report"}
    sent = mine_sent = 0
    market_brief = dict(shared, events=events, reports=[tk for tk, _ in reports])
    for user_id in users:
        want_market, want_mine = switches[user_id]
        if want_market and _first_time(cur, user_id, f"morning:{day.isoformat()}"):
            sent += _send_or_release(cur, user_id, f"morning:{day.isoformat()}",
                                     lambda lang: _morning_payload(lang, market_brief), only_morning=True)
        watch = watch_of.get(user_id, set())
        if not (want_mine and watch):
            continue
        mine = [(tk, s) for tk, s in reports if tk in watch]
        cur.execute(f"""SELECT DISTINCT ticker FROM scanned_stocks
                        WHERE ticker = ANY(%s) AND {last_scan} ORDER BY ticker""", (list(watch),))
        watch_sig = [r[0] for r in cur.fetchall()]
        wm = sorted(((tk, moves[tk], why.get(tk)) for tk in watch if moves.get(tk) is not None and abs(moves[tk]) >= MORNING_MOVE_MIN),
                    key=lambda x: -abs(x[1]))
        brief = {"watch_moves": wm, "watch_reports": mine, "watch_signals": watch_sig}
        if _morning_watch_payload("en", brief) is None:
            continue                       # a quiet morning for this watchlist: no second message
        if _first_time(cur, user_id, f"mylist:{day.isoformat()}"):
            mine_sent += _send_or_release(cur, user_id, f"mylist:{day.isoformat()}",
                                          lambda lang, b=brief: _morning_watch_payload(lang, b), only_morning_list=True)
    conn.commit()
    cur.close()
    print(f"[push] morning brief {day}: {len(users)} user(s), {len(events)} event(s), {len(reports)} report(s), "
          f"{len(moves)} watchlist price(s), {sent} brief(s) + {mine_sent} 'your stocks' delivered")
    return sent + mine_sent

def open_alert_tickers(conn) -> list:
    cur = conn.cursor()
    ensure_tables(cur)
    conn.commit()
    cur.execute("SELECT DISTINCT ticker FROM price_alerts WHERE triggered_at IS NULL")
    out = [r[0] for r in cur.fetchall()]
    cur.close()
    return out


def range_since(bars, since):
    """(lowest low, highest high) of the bars that end after `since` (UTC) — the bar running at that moment counts;
    None if there is none yet. bars = [(bar start UTC, low, high, bar length timedelta)]."""
    lo = hi = None
    for start, low, high, length in bars or ():
        if start + length <= since:
            continue
        lo = low if lo is None else min(lo, low)
        hi = high if hi is None else max(hi, high)
    return None if lo is None else (lo, hi)


# ---- v60 (owner, 17.11.2026): an alert on a line of the stock page's chart ("line 2 = resistance: tell me when the
# price goes above / below / touches it"). Three kinds (line_kind):
#   NULL  - a price, as before (a horizontal line of the chart is saved this way, with its name in label_he/label_en);
#   trend - a sloped line: its value on the anchor session (anchor_date, `price`) + `slope` dollars per trading session.
#           The sessions are counted on the stock's own daily bars (the chart was drawn on the same bars), so a
#           holiday is not a step of the line;
#   zone  - a support / resistance zone zone_lo..zone_hi: touch = traded inside it, above = over its top, below = under
#           its bottom.
#   ma    - v60b (owner): a moving average of ma_days (50 / 150 / 200) daily closes, real prices like the chart. It
#           moves with the price itself: on a day, its value at a price P = (the ma_days-1 closes before that day + P)
#           / ma_days.
MA_DAYS = (50, 150, 200)
# The line is kept as it was when the alert was set: a line the scanner draws differently tomorrow does not move it.
_ET_ZONE = None


def _et_date(ts):
    """The New York calendar day of a UTC moment (the session a 5-minute bar belongs to)."""
    global _ET_ZONE
    if _ET_ZONE is None:
        from zoneinfo import ZoneInfo
        _ET_ZONE = ZoneInfo("America/New_York")
    return ts.astimezone(_ET_ZONE).date()


def line_value(price, slope, anchor_date, day, sessions):
    """A trend line's value on `day`: price + slope x (sessions after the anchor up to `day`). sessions = the stock's
    daily bar dates (sorted). `day` itself counts even when its daily bar is not in the list yet (a session that has
    just opened). None when the anchor is older than the bars we have (the count would be wrong)."""
    if not sessions or anchor_date < sessions[0]:
        return None
    n = sum(1 for s in sessions if anchor_date < s <= day)
    if day > anchor_date and day not in sessions:
        n += 1
    return price + slope * n


def ma_base(closes, day, n):
    """The sum of the n-1 daily closes before `day` (closes = [(date, close)] sorted) — a moving average on `day` at
    price P is (base + P) / n. None when there are not enough closes."""
    prev = [c for d, c in closes if d < day][-(n - 1):]
    return sum(prev) if len(prev) == n - 1 else None


def line_touched(bars, since, level_of):
    """Did the price trade AT the line since `since`? bars = [(start UTC, low, high, length)]; level_of(bar start) =
    the line's (lo, hi) at that bar (lo == hi for a line). A bar whose range meets it = touched; a jump from one side
    to the other between two bars (a gap through the line) also counts. None = no bars since `since` yet."""
    side = None
    seen = False
    for start, low, high, length in bars or ():
        if start + length <= since:
            continue
        lv = level_of(start)
        if lv is None:
            continue
        seen = True
        lo, hi = lv
        if low <= hi and high >= lo:
            return True
        s = 1 if low > hi else -1
        if side is not None and s != side:
            return True
        side = s
    return False if seen else None


def line_text(lang, kind, label, direction, value, lo=None, hi=None):
    """(title part, level text) of a line alert's message, e.g. 'resistance line $189.20'."""
    what = label or ({"trend": "trend line", "zone": "zone", "ma": "moving average"}.get(kind, "line") if lang == "en"
                     else {"trend": "קו מגמה", "zone": "אזור", "ma": "ממוצע נע"}.get(kind, "קו"))
    if kind == "zone":
        return what, f"${lo:,.2f}–${hi:,.2f}"
    return what, f"${value:,.2f}"


def check_price_alerts(conn, prices: dict, bars: dict = None, sessions: dict = None, closes: dict = None) -> int:
    """prices = {ticker: last price}; bars = {ticker: [(bar start UTC, low, high, length)]} — 5-minute bars of the
    last few sessions; sessions = {ticker: sorted daily bar dates} (v60: to count a trend line's steps).
    Every open alert whose condition was met fires once and is closed.
    above / below: the last price is at/over (at/under) the level.
    touch (v27, the default — owner: "when the stock touches the support line, at that exact point"): the price
    traded AT the level at some moment since the alert was set — the low..high range of the bars since then contains
    it. A gap straight through the level also counts (the range spans it). No bars yet = not fired (retried next run).
    v60: the same for a line of the chart (a trend line's level is the one of each bar's own session; a zone counts
    from its bottom to its top)."""
    if not prices:
        return 0
    cur = conn.cursor()
    cur.execute("""SELECT id, user_id, ticker, direction, price, created_at, line_kind, anchor_date, slope,
                          zone_lo, zone_hi, label_he, label_en, ma_days FROM price_alerts
                   WHERE triggered_at IS NULL AND ticker = ANY(%s)""", (list(prices),))
    fired = waiting = 0
    for (aid, user_id, tk, direction, level, created_at, kind, anchor, slope,
         zlo, zhi, lab_he, lab_en, ma_days) in cur.fetchall():
        p = prices.get(tk)
        if p is None:
            continue
        ses = (sessions or {}).get(tk) or []
        if kind == "ma":
            cl = (closes or {}).get(tk) or []
            n = ma_days if ma_days in MA_DAYS else 150
            today = cl[-1][0] if cl else None
            base = ma_base(cl, today, n) if today else None
            if base is None:
                print(f"[warn] price alerts: line alert {aid} on {tk}: not enough closes for the {n}-day average — skipped")
                continue
            # The price P is AT its average when P = (base + P) / n, i.e. P = base / (n-1): on each day the average
            # crosses the price at one fixed price, so above / below / touch compare with that (the message shows
            # the average itself, (base + last price) / n — the same number to a cent or two)
            level = base / (n - 1)
            ma_now = (base + p) / n
            bases = {}

            def level_of(start, cl=cl, n=n, bases=bases):
                d = _et_date(start)
                if d not in bases:
                    bases[d] = ma_base(cl, d, n)
                return None if bases[d] is None else (bases[d] / (n - 1),) * 2
        elif kind == "trend":
            if anchor is None or slope is None or not ses:
                continue
            base = level
            level = line_value(base, slope, anchor, ses[-1], ses)     # the line today (the last session's bar)
            if level is None:
                print(f"[warn] price alerts: line alert {aid} on {tk} starts {anchor}, before the bars we have — skipped")
                continue

            def level_of(start, base=base, slope=slope, anchor=anchor, ses=ses):
                v = line_value(base, slope, anchor, _et_date(start), ses)
                return None if v is None else (v, v)
        elif kind == "zone":
            if zlo is None or zhi is None:
                continue
            level_of = lambda start, z=(zlo, zhi): z      # noqa: E731
        if direction == "touch":
            if kind in ("trend", "zone", "ma"):
                hit = bool(line_touched((bars or {}).get(tk), created_at, level_of))
            else:
                rng = range_since((bars or {}).get(tk), created_at)
                hit = bool(rng) and rng[0] <= level <= rng[1]   # no bars since the alert was set = nothing traded yet
        elif kind == "zone":
            hit = (direction == "above" and p >= zhi) or (direction == "below" and p <= zlo)
        else:
            hit = (direction == "above" and p >= level) or (direction == "below" and p <= level)
        if not hit:
            continue

        shown = ma_now if kind == "ma" else level

        def payload(lang, tk=tk, direction=direction, level=shown, p=p, kind=kind, lab_he=lab_he, lab_en=lab_en,
                    zlo=zlo, zhi=zhi):
            if kind or lab_he or lab_en:      # v60: a line of the chart
                what, lvl = line_text(lang, kind, lab_en if lang == "en" else lab_he, direction, level, zlo, zhi)
                if lang == "en":
                    word = {"above": "rose above", "below": "fell below"}.get(direction, "touched")
                    return {"title": f"{tk} {word} the line: {what}", "body": f"Line {lvl}, last price ${p:,.2f} (your alert on the chart).",
                            "url": f"/?ticker={tk}", "tag": f"px-{tk}"}
                word = {"above": "עלתה מעל הקו", "below": "ירדה מתחת לקו"}.get(direction, "נגעה בקו")
                return {"title": f"{tk} {word}: {what}", "body": f"הקו {lvl}, מחיר אחרון ${p:,.2f} (התראה שקבעת על הגרף).",
                        "url": f"/?ticker={tk}", "tag": f"px-{tk}"}
            if lang == "en":
                word = {"above": "rose above", "below": "fell below"}.get(direction, "touched")
                return {"title": f"{tk} {word} ${level:,.2f}", "body": f"Last price ${p:,.2f} (your price alert).",
                        "url": f"/?ticker={tk}", "tag": f"px-{tk}"}
            word = {"above": "עלתה מעל", "below": "ירדה מתחת ל-"}.get(direction, "נגעה ב-")
            return {"title": f"{tk} {word} ${level:,.2f}", "body": f"מחיר אחרון ${p:,.2f} (התראת מחיר שקבעת).",
                    "url": f"/?ticker={tk}", "tag": f"px-{tk}"}
        # v46: the alert used to be closed before the send. A temporary failure on every device now leaves it open, and
        # the next quick refresh (~20 minutes) tries again. Push not configured / no device = closed as before: the
        # site still shows it as triggered.
        sent, failed = _send_all(cur, user_id, payload, ref=f"price:{aid}", kind=KIND_HE["price"]) if ready() else (0, 0)
        if failed and not sent:
            waiting += 1
            continue
        cur.execute("UPDATE price_alerts SET triggered_at = NOW(), triggered_price = %s WHERE id = %s", (p, aid))
        fired += 1
    conn.commit()
    cur.close()
    print(f"[push] price alerts: {fired} triggered out of {len(prices)} watched ticker(s)"
          + (f", {waiting} not delivered (temporary failure) — left open for the next run" if waiting else ""))
    return fired
