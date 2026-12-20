# News alert bot (free, GitHub Actions + Telegram)

Checks news for MU, NVDA, MRNA, ANT, SPCX every ~5 minutes (GitHub often runs it 5-15 min late)
and sends big items to Telegram. Medium items go into digests at ~08:27 and ~21:27 SGT.
Between 01:00 and 08:30 SGT only the biggest items (score 8+, e.g. trading halts) wake you.

Sources: Google News (company names + topics), SEC EDGAR filings, Nasdaq trading halts,
optional Finnhub (free key). Edit tickers, words and quiet hours in `config.json`.

Every item is saved to `log/news_log.csv` (time, ticker, score, title, link). This is the
"news day" list for the overnight research.

## Setup (about 15 minutes, all free)

### 1. Telegram bot
1. In Telegram, open a chat with **@BotFather**, send `/newbot`, pick a name. Copy the **token** it gives you.
2. Open a chat with your new bot and send it any message (e.g. "hi").
3. In a browser open `https://api.telegram.org/bot<TOKEN>/getUpdates` (put your token in).
   Find `"chat":{"id":123456789` and copy that number. That's your **chat id**.

### 2. GitHub repo
1. Make a free account at github.com.
2. Create a **public** repository called `newsbot` (public = unlimited free Actions minutes;
   a private repo would use up the free allowance in about a week).
   The code is visible to others, but your Telegram token is not: it goes in Secrets below.
3. Upload all files from this folder, including the `.github/workflows/newsbot.yml` file.

### 3. Secrets
Repo → Settings → Secrets and variables → Actions → New repository secret:
- `TELEGRAM_TOKEN` = the BotFather token
- `TELEGRAM_CHAT_ID` = your chat id
- `SEC_CONTACT` (optional but recommended) = your name and an email, e.g. `Jane Tan jane@gmail.com`.
  SEC blocks automated requests without one. Without it, SEC filings are skipped.
- `ANTHROPIC_API_KEY` (optional, paid, ~US$0.50/month) = key from console.anthropic.com.
  Adds a 2-line AI synopsis (what happened, likely effect, bullish/bearish) to each alert and digest line.
  Model and effort are set under `ai` in `config.json`.
- `FINNHUB_KEY` (optional) = free key from finnhub.io; adds more headlines and "% today" on alerts

### 4. Start it
1. Repo → Actions tab → enable workflows if asked.
2. Click **newsbot** → **Run workflow** (leave "digest" unticked). The first run only
   records current news so you don't get a flood. No message is expected.
3. Run it again with **digest** ticked. You should get a "News digest" message in Telegram.
4. After that it runs by itself.

## Notes
- GitHub pauses scheduled workflows in a public repo after 60 days without activity.
  The bot commits its log when it finds news, which should keep it active [Likely].
  If alerts stop, check the Actions tab and re-enable.
- Score guide: 10 halt · 6 SEC 8-K/offering filing · 5+ headline with big words
  (guidance, FDA, export controls, acquisition…) from a named company · junk
  ("stocks to buy", price recaps) is dropped.
- Keyword scoring is noisier than an AI filter. Tune `strong_words`, `big_words`,
  `junk_words` in `config.json` after a few weeks.
