#!/usr/bin/env python3
"""Market-wide breakout scanner: tells you when ANY US stock is up 7%+ on news.

Runs after the news check (GitHub every 5 min, or every minute on the server).

How it works
  1. Universe: every Nasdaq/NYSE-listed common stock (official Nasdaq Trader lists),
     no ETFs, warrants, units, rights or preferreds. Refreshed once a day.
  2. Prices: Alpaca market data (free account). All-market snapshots on the
     15-minute-delayed consolidated feed (covers pre-market, after-hours and the
     overnight session), plus Alpaca's real-time IEX feed during regular hours.
     If Yahoo answers, the alert also shows the live price.
  3. Filters: price >= $5, >= $10M traded the previous day, market cap >= $1B (Finnhub),
     and in pre-market/after-hours/overnight >= $1M traded this session, so a few
     thin prints can't trigger it.
  4. News: headlines from the last 24 h (Finnhub, Google News, Alpaca). Claude says
     whether one of them is company-specific news that explains the move.
  5. Alert at +7%, then a short update at +20% and +50%. Moves with no clear news
     are logged, re-checked every 15 min for 3 h, and only sent if news turns up.

Every candidate goes to log/breakouts.csv so the results can be checked later.

Secrets (GitHub) or ~/.newsbot.env (server): ALPACA_KEY_ID, ALPACA_SECRET_KEY,
plus the news bot's TELEGRAM_*, FINNHUB_KEY and ANTHROPIC_API_KEY.

    python breakouts.py             # one scan
    python breakouts.py --dry-run   # print alerts instead of sending them
"""
import argparse
import csv
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import newsbot as nb

NY = ZoneInfo("America/New_York")
UTC = dt.timezone.utc
STATE_PATH = os.path.join(nb.STATE_DIR, "breakouts.json")
UNIVERSE_PATH = os.path.join(nb.STATE_DIR, "universe.json")
CAPS_PATH = os.path.join(nb.STATE_DIR, "caps.json")
LOG_PATH = os.path.join(nb.HERE, "log", "breakouts.csv")
LOG_FIELDS = ["time_utc", "ticker", "name", "session", "ref_close", "price", "move_pct", "milestone",
              "data", "session_dollar_vol", "prev_dollar_vol", "mcap_musd", "catalyst",
              "company_specific", "pushed", "reason", "headline", "url"]
ALPACA = "https://data.alpaca.markets"
SYMBOL_LISTS = ["https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt",
                "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"]
DEFAULTS = {
    "enabled": True,
    "milestones": [7, 20, 50],
    "min_price": 5,
    "min_prev_dollar_volume": 10_000_000,
    "min_market_cap_musd": 1000,
    "min_session_dollar_volume": 1_000_000,
    "max_pushes_per_day": 12,
    "max_new_per_run": 15,
    "news_hours": 24,
    "recheck_minutes": 15,
    "recheck_hours": 3,
    "silent_in_quiet_hours": True,
    "time_budget_seconds": 150,
}
CATALYSTS = ["trial_results", "fda", "earnings", "guidance", "merger_acquisition",
             "contract_or_partnership", "analyst_rating", "offering_or_dilution", "index_inclusion",
             "legal_or_regulatory", "sector_or_market_move", "other_company_news", "none"]
CAT_LABEL = {"trial_results": "🧪 Trial results", "fda": "💊 FDA / regulator", "earnings": "📊 Earnings",
             "guidance": "📈 Guidance", "merger_acquisition": "🤝 Takeover / merger",
             "contract_or_partnership": "📝 Contract / partnership", "analyst_rating": "🏦 Analyst call",
             "offering_or_dilution": "💵 Share offering", "index_inclusion": "📋 Index change",
             "legal_or_regulatory": "⚖️ Legal / policy", "sector_or_market_move": "🌊 Sector move",
             "other_company_news": "📰 Company news", "none": "❔ No clear news"}
