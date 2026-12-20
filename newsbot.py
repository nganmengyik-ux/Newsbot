"""Market-moving news alert bot for a short list of US stocks.

Runs once per call (GitHub Actions calls it every 5 minutes):
  python newsbot.py            -> fetch news, push big items to Telegram now
  python newsbot.py --digest   -> send a digest of medium items not yet sent
  python newsbot.py --dry-run  -> print instead of sending

Standard library only. Needs env vars TELEGRAM_TOKEN and TELEGRAM_CHAT_ID
(and optionally FINNHUB_KEY for extra headlines and price moves).
"""
import argparse
import csv
import datetime as dt
import email.utils
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(HERE, "state")
SEEN_PATH = os.path.join(STATE_DIR, "seen.json")
CIK_PATH = os.path.join(STATE_DIR, "ciks.json")
LOG_PATH = os.path.join(HERE, "log", "news_log.csv")
LOG_FIELDS = ["time_utc", "ticker", "score", "action", "source", "title", "url", "key"]
UA = "newsbot/1.0 (personal news alerts)"
# SEC blocks requests without a contact in the User-Agent ("Name email"). Set the
# SEC_CONTACT secret, e.g. "Jane Tan jane@example.com", or SEC filings are skipped.
SEC_UA = os.environ.get("SEC_CONTACT", "")
UTC = dt.timezone.utc


# ---------------------------------------------------------------- helpers
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def http_get(url, timeout=20):
    ua = SEC_UA if ("sec.gov" in url and SEC_UA) else UA
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def parse_date(text):
    if not text:
        return None
    text = text.strip()
    try:
        d = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        try:
            d = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return d.astimezone(UTC)


def norm_title(title):
    """Lowercase, drop ' - Publisher' suffix and punctuation, for de-duplication."""
    t = re.sub(r"\s+[-|]\s+[^-|]{2,40}$", "", title.strip())
    t = re.sub(r"[^a-z0-9 ]+", " ", t.lower())
    return " ".join(t.split())


def story_key(title):
    words = [w for w in norm_title(title).split() if len(w) > 2][:12]
    return hashlib.sha1(" ".join(sorted(words)).encode()).hexdigest()[:16]


def has_word(text, word):
    if " " in word or not word.isalnum():
        return word in text
    # Words of 5+ letters also match longer forms ("subpoena" -> "subpoenaed").
    end = "" if len(word) >= 5 else r"\b"
    return re.search(r"\b" + re.escape(word) + end, text) is not None


def title_words(title):
    return {w for w in norm_title(title).split() if len(w) > 3}


def similar(a, b):
    """Share of overlapping words between two titles (0-1)."""
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


# ---------------------------------------------------------------- sources
def parse_rss(raw, source_name):
    """Return list of dicts from RSS 2.0 or Atom bytes."""
    items = []
    root = ET.fromstring(raw)
    atom = "{http://www.w3.org/2005/Atom}"
    for it in root.iter("item"):
        src = it.find("source")
        items.append({
            "title": (it.findtext("title") or "").strip(),
            "url": (it.findtext("link") or "").strip(),
            "published": parse_date(it.findtext("pubDate")),
            "source": (src.text.strip() if src is not None and src.text else source_name),
            "summary": re.sub("<[^>]+>", " ", it.findtext("description") or ""),
        })
    for e in root.iter(atom + "entry"):
        link = e.find(atom + "link")
        items.append({
            "title": (e.findtext(atom + "title") or "").strip(),
            "url": link.get("href", "") if link is not None else "",
            "published": parse_date(e.findtext(atom + "updated") or e.findtext(atom + "published")),
            "source": source_name,
            "summary": re.sub("<[^>]+>", " ", e.findtext(atom + "summary") or ""),
        })
    return items


_GN_CACHE = {}


def google_news(query):
    if query in _GN_CACHE:  # same topic query used by two tickers
        return _GN_CACHE[query]
    q = urllib.parse.quote(f"{query} when:1d")
    url = f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
    _GN_CACHE[query] = parse_rss(http_get(url), "Google News")
    return _GN_CACHE[query]


def load_ciks(tickers):
    ciks = load_json(CIK_PATH, {})
    missing = [t for t in tickers if t not in ciks]
    if missing:
        data = json.loads(http_get("https://www.sec.gov/files/company_tickers.json"))
        for row in data.values():
            if row["ticker"] in missing:
                ciks[row["ticker"]] = str(row["cik_str"]).zfill(10)
        save_json(CIK_PATH, ciks)
    return ciks


