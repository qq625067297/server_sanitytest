#!/usr/bin/env bash
# GPU perf via reboot entry (gpu_perf/ under this repo).
# Prefer: python3 sanitytest.py gpu_perf_main HOST USER PASS [--quick ...]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  exec python3 "$ROOT/sanitytest.py" gpu_perf_main --help
fi
if [[ $# -ge 3 && "${1:0:1}" != "-" ]]; then
  exec python3 "$ROOT/sanitytest.py" gpu_perf_main "$@"
fi
# --local / bare flags → module (must run on GPU host)
exec bash "$ROOT/gpu_perf/run_gpu_perf.sh" "$@"
