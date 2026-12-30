"""v90 (owner 10.12.2026): "market-moving news" — an alert the moment a story that moves the whole market (or one of the
giant companies) breaks. His examples: Jensen Huang leaving Nvidia and coming back, Trump's tariff day and the 90-day pause
(April 2025), the Bank of Japan hike of July 2024, Nvidia's late 10-Q.

Two ways in, both read by the SERVER every few minutes, with no database (Neon sleeps; the database is opened only to send):
  1. SEC filings (EDGAR "current filings", official, exact time): a giant company (MEGA) files
       - NT 10-Q / NT 10-K  = its quarterly / annual report will be late (Nvidia 4.12.2026 21:45Z — a day before our news
         pipeline had the CNBC story);
       - 8-K item 5.02 that says its CEO leaves / is appointed / returns (Nvidia 12.11 and 23.11, Apple 20.4, Home Depot) —
         `sec_ceo_change` reads the text: in the year to 10.12.2026 the 30 giants filed 82 items 5.02, 6 of them a CEO change;
       - 8-K item 4.02 (earlier financial statements can no longer be relied on), 1.03 (bankruptcy), 3.01 (delisting).
  2. Headlines from fast feeds (FEEDS: new items 2–3 minutes after they are published, measured 10.12.2026). A headline must
     match a RULE (an event type, not a loose word), and the story must be confirmed (`decide`):
       tier A (rare words: an emergency Fed move, the Fed chair fired, the US credit rating cut, a market-wide halt, a bank
               failure): 2 different major outlets;
       tier B (tariffs, a giant company's CEO, a foreign central bank, war, export bans): 2 major outlets AND either the market
               (or the company) moved hard in the last 30 minutes, or at least 4 outlets carry it.
     The check of "the market moved" is done by the server (Yahoo 5-minute bars incl. futures), passed in as `reaction`.

Kept to the facts: the alert is the headline, its outlets and the move — never "buy" / "sell".
docs/HISTORY.md 27.3קטז has the study of the past year these rules were checked against.
"""
import html
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, List, Optional, Tuple

from news_links import outlet_key

# ---------------------------------------------------------------- feeds
FEEDS = [
    ("CNBC", "https://www.cnbc.com/id/100003114/device/rss/rss.html"),                  # top news
    ("CNBC", "https://www.cnbc.com/id/20910258/device/rss/rss.html"),                   # economy
    ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_bulletins"),      # breaking bulletins
    ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
    ("Bloomberg", "https://feeds.bloomberg.com/markets/news.rss"),
    ("Seeking Alpha", "https://seekingalpha.com/market_currents.xml"),
    ("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml"),
    # many outlets at once (Reuters, AP, WSJ, Bloomberg ...): Google News, the last hour, only the event words
    ("", "https://news.google.com/rss/search?q=" + "(tariff OR tariffs OR \"Fed\" OR \"Federal Reserve\" OR \"Bank of Japan\" "
         "OR CEO OR \"steps down\" OR resigns OR \"export\" OR downgrade OR halt OR strikes OR attack OR war) when:1h"
         .replace(" ", "+").replace("\"", "%22") + "&hl=en-US&gl=US&ceid=US:en"),
    # v112: military action alone — in the search above it shares 100 places with every tariff and CEO headline
    ("", "https://news.google.com/rss/search?q=" + "(\"US strikes\" OR \"military strike\" OR \"strike on\" OR \"strike against\" "
         "OR airstrikes OR invades OR \"declares war\") when:1h".replace(" ", "+").replace("\"", "%22") + "&hl=en-US&gl=US&ceid=US:en"),
]


def feed_names() -> List[str]:
    """v114: a name of its own for every address in FEEDS: "CNBC", "CNBC 2", "Google News", "Google News 2" (military action)."""
    seen: Dict[str, int] = {}
    out = []
    for outlet, _url in FEEDS:
        name = outlet or "Google News"
        seen[name] = seen.get(name, 0) + 1
        out.append(name if seen[name] == 1 else f"{name} {seen[name]}")
    return out


SEC_FEEDS = [
    "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&count=100&output=atom",
    "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=NT%2010-Q&count=40&output=atom",
    "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=NT%2010-K&count=40&output=atom",
]

# The giant companies (about $200B and up, US-listed): ticker -> the names headlines use. A change in the list is a yearly
# chore like the calendar (data_health warns when a scanned stock of $300B+ is missing here: `missing_megas`).
MEGA: Dict[str, Tuple[str, ...]] = {
    "NVDA": ("nvidia", "jensen huang", "huang"), "AAPL": ("apple", "tim cook", "john ternus"),
    "MSFT": ("microsoft", "satya nadella", "nadella"), "GOOGL": ("alphabet", "google", "sundar pichai", "pichai"),
    "AMZN": ("amazon", "andy jassy", "jassy"), "META": ("meta platforms", "meta", "zuckerberg"),
    "AVGO": ("broadcom", "hock tan"), "TSLA": ("tesla", "elon musk", "musk"), "BRK-B": ("berkshire", "greg abel"),
    "JPM": ("jpmorgan", "jamie dimon", "dimon"), "LLY": ("eli lilly", "lilly"), "V": ("visa",),
    "WMT": ("walmart",), "ORCL": ("oracle", "larry ellison", "ellison"), "MA": ("mastercard",),
    "XOM": ("exxon",), "NFLX": ("netflix",), "COST": ("costco",), "UNH": ("unitedhealth",),
    "PLTR": ("palantir", "alex karp"), "AMD": ("advanced micro devices", "amd", "lisa su"), "JNJ": ("johnson & johnson",),
    "HD": ("home depot",), "BAC": ("bank of america",), "ABBV": ("abbvie",), "PG": ("procter & gamble", "procter"),
    "CRM": ("salesforce", "benioff"), "CVX": ("chevron",), "KO": ("coca-cola",), "WFC": ("wells fargo",),
    "TSM": ("tsmc", "taiwan semiconductor"), "ASML": ("asml",), "MU": ("micron",), "GS": ("goldman sachs",),
}
_MEGA_RE = {tk: re.compile(r"\b(" + "|".join(re.escape(n) for n in names) + r")\b", re.I) for tk, names in MEGA.items()}

