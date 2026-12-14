#!/usr/bin/env bash
# 生成 nvidia-smi 可见 GPU 与 NUMA/PCIe 粗映射，辅助改 tools_config.json topology
set -euo pipefail
echo "=== nvidia-smi -L ==="
nvidia-smi -L
echo
echo "=== index / PCI bus / numa ==="
nvidia-smi --query-gpu=index,name,pci.bus_id,pci.domain --format=csv
echo
if command -v nvidia-smi >/dev/null; then
  echo "=== topo matrix (brief) ==="
  nvidia-smi topo -m 2>/dev/null || true
fi
echo
echo "建议：同一 Switch 下四卡填 same_sw_a / same_sw_b；跨 Switch 选一对角填 cross_sw_pair。"
