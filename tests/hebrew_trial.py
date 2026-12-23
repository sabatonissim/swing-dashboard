"""v104 trial (23.12.2026): is Dicta's Hebrew better than Qwen's on our own daily summaries, and how long does it take?

Run by GitHub (hebrew-trial.yml), one job per day of tests/fixtures/hebrew_trial.json. Not part of the site: no database, no
secrets, nothing is saved. Nothing imports this file; to undo the trial, delete it, the json and the workflow.

    python tests/hebrew_trial.py --server <llama-server> --model <file.gguf> --day 2026-12-22

Three ways are tried, each with the same checks the site uses (ai_digest.clean_hebrew):
    fresh  = the English summary, translated in one request (the site's own instructions)
    edit   = Qwen's Hebrew, corrected next to the English (the site's second reading)
    short  = one field at a time, with short instructions in Hebrew
The answers go to the run's page, and to its annotations (readable without signing in, unlike the log).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ai_digest as aid                                              # noqa: E402

CASES = ROOT / "tests" / "fixtures" / "hebrew_trial.json"
URL = "http://127.0.0.1:8080"
FIELDS = ("title", "summary", "impact")
BUDGET_SEC = 50 * 60            # the job stops at 75 minutes, download included
NOTICE_CHARS = 3500             # GitHub cuts an annotation at 4096

SHORT_SYSTEM = """אתה עורך בעיתון כלכלי ישראלי. תרגם את הטקסט מאנגלית לעברית טבעית ופשוטה, כמו שכתב כלכלי היה כותב אותו.
שמור על המשמעות ועל כל המספרים בדיוק. אל תוסיף דבר ואל תשמיט דבר. שמות של חברות, מדדים ואנשים נשארים באנגלית.
אם הטקסט מתחיל משפט ב-"Why:", כתוב "הסיבה:". ענה בתרגום בלבד, בלי הסברים."""


def wait_ready(proc, limit=600):
    end = time.time() + limit
    while time.time() < end:
        if proc.poll() is not None:
            raise RuntimeError(f"the model's program stopped (code {proc.returncode})")
        try:
            if requests.get(f"{URL}/health", timeout=5).status_code == 200:
                return
        except requests.RequestException:
            pass
        time.sleep(2)
    raise RuntimeError("the model did not load in time")


def peak_memory_gb(pid):
    try:
        text = Path(f"/proc/{pid}/status").read_text()
        return round(int(re.search(r"VmHWM:\s+(\d+)", text).group(1)) / 1024 / 1024, 1)
    except (OSError, AttributeError):
        return None


class Meter:
    """Every request of one way: seconds, words read and written, and how fast."""
    def __init__(self, deadline):
        self.deadline, self.sec, self.calls, self.read, self.wrote = deadline, 0.0, 0, 0, 0

    def chat(self, msgs, max_tokens):
        left = self.deadline - time.time()
        if left < 30:
            raise RuntimeError("no time left")
        t0 = time.time()
        r = requests.post(f"{URL}/v1/chat/completions", timeout=left,
                          json={"messages": msgs, "max_tokens": max_tokens, "temperature": 0.1})
        r.raise_for_status()
        got = r.json()
        self.sec += time.time() - t0
        self.calls += 1
        self.read += got.get("usage", {}).get("prompt_tokens", 0)
        self.wrote += got.get("usage", {}).get("completion_tokens", 0)
        choice = got["choices"][0]
        if choice.get("finish_reason") == "length":
            raise ValueError("the answer was cut in the middle")
        text = choice["message"].get("content") or ""
        return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()

    def facts(self):
        return {"minutes": round(self.sec / 60, 1), "requests": self.calls, "read": self.read, "wrote": self.wrote}


def whole(meter, system, user, en):
    """One request for everything; a rejected answer goes back once with the reason, as on the site.
    -> (hebrew or None, why answers were rejected). A field that fails the checks stays empty."""
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": json.dumps(user, ensure_ascii=False)}]
    why, last = [], None
    for _ in range(2):
        try:
            text = meter.chat(msgs, 3000)
        except ValueError as e:
            why.append(str(e))
            break
        last = text
        try:
            return aid.clean_hebrew(text, en), why
        except ValueError as e:
            why.append(str(e))
            msgs = msgs[:2] + [{"role": "assistant", "content": text[:6000]},
                               {"role": "user", "content": f"Problem: {e}. Fix that and answer again with the complete JSON, nothing else."}]
    try:
        return (aid.clean_hebrew(last, en, strict=False) if last else None), why
    except ValueError:
        return None, why


def one_by_one(meter, en):
    """-> (hebrew, why fields were rejected)."""
    why = []

    def put(field, text):
        if not text:
            return ""
        try:
            he = meter.chat([{"role": "system", "content": SHORT_SYSTEM}, {"role": "user", "content": text}], 600)
            aid._check_hebrew(field, he, text, aid._numbers(text))
            return aid.fix_he(he)
        except ValueError as e:
            why.append(str(e))
            return ""
    out = {"overview": put("overview", en["overview"]), "topics": []}
    for t in en["topics"]:
        out["topics"].append({k: put(k, t[k]) for k in FIELDS})
    return out, why


def rows(blob):
    """[(name, text)] of every field, in the order the site shows them."""
    out = [("overview", blob["overview"])]
    for i, t in enumerate(blob["topics"], 1):
        out += [(f"{i}.{k}", t[k]) for k in FIELDS]
    return out


def empty_fields(en, he):
    return [name for (name, e), (_, h) in zip(rows(en), rows(he)) if e and not h]


def notices(title, text):
    """GitHub annotations: at most NOTICE_CHARS in each, cut at the end of a line."""
    parts, now = [], ""
    for line in text.split("\n"):
        if now and len(now) + len(line) + 1 > NOTICE_CHARS:
            parts.append(now)
            now = ""
        now = f"{now}\n{line}" if now else line
    parts.append(now)
    for i, p in enumerate(parts, 1):
        safe = p[:NOTICE_CHARS + 400].replace("%", "%25").replace("\r", "").replace("\n", "%0A")
        name = f"{title} {i}/{len(parts)}" if len(parts) > 1 else title
        print(f"::notice title={name}::{safe}", flush=True)


def page(case, done):
    """The comparison for the run's page: every field, the English first, then each Hebrew."""
    cell = lambda x: (x or "—").replace("|", "\\|").replace("\n", " ")
    out = [f"## {case['day']}", "", "| | " + " | ".join(["English", "Qwen (באתר)"] + [f"Dicta {k}" for k in done]) + " |",
           "|---" * (3 + len(done)) + "|"]
    blobs = [rows(case["en"]), rows(case["qwen"])] + [rows(d["he"]) for d in done.values()]
    for line in zip(*blobs):
        if line[0][1]:
            out.append(f"| {line[0][0]} | " + " | ".join(cell(text) for _, text in line) + " |")
    out += [""] + [f"- **{k}**: {json.dumps(d['facts'], ensure_ascii=False)}" for k, d in done.items()]
    return "\n".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--day", required=True)
    a = ap.parse_args()
    case = next(c for c in json.loads(CASES.read_text(encoding="utf-8")) if c["day"] == a.day)
    en, cores, started = case["en"], os.cpu_count() or 4, time.time()
    done, failed = {}, []
    with open("server.log", "w", encoding="utf-8") as log:
        proc = subprocess.Popen([a.server, "-m", a.model, "-t", str(cores), "-c", "12288", "-np", "1", "--jinja", "--port", "8080"],
                                stdout=log, stderr=subprocess.STDOUT)
        try:
            wait_ready(proc)
            load_sec = round(time.time() - started)
            ways = {"short": lambda m: one_by_one(m, en),
                    "fresh": lambda m: whole(m, aid.SYSTEM_HE, en, en),
                    "edit": lambda m: whole(m, aid.SYSTEM_HE_EDIT, {"english": en, "draft": case["qwen"]}, en)}
            for name, run in ways.items():
                meter = Meter(started + BUDGET_SEC)
                try:
                    he, why = run(meter)
                except (RuntimeError, requests.RequestException) as e:
                    failed.append(f"{name}: {type(e).__name__}: {str(e)[:200]} {meter.facts()}")
                    continue
                if he is None:
                    failed.append(f"{name}: no usable answer: {why} {meter.facts()}")
                    continue
                facts = dict(meter.facts(), rejected=why, empty=empty_fields(en, he), load_sec=load_sec, cores=cores,
                             memory_gb=peak_memory_gb(proc.pid))
                done[name] = {"he": he, "facts": facts}
                # told at once: a job that is stopped later still leaves what it has
                notices(f"{a.day} {name}", json.dumps(facts, ensure_ascii=False) + "\n" + "\n".join(f"{n}: {t}" for n, t in rows(he) if t))
        except RuntimeError as e:
            failed.append(str(e))
        finally:
            proc.terminate()
    if failed:
        tail = Path("server.log").read_text(encoding="utf-8", errors="replace")[-1500:]
        notices(f"{a.day} failed", "\n".join(failed) + "\n--- server log\n" + tail)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(page(case, done) + "".join(f"- ❌ {x}\n" for x in failed))
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main())