MAJOR_OUTLETS = ("reuters", "bloomberg", "cnbc", "wall street journal", "wsj", "associated press", "ap news", "financial times",
                 "marketwatch", "barron", "new york times", "axios", "fox business", "cnn", "bbc", "yahoo finance",
                 "seeking alpha", "politico", "the guardian", "washington post", "federal reserve", "nikkei", "business insider",
                 "fortune", "the information")


def is_major(outlet: str) -> bool:
    o = (outlet or "").lower()
    return any(m in o for m in MAJOR_OUTLETS)


# ---------------------------------------------------------------- rules
# Not an event: a preview, a question, an explainer, an opinion, a list, a "what it means", markets / a stock reacting
# without the cause in the headline, something that might happen.
_NOT_EVENT = re.compile(
    r"\?\s*$|^\s*(why|how|what|where|when|who|is|are|will|could|should|can|does|do)\b|"
    r"\b(opinion|commentary|column|analysis|explainer|podcast|video|live updates?|live:|recap|week ahead|what to (know|watch|expect)|"
    r"here'?s|stocks? to (buy|watch)|things to know|morning (brief|bid|rundown|call)|first thing:|newsletter|cheat sheet|"
    r"could|might|may (?:be|have|not|soon|face|need|see|hit|get|come|take|seek|raise|cut|end|impose)|would|weighs?|considers?|considering|mulls?|eyes|plans? to|expected to|set to|poised|odds|bets?|"
    r"talks? of|speculation|reportedly weighing|if trump|after .* (anniversary|year)|a year after|one year|since \w+ 20\d\d|"
    r"unlike|lessons|history shows|remember|anniversary|in 20\d\d|survey|polls?|polling|and more in|morning squawk|mapping|"
    r"satellite (images?|imagery) show|what we know|timeline|explained|inside the|how the|the case for|the cost of)\b", re.I)

# (key, tier, the event, a second condition or None, an exclusion or None, needs a giant company?)
RULES: List[tuple] = [
    # --- tier A: rare, and the market moves on them within minutes
    ("fed_emergency", "A", r"\b(fed|federal reserve|fomc)\b",
     r"\b(emergency|unscheduled|inter-?meeting|surprise)\b.{0,40}\b(cut|cuts|hike|hikes|meeting|action|rate)|\b(emergency|surprise) (rate )?(cut|hike)",
     r"\b(says|said|needs?|calls? for|urges?|should|wants?|pressure|demands?|odds|chance|case for)\b", False),   # 5.8.2024: "Siegel says Fed needs an emergency cut"
    ("fed_chair", "A", r"\b(fed chair|federal reserve chair|powell|warsh)\b",
     r"\b(fired|fires|ousted|ousts|removed|removes|resigns|resignation|steps down|dismiss(es|ed)?)\b", r"\bnominat", False),
    ("us_downgrade", "A", r"\b(moody'?s|s&p|fitch)\b",
     r"\b(downgrades?|cuts?|strips?|loses?)\b.{0,40}\b(u\.?s\.?|united states|america'?s?|us)\b.{0,30}\b(credit|rating|aaa|sovereign)", None, False),
    ("market_halt", "A", r"\b(circuit breaker|market-?wide (trading )?halt|trading halted across|nyse halts (all )?trading|halts trading on (the )?(nyse|nasdaq))\b",
     None, None, False),
    ("bank_failure", "A", r"\bbanks?\b",
     r"\b(collapses?|collapsed|fails|failed|failure|seized|shut down by regulators|bank run|run on)\b",
     r"\b(world bank|central bank|bank of (japan|england|canada)|fails to (beat|meet|top))\b", False),
    # --- tier B: common words — confirmed by the market or by wide coverage
    ("tariffs", "B", r"\btariffs?\b",
     r"\b(announces?|announced|imposes?|imposed|slaps?|unveils?|unveiled|orders?|signs?|raises?|hikes?|doubles?|triples?|"
     r"pauses?|paused|delays?|delayed|suspends?|suspended|lifts?|scraps?|exempts?|exempted|halts?|reverses?|ends?|"
     r"strikes down|struck down|blocks?|blocked|retaliat\w*|threatens?|sweeping|reciprocal|\d+% tariff|\d+ ?percent)\b", None, False),
    ("central_bank", "B", r"\b(bank of japan|boj|ecb|european central bank|bank of england|boe|pboc|people'?s bank of china|snb|swiss national bank)\b",
     r"\b(raises?|raised|hikes?|hiked|cuts?|surprise|unexpected(ly)?|intervenes?|intervention|abandons?|ends?)\b", r"\b(expected to|likely|seen|could)\b", False),
    ("export_ban", "B", r"\b(export (ban|controls?|curbs?|restrictions?|license)|bans? (the )?(sale|export)|rare earths?)\b",
     r"\b(chips?|semiconductors?|nvidia|amd|china|beijing|u\.?s\.?|commerce)\b", None, False),
    # an act (a strike, an invasion, a ceasefire) — not "the war" as a topic: in the study the Iran war was in 10–30
    # headlines every day for two months
    ("war", "B", r"\b(attacks?|attacked|strikes?|struck|missiles?|invades?|invasion|bomb(s|ed|ing)?|airstrikes?|blockade|"
                 r"declares? war|ceasefire|cease-fire|truce|peace (deal|agreement))\b",
     r"\b(iran|israel|russia|ukraine|china|taiwan|u\.?s\.? (forces|military|troops)|united states|nato|north korea|hormuz|"
     r"saudi|oil (field|facilities|tanker)|refinery|pentagon|cuba|havana|venezuela|yemen|houthis?|lebanon|syria|qatar|"
     r"pakistan|south korea)\b",
     r"\b(trade war|price war|war of words|culture war|chip war|talent war|bidding war|war chest|strikes? (deal|back at critics)|"
     r"labor strike|workers strike|lucky strike|strike price)\b", False),
    ("ceo", "B", r"\b(ceo|chief executive|chairman|founder)\b",
     r"\b(resigns?|resigned|resignation|steps down|stepping down|step down|ousted|ousts|fired|fires|exits?|departs?|departure|"
     r"leaves?|leaving|quits?|reinstated?|reinstates|returns? as|to return|comeback|dies|died|death|arrested|charged|indicted|"
     r"medical leave|leave of absence|succeed(s|ed)?|successor|named ceo|to replace|replaced|retire|retires|retirement)\b",
     r"\b(former ceo|ex-ceo|ceo says|ceo said|ceo on|ceo of the year|interview|tells|warns|predicts)\b", True),
    ("filing_late", "B", r"\b(10-?q|10-?k|quarterly (report|filing)|annual (report|filing)|filing)\b",
     r"\b(delay(s|ed)?|late|fails to file|misses (the )?deadline|postpones?)\b", None, True),
    ("accounting", "B", r"\b(restate(s|ment)?|accounting (irregularities|probe|scandal)|auditor (resigns|quits)|sec (probe|investigation|charges))\b",
     None, None, True),
    ("shutdown_default", "B", r"\b(government shutdown|shutdown begins|government shuts down|debt default|defaults? on (its )?debt|debt ceiling breach)\b",
     None, r"\b(avert|averted|avoid|ends|ended|deal to)\b", False),
]
_RULES_RX = [(k, tier, re.compile(a, re.I), re.compile(b, re.I) if b else None, re.compile(x, re.I) if x else None, mega)
             for k, tier, a, b, x, mega in RULES]

