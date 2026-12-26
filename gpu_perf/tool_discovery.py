# -*- coding: utf-8 -*-
"""GPU 工具（nccl / nvbandwidth / p2p / diagnostics）发现、搜索与配置解析。

已从 run_gpu_perf 抽出；原文件再导出，调用点不变。
纯本地文件系统扫描 + 打分；短名/路径展开经 comm.tool_resolve。
工具路径校验与告警输出（configured_tool_errors / require_tools）仍留在
run_gpu_perf（依赖 announce）。
"""

from __future__ import annotations

import glob
import json
import os
import re
import sys

__all__ = [
    "ROOT",
    "PROJECT_ROOT",
    "PATH_KEYS",
    "NCCL_TESTS",
    "find_file",
    "TOOL_SHORT_DEFAULTS",
    "_is_short_tool_name",
    "load_tools",
    "tool_value",
    "is_exec",
    "loc_bonus",
    "depth_bonus",
    "choose_unique",
    "glob_existing",
    "walk_files",
    "_SEARCH_CACHE",
    "search_nccl",
    "search_nvb",
    "search_p2p",
    "search_diag",
    "_expand_tool_name",
    "find_nccl",
    "find_nvb",
    "find_p2p",
    "find_diag",
    "save_discovered",
    "_tool_path_ok",
    "resolve_tools",
]

ROOT = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(ROOT, ".."))


def _ensure_comm_importable():
    """Put the project ``comm`` package ahead of a same-named site package.

    ``run_gpu_perf.py`` is started from the ``gpu_perf`` directory, so the repo
    root is otherwise absent from ``sys.path``. On the DUT the uploaded ``comm``
    sits beside this file. Jupyter also installs a package named ``comm``.
    """
    chosen = ""
    for root in (ROOT, PROJECT_ROOT):
        if os.path.isfile(os.path.join(root, "comm", "crosslink_fun.py")):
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

PATH_KEYS = ("nccl_home", "nvbandwidth", "p2p_test", "diag_home", "crosslink_json")

NCCL_TESTS = [
    "all_reduce_perf",
    "all_gather_perf",
    "alltoall_perf",
]


def find_file(cands):
    for cand in cands:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


# Config short names → catalog keys (persisted in tools.json; runtime expands).
TOOL_SHORT_DEFAULTS = {
    "nccl_home": "nccl_home",
    "nvbandwidth": "nvbandwidth",
    "p2p_test": "p2pBandwidthLatencyTest",
    "diag_home": "diagnostics",
}


def _is_short_tool_name(text):
    """Bare token like ``nvbandwidth`` / ``diagnostics`` — not a relative path."""
    text = (text or "").strip()
    if not text or os.path.isabs(text):
        return False
    if "/" in text or "\\" in text or text.startswith("."):
        return False
    return True


def load_tools(path):
    if not path:
        return {}, ""
    if not os.path.isfile(path):
        raise SystemExit("配置文件不存在: %s" % path)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except ValueError as ex:
        raise SystemExit("配置文件不是合法 JSON: %s (%s)" % (path, ex))
    if not isinstance(data, dict):
        raise SystemExit("配置文件必须是 JSON 对象: %s" % path)
    base = os.path.dirname(os.path.abspath(path))
    cleaned = {}
    for key, value in data.items():
        if str(key).startswith("_"):
            continue
        if isinstance(value, dict):
            cleaned[key] = {
                str(k): "" if v is None else str(v)
                for k, v in value.items()
                if not str(k).startswith("_")
            }
            continue
        text = "" if value is None else str(value).strip()
        if key in PATH_KEYS and text and not os.path.isabs(text):
            from comm.crosslink_fun import CROSSLINK_JSON, classify_crosslink
            # crosslink_json 仅在真正是 json 路径时才相对化；auto / 六整数保持原样
            if key == "crosslink_json":
                if classify_crosslink(text, empty_means="none") != CROSSLINK_JSON:
                    cleaned[key] = text
                    continue
            # Short catalog names must NOT be joined onto the config directory
            # (``"nvbandwidth"`` → ``…/gpu_perf/nvbandwidth`` was wrong).
            if _is_short_tool_name(text):
                cleaned[key] = text
                continue
            text = os.path.normpath(os.path.join(base, text))
        cleaned[key] = text
    return cleaned, os.path.abspath(path)