SESSION_NAME = {"pre": "pre-market", "regular": "regular hours", "post": "after-hours",
                "overnight": "overnight", "closed": "closed"}


# ---------------------------------------------------------------- data
def alpaca_get(path, **params):
    """GET from Alpaca market data. Keys come from env; in the Claude sandbox a proxy adds them."""
    key, secret = os.environ.get("ALPACA_KEY_ID"), os.environ.get("ALPACA_SECRET_KEY")
    headers = {"Accept": "application/json", "User-Agent": nb.UA}
    if key and secret:
        headers.update({"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})
    url = ALPACA + path + "?" + urllib.parse.urlencode(params)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            raise RuntimeError(f"Alpaca {path}: HTTP {e.code} {e.read()[:150]!r}") from None
    raise RuntimeError(f"Alpaca {path}: rate limited")


SUFFIX = re.compile(r",?\s+(Inc\.?|Incorporated|Corporation|Corp\.?|Company|Co\.?|Holdings?|Group|"
                    r"Ltd\.?|Limited|plc|PLC|N\.V\.|S\.A\.|SE|AG|L\.P\.|LP|PBC|Trust)\s*$")


def clean_name(name):
    """'Moderna, Inc. - Common Stock' -> 'Moderna'; 'Energy Fuels Inc Ordinary Shares (Canada)' -> 'Energy Fuels'."""
    n = name.split(" - ")[0]
    n = re.split(r"\s+(?:Class [A-Z]\b|Common\b|Ordinary\b|American Depositary\b|Depositary\b|Shares?\b|"
                 r"Sponsored\b|Subordinate\b|Voting\b)", n)[0]
    for _ in range(2):
        n = SUFFIX.sub("", n).strip(" ,")
    return n or name


BAD_NAME = re.compile(r"\b(warrants?|units?|rights?|preferred|notes? due|debentures?|subordinated|"
                      r"depositary shares,? each representing a 1/|acquisition corp)\b|%", re.I)


def parse_symbol_lists(texts):
    syms = {}
    for text in texts:
        lines = text.splitlines()
        if not lines:
            continue
        head = lines[0].split("|")
        col = {h: i for i, h in enumerate(head)}
        sym_col = col.get("Symbol", col.get("ACT Symbol", 0))
        for line in lines[1:]:
            p = line.split("|")
            if len(p) < len(head) or line.startswith("File Creation"):
                continue
            s, name = p[sym_col], p[col["Security Name"]]
            if p[col["ETF"]] == "Y" or p[col["Test Issue"]] == "Y":
                continue
            if "Financial Status" in col and p[col["Financial Status"]] in ("Q", "E"):
                continue  # bankrupt / delinquent
            if not re.fullmatch(r"[A-Z]{1,5}", s) or BAD_NAME.search(name):
                continue
            syms[s] = clean_name(name)
    return syms


def load_universe(today):
    u = nb.load_json(UNIVERSE_PATH, {})
    if u.get("date") == today and len(u.get("symbols", {})) > 1000:
        return u["symbols"]
    texts = [nb.http_get(url, timeout=30).decode("utf-8", "replace") for url in SYMBOL_LISTS]
    syms = parse_symbol_lists(texts)
    if len(syms) < 1000:
        if u.get("symbols"):
            return u["symbols"]  # keep yesterday's list rather than a broken one
        raise RuntimeError(f"symbol lists look broken ({len(syms)} symbols)")
    nb.save_json(UNIVERSE_PATH, {"date": today, "symbols": syms})
    return syms


def snapshots(symbols, feed, chunk=1500):
    out = {}
    for i in range(0, len(symbols), chunk):
        part = symbols[i:i + chunk]
        out.update(alpaca_get("/v2/stocks/snapshots", symbols=",".join(part), feed=feed))
    return out


def minute_bars(symbols, start, end):
    out, token = {}, None
    while True:
        p = dict(symbols=",".join(symbols), timeframe="1Min", start=iso(start), end=iso(end),
                 feed="sip", limit=10000)
        if token:
            p["page_token"] = token
        d = alpaca_get("/v2/stocks/bars", **p)
        for s, bars in d.get("bars", {}).items():
            out.setdefault(s, []).extend(bars)
        token = d.get("next_page_token")
        if not token:
            return out


def alpaca_news(sym, start):
    try:
        d = alpaca_get("/v1beta1/news", symbols=sym, start=iso(start), limit=20, sort="desc")
    except Exception as e:
        print(f"alpaca news {sym}: {e}", file=sys.stderr)
        return []
    return [{"title": n.get("headline", ""), "url": n.get("url", ""), "source": n.get("source", "Alpaca"),
             "summary": n.get("summary", ""), "published": parse_ts(n.get("created_at"))}
            for n in d.get("news", [])]


def finnhub_profile(sym, key, caps):
    """Market cap in $M (cached 7 days). None if unknown."""
    c = caps.get(sym)
    if c and time.time() - c.get("t", 0) < 7 * 86400:
        return c
    try:
        p = json.loads(nb.http_get(f"https://finnhub.io/api/v1/stock/profile2?symbol={sym}&token={key}"))
    except Exception as e:
        print(f"finnhub profile {sym}: {e}", file=sys.stderr)
        return None
    c = {"t": int(time.time()), "cap": p.get("marketCapitalization"), "industry": p.get("finnhubIndustry", "")}
    caps[sym] = c
    return c


def yahoo_last(sym):
    """(price, unix time) of the latest trade incl. pre/after-hours, or None."""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}"
           "?interval=1m&range=1d&includePrePost=true")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; newsbot/1.0)"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            res = json.loads(r.read())["chart"]["result"][0]
    except Exception:
        return None
    closes = (res.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
    stamps = res.get("timestamp") or []
    for i in range(min(len(closes), len(stamps)) - 1, -1, -1):
        if closes[i] is not None:
            return closes[i], stamps[i]
    return None


# ---------------------------------------------------------------- time helpers
def iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s):
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def session_of(t_ny):
    if t_ny.weekday() >= 5 and not (t_ny.weekday() == 6 and t_ny.hour >= 20):
        return "closed"
    m = t_ny.hour * 60 + t_ny.minute
    if 240 <= m < 570:
        return "pre"
    if 570 <= m < 960:
        return "regular"
    if 960 <= m < 1200:
        return "post"
    return "overnight"