LABEL_HE = {"fed_emergency": "צעד חירום של הפד", "fed_chair": 'יו"ר הפד', "us_downgrade": "הורדת דירוג האשראי של ארה\"ב",
            "market_halt": "עצירת מסחר בבורסה", "bank_failure": "קריסת בנק", "tariffs": "מכסים",
            "central_bank": "בנק מרכזי", "fed_decision": "החלטת ריבית", "export_ban": "הגבלות יצוא",
            "war": "מלחמה / תקיפה", "ceo": 'מנכ"ל של חברת ענק', "filing_late": "דוח באיחור",
            "accounting": "בעיה חשבונאית", "shutdown_default": "השבתת הממשל",
            "sec_ceo": 'שינוי מנכ"ל (דיווח ל-SEC)', "sec_late": "דוח באיחור (דיווח ל-SEC)",
            "sec_402": "הדוחות הקודמים לא אמינים (דיווח ל-SEC)", "sec_103": "פשיטת רגל (דיווח ל-SEC)",
            "sec_301": "מחיקה מהמסחר (דיווח ל-SEC)"}
LABEL_EN = {"fed_emergency": "Emergency Fed action", "fed_chair": "Fed chair", "us_downgrade": "US credit rating cut",
            "market_halt": "Market-wide trading halt", "bank_failure": "Bank failure", "tariffs": "Tariffs",
            "central_bank": "Central bank", "fed_decision": "Fed rate decision", "export_ban": "Export curbs",
            "war": "War / attack", "ceo": "Giant company's CEO", "filing_late": "Late filing",
            "accounting": "Accounting problem", "shutdown_default": "Government shutdown",
            "sec_ceo": "CEO change (SEC filing)", "sec_late": "Late report (SEC filing)",
            "sec_402": "Past financials not reliable (SEC filing)", "sec_103": "Bankruptcy (SEC filing)",
            "sec_301": "Delisting (SEC filing)", "market_move": "Unusual market move"}
LABEL_HE["market_move"] = "תנועה חריגה בשוק"
LABEL_HE["us_strike"], LABEL_EN["us_strike"] = "תקיפה צבאית", "Military action"


def clean_title(title: str) -> Tuple[str, str]:
    """(headline, outlet): Google News puts " - Outlet" at the end."""
    t = html.unescape(re.sub(r"<[^>]+>", "", title or "")).strip()
    m = re.match(r"^(.*\S)\s+[-–—|]\s+([^-–—|]{2,40})$", t)
    return (m.group(1), m.group(2).strip()) if m else (t, "")


def megas_in(title: str) -> List[str]:
    return [tk for tk, rx in _MEGA_RE.items() if rx.search(title or "")]


# A market report ("Stocks slide after ...", "Wall Street ends lower as ...") tells the reaction, hours later; the event
# itself has a headline of its own, earlier. In the study these reports were most of the matches on war days.
_MARKET_WRAP = re.compile(
    r"^\s*(?:(?:us|u\.s\.|asian?|european|global|world|chinese|japanese) )?(?:stocks?|stock (?:market|futures)|shares|equities|"
    r"wall street|wall st\.?|s&p(?: 500)?|dow(?: jones)?|nasdaq|markets?|futures|oil(?: prices?)?|crude|brent|gold|dollar|"
    r"treasur(?:y|ies)|bonds?|yields?|bitcoin|investors|traders)\b|\bstock market (?:today|news)\b|\b(?:stocks?|markets?) (?:live|today)\b",
    re.I)


