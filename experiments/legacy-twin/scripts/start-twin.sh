#!/usr/bin/env bash
# Linux 等价一键启动与脱敏诊断包采集脚本（供 CI 与沙箱自测）
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG_PATH="${1:-demo-app/src/main/resources/demo-twin.properties}"
DIAG_DIR="${2:-diagnostics}"
DRY_RUN="${DRY_RUN:-0}"

cd "$ROOT_DIR"
CONFIG_FULL_PATH="$(python3 -c 'import os, sys; print(os.path.abspath(sys.argv[1]))' "$CONFIG_PATH")"

echo "[1/4] Running pre-start safety guard (LOOPBACK / scheduler / discovery)..."
python3 scripts/collect_diagnostics.py --check-config "$CONFIG_FULL_PATH"

mkdir -p "$DIAG_DIR"
LOG_FILE="$DIAG_DIR/startup.log"
COUNTS_FILE="$DIAG_DIR/stub-counts.json"
EXIT_CODE=0

if [ "$DRY_RUN" = "1" ]; then
  echo "DRY_RUN_OK host=LOOPBACK" > "$LOG_FILE"
else
  echo "[2/4] Starting multi-channel LOOPBACK stubs..."
  python3 stubs/multi_channel_stubs.py > "$DIAG_DIR/stubs.log" 2> "$DIAG_DIR/stubs-err.log" &
  STUB_PID=$!
  trap 'kill "$STUB_PID" 2>/dev/null || true' EXIT

  python3 -c '
import time, urllib.request
for _ in range(60):
    try:
        with urllib.request.urlopen("http://127.0.0.1:19000/admin/health", timeout=2) as r:
            if r.status == 200:
                break
    except Exception:
        time.sleep(0.25)
else:
    raise SystemExit("Stubs failed to become healthy on LOOPBACK:19000")
'

  echo "[3/4] Running twin E2E via Maven..."
  set +e
  mvn -B test "-Dtwin.config.file=$CONFIG_FULL_PATH" > "$LOG_FILE" 2>&1
  EXIT_CODE=$?
  set -e

  if ! python3 -c '
import sys, urllib.request
with urllib.request.urlopen("http://127.0.0.1:19000/admin/counts", timeout=5) as r:
    data = r.read().decode("utf-8")
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    fh.write(data)
' "$COUNTS_FILE"; then
    echo "WARNING: Failed to fetch stub counts from LOOPBACK:19000" >&2
    echo '{"counts_unavailable":true,"error":"fetch_failed"}' > "$COUNTS_FILE"
  fi
fi

echo "[4/4] Collecting sanitized diagnostic bundle..."
if [ -f "$COUNTS_FILE" ]; then
  python3 scripts/collect_diagnostics.py --collect --log "$LOG_FILE" --out-dir "$DIAG_DIR" --counts-json "$COUNTS_FILE" --exit-code "$EXIT_CODE"
else
  python3 scripts/collect_diagnostics.py --collect --log "$LOG_FILE" --out-dir "$DIAG_DIR" --exit-code "$EXIT_CODE"
fi
exit "$EXIT_CODE"