def tool_value(cfg, key):
    return (cfg or {}).get(key, "") or ""


def is_exec(path):
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def loc_bonus(path):
    if path.startswith("/opt/"):
        return 30
    if path.startswith("/usr/local/"):
        return 20
    if path.startswith("/root/"):
        return 10
    return 0


def depth_bonus(path):
    return max(0, 16 - path.count("/"))


def choose_unique(cands, score_fn):
    # 同分的候选不猜测。只有唯一最高分才写进配置。
    best = {}
    for cand in cands:
        if not cand or not os.path.exists(cand):
            continue
        score = score_fn(cand)
        if score <= 0:
            continue
        real = os.path.realpath(cand)
        prev = best.get(real)
        if prev is None or score > prev[0]:
            best[real] = (score, real)
    if not best:
        return "", []
    ranked = sorted(best.values(), key=lambda item: (-item[0], len(item[1]), item[1]))
    top = ranked[0][0]
    winners = [path for score, path in ranked if score == top]
    if len(winners) == 1:
        return winners[0], []
    return "", winners


def glob_existing(patterns):
    found = []
    for pattern in patterns:
        found.extend(glob.glob(pattern))
    return found


def walk_files(names, max_depth=6):
    roots = ["/opt", "/usr/local", "/root", "/home"]
    skip = {".git", "proc", "sys", "dev", "node_modules", "__pycache__", ".cache", "open-gpu-kernel-modules"}
    wanted = set(names)
    found = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        base_depth = root.count("/")
        for dirpath, dirnames, filenames in os.walk(root):
            if dirpath.count("/") - base_depth >= max_depth:
                dirnames[:] = []
                continue
            dirnames[:] = [name for name in dirnames if name not in skip and not name.startswith(".")]
            for name in wanted.intersection(filenames):
                found.append(os.path.join(dirpath, name))
    return found


_SEARCH_CACHE = {}


def search_nccl():
    if "nccl" in _SEARCH_CACHE:
        return _SEARCH_CACHE["nccl"]

    def score(path):
        if not os.path.isdir(path) or not is_exec(os.path.join(path, "all_reduce_perf")):
            return 0
        hits = sum(1 for name in NCCL_TESTS if is_exec(os.path.join(path, name)))
        build_bonus = 40 if "/build" in path and "/src/" not in path else 0
        return hits * 100 + build_bonus + loc_bonus(path) + depth_bonus(path)

    cands = [os.environ.get("NCCL_HOME", "")]
    cands.extend(glob_existing([
        "/opt/nccl-tests*/build",
        "/opt/nccl-tests*",
        "/opt/offline/software/nccl-tests*/build",
        "/nccl-tests*/build",
        "/nccl-tests*",
        "/root/nccl-tests*/build",
        "/root/nccl-tests*",
        "/home/*/nccl-tests*/build",
        "/home/*/nccl-tests*",
        "/usr/local/nccl-tests*/build",
        "/usr/local/nccl-tests*",
    ]))
    found, ties = choose_unique(cands, score)
    if not found and not ties:
        found, ties = choose_unique([os.path.dirname(path) for path in walk_files(["all_reduce_perf"])], score)
    _SEARCH_CACHE["nccl"] = (found, ties)
    return found, ties


