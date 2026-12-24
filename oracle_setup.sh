#!/usr/bin/env bash
# One-time setup of the news bot on a fresh Ubuntu server (Oracle Cloud free tier).
#
# On the server, run:
#   curl -fsSL https://raw.githubusercontent.com/nganmengyik-ux/Newsbot/main/oracle_setup.sh -o setup.sh && bash setup.sh
#
# It installs the bot, asks for your keys (typing is hidden), sends a Telegram
# test message, and starts the bot as a service that checks news every minute
# and restarts itself after crashes or reboots. Safe to run again.
set -euo pipefail

REPO="${NEWSBOT_REPO:-nganmengyik-ux/Newsbot}"
DIR="$HOME/Newsbot"
VENV="$HOME/newsbot-venv"
ENV_FILE="$HOME/.newsbot.env"
CRED_FILE="$HOME/.newsbot-git-credentials"
OWNER="${REPO%%/*}"

say() { printf '\n\033[1;36m== %s\033[0m\n' "$*"; }
ask() {  # ask VAR "question" [secret]
  local __v
  if [ "${3:-}" = secret ]; then read -rsp "$2: " __v </dev/tty; echo; else read -rp "$2: " __v </dev/tty; fi
  __v="${__v//\"/}"            # no double quotes in values
  __v="$(echo -n "$__v" | tr -d '\r' | sed 's/^ *//;s/ *$//')"
  printf -v "$1" '%s' "$__v"
}

say "1/6 Installing git and Python (takes 1-3 minutes)"
sudo apt-get -o DPkg::Lock::Timeout=600 update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y -qq git python3-venv curl >/dev/null

say "2/6 Downloading the bot from github.com/$REPO"
if [ -d "$DIR/.git" ]; then
  git -C "$DIR" pull -q || true
else
  git clone -q "https://github.com/$REPO.git" "$DIR"
fi
python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip >/dev/null
"$VENV/bin/pip" install -q anthropic >/dev/null
echo "OK"

say "3/6 Your keys (paste with right-click; secret ones stay invisible while you type)"
KEEP=n
if [ -f "$ENV_FILE" ]; then
  ask KEEP "Keys from an earlier setup found. Keep them? (y/n)"
fi
if [ "$KEEP" != y ] && [ "$KEEP" != Y ]; then
  while :; do
    ask TG_TOKEN "Telegram bot token (BotFather > /mybots > your bot > API Token)" secret
    BOTNAME=$(curl -s "https://api.telegram.org/bot${TG_TOKEN}/getMe" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d["result"]["username"] if d.get("ok") else "")' 2>/dev/null || true)
    [ -n "$BOTNAME" ] && { echo "Token works: @$BOTNAME"; break; }
    echo "That token didn't work. Try again."
  done

  echo
  echo "Now open Telegram and send any message (e.g. hi) to @$BOTNAME."
  read -rp "Press Enter once you've sent it... " _ </dev/tty
  TG_CHAT=""
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12; do
    TG_CHAT=$(curl -s "https://api.telegram.org/bot${TG_TOKEN}/getUpdates" | python3 -c 'import sys,json
d=json.load(sys.stdin).get("result",[])
ids=[u[k]["chat"]["id"] for u in d for k in ("message","channel_post") if k in u]
print(ids[-1] if ids else "")' 2>/dev/null || true)
    [ -n "$TG_CHAT" ] && break
    sleep 5
  done
  if [ -n "$TG_CHAT" ]; then echo "Found your chat ID: $TG_CHAT"; else ask TG_CHAT "Couldn't find it automatically. Type your chat ID"; fi

  ask FINNHUB "Finnhub API key (finnhub.io dashboard; Enter to skip)" secret
  ask ANTHROPIC "Anthropic API key for the AI synopsis (starts sk-ant-; Enter to skip)" secret
  ask SEC "Your name and email for SEC filings, e.g. Jane Tan jane@mail.com (Enter to skip)"
  ask ALP_ID "Alpaca API key ID for the all-stock breakout scan (Enter to skip)" secret
  ALP_SECRET=""
  [ -n "$ALP_ID" ] && ask ALP_SECRET "Alpaca API secret key" secret

  while :; do
    ask GH_TOKEN "GitHub token (lets the server save the news log to your repo)" secret
    PUSH=$(curl -s -H "Authorization: Bearer $GH_TOKEN" "https://api.github.com/repos/$REPO" | python3 -c 'import sys,json; print(json.load(sys.stdin).get("permissions",{}).get("push",False))' 2>/dev/null || true)
    [ "$PUSH" = True ] && { echo "GitHub token works (can save to $REPO)"; break; }
    echo "That token can't save to $REPO. Check it has Contents: Read and write on Newsbot, then try again."
  done

  umask 077
  cat > "$ENV_FILE" <<ENV
TELEGRAM_TOKEN=$TG_TOKEN
TELEGRAM_CHAT_ID=$TG_CHAT
FINNHUB_KEY=$FINNHUB
ANTHROPIC_API_KEY=$ANTHROPIC
SEC_CONTACT="$SEC"
ALPACA_KEY_ID=$ALP_ID
ALPACA_SECRET_KEY=$ALP_SECRET
ENV
  printf 'https://%s:%s@github.com\n' "$OWNER" "$GH_TOKEN" > "$CRED_FILE"
  chmod 600 "$ENV_FILE" "$CRED_FILE"
  umask 022
fi

say "4/6 Connecting the bot to GitHub"
git -C "$DIR" config credential.helper "store --file=$CRED_FILE"
git -C "$DIR" config user.name "newsbot-server"
git -C "$DIR" config user.email "newsbot-server@users.noreply.github.com"
git -C "$DIR" config pull.rebase false
if git -C "$DIR" push --dry-run -q origin HEAD 2>/dev/null; then
  echo "OK (the server can save to GitHub)"
else
  echo "WARNING: GitHub refused the token. Alerts will still work, but the log won't be saved."
  echo "Make a token with Contents: Read and write on Newsbot, then run this setup again."
fi

say "5/6 Sending a Telegram test message"
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
(cd "$DIR" && "$VENV/bin/python" newsbot.py --hello)

say "6/6 Starting the bot (checks every minute, restarts by itself)"
sudo tee /etc/systemd/system/newsbot.service >/dev/null <<UNIT
[Unit]
Description=News alert bot (checks every minute)
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$DIR
EnvironmentFile=$ENV_FILE
ExecStart=$VENV/bin/python $DIR/newsbot.py --loop
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable -q newsbot
sudo systemctl restart newsbot
sleep 20
if systemctl is-active -q newsbot; then
  echo
  echo "ALL DONE. The bot is running and checks news every minute."
  echo "GitHub now acts as a backup: it takes over by itself if this server stops."
  echo "Useful later:  sudo systemctl status newsbot      (is it running?)"
  echo "               journalctl -u newsbot -n 50        (last 50 log lines)"
else
  echo "The bot didn't start. Send Claude a screenshot of:"
  journalctl -u newsbot -n 30 --no-pager
fi
