#!/usr/bin/env bash
# LT / mixed / multi stress via reboot entry.
#   bash scripts/run_lt_stress.sh HOST USER PASS --suite lt_loop
#   bash scripts/run_lt_stress.sh --local --suite mixed_stress
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  exec python3 "$ROOT/sanitytest.py" lt_stress_main --help
fi
if [[ $# -ge 3 && "${1:0:1}" != "-" ]]; then
  exec python3 "$ROOT/sanitytest.py" lt_stress_main "$@"
fi
exec python3 "$ROOT/sanitytest.py" lt_stress_main --local "$@"
