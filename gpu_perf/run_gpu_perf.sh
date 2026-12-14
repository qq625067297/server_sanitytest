#!/usr/bin/env bash
# 在 GPU 服务器上本地跑（工程内副本）。完整测试约一到两小时；调试用 --quick。
#   ./run_gpu_perf.sh
#   ./run_gpu_perf.sh --quick
# 推荐入口：python3 sanitytest.py gpu_perf_main --local --quick
cd "$(dirname "$0")"
exec python3 -u run_gpu_perf.py "$@"
