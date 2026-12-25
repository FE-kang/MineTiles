#!/usr/bin/env bash
# Validate, checksum, seal, and activate an existing ODM/Obj2Tiles output.
# Example:
#   scripts/publish.sh --tileset data/work/<run>/datasets/mine/odm_3dtiles/tileset.json
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
if [[ -x "$ROOT/.venv/bin/minetiles" ]]; then
  exec "$ROOT/.venv/bin/minetiles" publish "$@"
elif command -v minetiles >/dev/null 2>&1; then
  exec minetiles publish "$@"
else
  exec python3 -m minetiles.cli publish "$@"
fi
