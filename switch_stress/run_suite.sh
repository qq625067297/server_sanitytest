#!/bin/bash
# 在 GPU 服务器上运行。用法见 测试用例.md
cd "$(dirname "$0")"
exec python3 run_suite.py "$@"
