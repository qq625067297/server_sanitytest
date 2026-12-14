#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

cd "${PROJECT_ROOT}"

rm -rf __pycache__ */__pycache__ .pytest_cache tmp_logs
rm -f DC_*.json

echo "workspace cache cleaned."
