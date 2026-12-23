"""v104b trial (23.12.2026): does Qwen write better Hebrew when it gets one piece at a time, with instructions in Hebrew?

Today it gets the whole daily summary in one request, with long English instructions, and answers in JSON. Two other ways,
on the same three days as the Dicta trial (tests/fixtures/hebrew_trial.json):
    short = one field at a time, the same short Hebrew instructions Dicta got
    topic = one topic at a time (title, summary and impact together), Hebrew instructions with a glossary and examples
Run by GitHub (hebrew-trial.yml), one request after the other. Not part of the site: no database, nothing is saved.
To undo: delete the two tests/hebrew_trial*.py files, tests/fixtures/hebrew_trial.json and the workflow.

    python tests/hebrew_trial_qwen.py --day 2026-12-22
"""
import argparse
import json
import os
import re
import sys
import time

from hebrew_trial import CASES, FIELDS, SHORT_SYSTEM, aid, empty_fields, page, rows

import llm_provider

MODEL = "qwen/qwen4-35b-a3b"
BUDGET_SEC = 8 * 60             # for one day; the job stops at 30 minutes
NOTICE_BYTES = 3600             # GitHub cuts an annotation at 4096 bytes, and a Hebrew letter is two

# the examples are not from the three days of the trial
TOPIC_SYSTEM = """אתה עורך בעיתון כלכלי ישראלי. תקבל ידיעה קצרה באנגלית על שוק ההון. כתוב אותה בעברית, כמו שכתב כלכלי ישראלי היה כותב אותה מלכתחילה.

כללים:
- המשמעות נשמרת בדיוק: מי עשה מה, לאיזה כיוון, באיזה יום וכמה. אל תוסיף ואל תשמיט.
- אל תתרגם מילה במילה. משפטים קצרים, סדר מילים עברי, מילים שישראלי משתמש בהן.
- כל המספרים נשארים כמו שהם. שמות של חברות, מדדים ואנשים נשארים באנגלית. חברה היא בלשון נקבה.
- ראשי תיבות עם ״ (ארה״ב, נאסד״ק). משפט שמתחיל ב-"Why:" מתחיל ב-"הסיבה:".

מונחים: Monday = יום שני; Tuesday = יום שלישי; Wednesday = יום רביעי; Thursday = יום חמישי; Friday = יום שישי; Congress = הקונגרס; consumer confidence / sentiment = אמון הצרכנים; futures = החוזים העתידיים; extends a streak = מאריך את הרצף; ends a streak = קוטע את הרצף; sell-off = גל מכירות; rebound = התאוששות; weigh on = להכביד על; steadied = התייצב; downside risk = סיכון לירידה; export controls = הגבלות יצוא; trade war = מלחמת סחר; rare earths = מתכות נדירות; index fund = קרן מחקה; Core PCE = מדד ה-Core PCE; month over month = בחישוב חודשי; positioned = נערכים.

דוגמאות:
Stocks pared early losses as falling yields lifted growth shares. -> המניות צמצמו את הירידות מתחילת המסחר, אחרי שהתשואות ירדו ותמכו במניות הצמיחה.
Weak retail sales could weigh on the sector. -> מכירות קמעונאיות חלשות עלולות להכביד על הענף.
The euro steadied near a three-week low as traders awaited the ECB decision. -> האירו התייצב סמוך לשפל של שלושה שבועות, והסוחרים המתינו להחלטת הבנק המרכזי של אירופה.

ענה באותן שורות ועם אותן תוויות שקיבלת (כותרת, תקציר, השפעה, פתיח), בלי שום הסבר."""
LABELS = {"title": "כותרת", "summary": "תקציר", "impact": "השפעה", "overview": "פתיח"}


