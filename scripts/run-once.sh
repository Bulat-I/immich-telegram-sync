#!/usr/bin/env bash
set -euo pipefail

docker compose run --rm immich-telegram-sync immich-telegram-sync once "$@"
