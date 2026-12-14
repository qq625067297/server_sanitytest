#!/usr/bin/env bash
# 压测时并行监控：GPU 利用率/功耗/温度 + 可选 dmesg 跟随
set -euo pipefail
LOG_DIR="${1:-./logs/monitor_$(date +%Y%m%d_%H%M%S)}"
mkdir -p "$LOG_DIR"
echo "monitor log_dir=$LOG_DIR"

cleanup() {
  jobs -p | xargs -r kill 2>/dev/null || true
}
trap cleanup EXIT INT TERM

nvidia-smi dmon -s puct -d 5 >"$LOG_DIR/nvidia_dmon.csv" 2>&1 &
nvidia-smi --query-gpu=timestamp,index,utilization.gpu,utilization.memory,memory.used,power.draw,temperature.gpu \
  --format=csv -l 5 >"$LOG_DIR/nvidia_query.csv" 2>&1 &
dmesg -wT >"$LOG_DIR/dmesg_follow.log" 2>&1 &

echo "监控已启动。Ctrl+C 结束。"
wait