def search_nvb():
    if "nvb" in _SEARCH_CACHE:
        return _SEARCH_CACHE["nvb"]

    def score(path):
        if os.path.basename(path) != "nvbandwidth" or not is_exec(path):
            return 0
        build_bonus = 40 if "/build/" in path else 0
        return 100 + build_bonus + loc_bonus(path) + depth_bonus(path)

    cands = [os.environ.get("NVBANDWIDTH", "")]
    cands.extend(glob_existing([
        "/opt/nvbandwidth*/build/nvbandwidth",
        "/opt/nvbandwidth*/nvbandwidth",
        "/opt/offline/software/nvbandwidth*/build/nvbandwidth",
        "/nvbandwidth*/build/nvbandwidth",
        "/nvbandwidth*/nvbandwidth",
        "/root/nvbandwidth*/build/nvbandwidth",
        "/root/nvbandwidth*/nvbandwidth",
        "/home/*/nvbandwidth*/build/nvbandwidth",
        "/home/*/nvbandwidth*/nvbandwidth",
        "/usr/local/bin/nvbandwidth",
        "/usr/local/nvbandwidth*/build/nvbandwidth",
        "/usr/local/nvbandwidth*/nvbandwidth",
    ]))
    found, ties = choose_unique(cands, score)
    if not found and not ties:
        found, ties = choose_unique(walk_files(["nvbandwidth"]), score)
    _SEARCH_CACHE["nvb"] = (found, ties)
    return found, ties


def search_p2p():
    if "p2p" in _SEARCH_CACHE:
        return _SEARCH_CACHE["p2p"]

    def score(path):
        if os.path.basename(path) != "p2pBandwidthLatencyTest" or not is_exec(path):
            return 0
        build_bonus = 40 if "/build/" in path else 0
        version = 0
        match = re.search(r"cuda-samples-(\d+)", path)
        if match:
            version = int(match.group(1))
        return 100 + version + build_bonus + loc_bonus(path) + depth_bonus(path)

    cands = [os.environ.get("P2P_TEST", "")]
    cands.extend(glob_existing([
        "/opt/cuda-samples-*/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
        "/opt/cuda-samples-*/build/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
        "/cuda-samples-*/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
        "/cuda-samples-*/build/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
        "/root/cuda-samples-*/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
        "/root/cuda-samples-*/build/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
        "/home/*/cuda-samples-*/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
        "/home/*/cuda-samples-*/build/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
        "/usr/local/cuda/samples/bin/p2pBandwidthLatencyTest",
    ]))
    found, ties = choose_unique(cands, score)
    if not found and not ties:
        found, ties = choose_unique(walk_files(["p2pBandwidthLatencyTest"]), score)
    _SEARCH_CACHE["p2p"] = (found, ties)
    return found, ties


def search_diag():
    if "diag" in _SEARCH_CACHE:
        return _SEARCH_CACHE["diag"]

    def score(path):
        if not is_exec(os.path.join(path, "diagnostics")):
            return 0
        name = os.path.basename(path.rstrip("/"))
        if "diagnostics" not in name:
            return 0
        match = re.search(r"(20\d{6})", name)
        date = int(match.group(1)) if match else 0
        if name.startswith("diagnostics_release") and path.startswith("/home/"):
            return 100000000 + date
        if name.startswith("diagnostics_release"):
            return 10000000 + date
        return date + loc_bonus(path)

    cands = [os.environ.get("DIAG_HOME", "")]
    cands.extend(glob_existing(["/home/diagnostics_*"]))
    found, ties = choose_unique(cands, score)
    if not found and not ties:
        found, ties = choose_unique([os.path.dirname(path) for path in walk_files(["diagnostics"])], score)
    _SEARCH_CACHE["diag"] = (found, ties)
    return found, ties


def _expand_tool_name(configured, prefer="path"):
    """Absolute path kept; short name → comm.tool_resolve."""
    text = str(configured or "").strip()
    if not text:
        return ""
    if os.path.isabs(text) or os.sep in text or text.startswith("~") or text.startswith("."):
        return os.path.abspath(os.path.expanduser(text))
    try:
        if PROJECT_ROOT not in sys.path:
            sys.path.insert(0, PROJECT_ROOT)
        from comm.tool_resolve import expand_tool_field
        return expand_tool_field(text, prefer=prefer)
    except Exception:
        return text


