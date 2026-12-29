#!/bin/sh
# Link the gemini-gate agent into OpenCode's global agents folder and the review
# runner onto PATH. Safe to rerun.
set -eu
here="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$HOME/.config/opencode/agents" "$HOME/.local/bin"
ln -sfn "$here/agents/gemini-gate.md" "$HOME/.config/opencode/agents/gemini-gate.md"
ln -sfn "$here/gemini-gate-review" "$HOME/.local/bin/gemini-gate-review"
echo "linked: $HOME/.config/opencode/agents/gemini-gate.md"
echo "linked: $HOME/.local/bin/gemini-gate-review"
command -v opencode >/dev/null || echo "warning: opencode is not on PATH (brew install opencode)"
