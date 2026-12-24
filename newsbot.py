"""Market-moving news alert bot for a short list of US stocks.

Runs once per call (GitHub Actions calls it every 5 minutes):
  python newsbot.py            -> fetch news, push big items to Telegram now
  python newsbot.py --digest   -> send a digest of medium items not yet sent
  python newsbot.py --dry-run  -> print instead of sending
Server mode (Oracle free server, see oracle_setup.sh):
  python newsbot.py --loop     -> check every minute, send digests, save the
                                  log to GitHub every 10 min
  python newsbot.py --hello    -> send a test message
  python newsbot.py --server-check -> (GitHub) is the server alive?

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
import subprocess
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
HEALTH_PATH = os.path.join(STATE_DIR, "health.json")
SERVER_PATH = os.path.join(STATE_DIR, "server.json")
HEARTBEAT_PATH = os.path.join(STATE_DIR, "heartbeat.json")
SYNC_EVERY = 600          # server saves log/state to GitHub every 10 min
SERVER_STALE = 30 * 60    # GitHub takes over if the server is silent this long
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


# Words that describe WHAT happened. Same-story suppression only holds back a
# headline when it adds no new event word to an earlier alert, so "FDA grants
# priority review" still alerts after an earlier "trial results" alert.
GENERIC_EVENT = {"trial", "study", "data", "vaccine", "efficacy", "survival", "phase 1", "phase 2"}
EVENT_SYNONYMS = {"approval": "fda", "approves": "fda", "approved": "fda", "fda approval": "fda",
                  "fda grants": "fda", "fda accepts": "fda"}


def strip_source(title):
    """'Big news - Endpoints News' -> 'Big news' (outlet names can look like event words)."""
    return re.sub(r"\s+-\s+[^-]{2,60}$", "", title)


def event_words(title, cfg):
    t = strip_source(title).lower()
    return {EVENT_SYNONYMS.get(w, w) for w in cfg["big_words"] + cfg["strong_words"]
            if w not in GENERIC_EVENT and has_word(t, w)}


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


def _ny_session(ts, ny):
    t = dt.datetime.fromtimestamp(ts, ny)
    hm = t.hour * 60 + t.minute
    if t.weekday() >= 5:
        return t, "closed"
    if 4 * 60 <= hm < 9 * 60 + 30:
        return t, "pre"
    if 9 * 60 + 30 <= hm < 16 * 60:
        return t, "regular"
    if 16 * 60 <= hm < 20 * 60:
        return t, "post"
    return t, "overnight"


def yahoo_move(ticker):
    """Latest price move including pre-market and after-hours (Yahoo chart data, free).

    Returns a short label such as 'Pre-mkt -1.7% vs Fri close' or None if unavailable.
    Yahoo has no overnight-session (8pm-4am ET) prices, so at those times the label says
    the market is shut and shows the last after-hours trade instead.
    """
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}"
           "?interval=1m&range=1d&includePrePost=true")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; newsbot/1.0)"})
    with urllib.request.urlopen(req, timeout=15) as r:
        res = json.loads(r.read())["chart"]["result"][0]
    meta = res["meta"]
    closes = res.get("indicators", {}).get("quote", [{}])[0].get("close") or []
    stamps = res.get("timestamp") or []
    last = next(((stamps[i], c) for i in range(len(closes) - 1, -1, -1)
                 if (c := closes[i]) is not None), None)
    if not last:
        return None
    ny = ZoneInfo("America/New_York")
    ts, price = last
    when, session = _ny_session(ts, ny)
    stale = time.time() - ts > 20 * 60
    reg_price = meta.get("regularMarketPrice")
    reg_time = meta.get("regularMarketTime") or 0
    reg_day = dt.datetime.fromtimestamp(reg_time, ny).strftime("%a")
    day_pct = meta.get("regularMarketChangePercent")
    if session == "regular":
        prev = meta.get("previousClose")
        if not prev:
            return None
        pct = (price / prev - 1) * 100
        label = f"Today {pct:+.1f}%"
    elif session in ("pre", "post"):
        if not reg_price:
            return None
        pct = (price / reg_price - 1) * 100
        name = "Pre-mkt" if session == "pre" else "After-hrs"
        label = f"{name} {pct:+.1f}% vs {reg_day} close"
        if session == "post" and day_pct is not None and not stale:
            label += f" (day {day_pct:+.1f}%)"
    else:
        return None
    if stale:
        at = when.strftime("%a %-I:%M") + when.strftime("%p").lower()
        label = f"Overnight/closed, no live price · last trade {at} ET: {label}"
    return label


def finnhub_change(ticker, key):
    """Fallback (regular session only). Labels the number so it can't be read as today's move."""
    try:
        q = json.loads(http_get(f"https://finnhub.io/api/v1/quote?symbol={ticker}&token={key}"))
        dp, ts = q.get("dp"), q.get("t")
        if dp is None:
            return None
        ny = ZoneInfo("America/New_York")
        now_ny = dt.datetime.now(ny)
        if now_ny.weekday() < 5 and dt.time(9, 30) <= now_ny.time() < dt.time(16, 0):
            return f"Today {dp:+.1f}%"
        day = dt.datetime.fromtimestamp(ts, ny).strftime("%a") if ts else "Last"
        return f"Market shut · {day} regular session {dp:+.1f}%"
    except Exception:
        return None


def price_move(ticker):
    try:
        label = yahoo_move(ticker)
        if label:
            return label
    except Exception as e:
        print(f"yahoo price failed for {ticker}: {e}", file=sys.stderr)
    key = os.environ.get("FINNHUB_KEY")
    return finnhub_change(ticker, key) if key else None


# ---------------------------------------------------------------- scoring
def score_item(item, ticker, cfg):
    """Return (score, must_push, reason). Higher score = more likely to move price."""
    full_title = item["title"].lower()
    title = strip_source(item["title"]).lower()
    text = (title + " " + item.get("summary", "")[:300]).lower()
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

    if any(has_word(full_title, j) or j in src for j in cfg["junk_words"]):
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
    move = f"📊 {html.escape(change)}\n" if change else ""
    lock = " 🔒paywall" if locked else ""
    return (f"{icon} <b>{row['ticker']}</b> {row['score']}/10 · {t}\n" + move +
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


LOG_KEEP_DAYS = 35  # older rows move to log/archive/news_log_YYYY-MM.csv


def rotate_log():
    """Keep news_log.csv to ~5 weeks so it stays small (GitHub refuses files over
    100 MB). Older rows are kept in one archive file per month."""
    rows = read_log()
    if not rows:
        return
    cutoff = (dt.datetime.now(UTC) - dt.timedelta(days=LOG_KEEP_DAYS)).isoformat()
    movable = [r["time_utc"] for r in rows if r["action"] != "digest"]
    if not movable or min(movable) >= (dt.datetime.fromisoformat(cutoff)
                                       - dt.timedelta(days=1)).isoformat():
        return  # move old rows about once a day, not every run
    keep, old = [], {}
    for r in rows:
        if r["time_utc"] < cutoff and r["action"] != "digest":
            old.setdefault(r["time_utc"][:7], []).append(r)
        else:
            keep.append(r)
    arch = os.path.join(os.path.dirname(LOG_PATH), "archive")
    os.makedirs(arch, exist_ok=True)
    for month, rs in sorted(old.items()):
        path = os.path.join(arch, f"news_log_{month}.csv")
        new = not os.path.exists(path)
        with open(path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=LOG_FIELDS)
            if new:
                w.writeheader()
            w.writerows(rs)
    rewrite_log(keep)


# ---------------------------------------------------------------- main
def in_quiet_hours(now_local, cfg):
    start, end = (dt.time.fromisoformat(x) for x in cfg["quiet_hours"])
    t = now_local.time()
    return (start <= t < end) if start < end else (t >= start or t < end)


STATS = {"tries": 0}


def collect(cfg, errors):
    """Yield (ticker, item) pairs from every source; record failures in errors."""
    tickers = list(cfg["tickers"])
    out = []

    def safe(label, fn, *a):
        STATS["tries"] += 1
        try:
            return fn(*a)
        except Exception as e:  # one bad source must not kill the run
            errors.append(f"{label}: {e}")
            return []

    # Server mode runs every minute. Spread the Google News queries so company
    # names run every 2 minutes and the extra queries every 10, which keeps the
    # request rate polite. On GitHub (no tick) every query runs every time.
    tick = os.environ.get("NEWSBOT_TICK")

    def due(n, every):
        return tick is None or int(tick) % every == n % every

    n = 0
    for tk, info in cfg["tickers"].items():
        for name in info["names"]:
            if due(n, 2):
                for it in safe(f"google {name}", google_news, f'"{name}"'):
                    out.append((tk, it))
            n += 1
        for q in info.get("extra_queries", []):
            if due(n, 10):
                for it in safe(f"google {q}", google_news, q):
                    out.append((tk, it))
            n += 1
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
    window = (now - dt.timedelta(hours=12)).isoformat()  # same-story memory: 12 h
    two_h_ago = (now - dt.timedelta(hours=2)).isoformat()
    recent = [r for r in load_json(recent_path, []) if r["t"] >= window]
    client = ai_client(cfg) if to_push else None
    for row in sorted(to_push, key=lambda r: -int(r["score"])):
        story = row["key"]
        words = title_words(strip_source(row["title"]))
        events = event_words(row["title"], cfg)

        def same_story(r):
            # Similar headline that adds no new event word...
            if similar(words, set(r["w"])) >= 0.5 and events <= set(r.get("e", [])):
                return True
            # ...or the same stock, same kind of event, alerted in the last 2 hours.
            return (r.get("tk") == row["ticker"] and r["t"] >= two_h_ago
                    and bool(events & set(r.get("e", []))))

        if story in pushed_stories or any(same_story(r) for r in recent):
            # Same story already sent (another headline or ticker): keep it for the digest.
            row["action"] = "dup" if story in pushed_stories else "digest"
            continue
        pushed_stories.add(story)
        recent.append({"t": now.isoformat(), "w": sorted(words), "e": sorted(events), "tk": row["ticker"]})
        change = price_move(row["ticker"])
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
        rotate_log()
    print(f"{len(new_rows)} new items, {len(to_push)} pushed, quiet={quiet}, first_run={first_run}")
    for e in errors:
        print("source error:", e, file=sys.stderr)
    # Warn (at most every 12 h) when most sources keep failing for a while,
    # e.g. a site started blocking the bot. One bad run is ignored.
    health = load_json(HEALTH_PATH, {})
    failing = STATS["tries"] > 0 and len(errors) * 2 >= STATS["tries"]
    health["fail_streak"] = health.get("fail_streak", 0) + 1 if failing else 0
    if health["fail_streak"] >= 15 and time.time() - health.get("warned_unix", 0) > 12 * 3600:
        first = errors[0][:150] if errors else ""
        if send_telegram(f"⚠️ News bot: most news sources have failed for {health['fail_streak']} "
                         f"runs in a row. First error: {html.escape(first)}", dry_run):
            health["warned_unix"] = int(time.time())
    if not dry_run:
        save_json(HEALTH_PATH, health)


def digest(dry_run=False):
    cfg = load_json(os.path.join(HERE, "config.json"), None)
    tz = ZoneInfo(cfg["timezone"])
    rows = read_log()
    pending = [r for r in rows if r["action"] == "digest"]
    if not pending:
        if send_telegram("🗞 News digest: nothing notable since the last digest.", dry_run) and not dry_run:
            mark_digest_sent()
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
        mark_digest_sent()


# ---------------------------------------------------------------- server mode
def mark_digest_sent():
    st = load_json(SERVER_PATH, {})
    st["last_digest_utc"] = dt.datetime.now(UTC).isoformat(timespec="seconds")
    save_json(SERVER_PATH, st)


def digest_due(cfg, now):
    """True when a digest time has passed since the last digest (within 3 h of it)."""
    tz = ZoneInfo(cfg["timezone"])
    last = load_json(SERVER_PATH, {}).get("last_digest_utc")
    if not last:
        mark_digest_sent()  # first start: wait for the next digest time
        return False
    last = dt.datetime.fromisoformat(last)
    today = now.astimezone(tz).date()
    for day in (today - dt.timedelta(days=1), today):
        for hhmm in cfg.get("digest_times", ["08:27", "21:27"]):
            slot = dt.datetime.combine(day, dt.time.fromisoformat(hhmm), tz)
            if slot <= now < slot + dt.timedelta(hours=3) and last < slot:
                return True
    return False


def git(*args, timeout=120):
    try:
        r = subprocess.run(["git", "-C", HERE, *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "git timed out"
    return r.returncode == 0, (r.stdout + r.stderr).strip()


def git_sync(prefer):
    """Save log/state to GitHub. On clashes keep 'ours' (this server) or 'theirs' (GitHub)."""
    save_json(HEARTBEAT_PATH, {"unix": int(time.time()),
                               "utc": dt.datetime.now(UTC).isoformat(timespec="seconds")})
    git("add", "state", "log")
    if not git("diff", "--cached", "--quiet")[0]:
        git("commit", "-q", "-m", "newsbot server: update log")
    ok, out = git("fetch", "-q", "origin")
    if not ok:
        return False, "fetch: " + out
    ok, out = git("merge", "-q", "--no-edit", "-X", prefer, "@{u}")
    if not ok:
        git("merge", "--abort")
        return False, "merge: " + out
    ok, out = git("push", "-q", "origin", "HEAD")
    return ok, "" if ok else "push: " + out


def loop(dry_run=False):
    """Server mode: check news every minute until newsbot.py changes on GitHub."""
    me = os.path.join(HERE, "newsbot.py")

    def code_hash():
        with open(me, "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()

    start_code = code_hash()
    extra = ["--dry-run"] if dry_run else []
    git("merge", "--abort")              # tidy up if we crashed mid-merge
    ok, msg = git_sync("theirs")         # after downtime GitHub's copy is the newer one
    print("server started; first sync", "ok" if ok else "FAILED " + msg, flush=True)
    last_sync, fails, warned = time.time(), (0 if ok else 1), 0.0
    while True:
        try:
            env = dict(os.environ, NEWSBOT_TICK=str(int(time.time() // 60)))
            subprocess.run([sys.executable, me, *extra], env=env, timeout=240)
            brk = os.path.join(HERE, "breakouts.py")   # market-wide breakout scan
            if os.path.exists(brk):
                subprocess.run([sys.executable, brk, *extra], env=env, timeout=170)
            cfg = load_json(os.path.join(HERE, "config.json"), None)
            if cfg and digest_due(cfg, dt.datetime.now(UTC)):
                subprocess.run([sys.executable, me, "--digest", *extra], env=env, timeout=240)
            if time.time() - last_sync >= SYNC_EVERY:
                ok, msg = git_sync("ours")
                last_sync = time.time()
                if ok:
                    fails = 0
                else:
                    fails += 1
                    print("sync failed:", msg, flush=True)
                    if fails >= 3 and time.time() - warned > 12 * 3600:
                        send_telegram("⚠️ News bot server can't save its log to GitHub "
                                      "(GitHub token expired?). Alerts still work.", dry_run)
                        warned = time.time()
                if code_hash() != start_code:
                    print("newsbot.py changed on GitHub; restarting with the new code", flush=True)
                    return
        except subprocess.TimeoutExpired:
            print("a run took over 4 minutes and was stopped", flush=True)
        except Exception as e:  # keep the server alive whatever happens
            print("loop error:", repr(e), flush=True)
        pause()


def pause():
    time.sleep(max(1.0, 62 - time.time() % 60))  # until the next minute, 2 s past


def hello():
    ok = send_telegram("✅ News bot server connected. It now checks news every minute.", False)
    print("Telegram test message sent." if ok else "Telegram test message FAILED.")
    sys.exit(0 if ok else 1)


def server_check():
    """GitHub Actions: is the Oracle server alive? Warns once (per 6 h) if it went silent."""
    hb = load_json(HEARTBEAT_PATH, None)
    alive = False
    if hb is None:
        print("No server set up: GitHub runs the bot.")
    else:
        age = time.time() - hb["unix"]
        alive = age < SERVER_STALE
        print(f"Server last saved {age / 60:.0f} min ago -> {'alive' if alive else 'SILENT'}")
        st = load_json(SERVER_PATH, {})
        if not alive and time.time() - st.get("down_warned_unix", 0) > 6 * 3600:
            if send_telegram(f"⚠️ News bot server silent for {age / 60:.0f} min. GitHub backup is "
                             "checking news (5-15 min delay) until it's back.", False):
                st["down_warned_unix"] = int(time.time())
                save_json(SERVER_PATH, st)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"alive={'true' if alive else 'false'}\n")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--digest", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--hello", action="store_true")
    ap.add_argument("--server-check", action="store_true")
    a = ap.parse_args()
    if a.loop:
        loop(a.dry_run)
    elif a.hello:
        hello()
    elif a.server_check:
        server_check()
    elif a.digest:
        digest(a.dry_run)
    else:
        run(a.dry_run)