def session_start(t_ny, sess):
    d = t_ny.replace(second=0, microsecond=0)
    if sess == "pre":
        return d.replace(hour=4, minute=0)
    if sess == "regular":
        return d.replace(hour=9, minute=30)
    if sess == "post":
        return d.replace(hour=16, minute=0)
    if t_ny.hour >= 20:
        return d.replace(hour=20, minute=0)
    return (d - dt.timedelta(days=1)).replace(hour=20, minute=0)


def bar_date(bar):
    t = parse_ts(bar.get("t"))
    return t.astimezone(NY).date() if t else None


def reference(snap, now_ny):
    """(previous close, previous day's $ volume, its date) for the move being measured."""
    db, pdb = snap.get("dailyBar"), snap.get("prevDailyBar")
    if not db:
        return None
    if bar_date(db) == now_ny.date() and now_ny.time() < dt.time(16, 0):
        ref = pdb          # today's regular session is under way (or only pre-market so far)
    else:
        ref = db           # pre-market / after-hours / overnight: last completed day
    if not ref or not ref.get("c"):
        return None
    return ref["c"], ref["c"] * ref.get("v", 0), bar_date(ref)


# ---------------------------------------------------------------- AI
BRK_SYSTEM = (
    "You help a retail trader in Singapore spot stocks breaking out on news. A stock has just "
    "jumped. From the numbered headlines (newest first, with times), pick the one that best explains "
    "the jump, or 0 if none does. Prefer news published after the previous close. "
    "company_specific is true only for new, material news about this company itself: trial results, "
    "FDA or other regulator decisions, earnings, guidance, takeover or merger, a major contract or "
    "partnership, an analyst rating change, index inclusion, a legal ruling. It is false for: headlines "
    "that only report the price move ('shares up 12%', 'stock jumps - here's why', 'what's next') "
    "unless they state the cause; chart or price-level commentary; company profiles and explainers; "
    "insider filings; sector, commodity or market moves; news about another company with a similar "
    "name; and news that is days old. Use only what the headlines say; never invent numbers. "
    "No buy/sell advice. Keep each text field under 25 words."
)
BRK_SCHEMA = {
    "type": "object",
    "properties": {
        "news_index": {"type": "integer", "description": "Headline number that explains the move, 0 if none"},
        "catalyst": {"type": "string", "enum": CATALYSTS},
        "company_specific": {"type": "boolean"},
        "what": {"type": "string", "description": "What happened, one sentence"},
        "why": {"type": "string", "description": "Why it could matter for the stock, one sentence"},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
    },
    "required": ["news_index", "catalyst", "company_specific", "what", "why", "confidence"],
    "additionalProperties": False,
}