# v112 (28.12.2026): the US struck Cuba at 07:16Z; CNBC, the FT and Politico had it by 07:35 and no alert went out: the "war"
# rule names its countries, and Cuba was not one of them. And with it there, the rule waits for a 0.8% move, while the owner
# wants to be told of such an attack anyway. So the START of a military action against a country is an event of its own, one
# group per country ("us_strike:cuba"), tier "S": 3 major outlets are enough, once in REPEAT_DAYS; after that it is an ongoing
# war and needs a move, like "war". The war with Iran is in the news every day (day 303): it stays with "war" only.
ONGOING_WARS = ("iran",)
_PLACES = {"cuba": r"cuban?|havana", "venezuela": r"venezuelan?|caracas", "china": r"china|chinese|beijing", "taiwan": r"taiwan",
           "north_korea": r"north korean?|pyongyang", "south_korea": r"south korean?|seoul", "russia": r"russian?|moscow",
           "iran": r"iranian?|iran|tehran", "mexico": r"mexican?|mexico", "colombia": r"colombian?", "panama": r"panama",
           "greenland": r"greenland", "qatar": r"qatar", "saudi": r"saudi", "turkey": r"turkey|turkish", "pakistan": r"pakistani?",
           "india": r"indian?", "japan": r"japan", "poland": r"poland", "nigeria": r"nigerian?"}
_PLACE_RX = "(?P<place>" + "|".join(_PLACES.values()) + ")"
_US = r"(?:u\.s\.|(?-i:US)|united states|american|pentagon)"
_OTHER = r"(?:russia|china|north korea|india|pakistan|turkey|saudi arabia|israel)"
_STRIKE_RX = [re.compile(p, re.I) for p in (
    # "Trump says U.S. launched a 'precision strike' against Cuba", "US strikes Cuba", "Trump orders strikes on ... in Cuba"
    rf"(?<!\w)(?:{_US}|trump)(?!\w).{{0,60}}?\b(?:air ?|air-)?(?:strikes?|struck|bombs|bombed|bombing|invades?|invaded)\b.{{0,45}}?\b{_PLACE_RX}\b",
    # "attack" is also said of words ("Trump attacks Canada"): only with the US itself, or "military attack"
    rf"(?<!\w)(?:{_US}|military)(?!\w).{{0,30}}?\battack(?:s|ed)?\b(?: on| against)?.{{0,25}}?\b{_PLACE_RX}\b",
    rf"\b{_OTHER}\b.{{0,25}}?\b(?:invades|declares war on|(?:begins|launches|starts|imposes) (?:an? |its |the )?(?:full-scale |military |naval )?"
    rf"(?:invasion|attack|blockade|strikes?)\b.{{0,15}}?(?:of|on|against|around))\b.{{0,20}}?\b{_PLACE_RX}\b")]
_STRIKE_NOT = re.compile(
    r"\b(warns?|warned|warning|threatens?|vows?|urges?|condemn\w*|denounc\w*|slams?|rebuke\w*|reacts?|reaction|responds?|celebrat\w*|"
    r"fears?|averts?|not to|deals?|agreements?|pact|truce|cease-?fire|tariffs?|trade|sanctions?|boats?|vessels?|lawmakers|"
    r"leaders|oppose[sd]?|if|rejects?|concern\w*|joint|exercises?|drills?|cyber\w*|visas?|workers?|unions?|"
    # measured on 2,250 headlines of 10 months: strikes of others that Trump talks about, a killed gang leader, a hit base
    r"ukrain\w*|ukraine[’']s|kyiv|zelensk\w*|iran\w*|iran[’']s|planning|plans?|possible|likely|brace|gang|cartel|leader|isil|isis|"
    r"militants?|base|injured|wounded|briefing|calls on|halt|big blow|more strikes|new strikes|reportedly|options|potential|no|suspected|strike group|experts?|violat\w*|illegal\w*|analysts?|opinion|legality)\b", re.I)


def strike_place(title: str) -> Optional[str]:
    """The country a headline says a military action was started against ("cuba"), or None."""
    if _STRIKE_NOT.search(title or ""):
        return None
    for rx in _STRIKE_RX:
        m = rx.search(title or "")
        if m:
            got = m.group("place")
            place = next(k for k, p in _PLACES.items() if re.fullmatch(p, got, re.I))
            return None if place in ONGOING_WARS else place
    return None


_PLACES_HE = {"cuba": "קובה", "venezuela": "ונצואלה", "china": "סין", "taiwan": "טאיוואן", "north_korea": "צפון קוריאה",
              "south_korea": "דרום קוריאה", "russia": "רוסיה", "mexico": "מקסיקו", "colombia": "קולומביה", "panama": "פנמה",
              "greenland": "גרינלנד", "qatar": "קטר", "saudi": "ערב הסעודית", "turkey": "טורקיה", "pakistan": "פקיסטן",
              "india": "הודו", "japan": "יפן", "poland": "פולין", "nigeria": "ניגריה"}


def fallback_he(key: str, ticker: Optional[str] = None) -> str:
    """v112b (28.12.2026: all three translation services answered 429 to the server all day, and an alert went out in English):
    the event in Hebrew without a translator, from the rule that found it."""
    place = _PLACES_HE.get(key.split(":", 1)[1]) if ":" in key else None
    return f"דיווחים בכלי תקשורת מרכזיים: {label(key, 'he')}" + (f", {place}" if place else "") + (f" ({ticker})" if ticker else "")


def label(key: str, lang: str) -> str:
    """The event's name in an alert. "us_strike:cuba" -> "us_strike"."""
    k = key.split(":", 1)[0]
    return (LABEL_EN if lang == "en" else LABEL_HE).get(k, k)


