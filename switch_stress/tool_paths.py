# -*- coding: utf-8 -*-
"""switch_stress 工具发现与 pcie_pattern 构建（nccl / nvbandwidth / nvcc）。

已从 run_suite 抽出；原文件再导出，调用点不变。
纯本地文件系统扫描 + 子进程编译；短名解析经 comm.tool_resolve。
依赖 ctx（Ctx）的 nccl_exe 仍留在 run_suite。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

__all__ = [
    "ROOT",
    "child_env",
    "_nccl_home_ok",
    "find_nccl",
    "find_nvb",
    "find_nvcc",
    "ensure_pattern",
]

ROOT = os.path.dirname(os.path.abspath(__file__))


def child_env(extra=None):
    env = os.environ.copy()
    env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    env["LC_ALL"] = "C"
    if extra:
        env.update(extra)
    return env


def _nccl_home_ok(path):
    """Directory that looks like nccl-tests build (至少有 all_reduce_perf)。"""
    if not path or not os.path.isdir(path):
        return False
    return os.path.isfile(os.path.join(path, "all_reduce_perf"))


def find_nccl():
    """自动找 nccl-tests 的 build 目录。

    候选位置统一来自 ``comm.probe``（含 ``NCCL_HOME`` 与常见安装位置）；
    再退回 ``comm.tool_resolve`` 的 basename walk。套件上传到 DUT 后仍可独立运行。
    """
    from comm.probe import nccl_home_candidates

    for cand in nccl_home_candidates():
        if _nccl_home_ok(cand):
            return os.path.abspath(cand)
    try:
        from comm.tool_resolve import expand_tool_field
        resolved = expand_tool_field("nccl_home", prefer="path")
        if _nccl_home_ok(resolved):
            return os.path.abspath(resolved)
    except Exception:
        pass
    return ""


def find_nvb():
    """自动找 nvbandwidth 二进制（候选位置来自 ``comm.probe``）。"""
    from comm.probe import nvbandwidth_candidates

    for cand in nvbandwidth_candidates():
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return os.path.abspath(cand)
    try:
        from comm.tool_resolve import expand_tool_field
        resolved = expand_tool_field("nvbandwidth", prefer="binary")
        if resolved and os.path.isfile(resolved) and os.access(resolved, os.X_OK):
            return os.path.abspath(resolved)
    except Exception:
        pass
    found = shutil.which("nvbandwidth")
    if found:
        return found
    return ""


def find_nvcc():
    found = shutil.which("nvcc")
    if found:
        return found
    cands = ["/usr/local/cuda/bin/nvcc"]
    base = "/usr/local"
    if os.path.isdir(base):
        names = [name for name in os.listdir(base) if name.startswith("cuda")]
        for name in sorted(names, reverse=True):
            cands.append(os.path.join(base, name, "bin", "nvcc"))
    for cand in cands:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def ensure_pattern():
    cu = os.path.join(ROOT, "pcie_pattern.cu")
    bin_path = os.path.join(ROOT, "pcie_pattern")
    if os.path.isfile(bin_path) and os.path.getmtime(bin_path) >= os.path.getmtime(cu):
        return bin_path
    nvcc = find_nvcc()
    if not nvcc:
        return ""
    env = os.environ.copy()
    env["PATH"] = os.path.dirname(nvcc) + os.pathsep + env.get("PATH", "")
    attempts = [
        [nvcc, "-O2", "-std=c++14", "-o", bin_path, cu,
         "-gencode", "arch=compute_80,code=sm_80",
         "-gencode", "arch=compute_89,code=sm_89",
         "-gencode", "arch=compute_90,code=sm_90"],
        [nvcc, "-O2", "-std=c++14", "-o", bin_path, cu,
         "-gencode", "arch=compute_80,code=sm_80",
         "-gencode", "arch=compute_89,code=sm_89"],
        [nvcc, "-O2", "-std=c++14", "-o", bin_path, cu],
    ]
    notes = []
    for cmd in attempts:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, env=env)
        notes.append(proc.stdout or "")
        if proc.returncode == 0 and os.path.isfile(bin_path):
            try:
                os.chmod(bin_path, 0o755)
            except OSError:
                pass
            return bin_path
    sys.stderr.write("".join(notes))
    return ""