class Asker:
    """One request at a time to the site's own provider, and what it cost."""
    def __init__(self, deadline):
        self.deadline, self.calls, self.sec, self.why = deadline, 0, [], []

    def ask(self, system, user, check):
        """The checked answer, or None. A rejected answer goes back once with the reason."""
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        for _ in range(2):
            if time.time() > self.deadline:
                self.why.append("no time left")
                return None
            t0 = time.time()
            try:
                text, _model = llm_provider.chat(msgs, max_tokens=1200, temperature=0.1)
            except RuntimeError:                     # not the provider's own text: it can hold an account id, and this is public
                self.why.append("no answer")
                continue
            finally:
                self.calls += 1
                self.sec.append(time.time() - t0)
            try:
                return check(text)
            except ValueError as e:
                self.why.append(str(e))
                msgs = msgs[:2] + [{"role": "assistant", "content": text}, {"role": "user", "content": f"בעיה: {e}. תקן וכתוב שוב את כל התשובה."}]
        return None

    def facts(self):
        return {"seconds": round(sum(self.sec)), "requests": self.calls, "slowest": round(max(self.sec, default=0), 1), "rejected": self.why}


def checked(field, he, en_text, allowed):
    aid._check_hebrew(field, he, en_text, allowed)
    return aid.fix_he(he)


def short(asker, en):
    def put(field, text):
        return (asker.ask(SHORT_SYSTEM, text, lambda he: checked(field, he, text, aid._numbers(text))) or "") if text else ""
    return {"overview": put("overview", en["overview"]), "topics": [{k: put(k, t[k]) for k in FIELDS} for t in en["topics"]]}


def by_labels(text, piece):
    """The answer's lines back into fields. ValueError when a field is missing or fails the site's checks."""
    names = "|".join(LABELS.values())
    found = dict(re.findall(rf"^\W*({names})\W*?:\W*?(\S.*?)\s*(?=^\W*(?:{names})\W*?:|\Z)", text, re.M | re.S))
    allowed, out = aid._numbers(" ".join(piece.values())), {}
    for k, en_text in piece.items():
        he = " ".join(found.get(LABELS[k], "").split()).strip("* ")
        if en_text and not he:
            raise ValueError(f"חסרה השורה '{LABELS[k]}:'")
        out[k] = checked(k, he, en_text, allowed) if en_text else ""
    return out


def topic(asker, en):
    def put(piece):
        user = "\n".join(f"{LABELS[k]}: {v}" for k, v in piece.items() if v)
        return asker.ask(TOPIC_SYSTEM, user, lambda text: by_labels(text, piece)) or dict.fromkeys(piece, "")
    return {"overview": put({"overview": en["overview"]})["overview"], "topics": [put({k: t[k] for k in FIELDS}) for t in en["topics"]]}


def notices(title, text):
    parts, now = [], ""
    for line in text.split("\n"):
        if now and len(f"{now}\n{line}".encode()) > NOTICE_BYTES:
            parts.append(now)
            now = ""
        now = f"{now}\n{line}" if now else line
    parts.append(now)
    for i, p in enumerate(parts, 1):
        safe = p.replace("%", "%25").replace("\r", "").replace("\n", "%0A")
        print(f"::notice title={title} {i}/{len(parts)}::{safe}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", required=True)
    day = ap.parse_args().day
    os.environ.update(LLM_MODELS=MODEL, LLM_TIMEOUT_SECONDS="60", LLM_BUDGET_SECONDS="120")      # only Qwen is on trial
    case = next(c for c in json.loads(CASES.read_text(encoding="utf-8")) if c["day"] == day)
    en, done, deadline = case["en"], {}, time.time() + BUDGET_SEC
    for name, way in (("topic", topic), ("short", short)):
        asker = Asker(deadline)
        llm_provider.FAILURES.clear()
        try:
            he = way(asker, en)
        except (llm_provider.LLMAuthError, llm_provider.LLMNotConfigured) as e:
            notices(f"{day} failed", f"{type(e).__name__}: the AI key is missing or was refused")
            return 1
        facts = dict(asker.facts(), empty=empty_fields(en, he), silent=list(llm_provider.FAILURES))
        done[name] = {"he": he, "facts": facts}
        notices(f"{day} {name}", json.dumps(facts, ensure_ascii=False) + "\n" + "\n".join(f"{n}: {t}" for n, t in rows(he) if t))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(page(case, done).replace("| Dicta ", "| Qwen "))
    return 0


if __name__ == "__main__":
    sys.exit(main())