def edgar_filings(cik):
    url = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
           f"&CIK={cik}&type=&dateb=&owner=include&count=20&output=atom")
    items = parse_rss(http_get(url), "SEC EDGAR")
    for it in items:
        # Atom titles look like "8-K - MICRON TECHNOLOGY INC (0000723125) (Filer)"
        it["form"] = it["title"].split(" - ")[0].strip()
        found = re.findall(r"\d\.\d\d", it["summary"])
        it["title"] = f"SEC {it['form']} filed" + (f" (items {', '.join(found)})" if found else "")
    return items


def nasdaq_halts():
    raw = http_get("https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts")
    items = []
    root = ET.fromstring(raw)
    for it in root.iter("item"):
        desc = it.findtext("description") or ""
        items.append({
            "title": (it.findtext("title") or "").strip(),
            "summary": re.sub("<[^>]+>", " ", desc),
            "url": "https://www.nasdaqtrader.com/trader.aspx?id=tradehalts",
            "published": parse_date(it.findtext("pubDate")),
            "source": "Nasdaq halts",
        })
    return items


def finnhub_news(ticker, key):
    today = dt.date.today()
    url = ("https://finnhub.io/api/v1/company-news?symbol=" + ticker +
           f"&from={today - dt.timedelta(days=1)}&to={today}&token={key}")
    out = []
    for a in json.loads(http_get(url)):
        out.append({
            "title": a.get("headline", ""),
            "url": a.get("url", ""),
            "published": dt.datetime.fromtimestamp(a.get("datetime", 0), UTC),
            "source": a.get("source", "Finnhub"),
            "summary": a.get("summary", ""),
        })
    return out


def finnhub_change(ticker, key):
    try:
        q = json.loads(http_get(f"https://finnhub.io/api/v1/quote?symbol={ticker}&token={key}"))
        return q.get("dp")
    except Exception:
        return None


# ---------------------------------------------------------------- scoring
def score_item(item, ticker, cfg):
    """Return (score, must_push, reason). Higher score = more likely to move price."""
    text = (item["title"] + " " + item.get("summary", "")[:300]).lower()
    title = item["title"].lower()
    src = item.get("source", "").lower()

    if item.get("kind") == "halt":
        return 10, True, "trading halt"
    if item.get("kind") == "edgar":
        form = item.get("form", "")
        if form in cfg["edgar_push_forms"]:
            return 6, True, f"SEC {form}"
        if form in cfg["edgar_digest_forms"]:
            return 3, False, f"SEC {form}"
        return 1, False, f"SEC {form}"

    if any(has_word(title, j) or j in src for j in cfg["junk_words"]):
        return 0, False, "junk"

    names = [n.lower() for n in cfg["tickers"][ticker]["names"]]
    about_company = any(n in title for n in names) or has_word(title, ticker.lower())

    score = 0
    strong = [w for w in cfg["strong_words"] if has_word(text, w)]
    big = [w for w in cfg["big_words"] if has_word(title, w)]
    if strong:
        score += 2 + min(len(strong) - 1, 2)
    if big:
        score += 3
    # A headline that reports a big price move ("soars 28%") means something big happened.
    m = re.search(r"\b(soar|surge|skyrocket|jump|spike|rall|plunge|tumble|crash|sink|slump|sank)\w*\D{0,25}?(\d+(?:\.\d+)?)\s?%", title)
    if m and float(m.group(2)) >= 7:
        score += 3
        reason = f"{m.group(1)} {m.group(2)}%"
    if about_company:
        score += 1
    else:
        score -= 1  # topic query hit that doesn't name the company
    trusted = any(t in src for t in cfg["trusted_sources"])
    if trusted:
        score += 1
    if not about_company and not trusted:
        score = min(score, cfg["push_score"] - 1)  # sector/topic news: digest only
    reason = locals().get("reason") or ", ".join((big or strong)[:3])
    return score, False, reason


