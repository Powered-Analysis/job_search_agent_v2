#!/usr/bin/env bash
# Rebuilds $JSA_PROFILE_DIR as a copy of profile.example/ at the live-check
# settings (docs/agentic_coding_team.md, CI environment): the cheapest settings
# that still exercise each integration. Run it again after changing
# profile.example/.
source "$(dirname "$0")/lib.sh"

target="${JSA_PROFILE_DIR:?JSA_PROFILE_DIR must be set}"
if [[ ! -d profile.example ]]; then
  echo "profile.example/ does not exist yet; nothing to copy."
  exit 0
fi

rm -rf "$target"
cp -r profile.example "$target"

# set_key <file> <section> <key> <value>: rewrites one key of one TOML table.
# A file or key that is not built yet is left alone.
set_key() {
  local file="$target/$1"
  [[ -f "$file" ]] || return 0
  awk -v section="[$2]" -v key="$3" -v value="$4" '
    /^\[/ { in_section = ($0 == section) }
    in_section && $0 ~ "^" key "[ \t]*=" { print key " = \"" value "\""; next }
    { print }' "$file" >"$file.tmp"
  mv "$file.tmp" "$file"
}

claude_model=$(cfg '.live_checks.claude_model')
claude_effort=$(cfg '.live_checks.claude_effort')
gemini_model=$(cfg '.live_checks.gemini_model')
gemini_effort=$(cfg '.live_checks.gemini_effort')

if [[ -n "${FSE_CLAUDE_OAUTH_TOKEN:-}${CLAUDE_CODE_OAUTH_TOKEN:-}" ]]; then
  agent_provider="claude-oauth"
  agent_model="$claude_model"
  agent_effort="$claude_effort"
elif [[ -n "${FSE_ANTHROPIC_API_KEY:-}${ANTHROPIC_API_KEY:-}" ]]; then
  agent_provider="claude-api"
  agent_model="$claude_model"
  agent_effort="$claude_effort"
else
  agent_provider="antigravity-api"
  agent_model="$gemini_model"
  agent_effort="$gemini_effort"
fi

set_key search/search.toml runners.claude model "$claude_model"
set_key search/search.toml runners.claude effort "$claude_effort"
for agent in redline refine; do
  set_key config.toml "agents.$agent" provider "$agent_provider"
  set_key config.toml "agents.$agent" model "$agent_model"
  set_key config.toml "agents.$agent" effort "$agent_effort"
done
echo "Live-check profile written to $target (provider=$agent_provider)"