def ai_explain(client, cfg, c, heads, ref_time_txt):
    lines = []
    for i, h in enumerate(heads, 1):
        when = h["published"].astimezone(NY).strftime("%a %H:%M ET") if h.get("published") else "time?"
        summ = re.sub(r"\s+", " ", h.get("summary") or "")[:200]
        lines.append(f"{i}. [{when}, {h['source']}] {h['title']}" + (f" | {summ}" if summ else ""))
    prompt = (f"Stock: {c['sym']} = {c['name']}" + (f" ({c['industry']})" if c.get("industry") else "") +
              f"\nMove: {c['move']:+.1f}% vs previous close, in the {SESSION_NAME[c['session']]} session"
              f"\nPrevious close: {ref_time_txt}\nHeadlines:\n" + "\n".join(lines))
    try:
        resp = client.messages.create(
            model=cfg["ai"]["model"], max_tokens=2048, system=BRK_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": cfg["ai"].get("effort", "low"),
                           "format": {"type": "json_schema", "schema": BRK_SCHEMA}})
        if resp.stop_reason in ("refusal", "max_tokens"):
            return None
        out = json.loads(next(b.text for b in resp.content if b.type == "text"))
        if not 0 <= out["news_index"] <= len(heads):
            out["news_index"] = 0
        return out
    except Exception as e:
        print(f"AI explain failed for {c['sym']}: {e}", file=sys.stderr)
        return None


# ---------------------------------------------------------------- news
# Headlines that say nothing about the cause: price-level chatter, explainers, recaps.
NOISE = re.compile(r"here'?s why|what'?s next|shares moved|pivot|support level|\bsupport\b.*\$|resistance|"
                   r"tokenized|largest compan|\bytd\b|year[- ]to[- ]date|stock forecast|price prediction|"
                   r"should you buy|is it too late|how .* makes money|business model|stock analysis$", re.I)


def gather_news(c, since, finnhub_key, until=None):
    heads, seen = [], set()

    def add(items):
        for it in items:
            t = it.get("published")
            if not it.get("title") or (t and (t < since or (until and t > until))):
                continue
            if NOISE.search(nb.strip_source(it["title"])):
                continue
            k = nb.norm_title(nb.strip_source(it["title"]))[:80]
            if k in seen:
                continue
            seen.add(k)
            heads.append(it)

    if finnhub_key:
        try:
            add(nb.finnhub_news(c["sym"], finnhub_key))
        except Exception as e:
            print(f"finnhub news {c['sym']}: {e}", file=sys.stderr)
    q = f'"{c["name"]}"' + (f' {c["sym"]}' if len(c["name"]) <= 5 else "")  # short names are ambiguous
    try:
        add(nb.google_news(q))
    except Exception as e:
        print(f"google news {c['name']}: {e}", file=sys.stderr)
    add(alpaca_news(c["sym"], since))
    far = dt.datetime(1970, 1, 1, tzinfo=UTC)
    heads.sort(key=lambda h: h.get("published") or far, reverse=True)
    return heads[:20]