# ---------------------------------------------------------------- telegram
def send_telegram(text, dry_run):
    if dry_run:
        print("---- TELEGRAM ----\n" + re.sub("<[^>]+>", "", text) + "\n")
        return True
    token = os.environ.get("TELEGRAM_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("TELEGRAM_TOKEN / TELEGRAM_CHAT_ID not set", file=sys.stderr)
        return False
    body = urllib.parse.urlencode({
        "chat_id": chat, "text": text, "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status == 200
    except Exception as e:
        print(f"telegram send failed: {e}", file=sys.stderr)
        return False


def fmt_alert(row, tz, change=None, ai=None, locked=False):
    t = dt.datetime.fromisoformat(row["time_utc"]).astimezone(tz).strftime("%H:%M SGT")
    icon = "🚨" if int(row["score"]) >= 8 else "🔴"
    move = f" · {change:+.1f}% today" if change is not None else ""
    lock = " 🔒paywall" if locked else ""
    return (f"{icon} <b>{row['ticker']}</b> {row['score']}/10 · {t}{move}\n"
            f"<b>{html.escape(re.sub(r'\s+-\s+[^-]{2,60}$', '', row['title'])[:160])}</b>\n"
            + fmt_ai(ai) +
            f"<a href=\"{html.escape(row['url'], quote=True)}\">{html.escape(row['source'][:30])}</a>{lock}")


# ---------------------------------------------------------------- AI synopsis
# Optional: set the ANTHROPIC_API_KEY secret to add a short synopsis and likely
# stock impact to each alert and digest line. Without the key the bot works as before.
AI_SYSTEM = (
    "You brief a retail stock trader in Singapore who reads on a phone. For each news item, "
    "say in plain words what happened and how it could move the named stock in the next few days. "
    "Use only the headline, summary and related headlines given; if they don't say enough, say so "
    "and set direction to unclear. Never invent numbers or facts. No buy/sell advice. "
    "Keep each field under 25 words."
)
ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "what": {"type": "string", "description": "What happened, one sentence"},
        "impact": {"type": "string", "description": "Likely effect on the stock and why, one sentence"},
        "direction": {"type": "string", "enum": ["bullish", "bearish", "mixed", "unclear"]},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
    },
    "required": ["what", "impact", "direction", "confidence"],
    "additionalProperties": False,
}
DIR_ICON = {"bullish": "📈", "bearish": "📉", "mixed": "↔️", "unclear": "❔"}


def ai_client(cfg):
    if not os.environ.get("ANTHROPIC_API_KEY") or not cfg.get("ai", {}).get("enabled", True):
        return None
    try:
        import anthropic
    except ImportError:
        print("anthropic package not installed; skipping AI synopsis", file=sys.stderr)
        return None
    return anthropic.Anthropic(timeout=60.0)


def ai_call(client, cfg, prompt, schema, max_tokens):
    """One Claude request with JSON output. Returns parsed dict, or None on any failure."""
    try:
        resp = client.messages.create(
            model=cfg["ai"]["model"],
            max_tokens=max_tokens,
            system=AI_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": cfg["ai"].get("effort", "low"),
                           "format": {"type": "json_schema", "schema": schema}},
        )
        if resp.stop_reason in ("refusal", "max_tokens"):
            print(f"AI stopped: {resp.stop_reason}", file=sys.stderr)
            return None
        text = next(b.text for b in resp.content if b.type == "text")
        return json.loads(text)
    except Exception as e:  # never let the AI step block an alert
        print(f"AI synopsis failed: {e}", file=sys.stderr)
        return None


def ticker_line(cfg, tk):
    info = cfg["tickers"][tk]
    return f"{tk} = {info['names'][0]}" + (f" ({info['about']})" if info.get("about") else "")


def ai_alert(client, cfg, row, summary, related):
    prompt = (f"Stock: {ticker_line(cfg, row['ticker'])}\n"
              f"Headline: {row['title']}\nSource: {row['source']}\n"
              f"Summary: {summary or '(none)'}\n"
              "Related headlines:\n" + ("\n".join(f"- {t}" for t in related[:6]) or "(none)"))
    return ai_call(client, cfg, prompt, ITEM_SCHEMA, 2048)


def ai_digest(client, cfg, rows):
    schema = {"type": "object", "properties": {"items": {"type": "array", "items": ITEM_SCHEMA}},
              "required": ["items"], "additionalProperties": False}
    lines = [f"{i + 1}. [{ticker_line(cfg, r['ticker'])}] {r['title']} ({r['source']})"
             for i, r in enumerate(rows)]
    prompt = ("Brief each numbered item, in the same order, one entry per item:\n" + "\n".join(lines))
    out = ai_call(client, cfg, prompt, schema, 8000)
    if not out or len(out.get("items", [])) != len(rows):
        return None
    return out["items"]