def match(title: str) -> List[Tuple[str, str, Optional[str]]]:
    """The events a headline names: [(rule key, tier, giant company ticker or None)]. A "ceo" / filing rule only for a
    headline that names one giant company (two = an article comparing them)."""
    t = title or ""
    if not t or _NOT_EVENT.search(t) or _MARKET_WRAP.search(t):
        return []
    place = strike_place(t)
    if place:
        return [(f"us_strike:{place}", "S", None)]
    out = []
    for key, tier, a, b, x, mega in _RULES_RX:
        if not a.search(t) or (b and not b.search(t)) or (x and x.search(t)):
            continue
        if mega:
            ms = megas_in(t)
            if len(ms) != 1:
                continue
            out.append((key, tier, ms[0]))
        else:
            out.append((key, tier, None))
    # one headline, one event: the first (strongest) rule; "fed_decision" yields to an emergency move
    return out[:1]


# ---------------------------------------------------------------- confirmation
MIN_MAJOR = 2              # different major outlets
MIN_MAJOR_START = 3        # v112, tier S: the start of a military action goes out without waiting for the market
WINDOW_H = 3               # headlines of one event count together this long
REACT_MARKET_PCT = 0.8     # S&P 500 / Nasdaq-100 (or their futures) in the last 30 minutes, either way
REACT_STOCK_PCT = 4.0      # a giant company's own stock in the last 30 minutes (pre-market / after-hours included)
REPEAT_DAYS = 14           # the same event type already alerted this recently (an ongoing war, a tariff fight) ...
REPEAT_FACTOR = 2.0        # ... needs a move this many times bigger: the 1-year study fired on the Iran war every day
DAILY_MAX = 4              # alerts in one New York day, whatever happens
# v117 (30.12.2026): a story with new headlines every hour (the Iran war, tariffs) never left the memory, its "first headline" got
# older than WINDOW_H, and the move since it was "unknown" from then on: such a story could not send an alert whatever the market did.
# Now it is an `ongoing` story: the move of the last ONGOING_MOVE_MIN minutes, twice the usual limit (like REPEAT_FACTOR: it is
# not new), and only when MIN_MAJOR major outlets wrote about it in the last ONGOING_NEWS_MIN minutes.
ONGOING_MOVE_MIN = 60
ONGOING_NEWS_MIN = 90


def group_key(key: str, ticker: Optional[str]) -> str:
    return f"{key}:{ticker or '-'}"


def decide(tier: str, outlets: Dict[str, bool], reaction: Optional[float], ticker: Optional[str],
           repeat: bool = False, ongoing: bool = False) -> Tuple[bool, str]:
    """outlets = {outlet name: is major}. reaction = the biggest move in % over the last 30 minutes (the market, or the
    company's stock against the market when ticker is given), None = unknown (Yahoo did not answer = no alert for tier B).
    repeat = this event type alerted in the last REPEAT_DAYS days; ongoing = the story is older than WINDOW_H. Returns (send?, why).
    Wide coverage alone is NOT enough for tier B: in the study a war or a tariff threat is covered by 10–25 outlets on
    ordinary days; what set the user's examples apart is that the market moved at once."""
    majors = sum(1 for v in outlets.values() if v)
    if majors < MIN_MAJOR:
        return False, f"{majors} major outlet(s)"
    if tier == "A":
        return True, f"{majors} major outlets"
    if tier == "S" and not repeat and majors >= MIN_MAJOR_START:
        return True, f"{majors} major outlets, a new military action"
    need = (REACT_STOCK_PCT if ticker else REACT_MARKET_PCT) * (REPEAT_FACTOR if repeat or ongoing else 1)
    if reaction is not None and abs(reaction) >= need:
        return True, f"{majors} major outlets + a {reaction:+.1f}% move"
    return False, f"{majors} major outlets, move {'?' if reaction is None else f'{reaction:+.1f}%'} < {need:.1f}%"


def outlets_of(items: List[dict]) -> Dict[str, bool]:
    """{outlet: is major} of these headlines; one outlet under two names counts once (v115)."""
    out: Dict[str, bool] = {}
    for i in items:
        known = next((o for o in out if outlet_key(o) == outlet_key(i["outlet"])), i["outlet"])
        out[known] = out.get(known, False) or is_major(i["outlet"])
    return out


def latest_of(group: dict, now: datetime) -> Optional[dict]:
    """An ongoing story as its headlines of the last ONGOING_NEWS_MIN minutes tell it, or None with fewer than MIN_MAJOR major
    outlets among them. A story that is not ongoing = itself."""
    if not group.get("ongoing"):
        return group
    items = [i for i in group["items"] if now - i["published"] <= timedelta(minutes=ONGOING_NEWS_MIN)]
    outlets = outlets_of(items)
    return {**group, "items": items, "outlets": outlets} if sum(outlets.values()) >= MIN_MAJOR else None


