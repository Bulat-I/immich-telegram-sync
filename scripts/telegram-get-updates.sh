#!/usr/bin/env bash
set -euo pipefail

set -a
source .env
set +a

curl -sS "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/getUpdates" \
  | python3 -m json.tool
