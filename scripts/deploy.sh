#!/usr/bin/env bash
set -euo pipefail

KEY_PATH="${KEY_PATH:-$HOME/.ssh/id_ed25519}"
REMOTE="${REMOTE:-user@homeserver.example.com}"
REMOTE_DIR="${REMOTE_DIR:-~/immich-telegram-sync}"
SSH_OPTS=(-F /dev/null -i "$KEY_PATH" -o IdentityAgent=none -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new)

scp "${SSH_OPTS[@]}" -r "$(dirname "$0")/.." "$REMOTE:$REMOTE_DIR"
ssh "${SSH_OPTS[@]}" "$REMOTE" "cd $REMOTE_DIR && docker compose up -d --build"
