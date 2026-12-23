#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

cd "${PROJECT_ROOT}"
# 平台：共用一份 job YAML，CLI 显式指定入口
#   bash scripts/run_job.sh /path/to/job.yaml --entry flashfw_main
#   bash scripts/run_job.sh /path/to/job.yaml --entry reboot_main
if [[ $# -lt 1 ]]; then
  echo "usage: $0 JOB.yaml [--entry flashfw_main|reboot_main|…]" >&2
  echo "example: $0 comm/config/job.example.yaml --entry reboot_main" >&2
  echo "workflow: python3 sanitytest.py run --job comm/config/workflow_sanitytest.yaml" >&2
  exit 2
fi
JOB="$1"
shift
python3 sanitytest.py run --job "${JOB}" "$@"