def find_nccl(cfg):
    configured = tool_value(cfg, "nccl_home")
    if configured:
        path = _expand_tool_name(configured, prefer="path")
        return path if is_exec(os.path.join(path, "all_reduce_perf")) else ""
    return search_nccl()[0]


def find_nvb(cfg):
    configured = tool_value(cfg, "nvbandwidth")
    if configured:
        path = _expand_tool_name(configured, prefer="binary")
        return path if is_exec(path) else ""
    return search_nvb()[0]


def find_p2p(cfg):
    configured = tool_value(cfg, "p2p_test")
    if configured:
        path = _expand_tool_name(configured, prefer="binary")
        return path if is_exec(path) else ""
    return search_p2p()[0]


def find_diag(cfg):
    configured = tool_value(cfg, "diag_home")
    if configured:
        path = _expand_tool_name(configured, prefer="path")
        # package name may resolve to dir; binary path → parent
        if path.endswith("/diagnostics") or os.path.basename(path) == "diagnostics":
            path = os.path.dirname(path)
        return path if is_exec(os.path.join(path, "diagnostics")) else ""
    return search_diag()[0]


def save_discovered(path, updates):
    if not updates:
        return path, []
    data = {}
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    elif not path:
        path = os.path.join(ROOT, "tools.json")
    written = []
    for key, value in updates.items():
        if str(data.get(key, "") or "").strip():
            continue
        data[key] = value
        written.append(key)
    if not written:
        return path, []
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    return path, written


def _tool_path_ok(key, cur):
    cur = str(cur or "").strip()
    if not cur or _is_short_tool_name(cur):
        return False
    if key == "diag_home":
        return is_exec(os.path.join(cur, "diagnostics"))
    if key == "nccl_home":
        return is_exec(os.path.join(cur, "all_reduce_perf"))
    return is_exec(cur)


def resolve_tools(cfg, path):
    """Resolve tool fields: short name / empty → find + verify (in-memory absolute).

    ``tools.json`` keeps **short names** (portable). Absolute paths are only
    filled at runtime. Empty keys that resolve successfully are auto-written
    back as short names (never machine-local absolute paths).
    """
    cfg = dict(cfg or {})
    original = {k: tool_value(cfg, k) for k in TOOL_SHORT_DEFAULTS}
    file_updates = {}
    ambiguous = []
    prefer_map = {
        "nccl_home": "path",
        "nvbandwidth": "binary",
        "p2p_test": "binary",
        "diag_home": "path",
    }
    search_map = {
        "nccl_home": search_nccl,
        "nvbandwidth": search_nvb,
        "p2p_test": search_p2p,
        "diag_home": search_diag,
    }

    for key, prefer in prefer_map.items():
        raw = tool_value(cfg, key)
        short = TOOL_SHORT_DEFAULTS[key]

        # 1) Expand configured value (short name or path) via tool_resolve.
        if raw:
            expanded = _expand_tool_name(raw, prefer=prefer)
            if prefer == "path" and (
                expanded.endswith("/diagnostics")
                or os.path.basename(expanded) == "diagnostics"
            ):
                expanded = os.path.dirname(expanded)
            if _tool_path_ok(key, expanded):
                cfg[key] = expanded
                continue

        # 2) Empty / broken → resolve default short name, then legacy search.
        expanded = _expand_tool_name(short, prefer=prefer)
        if prefer == "path" and (
            expanded.endswith("/diagnostics")
            or os.path.basename(expanded) == "diagnostics"
        ):
            expanded = os.path.dirname(expanded)
        if _tool_path_ok(key, expanded):
            cfg[key] = expanded
            if not str(original.get(key) or "").strip():
                file_updates[key] = short
            continue

        found, ties = search_map[key]()
        if found:
            cfg[key] = found
            if not str(original.get(key) or "").strip():
                file_updates[key] = short
        elif ties:
            ambiguous.append((key, ties))

    # Persist short names for previously empty keys only (not absolute paths).
    path, written = save_discovered(path, file_updates)
    return cfg, path, written, ambiguous
