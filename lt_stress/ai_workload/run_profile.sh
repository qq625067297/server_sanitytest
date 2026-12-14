#!/usr/bin/env bash
# 便捷入口：按画像跑 AI 模拟 workload
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
PROFILE="${1:-}"
shift || true

if [[ -z "$PROFILE" || "$PROFILE" == "-h" || "$PROFILE" == "--help" ]]; then
  echo "用法: $0 <profile> [--duration SEC] [--dry-run] ..."
  echo
  python3 "$HERE/ai_workload_runner.py" --list
  exit 0
fi

exec python3 "$HERE/ai_workload_runner.py" --profile "$PROFILE" "$@"
