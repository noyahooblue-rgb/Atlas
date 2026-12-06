#!/usr/bin/env bash
# Linux 等价一键启动与脱敏诊断包采集脚本（供 CI 与沙箱自测）
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG_PATH="${1:-demo-app/src/main/resources/demo-twin.properties}"
DIAG_DIR="${2:-diagnostics}"
DRY_RUN="${DRY_RUN:-0}"

cd "$ROOT_DIR"

echo "[1/3] Running pre-start safety guard (LOOPBACK / scheduler / discovery)..."
python3 scripts/collect_diagnostics.py --check-config "$CONFIG_PATH"

mkdir -p "$DIAG_DIR"
LOG_FILE="$DIAG_DIR/startup.log"
EXIT_CODE=0

if [ "$DRY_RUN" = "1" ]; then
  echo "DRY_RUN_OK host=LOOPBACK" > "$LOG_FILE"
else
  echo "[2/3] Starting multi-channel stubs & running twin E2E..."
  python3 stubs/multi_channel_stubs.py > "$DIAG_DIR/stubs.log" 2>&1 &
  STUB_PID=$!
  trap 'kill "$STUB_PID" 2>/dev/null || true' EXIT
  sleep 1
  set +e
  mvn test -Dtwin.stubs.running=true > "$LOG_FILE" 2>&1
  EXIT_CODE=$?
  set -e
fi

echo "[3/3] Collecting sanitized diagnostic bundle..."
python3 scripts/collect_diagnostics.py --collect --log "$LOG_FILE" --out-dir "$DIAG_DIR" --exit-code "$EXIT_CODE"
exit "$EXIT_CODE"
