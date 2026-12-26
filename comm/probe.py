# -*- coding: utf-8 -*-
"""现场探测原语：解析 GPU 拓扑。

只放 gpu_perf 与 switch_stress 都要读的事实。分组怎么用、怎样算通过，
仍由各套件自己判定。本文件只用标准库，随套件上传到 DUT。
"""
from __future__ import annotations

import re

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
CONN_RE = re.compile(r"^(X|PIX|PXB|PHB|NODE|SYS|NV\d+)$")
_GPU_RE = re.compile(r"GPU\d+")


def strip_ansi(text):
    return ANSI_RE.sub("", text or "")


def topo_rows(text):
    """``nvidia-smi topo -m`` → ``(ids, conns, tails)``。

    行不齐或没有 GPU 行时返回 ``None``。``tails`` 是互连矩阵后面的列，
    通常是 CPU / NUMA。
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
    """按 PIX 连通分量分组，组内和组间都按首个 GPU 序号排序。"""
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
