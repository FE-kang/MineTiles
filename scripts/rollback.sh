#!/usr/bin/env bash
# Atomically reactivate the previous (or --to RELEASE) immutable release.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
if [[ -x "$ROOT/.venv/bin/minetiles" ]]; then
  exec "$ROOT/.venv/bin/minetiles" rollback "$@"
elif command -v minetiles >/dev/null 2>&1; then
  exec minetiles rollback "$@"
else
  exec python3 -m minetiles.cli rollback "$@"
fi