class Detector:
    """Keeps the matching headlines of the last WINDOW_H hours, one group per event, in the server's memory."""

    def __init__(self):
        self.groups: Dict[str, dict] = {}
        self.seen: Dict[str, datetime] = {}          # headline -> when first seen (a feed repeats its items)

    def add(self, items: List[dict], now: datetime) -> List[str]:
        """items = [{"title", "outlet", "published", "link"}]. Returns the keys of groups that got a new outlet."""
        changed = []
        for it in items:
            title = it.get("title") or ""
            k = title.lower()[:160]
            if not title or k in self.seen:
                continue
            pub = it.get("published") or now
            if now - pub > timedelta(hours=WINDOW_H):
                self.seen[k] = now
                continue
            self.seen[k] = now
            for key, tier, tk in match(title):
                g = self.groups.setdefault(group_key(key, tk), {"key": key, "tier": tier, "ticker": tk, "first": pub,
                                                                 "outlets": {}, "items": []})
                outlet = it.get("outlet") or "?"
                # v115: "Bloomberg" (its feed) and "Bloomberg.com" (Google News) are one outlet, not two confirmations
                known = next((o for o in g["outlets"] if outlet_key(o) == outlet_key(outlet)), None)
                if known is None:
                    changed.append(group_key(key, tk))
                    g["outlets"][outlet] = is_major(outlet)
                elif is_major(outlet):
                    g["outlets"][known] = True
                g["items"].append({"title": title, "outlet": outlet, "published": pub, "link": it.get("link")})
                g["first"] = min(g["first"], pub)
        cutoff = now - timedelta(hours=WINDOW_H)
        for gk, g in list(self.groups.items()):
            fresh = [i for i in g["items"] if i["published"] >= cutoff]
            if not fresh:
                del self.groups[gk]
            elif len(fresh) < len(g["items"]):         # v117: old headlines leave the story, with their outlets
                g.update(items=fresh, outlets=outlets_of(fresh), first=min(i["published"] for i in fresh), ongoing=True)
        for k in [k for k, t in self.seen.items() if t < now - timedelta(hours=24)]:
            del self.seen[k]
        return list(dict.fromkeys(changed))


_EXPLAINER = re.compile(r"^(why|how|what|where|who|can|did|is|watch|live|photos?|maps?|video|podcast)\b|\b(what we know|what to know|explained|"
                        r"timeline|in photos|in maps)\b|\?", re.I)


def headline_of(group: dict) -> dict:
    """The headline to show: a major outlet's, the earliest; one that tells what happened before an explainer about it."""
    items = sorted(group["items"], key=lambda i: (not is_major(i["outlet"]), bool(_EXPLAINER.search(i["title"])), i["published"]))
    return items[0]


# ---------------------------------------------------------------- feeds parsing
def _text(el_xml: str, tag: str) -> str:
    m = re.search(rf"<{tag}\b[^>]*>(.*?)</{tag}>", el_xml, re.S | re.I)
    if not m:
        return ""
    v = m.group(1).strip()
    if v.startswith("<![CDATA["):
        v = v[9:-3] if v.endswith("]]>") else v[9:]
    return html.unescape(v).strip()


def parse_rss(xml: str, outlet: str = "") -> List[dict]:
    """RSS 2.0 items -> [{"title", "outlet", "published", "link"}]. A Google News item names its outlet in <source>."""
    out = []
    for raw in re.findall(r"<item\b.*?</item>", xml or "", re.S | re.I)[:150]:
        title, tail = clean_title(_text(raw, "title"))
        src = _text(raw, "source") or tail or outlet
        try:
            pub = parsedate_to_datetime(_text(raw, "pubDate")).astimezone(timezone.utc)
        except (TypeError, ValueError):
            pub = None
        if title:
            out.append({"title": title, "outlet": src, "published": pub, "link": _text(raw, "link")})
    return out


def parse_sec_atom(xml: str) -> List[dict]:
    """EDGAR current filings -> [{"form", "company", "cik", "items", "updated", "link"}]."""
    out = []
    for raw in re.findall(r"<entry\b.*?</entry>", xml or "", re.S | re.I)[:200]:
        title = _text(raw, "title")
        m = re.match(r"^(\S+(?: \S+)?) - (.*?) \((\d{10})\)", title)
        if not m:
            continue
        summary = re.sub(r"<[^>]+>", " ", _text(raw, "summary"))
        link = re.search(r'<link[^>]*href="([^"]+)"', raw)
        try:
            updated = datetime.fromisoformat(_text(raw, "updated")).astimezone(timezone.utc)
        except ValueError:
            updated = None
        out.append({"form": m.group(1).strip(), "company": m.group(2).strip(), "cik": int(m.group(3)),
                    "items": re.findall(r"Item (\d\.\d\d)", summary), "updated": updated,
                    "link": link.group(1) if link else ""})
    return out


SEC_ITEMS = {"4.02": "sec_402", "1.03": "sec_103", "3.01": "sec_301"}


def sec_event(filing: dict) -> Optional[str]:
    """The event key of a giant company's filing, before reading it: late report / 4.02 / 1.03 / 3.01, or "check_502"
    (an item 5.02 — its text decides, see sec_ceo_change)."""
    form = filing.get("form") or ""
    if form.startswith("NT 10-Q") or form.startswith("NT 10-K"):
        return "sec_late"
    if form != "8-K":
        return None
    for item, key in SEC_ITEMS.items():
        if item in filing.get("items", []):
            return key
    return "check_502" if "5.02" in filing.get("items", []) else None


_CEO_TITLE = r"(?:its |the company'?s |\w+'s )?(?:president(?:,| and) )?(?:chair(?:man)?(?:,| and) )?(?:president(?:,| and) )?chief executive officer"
_CEO_CHANGE = re.compile(
    r"(resignation of [^.]{0,80}?as [^.]{0,40}?" + _CEO_TITLE + r"|"
    r"(?:resign\w*|retire\w*|step(?:s|ped)? down|terminat\w*|remov\w*)[^.]{0,80}?(?:as|from (?:his|her|the) (?:role|position) as) [^.]{0,30}?" + _CEO_TITLE + r"|"
    r"transition from (?:his|her) role as " + _CEO_TITLE + r"|"
    r"(?:appointed|elected|named|reinstated) [^.]{0,120}?as [^.]{0,30}?" + _CEO_TITLE + r"|"
    r"(?:interim|new) chief executive officer|"
    + _CEO_TITLE + r"[^.]{0,40}?(?:\)\)?,? )?(?:will take a (?:temporary )?medical leave|concluded his temporary medical leave|passed away|died))",
    re.I)