# ---------------------------------------------------------------- output
def send(text, dry_run, silent):
    if dry_run:
        print(("---- TELEGRAM (silent) ----\n" if silent else "---- TELEGRAM ----\n") +
              re.sub("<[^>]+>", "", text) + "\n")
        return True
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("TELEGRAM_TOKEN / TELEGRAM_CHAT_ID not set", file=sys.stderr)
        return False
    body = urllib.parse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true",
                                   "disable_notification": "true" if silent else "false"}).encode()
    try:
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body)
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status == 200
    except Exception as e:
        print(f"telegram send failed: {e}", file=sys.stderr)
        return False


def money(x):
    if x is None:
        return "?"
    if x >= 1e9:
        return f"${x / 1e9:.1f}B"
    if x >= 1e6:
        return f"${x / 1e6:.0f}M" if x >= 1e7 else f"${x / 1e6:.1f}M"
    return f"${x / 1e3:.0f}K"


def fmt_alert(c, tz, ai, head):
    now_local = c["now"].astimezone(tz)
    day = c["ref_date"].strftime("%a") if c.get("ref_date") else "prev"
    lines = [f"🚀 <b>{c['sym']} {c['move']:+.1f}%</b> {SESSION_NAME[c['session']]} · ${c['price']:.2f} · "
             f"{now_local:%H:%M} SGT",
             f"<b>{html.escape(c['name'])}</b>" + (f" · mkt cap {money(c['cap'] * 1e6)}" if c.get("cap") else "")]
    if head:
        lines.append(f"📰 <b>{html.escape(nb.strip_source(head['title'])[:170])}</b>")
    if ai:
        lines.append(f"{CAT_LABEL.get(ai['catalyst'], '📰 News')} · {html.escape(ai['what'])}")
        lines.append(f"💡 {html.escape(ai['why'])}")
    stats = [f"{c['move']:+.1f}% vs {day} close ${c['ref']:.2f}"]
    if c.get("sess_move") is not None:
        stats.append(f"{c['sess_move']:+.1f}% this session")
    lines.append("📊 " + " · ".join(stats))
    if c.get("sess_dv"):
        rel = c["sess_dv"] / c["prev_dv"] if c.get("prev_dv") else 0
        lines.append(f"🔥 {money(c['sess_dv'])} traded this session" +
                     (f" ({rel:.1f}× a normal day)" if rel >= 0.3 else ""))
    lines.append("⏱ " + c["data_note"])
    if head and head.get("url"):
        lines.append(f"<a href=\"{html.escape(head['url'], quote=True)}\">{html.escape(head['source'][:30])}</a>")
    return "\n".join(lines)


def fmt_update(c, tz, first):
    now_local = c["now"].astimezone(tz)
    since = ""
    if first:
        since = f" (alerted at {first['move']:+.0f}%, ${first['price']:.2f})"
    return (f"🚀🚀 <b>{c['sym']} now {c['move']:+.1f}%</b> {SESSION_NAME[c['session']]} · ${c['price']:.2f} · "
            f"{now_local:%H:%M} SGT{since}\n⏱ {c['data_note']}")


def mark_pending(pending, sym, c, row, log_rows, now_ts, why):
    """Remember a move with no alert yet; log it the first time only."""
    p = pending.get(sym)
    if not p:
        log_rows.append(row)
        p = pending[sym] = {"first": int(now_ts), "move": c["move"]}
    p["last"], p["why"] = int(now_ts), why


