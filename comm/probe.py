# -*- coding: utf-8 -*-
"""探测原语：在“跑工具的那台机器”上定位 PCIe/GPU 工具并解析 GPU 拓扑。

gpu_perf 与 switch_stress 各自维护过一份「工具可能装在哪」+「nvidia-smi
topo -m 怎么解」的知识，容易随硬件漂移。这里只收敛这两块**按套件重复**的
知识；选择策略（打分 / 歧义 / 归属判定）仍留在各套件，避免改变既有行为。

约定：只用标准库——本文件随套件上传到 DUT（见各套件 remote_runner 的
``_COMM_UPLOAD``）。
"""
from __future__ import annotations

import glob
import os
import re

__all__ = [
    "ANSI_RE",
    "CONN_RE",
    "strip_ansi",
    "is_exec",
    "find_file",
    "topo_rows",
    "topo_components",
    "NCCL_HOME_GLOBS",
    "NVB_BINARY_GLOBS",
    "nccl_home_candidates",
    "nvbandwidth_candidates",
]

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# nvidia-smi topo -m 的互连标记；PIX 表示同挂一个 PCIe switch。
CONN_RE = re.compile(r"^(X|PIX|PXB|PHB|NODE|SYS|NV\d+)$")
_GPU_RE = re.compile(r"GPU\d+")

# nccl-tests build 目录可能出现的位置（/opt、/、/root、/home、/usr/local 下常见布局）。
NCCL_HOME_GLOBS = (
    "/opt/offline/software/nccl-tests*/build",
    "/opt/nccl-tests*/build",
    "/opt/nccl-tests*",
    "/nccl-tests*/build",
    "/nccl-tests*",
    "/root/nccl-tests*/build",
    "/root/nccl-tests*",
    "/home/*/nccl-tests*/build",
    "/home/*/nccl-tests*",
    "/usr/local/nccl-tests*/build",
    "/usr/local/nccl-tests*",
    os.path.expanduser("~/nccl-tests*/build"),
)
# nvbandwidth 二进制可能出现的路径。
NVB_BINARY_GLOBS = (
    "/opt/offline/software/nvbandwidth*/build/nvbandwidth",
    "/opt/nvbandwidth*/build/nvbandwidth",
    "/opt/nvbandwidth*/nvbandwidth",
    "/nvbandwidth*/build/nvbandwidth",
    "/nvbandwidth*/nvbandwidth",
    "/root/nvbandwidth*/build/nvbandwidth",
    "/root/nvbandwidth*/nvbandwidth",
    "/home/*/nvbandwidth*/build/nvbandwidth",
    "/home/*/nvbandwidth*/nvbandwidth",
    "/usr/local/bin/nvbandwidth",
    "/usr/local/nvbandwidth*/build/nvbandwidth",
    "/usr/local/nvbandwidth*/nvbandwidth",
)
# nvbandwidth 已知解包目录：glob 之外再做一层限量 walk 兜底。
_NVB_WALK_ROOTS = ("/opt/offline/software/nvbandwidth-0.8", "/opt/nvbandwidth-0.8")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def is_exec(path: str) -> bool:
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def find_file(cands):
    for cand in cands:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def _dedupe(paths):
    out, seen = [], set()
    for path in paths:
        if not path:
            continue
        real = os.path.abspath(path)
        if real in seen:
            continue
        seen.add(real)
        out.append(real)
    return out


def topo_rows(text):
    """``nvidia-smi topo -m`` → ``(ids, conns, tails)``。

    行/列不齐、无 GPU 行都返回 ``None``。``ids`` 为 GPU 序号，
    ``conns[a][b]`` 为第 a 行第 b 列的互连标记（PIX/PXB/…），
    ``tails[a]`` 为该行互连矩阵之后的剩余列（NUMA 等，可能为空）。
    """
    rows = []
    for line in strip_ansi(text).splitlines():
        parts = line.split()
        if len(parts) < 2 or not _GPU_RE.fullmatch(parts[0]):
            continue
        if not CONN_RE.match(parts[1]):
            continue
        rows.append(parts)
    if not rows:
        return None
    n = len(rows)
    ids, conns, tails = [], [], []
    for parts in rows:
        if len(parts) < 1 + n:
            return None
        ids.append(int(parts[0][3:]))
        conns.append(parts[1:1 + n])
        tails.append(parts[1 + n:])
    return ids, conns, tails


def topo_components(ids, conns):
    """按 PIX 连通分量分组（并查集），返回按首元素排序的 id 列表。"""
    parent = {g: g for g in ids}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a in range(len(ids)):
        for b in range(len(ids)):
            if conns[a][b] == "PIX":
                ra, rb = find(ids[a]), find(ids[b])
                if ra != rb:
                    parent[rb] = ra
    comp = {}
    for g in ids:
        comp.setdefault(find(g), []).append(g)
    groups = [sorted(v) for v in comp.values()]
    groups.sort(key=lambda g: g[0])
    return groups


def nccl_home_candidates(explicit: str = ""):
    """nccl-tests build 目录候选：显式/NCCL_HOME → 常见布局 → /opt 扫描。

    返回去重后的绝对路径列表（有效性由调用方校验）。
    """
    env = str(explicit or os.environ.get("NCCL_HOME") or "").strip()
    cands = []
    if env:
        cands.append(env)
        if os.path.isfile(env):
            cands.append(os.path.dirname(env))
        cands.append(os.path.join(env, "build"))
    for pattern in NCCL_HOME_GLOBS:
        cands.extend(sorted(glob.glob(pattern)))
    if os.path.isdir("/opt"):
        try:
            for name in os.listdir("/opt"):
                if "nccl" in name.lower():
                    cands.append(os.path.join("/opt", name, "build"))
        except OSError:
            pass
    return _dedupe(cands)


def nvbandwidth_candidates(explicit: str = ""):
    """nvbandwidth 二进制候选：显式/NVBANDWIDTH → 常见路径 → 限量 walk。"""
    env = str(explicit or os.environ.get("NVBANDWIDTH") or "").strip()
    cands = [
        env,
        "/usr/local/bin/nvbandwidth",
        "/opt/nvbandwidth-0.8/build/nvbandwidth",
        "/opt/offline/software/nvbandwidth-0.8/build/nvbandwidth",
        "/root/nvbandwidth-0.8/build/nvbandwidth",
        os.path.expanduser("~/nvbandwidth-0.8/build/nvbandwidth"),
    ]
    for pattern in NVB_BINARY_GLOBS:
        cands.extend(sorted(glob.glob(pattern)))
    for root in _NVB_WALK_ROOTS:
        if not os.path.isdir(root):
            continue
        base_depth = root.count(os.sep)
        for dirpath, dirs, files in os.walk(root):
            if dirpath.count(os.sep) - base_depth > 3:
                dirs[:] = []
                continue
            if "nvbandwidth" in files:
                cands.append(os.path.join(dirpath, "nvbandwidth"))
    return _dedupe(cands)