# the CEO of a business unit, of another company, or pay only
_CEO_NOT = re.compile(r"chief executive officer\s*[-–,]\s*(?:health|walmart|the|of the|\w+ (?:u\.s\.|international))|"
                      r"chief executive officer (?:at|of) (?!the company)[A-Z]", re.I)


def sec_ceo_change(text: str) -> Optional[str]:
    """The sentence of an item 5.02 that says the company's CEO changes, or None (a director, another officer, pay)."""
    t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or "")))
    i = t.lower().find("item 5.02")
    seg = t[i:i + 1600] if i >= 0 else t[:1600]
    seg = re.sub(r"&#8220;|&#8221;|“|”", '"', seg)
    for sentence in re.split(r"(?<=[a-z0-9)\"])\.\s+(?=[A-Z(])", seg):
        if re.match(r"^\s*\(e\)", sentence):          # (e) = compensation
            continue
        m = _CEO_CHANGE.search(sentence)
        if m and not _CEO_NOT.search(sentence[max(0, m.start() - 20):m.end() + 30]):
            return sentence.strip()[:300]
    return None


# ---------------------------------------------------------------- an unusual market move (v92)
# v92 (owner 11.12.2026, after 10.12: S&P 500 −2.9% with no alert — the fall built up through the day from planned events,
# the Fed's hike and CPI, and AI-funding worries, so no single surprise headline matched a RULE): an alert when the index
# itself moves hard during the regular session, whatever the reason, once a New York day. The text = the move and the
# latest important headlines ("in the news in the last two hours"), never "because" — we do not know the cause.
# Thresholds against the previous close, measured on 2 years of daily bars (12.2024–12.2026, 501 days): the S&P 500 went
# 2%+ either way during the day on 45 days (closed there on 24), the Nasdaq Composite 3%+ on 29 (2.5% = 57: too often).
# November 2026 alone had 7 such S&P days: in a stormy month this is close to one a few days.
MOVE_LIMITS = {"^GSPC": 2.0, "^IXIC": 3.0}
MOVE_NAMES = {"^GSPC": ("S&P 500", "S&P 500"), "^IXIC": ("Nasdaq", 'נאסד"ק')}
MOVE_HEADLINES = 2          # headlines in the alert (v98: from the news saved since the previous close)


def market_move_hit(moves: dict) -> Optional[str]:
    """moves = {symbol: % against the previous close}. The symbol that crossed its limit (the one furthest past it), or None."""
    hits = [(abs(v) / MOVE_LIMITS[s], s) for s, v in (moves or {}).items()
            if s in MOVE_LIMITS and v is not None and abs(v) >= MOVE_LIMITS[s]]
    return max(hits)[1] if hits else None


def _pct(v: float) -> str:
    return f"{'+' if v >= 0 else '−'}{abs(v):.1f}%"


def market_move_line(moves: dict, lang: str) -> str:
    """"S&P 500 −2.1% today · Nasdaq −2.6%" — both indices, S&P first."""
    he = lang != "en"
    parts = [f"{MOVE_NAMES[s][1 if he else 0]} {_pct(moves[s])}" for s in ("^GSPC", "^IXIC") if moves.get(s) is not None]
    if not parts:
        return ""
    parts[0] += " היום" if he else " today"
    return " · ".join(parts)


# v98 (owner 17.12.2026, with a screenshot): the S&P 500 +2.0% / Nasdaq +2.8% alert listed "the ECB raised rates for the
# third time" and "Samsung raises its Texas investment to $133B" — the most "important" headlines of the last two hours,
# but neither was the move. The chip rally was ("Nvidia and other chipmaker stocks gain as investors eye Lutnick hearing,
# Micron earnings", "Tech bounce lifts stocks ahead of ECB, BoE rate decisions"), and the +2% was already in the futures
# overnight, before the two-hour window. Now:
#   - the window is the whole time since the previous close (MOVE_SINCE_CLOSE in api_server);
#   - a headline must be about the US market itself, going the same way as the move (move_headline_kind "move"), or a
#     US driver that moves markets — the Fed, US data, tariffs, Treasury yields ("driver"); another country's market,
#     data or central bank never (ai_digest.abroad_story's rules);
#   - market headlines that say why ("as", "on", "after", "amid") come first;
#   - no such headline = the alert carries the move alone. A misleading headline is worse than none.
_MKT_SUBJ = (r"(?:u\.?s\.? stocks?|stocks?|wall street|s&p(?: 500)?|nasdaq|dow|stock futures|futures|equities|"
             r"chip ?(?:maker)?s?(?: stocks| shares)?|semiconductor(?:s| stocks)?|tech(?: stocks| shares)?|megacaps?|"
             r"big tech|ai stocks|the market|markets)")
_UP = r"(?:rall(?:y|ies|ied)|jump\w*|surg\w*|soar\w*|gain\w*|ris(?:e|es|ing)|rose|climb\w*|bounc\w*|rebound\w*|lift\w*|" \
      r"boost\w*|higher|advanc\w*|record high|best day)"
_DOWN = r"(?:fall\w*|fell|drop\w*|slid\w*|slump\w*|tumbl\w*|sink\w*|sank|plung\w*|sell-?off|lower|retreat\w*|declin\w*|" \
        r"drag\w*|weigh\w*|rout|crash\w*|losses|worst day|slammed|hit)"
_MKT_MOVE = {d: re.compile(rf"\b{_MKT_SUBJ}\b[^.;:]{{0,40}}?\b{v}\b|\b{v}\b[^.;:]{{0,15}}?\b{_MKT_SUBJ}\b", re.I)
             for d, v in (("up", _UP), ("down", _DOWN))}