def fmt_ai(ai):
    if not ai:
        return ""
    icon = DIR_ICON.get(ai["direction"], "❔")
    return (f"📝 {html.escape(ai['what'])}\n"
            f"{icon} <b>{ai['direction'].capitalize()}</b> ({ai['confidence']}): {html.escape(ai['impact'])}\n")


def is_paywalled(cfg, source):
    s = source.lower()
    return any(p in s for p in cfg.get("paywalled_sources", []))


# ---------------------------------------------------------------- log
def read_log():
    if not os.path.exists(LOG_PATH):
        return []
    with open(LOG_PATH, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def append_log(rows):
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    new = not os.path.exists(LOG_PATH)
    with open(LOG_PATH, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)


def rewrite_log(rows):
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    with open(LOG_PATH, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS)
        w.writeheader()
        w.writerows(rows)


# ---------------------------------------------------------------- main
def in_quiet_hours(now_local, cfg):
    start, end = (dt.time.fromisoformat(x) for x in cfg["quiet_hours"])
    t = now_local.time()
    return (start <= t < end) if start < end else (t >= start or t < end)


def collect(cfg, errors):
    """Yield (ticker, item) pairs from every source; record failures in errors."""
    tickers = list(cfg["tickers"])
    out = []

    def safe(label, fn, *a):
        try:
            return fn(*a)
        except Exception as e:  # one bad source must not kill the run
            errors.append(f"{label}: {e}")
            return []

    for tk, info in cfg["tickers"].items():
        for name in info["names"]:
            for it in safe(f"google {name}", google_news, f'"{name}"'):
                out.append((tk, it))
        for q in info.get("extra_queries", []):
            for it in safe(f"google {q}", google_news, q):
                out.append((tk, it))
        key = os.environ.get("FINNHUB_KEY")
        if key:
            for it in safe(f"finnhub {tk}", finnhub_news, tk, key):
                out.append((tk, it))

    ciks = (safe("sec tickers", load_ciks, tickers) or {}) if SEC_UA else {}
    for tk in tickers:
        if tk in ciks:
            for it in safe(f"edgar {tk}", edgar_filings, ciks[tk]):
                it["kind"] = "edgar"
                it["key"] = "edgar:" + it["url"]
                out.append((tk, it))
            time.sleep(0.2)  # SEC limit is 10 req/s

    for it in safe("nasdaq halts", nasdaq_halts):
        text = (it["title"] + " " + it["summary"]).upper()
        for tk in tickers:
            if re.search(r"\b" + tk + r"\b", text):
                it = dict(it, kind="halt", title=f"Trading halt: {it['title']}")
                it["key"] = "halt:" + story_key(it["title"] + it["summary"])
                out.append((tk, it))
    return out


def run(dry_run=False):
    cfg = load_json(os.path.join(HERE, "config.json"), None)
    tz = ZoneInfo(cfg["timezone"])
    now = dt.datetime.now(UTC)
    quiet = in_quiet_hours(now.astimezone(tz), cfg)
    seen = load_json(SEEN_PATH, None)
    first_run = seen is None
    seen = seen or {}
    errors = []
    max_age = dt.timedelta(hours=cfg["max_age_hours"])

    new_rows, to_push, summaries = [], [], {}
    for tk, it in collect(cfg, errors):
        if not it["title"]:
            continue
        key = it.get("key") or "news:" + story_key(it["title"])
        seen_key = f"{tk}|{key}"
        if seen_key in seen:
            continue
        seen[seen_key] = now.isoformat()
        if it["published"] and now - it["published"] > max_age:
            continue
        score, must, reason = score_item(it, tk, cfg)
        if score <= 0 and not must:
            continue
        push = must or score >= cfg["push_score"]
        if push and quiet and score < 8:
            push = False  # asleep: only the biggest items wake you
        action = "pushed" if push else ("digest" if score >= cfg["digest_score"] else "logged")
        row = {
            "time_utc": (it["published"] or now).isoformat(timespec="seconds"),
            "ticker": tk, "score": min(score, 10), "action": action,
            "source": it.get("source", ""), "title": it["title"], "url": it["url"], "key": key,
        }
        new_rows.append(row)
        summaries[key] = re.sub(r"\s+", " ", it.get("summary", "")).strip()[:600]
        if push:
            to_push.append(row)

    if first_run:
        # First run only fills the 'seen' list so you don't get a flood of old news.
        for r in new_rows:
            r["action"] = "seed"
        to_push = []

    pushed_stories = set()
    key_env = os.environ.get("FINNHUB_KEY")
    recent_path = os.path.join(STATE_DIR, "recent_pushed.json")
    day_ago = (now - dt.timedelta(hours=24)).isoformat()
    recent = [r for r in load_json(recent_path, []) if r["t"] >= day_ago]
    client = ai_client(cfg) if to_push else None
    for row in sorted(to_push, key=lambda r: -int(r["score"])):
        story = row["key"]
        words = title_words(row["title"])
        if story in pushed_stories or any(similar(words, set(r["w"])) >= 0.5 for r in recent):
            # Same story already sent (another headline or ticker): keep it for the digest.
            row["action"] = "dup" if story in pushed_stories else "digest"
            continue
        pushed_stories.add(story)
        recent.append({"t": now.isoformat(), "w": sorted(words)})
        change = finnhub_change(row["ticker"], key_env) if key_env else None
        ai = None
        if client:
            related = [r["title"] for r in new_rows
                       if r is not row and similar(words, title_words(r["title"])) >= 0.3]
            ai = ai_alert(client, cfg, row, summaries.get(row["key"], ""), related)
        locked = is_paywalled(cfg, row["source"])
        if not send_telegram(fmt_alert(row, tz, change, ai, locked), dry_run):
            row["action"] = "digest"  # retry later in the digest

    # Forget 'seen' keys older than 3 days so the file stays small.
    cutoff = (now - dt.timedelta(days=3)).isoformat()
    seen = {k: v for k, v in seen.items() if v >= cutoff}
    if not dry_run:
        save_json(recent_path, recent)
        save_json(SEEN_PATH, seen)
        if new_rows:
            append_log(new_rows)
    print(f"{len(new_rows)} new items, {len(to_push)} pushed, quiet={quiet}, first_run={first_run}")
    for e in errors:
        print("source error:", e, file=sys.stderr)
    if errors and len(errors) > 10:
        send_telegram(f"⚠️ News bot: {len(errors)} sources failed this run. Check GitHub Actions log.", dry_run)


def digest(dry_run=False):
    cfg = load_json(os.path.join(HERE, "config.json"), None)
    tz = ZoneInfo(cfg["timezone"])
    rows = read_log()
    pending = [r for r in rows if r["action"] == "digest"]
    if not pending:
        send_telegram("🗞 News digest: nothing notable since the last digest.", dry_run)
        return
    # One entry per story, best first; at most 10 (with synopsis) or 15 lines to stay phone-sized.
    seen_keys, picked = set(), []
    for r in sorted(pending, key=lambda r: (-int(r["score"]), r["time_utc"])):
        if r["key"] in seen_keys:
            continue
        seen_keys.add(r["key"])
        picked.append(r)
    client = ai_client(cfg)
    limit = 10 if client else 15
    shown = picked[:limit]
    briefs = ai_digest(client, cfg, shown) if client else None
    lines = []
    for i, r in enumerate(shown):
        t = dt.datetime.fromisoformat(r["time_utc"]).astimezone(tz).strftime("%d %b %H:%M")
        lock = " 🔒" if is_paywalled(cfg, r["source"]) else ""
        title = re.sub(r"\s+-\s+[^-]{2,60}$", "", r["title"])[:110]
        line = (f"• <b>{r['ticker']}</b> {r['score']} · {t} · "
                f"<a href=\"{html.escape(r['url'], quote=True)}\">{html.escape(title)}</a>{lock}")
        if briefs:
            b = briefs[i]
            line += f"\n   {DIR_ICON.get(b['direction'], '❔')} {html.escape(b['impact'])}"
        lines.append(line)
    extra = len(picked) - len(shown)
    text = "🗞 <b>News digest</b>\n" + "\n".join(lines)
    if extra > 0:
        text += f"\n…and {extra} more in the log"
    if send_telegram(text, dry_run) and not dry_run:
        for r in rows:
            if r["action"] == "digest":
                r["action"] = "digested"
        rewrite_log(rows)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--digest", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    digest(a.dry_run) if a.digest else run(a.dry_run)
