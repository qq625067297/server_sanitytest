#!/usr/bin/env bash
# 一键跑单元测试：bash scripts/run_tests.sh [pytest 参数…]
# 例：bash scripts/run_tests.sh tests/test_result_contract.py -q
# 收集范围见仓库根目录 pytest.ini（仅 tests/ 与 lt_his 单测，不收集运行脚本）。
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"

exec python3 -m pytest -q "$@"