_US_DRIVER = re.compile(r"\b(?:fed|federal reserve|fomc|powell|warsh|treasury yields?|u\.?s\.? (?:inflation|cpi|jobs|payrolls|"
                        r"gdp|economy|data)|jobs report|payrolls|cpi|tariffs?|trade (?:deal|war|talks)|white house|"
                        r"u\.?s\.?-china)\b", re.I)
_US_MARKET = re.compile(r"\b(?:u\.?s\.?|wall street|fed|federal reserve|s&p|nasdaq|dow)\b", re.I)
_WHY_WORD = re.compile(r"\b(?:as|on|after|amid|ahead of|following|over)\b", re.I)


def move_headline_kind(title: str, down: bool) -> Optional[str]:
    """"move" (the US market going the alert's way), "driver" (a US event that moves markets) or None."""
    from ai_digest import abroad_story, _ABROAD_MACRO
    t = title or ""
    if not t or abroad_story(t):
        return None
    # "Canadian Dollar Loses Support as Soft CPI ..." — abroad_story lets it through for the word "dollar"
    if _ABROAD_MACRO.search(t) and not _US_MARKET.search(t):
        return None
    same, other = _MKT_MOVE["down" if down else "up"].search(t), _MKT_MOVE["up" if down else "down"].search(t)
    if other:
        return None                                  # the market going the other way is not this move
    if same:
        return "move"
    if _US_DRIVER.search(t):
        return "driver"
    return None


def pick_move_headlines(rows: list, n: int = MOVE_HEADLINES, down: bool = False) -> list:
    """rows = macro_news rows since the previous close (newest first: summary_en, source_name, category_tag ...). Up to n
    headlines about this move (move_headline_kind), one per story: the market's own headlines that give a reason first, then
    the others, then US drivers; inside a kind by news_links.home_score (at least HOME_MIN_SCORE), then the newest."""
    from news_links import home_score, story_groups, HOME_MIN_SCORE
    rows = [r for r in rows if r.get("summary_en")]
    if not rows:
        return []
    groups = story_groups([r["summary_en"] for r in rows])
    best = []
    for g in groups:
        scored = []
        for k, i in enumerate(g):
            t = rows[i]["summary_en"]
            kind = move_headline_kind(t, down)
            hs = home_score(t, rows[i].get("source_name") or "", rows[i].get("category_tag") or "")
            if not kind or hs < HOME_MIN_SCORE:
                continue
            rank = 2 if kind == "move" and _WHY_WORD.search(t) else 1 if kind == "move" else 0
            scored.append(((rank, hs), -i, i))
        if scored:
            key, neg_i, i = max(scored)
            best.append((key, neg_i, rows[i]))
    best.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [r for _s, _i, r in best[:n]]


# ---------------------------------------------------------------- the daily summary (v91)
# v91 (owner 10.12.2026): next to a story of the daily summary that a "market-moving news" alert was sent about, the words
# "(market-moving)", so he can tie the summary to the alert he got. The server keeps each alert sent (push_alerts
# `breaking_alerts`: its event key, giant company and the headlines of its group) and the summary marks a topic when one of
# its source headlines is the same story:
#   - the same headline (outlet suffix and case aside);
#   - or the same event rule (`match`) and at least ALERT_SHARED_WORDS words in common with one of the alert's headlines
#     (two war headlines of one day are not the same strike);
#   - or the same story in other words: at least ALERT_SHARED_WORDS words and half of the smaller headline's words shared
#     ("Nvidia says Huang returns as CEO" / "Huang returns as Nvidia CEO, company says");
#   - an SEC alert: the company's name and a word of the filing's subject (a CEO change / a late report).
ALERT_SHARED_WORDS = 3
ALERT_SAME_SHARE = 0.5
_SEC_SUBJECT = {"sec_ceo": r"\b(ceo|chief executive|steps? down|resign\w*|succeed\w*|successor|returns?|reinstat\w*)\b",
                "sec_late": r"\b(late|delay\w*|10-?q|10-?k|filing|postpone\w*)\b",
                "sec_402": r"\b(restate\w*|accounting|non-?reliance|financial statements)\b",
                "sec_103": r"\b(bankrupt\w*|chapter 11)\b",
                "sec_301": r"\b(delist\w*)\b"}


def _norm_title(t: str) -> str:
    return re.sub(r"\s+", " ", clean_title(t)[0]).strip().lower()


def alert_covers(title: str, alert: dict) -> bool:
    """alert = {"key", "ticker", "titles": [...]} as kept in breaking_alerts. True = `title` is the alert's story."""
    from news_links import story_words
    if not title or not alert:
        return False
    titles = [x for x in (alert.get("titles") or []) if x]
    key, tk = alert.get("key") or "", alert.get("ticker") or None
    own = _norm_title(title)
    if any(own == _norm_title(x) for x in titles):
        return True
    if key.startswith("sec_"):
        rx = _MEGA_RE.get(tk or "")
        subj = _SEC_SUBJECT.get(key)
        return bool(rx and subj and rx.search(title) and re.search(subj, title, re.I))
    words = story_words(title)
    if not words:
        return False
    m = match(title)
    same_rule = bool(m) and group_key(m[0][0], m[0][2]) == group_key(key, tk)
    for x in titles:
        other = story_words(clean_title(x)[0])
        shared = len(words & other)
        if same_rule and shared >= ALERT_SHARED_WORDS:
            return True
        if other and shared >= ALERT_SHARED_WORDS and shared >= ALERT_SAME_SHARE * min(len(words), len(other)):
            return True
    return False
