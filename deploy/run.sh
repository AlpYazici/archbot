#!/usr/bin/env bash
# Launch the bot with secrets injected from sops (never written to disk).
#
# Usage: deploy/run.sh [serve|doctor|simulate]
# ARCHBOT_SECRETS_FILE (required): a sops-encrypted env file holding
# JIRA_BOT_EMAIL, JIRA_BOT_API_TOKEN and JIRA_WEBHOOK_SECRET. The Claude
# credential is the host's existing `claude` login, or CLAUDE_CODE_OAUTH_TOKEN
# if set in that file.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CMD="${1:-serve}"
SECRETS="${ARCHBOT_SECRETS_FILE:-}"
if [ -z "$SECRETS" ]; then
  echo "ARCHBOT_SECRETS_FILE is not set: point it at a sops-encrypted env file" >&2
  exit 1
fi

# Ensure sops can find the age key even under a non-interactive shell
# (which do not source ~/.zshrc).
export SOPS_AGE_KEY_FILE="${SOPS_AGE_KEY_FILE:-$HOME/.config/sops/age/keys.txt}"

exec sops exec-env "$SECRETS" "$HERE/.venv/bin/python -m archbot.cli $CMD"
