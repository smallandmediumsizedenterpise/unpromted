#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

echo "[verify] Checking required public tool artifacts..."
for req_file in \
  "tools/seismograph/latest.json" \
  "tools/seismograph/test_seismograph.py" \
  "tools/delta-brain/delta_brain.py" \
  "tools/delta-brain/test_delta_brain.py"; do
  if [[ ! -f "$req_file" ]]; then
    echo "[verify] ERROR: missing required file: $req_file" >&2
    exit 1
  fi
done

if [[ -d "tests" ]]; then
  echo "[verify] Running unit tests (tests/)..."
  python3 -m unittest discover -s tests -v
fi

echo "[verify] Running Seismograph tests (tools/seismograph/)..."
python3 tools/seismograph/test_seismograph.py

echo "[verify] Running Delta-Brain tests (tools/delta-brain/)..."
python3 tools/delta-brain/test_delta_brain.py

echo "[verify] ALL CHECKS PASSED"
