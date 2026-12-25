#!/usr/bin/env bash
# Rebuild the full mine from effective archived imagery and publish it.
# Extra arguments are passed to `minetiles build`, e.g.
#   scripts/build.sh --config /opt/minetiles/minetiles.toml --label v2026-01
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
if [[ -x "$ROOT/.venv/bin/minetiles" ]]; then
  exec "$ROOT/.venv/bin/minetiles" build "$@"
elif command -v minetiles >/dev/null 2>&1; then
  exec minetiles build "$@"
else
  exec python3 -m minetiles.cli build "$@"
fi
