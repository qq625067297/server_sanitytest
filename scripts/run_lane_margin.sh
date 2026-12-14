#!/usr/bin/env bash
# Standalone lane-margin via reboot entry (comm/lane_margin_test.py).
# Prefer: python3 sanitytest.py lane_margin_main HOST USER PASS
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
# If first args look like HOST USER PASS, route through sanitytest entry;
# otherwise forward raw flags to the module (e.g. --local / --host ...).
if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  exec python3 "$ROOT/sanitytest.py" lane_margin_main --help
fi
if [[ $# -ge 3 && "${1:0:1}" != "-" ]]; then
  exec python3 "$ROOT/sanitytest.py" lane_margin_main "$@"
fi
exec python3 "$ROOT/comm/lane_margin_test.py" "$@"
