# -*- coding: utf-8 -*-
"""switch_stress 工具发现与 pcie_pattern 构建（nccl / nvbandwidth / nvcc）。

已从 run_suite 抽出；原文件再导出，调用点不变。
纯本地文件系统扫描 + 子进程编译；短名解析经 comm.tool_resolve。
依赖 ctx（Ctx）的 nccl_exe 仍留在 run_suite。
"""

from __future__ import annotations

import glob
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


def _ensure_comm_importable():
    """工具查找要导入 ``comm.tool_resolve``，路径规则与套件解析相同。"""
    here = ROOT
    chosen = ""
    for root in (here, os.path.dirname(here)):
        if os.path.isfile(os.path.join(root, "comm", "tool_resolve.py")):
            chosen = root
            break
    if not chosen:
        return
    if chosen in sys.path:
        sys.path.remove(chosen)
    sys.path.insert(0, chosen)
    loaded = sys.modules.get("comm")
    loaded_file = os.path.abspath(getattr(loaded, "__file__", "") or "")
    expected = os.path.abspath(os.path.join(chosen, "comm"))
    if loaded is not None and os.path.dirname(loaded_file) != expected:
        for name in list(sys.modules):
            if name == "comm" or name.startswith("comm."):
                del sys.modules[name]


_ensure_comm_importable()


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

    优先 ``NCCL_HOME``；再扫常见安装位置（含 ``/home/*/nccl-tests*/build``），
    与 ``comm.tool_resolve`` / ``gpu_perf`` 口径对齐。套件上传到 DUT 后仍可独立运行。
    """
    env = (os.environ.get("NCCL_HOME") or "").strip()
    cands = []
    if env:
        cands.append(env)
        # 有人把 NCCL_HOME 指到二进制本身或上级目录
        if os.path.isfile(env):
            cands.append(os.path.dirname(env))
        parent = os.path.join(env, "build")
        cands.append(parent)
        for cand in cands:
            if _nccl_home_ok(cand):
                return os.path.abspath(cand)
    # 短名解析与工程其它入口同一套规则；歧义时不改走目录扫描里的第一份。
    try:
        from comm.tool_resolve import ToolResolveError, expand_tool_field
        resolved = expand_tool_field("nccl_home", prefer="path")
        if _nccl_home_ok(resolved):
            return os.path.abspath(resolved)
    except ToolResolveError as ex:
        if "ambiguous" in str(ex).lower():
            return ""
    except Exception:
        pass
    patterns = (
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
    for pat in patterns:
        cands.extend(sorted(glob.glob(pat)))
    if os.path.isdir("/opt"):
        try:
            for name in os.listdir("/opt"):
                if "nccl" in name.lower():
                    cands.append(os.path.join("/opt", name, "build"))
        except OSError:
            pass
    # 去重保序
    seen = set()
    for cand in cands:
        if not cand:
            continue
        path = os.path.abspath(cand)
        if path in seen:
            continue
        seen.add(path)
        if _nccl_home_ok(path):
            return path
    return ""


def find_nvb():
    env = (os.environ.get("NVBANDWIDTH") or "").strip()
    try:
        from comm.tool_resolve import ToolResolveError, expand_tool_field
        resolved = expand_tool_field("nvbandwidth", prefer="binary")
        if resolved and os.path.isfile(resolved) and os.access(resolved, os.X_OK):
            return os.path.abspath(resolved)
    except ToolResolveError as ex:
        if "ambiguous" in str(ex).lower():
            return ""
    except Exception:
        pass
    cands = [
        env,
        "/usr/local/bin/nvbandwidth",
        "/opt/nvbandwidth-0.8/build/nvbandwidth",
        "/opt/offline/software/nvbandwidth-0.8/build/nvbandwidth",
        "/root/nvbandwidth-0.8/build/nvbandwidth",
        os.path.expanduser("~/nvbandwidth-0.8/build/nvbandwidth"),
    ]
    for pat in (
        "/opt/nvbandwidth*/build/nvbandwidth",
        "/opt/nvbandwidth*/nvbandwidth",
        "/nvbandwidth*/build/nvbandwidth",
        "/nvbandwidth*/nvbandwidth",
        "/opt/offline/software/nvbandwidth*/build/nvbandwidth",
        "/root/nvbandwidth*/build/nvbandwidth",
        "/root/nvbandwidth*/nvbandwidth",
        "/home/*/nvbandwidth*/build/nvbandwidth",
        "/home/*/nvbandwidth*/nvbandwidth",
    ):
        cands.extend(sorted(glob.glob(pat)))
    for root in ("/opt/offline/software/nvbandwidth-0.8", "/opt/nvbandwidth-0.8"):
        if not os.path.isdir(root):
            continue
        base_depth = root.count(os.sep)
        for dirpath, dirs, files in os.walk(root):
            if dirpath.count(os.sep) - base_depth > 3:
                dirs[:] = []
                continue
            if "nvbandwidth" in files:
                cands.append(os.path.join(dirpath, "nvbandwidth"))
    seen = set()
    for cand in cands:
        if not cand:
            continue
        path = os.path.abspath(cand)
        if path in seen:
            continue
        seen.add(path)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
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
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  universal_newlines=True, env=env, timeout=180)
        except subprocess.TimeoutExpired:
            notes.append("nvcc timed out after 180s\n")
            continue
        notes.append(proc.stdout or "")
        if proc.returncode == 0 and os.path.isfile(bin_path):
            try:
                os.chmod(bin_path, 0o755)
            except OSError:
                pass
            return bin_path
    sys.stderr.write("".join(notes))
    return ""
