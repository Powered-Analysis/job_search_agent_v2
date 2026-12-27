#!/usr/bin/env bash
# Runs a team agent role through the Antigravity CLI (`agy`) using GEMINI_API_KEY.
# Required env: GEMINI_API_KEY, MODEL, EFFORT, PROMPT.
# Optional env:
#   PRINT_TIMEOUT                agy --print-timeout duration (default: 30m)
#   GH_TOKEN, BOT_NAME, BOT_ID   configure git identity and gh auth for tick roles
#   READ_ONLY=true               deny all write/command/mcp/url tools (reporter)
#   DISPLAY_REPORT=true          append the agent's response to GITHUB_STEP_SUMMARY
#   OUTPUT_FILE                  where to write the JSON output envelope
set -euo pipefail

: "${GEMINI_API_KEY:?GEMINI_API_KEY must be set}"
: "${MODEL:?MODEL must be set}"
: "${EFFORT:?EFFORT must be set}"
: "${PROMPT:?PROMPT must be set}"

export PATH="$HOME/.local/bin:$PATH"
if ! command -v agy >/dev/null 2>&1; then
  curl -fsSL https://antigravity.google/cli/install.sh | bash
fi

if [[ -n "${BOT_NAME:-}" && -n "${BOT_ID:-}" && -n "${GH_TOKEN:-}" ]]; then
  git config user.name "$BOT_NAME"
  git config user.email "$BOT_ID+$BOT_NAME@users.noreply.github.com"
  gh auth setup-git
fi

out_file="${OUTPUT_FILE:-$(mktemp)}"
cleanup() {
  if [[ -z "${OUTPUT_FILE:-}" ]]; then
    rm -f "$out_file"
  fi
}
trap cleanup EXIT

if [[ "${READ_ONLY:-false}" == "true" ]]; then
  settings_json='{"modelProvider":"gemini","permissions":{"deny":["command(*)","write_file(*)","mcp(*)","read_url(*)"]}}'
  mode_args=(--disable-slash-commands)
else
  settings_json='{"modelProvider":"gemini"}'
  mode_args=(--dangerously-skip-permissions)
fi

agy -p "$PROMPT" \
  --model "$MODEL" \
  --effort "$EFFORT" \
  --output-format json \
  --print-timeout "${PRINT_TIMEOUT:-30m}" \
  --settings "$settings_json" \
  "${mode_args[@]}" >"$out_file"

status=$(jq -r '.status // empty' "$out_file" 2>/dev/null || true)
if [[ "$status" != "SUCCESS" ]]; then
  error=$(jq -r '.error // empty' "$out_file" 2>/dev/null || true)
  echo "::error::Antigravity run failed (status=${status:-unknown}): ${error:-no error message}" >&2
  exit 1
fi

if [[ "${DISPLAY_REPORT:-false}" == "true" && -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
  jq -r '.response // empty' "$out_file" >>"$GITHUB_STEP_SUMMARY"
fi
