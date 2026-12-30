#!/usr/bin/env bash
# 一键执行 AI workload（8×L20 / 双 SW / 无 Fabric）
#
# 用法:
#   ./run_oneclick.sh              # 默认：验收 suite_acceptance
#   ./run_oneclick.sh quick        # 冒烟 suite_quick
#   ./run_oneclick.sh baseline     # A 全套基线
#   ./run_oneclick.sh mixed        # B 混合
#   ./run_oneclick.sh day          # 一日：A全套→B混合
#   ./run_oneclick.sh accept       # 验收（同默认）
#   ./run_oneclick.sh <profile>    # 任意 profiles.json 名
#
# 环境变量:
#   DURATION=秒     覆盖各步时长（suite 内 micro/mixed）
#   NO_MONITOR=1    不后台起 monitor
#   DRY_RUN=1       只打印命令
#
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"

MODE="${1:-accept}"
shift || true

case "$MODE" in
  -h|--help|help)
    sed -n '2,20p' "$0"
    echo
    python3 "$HERE/ai_workload_runner.py" --list
    exit 0
    ;;
  quick|smoke)       PROFILE=suite_quick ;;
  baseline|a)        PROFILE=suite_baseline ;;
  mixed|b)           PROFILE=suite_mixed ;;
  day|full)          PROFILE=suite_day ;;
  accept|acceptance) PROFILE=suite_acceptance ;;
  *)                 PROFILE="$MODE" ;;
esac

TS="$(date +%Y%m%d%H%M%S)"
LOG_DIR="$HERE/logs"
mkdir -p "$LOG_DIR"
ONECLICK_LOG="$LOG_DIR/oneclick_${TS}_${PROFILE}.log"

echo "======== AI Workload 一键执行 ========"
echo "profile = $PROFILE"
echo "host    = $(hostname)"
echo "time    = $(date '+%Y-%m-%d %H:%M:%S')"
echo "log     = $ONECLICK_LOG"
echo "======================================"

# 基本检查
if ! command -v nvidia-smi >/dev/null 2>&1; then
  echo "[ERROR] 未找到 nvidia-smi" >&2
  exit 1
fi
GPU_N="$(nvidia-smi -L 2>/dev/null | grep -c '^GPU ' || true)"
echo "[INFO] GPU count = $GPU_N"
if [[ "${GPU_N:-0}" -lt 1 && "${DRY_RUN:-0}" != "1" ]]; then
  echo "[ERROR] 未检测到 GPU" >&2
  exit 1
fi

# 可选：后台监控
MON_PID=""
if [[ "${NO_MONITOR:-0}" != "1" && "${DRY_RUN:-0}" != "1" ]]; then
  MON_OUT="$LOG_DIR/monitor_${TS}_${PROFILE}"
  mkdir -p "$MON_OUT"
  nohup bash "$HERE/monitor.sh" "$MON_OUT" >>"$MON_OUT/monitor_launcher.log" 2>&1 &
  MON_PID=$!
  echo "[INFO] monitor pid=$MON_PID dir=$MON_OUT"
fi

cleanup() {
  if [[ -n "${MON_PID}" ]] && kill -0 "$MON_PID" 2>/dev/null; then
    # monitor.sh 可能再拉子进程，整组结束
    kill "$MON_PID" 2>/dev/null || true
    pkill -P "$MON_PID" 2>/dev/null || true
    echo "[INFO] monitor 已停止"
  fi
}
trap cleanup EXIT INT TERM

ARGS=(--profile "$PROFILE")
if [[ -n "${DURATION:-}" ]]; then
  ARGS+=(--duration "$DURATION")
fi
if [[ "${DRY_RUN:-0}" == "1" ]]; then
  ARGS+=(--dry-run)
fi

set +e
python3 "$HERE/ai_workload_runner.py" "${ARGS[@]}" "$@" 2>&1 | tee "$ONECLICK_LOG"
RC=${PIPESTATUS[0]}
set -e

echo
echo "======== 一键执行结束 rc=$RC ========"
# 只打印这一次 runner 写下的 RESULT，不按目录修改时间挑选。
LATEST="$(sed -n 's/.*RESULT: [^ ]* (\(.*\))$/\1/p' "$ONECLICK_LOG" | tail -1 || true)"
if [[ -n "$LATEST" && -f "$LATEST/RESULT.txt" ]]; then
  echo "RESULT dir: $LATEST"
  cat "$LATEST/RESULT.txt"
  if [[ -f "$LATEST/suite_results.json" ]]; then
    echo "--- suite_results ---"
    cat "$LATEST/suite_results.json"
  fi
fi
exit "$RC"
