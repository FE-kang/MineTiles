#!/usr/bin/env bash
# Create the MineTiles config and runtime directories.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
if [[ -x "$ROOT/.venv/bin/minetiles" ]]; then
  exec "$ROOT/.venv/bin/minetiles" init "$@"
elif command -v minetiles >/dev/null 2>&1; then
  exec minetiles init "$@"
else
  exec python3 -m minetiles.cli init "$@"
fi