def append_log(rows):
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    new = not os.path.exists(LOG_PATH)
    with open(LOG_PATH, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


# ---------------------------------------------------------------- scan
def find_candidates(cfg, b, universe, now):
    """Return candidates (dicts) sorted by move, from the all-market snapshots."""
    now_ny = now.astimezone(NY)
    syms = sorted(universe)
    delayed = snapshots(syms, "delayed_sip")
    live = {}
    if session_of(now_ny) == "regular":
        try:
            live = snapshots(syms, "iex")
        except Exception as e:
            print(f"IEX snapshots failed: {e}", file=sys.stderr)
    top = b["milestones"][0]
    out = []
    for s, snap in delayed.items():
        r = reference(snap, now_ny)
        lt = snap.get("latestTrade") or {}
        if not r or not lt.get("p"):
            continue
        ref, prev_dv, ref_date = r
        if ref < b["min_price"] or prev_dv < b["min_prev_dollar_volume"]:
            continue
        price, t = lt["p"], parse_ts(lt.get("t"))
        note = "price 15 min delayed"
        lv = (live.get(s) or {}).get("latestTrade") or {}
        lt_live = parse_ts(lv.get("t"))
        if lv.get("p") and lt_live and (now - lt_live).total_seconds() < 300 and (not t or lt_live > t):
            price, t, note = lv["p"], lt_live, "live price (IEX)"
        if not t or (now - t).total_seconds() > 45 * 60:
            continue  # nothing traded lately (weekend, holiday, halted)
        move = (price / ref - 1) * 100
        if move < top:
            continue
        sess = session_of(t.astimezone(NY))
        if sess == "closed":
            continue
        db = snap.get("dailyBar") or {}
        out.append({"sym": s, "name": universe[s], "ref": ref, "ref_date": ref_date, "prev_dv": prev_dv,
                    "price": price, "t": t, "move": move, "session": sess, "data_note": note,
                    "rth_open": db.get("o") if bar_date(db) == now_ny.date() else None})
    out.sort(key=lambda c: -c["move"])
    return out


def run(dry_run=False, now=None):
    """One scan. `now` can be set to replay a past moment (tests)."""
    t_start = time.time()
    cfg = nb.load_json(os.path.join(nb.HERE, "config.json"), None)
    b = dict(DEFAULTS, **cfg.get("breakouts", {}))
    if not b["enabled"]:
        print("breakout scanner disabled in config.json")
        return
    if not (os.environ.get("ALPACA_KEY_ID") and os.environ.get("ALPACA_SECRET_KEY")) \
            and not os.environ.get("ALPACA_PROXY_AUTH"):
        print("ALPACA_KEY_ID / ALPACA_SECRET_KEY not set: breakout scanner skipped")
        return
    tz = ZoneInfo(cfg["timezone"])
    now = now or dt.datetime.now(UTC)
    now_ts = now.timestamp()
    now_ny = now.astimezone(NY)
    if session_of(now_ny) == "closed":
        print("US market closed (weekend)")
        return
    st = nb.load_json(STATE_PATH, {})
    alerts = st.setdefault("alerts", {})      # sym -> {"7": {...}, "20": {...}}
    pending = st.setdefault("pending", {})    # sym -> {"first": unix, "last": unix, "move": pct}
    pushes = st.setdefault("pushes", {})      # NY date -> count
    today = now_ny.date().isoformat()
    # forget old entries
    for sym in list(alerts):
        alerts[sym] = {m: a for m, a in alerts[sym].items() if now_ts - a["unix"] < 20 * 3600}
        if not alerts[sym]:
            del alerts[sym]
    for sym in list(pending):
        if now_ts - pending[sym]["first"] > b["recheck_hours"] * 3600:
            del pending[sym]
    for d in list(pushes):
        if d < (now_ny.date() - dt.timedelta(days=3)).isoformat():
            del pushes[d]

    try:
        universe = load_universe(today)
        cands = find_candidates(cfg, b, universe, now)
    except Exception as e:
        print(f"breakout scan failed: {e}", file=sys.stderr)
        st["last_error"] = f"{iso(now)} {e}"[:300]
        nb.save_json(STATE_PATH, st)
        return
    st.pop("last_error", None)
    print(f"{len(universe)} stocks scanned, {len(cands)} up {b['milestones'][0]}%+ that pass price/volume")

    # which milestone is new for each candidate?
    work = []
    for c in cands:
        reached = [m for m in b["milestones"] if c["move"] >= m]
        done = alerts.get(c["sym"], {})
        new = [m for m in reached if str(m) not in done]
        if not new:
            continue
        p = pending.get(c["sym"])
        wait = 0 if p and p.get("why") == "thin" else b["recheck_minutes"] * 60
        if str(b["milestones"][0]) not in done and p and now_ts - p["last"] < wait:
            continue  # no news last time; wait before asking again
        c["milestone"] = max(new)
        work.append(c)
    work = work[:b["max_new_per_run"]]
    if not work:
        nb.save_json(STATE_PATH, st)
        return

    # session volume and session move from 1-minute bars (15 min delayed)
    try:
        starts = {c["sym"]: session_start(c["t"].astimezone(NY), c["session"]) for c in work}
        end = now - dt.timedelta(minutes=15, seconds=5)   # free plan: nothing newer than 15 min
        begin = min(starts.values())
        bars = minute_bars([c["sym"] for c in work], begin, end) if begin < end else {}
    except Exception as e:
        print(f"minute bars failed: {e}", file=sys.stderr)
        bars = {}
    for c in work:
        sb = [x for x in bars.get(c["sym"], []) if parse_ts(x["t"]) >= starts[c["sym"]]]
        c["sess_dv"] = sum(x["v"] * x.get("vw", x["c"]) for x in sb) if sb else 0
        first = sb[0]["o"] if sb else (c["rth_open"] if c["session"] == "regular" else None)
        c["sess_move"] = (c["price"] / first - 1) * 100 if first else None

    finnhub_key = os.environ.get("FINNHUB_KEY")
    caps = nb.load_json(CAPS_PATH, {})
    client = nb.ai_client(cfg)
    quiet = nb.in_quiet_hours(now.astimezone(tz), cfg)
    silent = quiet and b["silent_in_quiet_hours"]
    first_m = str(b["milestones"][0])
    log_rows = []
    for c in work:
        if time.time() - t_start > b["time_budget_seconds"]:
            print("time budget used up; the rest waits for the next run")
            break
        sym, m = c["sym"], str(c["milestone"])
        c["now"] = now
        row = {"time_utc": iso(now), "ticker": sym, "name": c["name"], "session": c["session"],
               "ref_close": f"{c['ref']:.2f}", "price": f"{c['price']:.2f}", "move_pct": f"{c['move']:.1f}",
               "milestone": m, "data": c["data_note"], "session_dollar_vol": int(c["sess_dv"]),
               "prev_dollar_vol": int(c["prev_dv"]), "pushed": "no"}
        # live price from Yahoo, if it answers
        y = yahoo_last(sym)
        if y and now_ts - y[1] < 10 * 60 and y[0]:
            c["price"], c["move"] = y[0], (y[0] / c["ref"] - 1) * 100
            c["data_note"] = "live price (Yahoo)"
            row.update(price=f"{c['price']:.2f}", move_pct=f"{c['move']:.1f}", data=c["data_note"])
        # follow-up milestone on a stock already alerted: short update, no news lookup
        if m != first_m and first_m in alerts.get(sym, {}):
            first = alerts[sym][first_m]
            if first.get("pushed"):
                ok = send(fmt_update(c, tz, first), dry_run, silent)
                row.update(pushed="yes" if ok else "failed", reason="update")
            else:
                row["reason"] = "update (first alert not sent)"
            alerts.setdefault(sym, {})[m] = {"unix": int(now_ts), "move": c["move"],
                                             "price": c["price"], "pushed": row["pushed"] == "yes"}
            log_rows.append(row)
            continue
        # thin pre-market / after-hours / overnight trading can't trigger an alert
        if c["session"] != "regular" and c["sess_dv"] < b["min_session_dollar_volume"]:
            row["reason"] = f"thin {c['session']} trading ({money(c['sess_dv'])})"
            mark_pending(pending, sym, c, row, log_rows, now_ts, "thin")
            continue
        if finnhub_key:
            prof = finnhub_profile(sym, finnhub_key, caps)
            if prof:
                c["cap"], c["industry"] = prof.get("cap"), prof.get("industry")
                row["mcap_musd"] = int(c["cap"] or 0)
                if c["cap"] and c["cap"] < b["min_market_cap_musd"]:
                    row["reason"] = f"market cap {money(c['cap'] * 1e6)} below {money(b['min_market_cap_musd'] * 1e6)}"
                    alerts.setdefault(sym, {})[m] = {"unix": int(now_ts), "move": c["move"],
                                                     "price": c["price"], "pushed": False}
                    log_rows.append(row)
                    continue
        since = now - dt.timedelta(hours=b["news_hours"])
        heads = gather_news(c, since, finnhub_key)
        ref_txt = (c["ref_date"].strftime("%a %d %b") + " 16:00 ET") if c.get("ref_date") else "unknown"
        ai = ai_explain(client, cfg, c, heads, ref_txt) if (client and heads) else None
        head = None
        if ai:
            head = heads[ai["news_index"] - 1] if ai["news_index"] > 0 else None
            has_news = bool(head) and ai["company_specific"] and ai["catalyst"] not in ("none", "sector_or_market_move")
            row.update(catalyst=ai["catalyst"], company_specific=ai["company_specific"])
        else:
            head = heads[0] if heads else None
            has_news = bool(head)
            row["catalyst"] = "unclassified" if heads else "none"
        if head:
            row.update(headline=head["title"][:200], url=head.get("url", ""))
        if not has_news:
            row["reason"] = "no clear company news yet" if heads else "no news found yet"
            mark_pending(pending, sym, c, row, log_rows, now_ts, "news")
            continue
        if pushes.get(today, 0) >= b["max_pushes_per_day"]:
            row["reason"] = f"daily limit of {b['max_pushes_per_day']} alerts reached"
            log_rows.append(row)
            alerts.setdefault(sym, {})[m] = {"unix": int(now_ts), "move": c["move"],
                                             "price": c["price"], "pushed": False}
            continue
        if pending.get(sym):
            first_seen = dt.datetime.fromtimestamp(pending[sym]["first"], UTC).astimezone(tz)
            c["data_note"] += f" · first seen up {pending[sym]['move']:+.0f}% at {first_seen:%H:%M} SGT, news came later"
        ok = send(fmt_alert(c, tz, ai, head), dry_run, silent)
        row.update(pushed="yes" if ok else "failed", reason="breakout" + (" (silent, quiet hours)" if silent else ""))
        if ok:
            pushes[today] = pushes.get(today, 0) + 1
            for mm in b["milestones"]:          # don't follow up on milestones already passed
                if c["move"] >= mm:
                    alerts.setdefault(sym, {})[str(mm)] = {"unix": int(now_ts), "move": c["move"],
                                                           "price": c["price"], "pushed": True}
            pending.pop(sym, None)
        log_rows.append(row)

    append_log(log_rows)
    nb.save_json(CAPS_PATH, caps)
    nb.save_json(STATE_PATH, st)
    print(f"breakouts: {sum(r['pushed'] == 'yes' for r in log_rows)} sent, {len(log_rows)} logged "
          f"in {time.time() - t_start:.0f}s")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    run(ap.parse_args().dry_run)
