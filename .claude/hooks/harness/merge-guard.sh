#!/bin/bash
# Claude Code entry. Codex uses the explicitly selected dispatcher.
set -eu
python3 -I -B -c 'import sys; sys.path.insert(0, sys.argv.pop(1)); from guard import main; sys.exit(0 if main() is True else 2)' \
  "$(dirname "$0")/../../harness-kit/runtime" claude || { echo "harness: guard unavailable" >&2; exit 2; }
