#!/usr/bin/env bash
#
# One-shot deploy: KV namespace, secrets, worker, Telegram webhook.
#
# Required env vars:
#   TELEGRAM_BOT_TOKEN    from @BotFather
#   GITHUB_TOKEN          classic token with repo + workflow scope
#
# Cloudflare auth: either run `npx wrangler login` once, or set
#   CLOUDFLARE_API_TOKEN  (Workers Scripts:Edit + Workers KV Storage:Edit)
#   CLOUDFLARE_ACCOUNT_ID
#
# Optional:
#   ALLOWED_CHAT_IDS      comma separated ids; empty = anyone can use the bot
#   WEBHOOK_SECRET        else a random one is generated
#
# Usage:
#   TELEGRAM_BOT_TOKEN=... GITHUB_TOKEN=... ./deploy.sh
#   # or with an API token:
#   TELEGRAM_BOT_TOKEN=... GITHUB_TOKEN=... \
#   CLOUDFLARE_API_TOKEN=... CLOUDFLARE_ACCOUNT_ID=... ./deploy.sh
set -euo pipefail
cd "$(dirname "$0")"

: "${TELEGRAM_BOT_TOKEN:?set TELEGRAM_BOT_TOKEN}"
: "${GITHUB_TOKEN:?set GITHUB_TOKEN}"

if [ -n "${CLOUDFLARE_API_TOKEN:-}" ]; then
  export CLOUDFLARE_API_TOKEN
fi
if [ -n "${CLOUDFLARE_ACCOUNT_ID:-}" ]; then
  export CLOUDFLARE_ACCOUNT_ID
fi
W="npx --yes wrangler@4"

echo "==> KV namespace"
if grep -q "REPLACE_WITH_KV_ID" wrangler.toml; then
  OUT="$($W kv namespace create STATE 2>&1)"
  echo "$OUT"
  ID="$(printf '%s' "$OUT" | grep -oE '"id": *"[a-f0-9]{32}"' | head -1 | grep -oE '[a-f0-9]{32}')"
  if [ -z "${ID:-}" ]; then
    echo "could not read the KV id from wrangler output" >&2
    exit 1
  fi
  python3 - "$ID" <<'PY'
import sys
p = "wrangler.toml"
s = open(p).read()
s = s.replace("REPLACE_WITH_KV_ID", sys.argv[1])
open(p, "w").write(s)
PY
  echo "KV id: $ID"
else
  echo "KV already configured in wrangler.toml"
fi

echo "==> secrets"
WEBHOOK_SECRET="${WEBHOOK_SECRET:-$(openssl rand -hex 24)}"
printf '%s' "$TELEGRAM_BOT_TOKEN" | $W secret put TELEGRAM_BOT_TOKEN >/dev/null
printf '%s' "$GITHUB_TOKEN" | $W secret put GITHUB_TOKEN >/dev/null
printf '%s' "$WEBHOOK_SECRET" | $W secret put WEBHOOK_SECRET >/dev/null
printf '%s' "${ALLOWED_CHAT_IDS:-}" | $W secret put ALLOWED_CHAT_IDS >/dev/null

echo "==> deploy"
LOG="$(mktemp)"
$W deploy 2>&1 | tee "$LOG"

URL="$(sed -e 's/\x1b\[[0-9;]*m//g' "$LOG" | grep -oE 'https://[a-z0-9-]+(\.[a-z0-9-]+)*\.workers\.dev' | head -1)"
if [ -z "${URL:-}" ]; then
  echo "worker URL not found in the deploy output; set the webhook manually:" >&2
  echo "  curl -F url=<worker>/telegram -F secret_token=... https://api.telegram.org/bot<token>/setWebhook" >&2
  exit 1
fi

echo "==> telegram webhook -> $URL/telegram"
curl -sS -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/setWebhook" \
  -d "url=${URL}/telegram" \
  -d "secret_token=${WEBHOOK_SECRET}" \
  -d "drop_pending_updates=true" \
  -d "allowed_updates=[\"message\",\"callback_query\"]"
echo

echo "==> bot commands"
curl -sS -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/setMyCommands" \
  -H "content-type: application/json" \
  -d '{"commands":[
    {"command":"start","description":"شروع و تنظیمات"},
    {"command":"settings","description":"تنظیمات دوبله"},
    {"command":"prompt","description":"پرامپت سفارشی"},
    {"command":"status","description":"وضعیت ران جاری"},
    {"command":"cancel","description":"لغو ران"},
    {"command":"help","description":"راهنما"}
  ]}' >/dev/null
echo

echo
echo "done: https://t.me/$(curl -sS "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/getMe" | python3 -c 'import json,sys;print(json.load(sys.stdin)["result"]["username"])')"
