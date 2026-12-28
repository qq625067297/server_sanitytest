# -*- coding: utf-8 -*-
"""gpu_perf 纯解析 / 格式化原语。

从 ``gpu_perf/run_gpu_perf.py`` 抽出无副作用部分：ANSI 清理、数值/文本格式化、
crosslink 端口解析、命令模板展开，以及 nvidia-smi / nvbandwidth / NCCL /
p2pBandwidthLatencyTest 等输出解析。``run_gpu_perf`` 以 ``from ... import *``
再导出这些名字，既有调用点保持不变。

注意：``run_gpu_perf.py`` 会被部署到 DUT 直接运行（远端 ``run_gpu_perf`` 以目录
方式上传 ``run_gpu_perf.py`` + 同级文件），故调用方采用双模式导入
（``gpu_perf.perf_parse`` 失败时退回同目录顶层模块），并在上传清单里带上本文件。
工具路径发现/解析（``search_*`` / ``_expand_tool_name`` / ``resolve_tools``）
依赖运行时 monkeypatch，仍留在 ``run_gpu_perf`` 内。
"""
from __future__ import annotations

import datetime
import json
import os
import re
import shlex
import sys


def _ensure_comm_importable():
    """Put the project ``comm`` package ahead of a same-named site package.

    ``crosslink_tokens`` imports ``comm.crosslink_fun``. The suite may be
    started from ``gpu_perf/`` or from a flat DUT directory that carries the
    uploaded ``comm`` package. Jupyter also installs a package named ``comm``.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    chosen = ""
    for root in (here, os.path.dirname(here)):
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

__all__ = [
    "ANSI",
    "now_stamp",
    "strip_ansi",
    "mean",
    "spread_pct",
    "fmt",
    "round_json",
    "gpu_csv",
    "format_nccl_env",
    "crosslink_tokens",
    "parse_fabric_ports",
    "crosslink_endpoints",
    "format_cmd",
    "replace_flag",
    "apply_nccl_iters",
    "parse_env_assignments",
    "parse_gpus",
    "parse_topo",
    "apply_group_override",
    "parse_nvb",
    "nccl_columns",
    "parse_nccl_rows",
    "choose_busbw",
    "parse_nccl",
    "matrix_after",
    "high_cluster",
    "spread_set",
    "off_pairs",
    "snippet_lines",
    "nccl_snippet",
]

ANSI = re.compile(r"\x1b\[[0-9;]*m")


def now_stamp():
    # 与工程其它 run 目录一致：YYYYMMDDHHMMSS（无下划线）
    try:
        from comm.logger import run_stamp
        return run_stamp()
    except Exception:
        return datetime.datetime.now().strftime("%Y%m%d%H%M%S")


def strip_ansi(text):
    return ANSI.sub("", text or "")


def mean(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return sum(vals) / float(len(vals))


def spread_pct(vals):
    vals = [v for v in vals if v is not None]
    if len(vals) < 2:
        return 0.0
    mid = mean(vals)
    if mid <= 0:
        return 100.0
    return (max(vals) - min(vals)) / mid * 100.0


def fmt(val):
    if val is None:
        return "-"
    return "%.2f" % val


def round_json(obj):
    # 带宽按工具和报告一样保留两位。直接 dump 浮点会带出 56.136224999999996 这种尾巴。
    if isinstance(obj, float):
        return float("%.2f" % obj)
    if isinstance(obj, dict):
        return {key: round_json(val) for key, val in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [round_json(val) for val in obj]
    return obj


def gpu_csv(gpus):
    return ",".join(str(g) for g in gpus)


def format_nccl_env(env):
    keys = [key for key in sorted(env) if key.startswith("NCCL_") or key == "CUDA_VISIBLE_DEVICES"]
    return " ".join("%s=%s" % (key, env[key]) for key in keys)


def crosslink_tokens(spec):
    # "0 20 0 1 4 0" 或 "0,20,0,1,4,0"：上游 switch、端口、时钟，下游 switch、端口、时钟。
    from comm.crosslink_fun import CROSSLINK_SIX, classify_crosslink, parse_crosslink_spec

    if classify_crosslink(spec, empty_means="none") != CROSSLINK_SIX:
        return None
    six, _ = parse_crosslink_spec(spec, empty_means="none")
    return list(six) if six else None


def parse_fabric_ports(text):
    # port all 里 Type F-USP 是 fabric USP，F-DSP 是 fabric DSP。
    # 没设置 fabric 时这两行不会出现。State 为 UP 才是已经 link。
    found = []
    for line in strip_ansi(text).splitlines():
        match = re.match(r"^\s*(\d+)\s+(\d+)\s+(\S+)\b(.*)$", line)
        if not match:
            continue
        tail = match.group(4).split()
        if not tail or tail[-1].upper() not in ("UP", "DOWN"):
            continue
        kind = match.group(3).upper()
        if kind not in ("F-USP", "F-DSP"):
            continue
        found.append({
            "stn": int(match.group(1)),
            "port": int(match.group(2)),
            "type": kind,
            "state": "UP" if tail[-1].upper() == "UP" else "Down",
        })
    return found


def crosslink_endpoints(spec, json_text=""):
    if isinstance(spec, (list, tuple)) and len(spec) == 6:
        return [(int(spec[0]), int(spec[1])), (int(spec[3]), int(spec[4]))]
    if not json_text:
        return []
    try:
        data = json.loads(json_text)
    except ValueError:
        return []
    ends = []
    for item in data.get("configs") or []:
        for side in ("usp", "dsp"):
            node = item.get(side) or {}
            if node.get("switch") is None or node.get("port") is None:
                continue
            ends.append((int(node["switch"]), int(node["port"])))
    return ends


def format_cmd(template, **values):
    text = str(template or "")
    for key, value in values.items():
        text = text.replace("{%s}" % key, "" if value is None else str(value))
    parts = []
    for part in shlex.split(text):
        if part and not part.endswith("="):
            parts.append(part)
    return parts


def replace_flag(argv, flag, value):
    if not value:
        return list(argv)
    out = []
    skip = False
    replaced = False
    for token in argv:
        if skip:
            skip = False
            continue
        if token == flag:
            out.extend([flag, str(value)])
            skip = True
            replaced = True
        else:
            out.append(token)
    if not replaced:
        out.extend([flag, str(value)])
    return out


def apply_nccl_iters(argv, iters, warmup):
    if not iters:
        return list(argv)
    out = []
    skip = False
    replaced = False
    for token in argv:
        if skip:
            skip = False
            continue
        if token == "-n":
            out.extend(["-n", str(iters)])
            skip = True
            replaced = True
        elif token == "-w":
            out.extend(["-w", str(warmup)])
            skip = True
        else:
            out.append(token)
    if not replaced:
        out.extend(["-n", str(iters), "-w", str(warmup)])
    return out


def parse_env_assignments(text):
    env = {}
    for part in re.split(r"[\s,]+", (text or "").strip()):
        if not part or "=" not in part:
            continue
        key, value = part.split("=", 1)
        if key:
            env[key] = value
    return env


def parse_gpus(text):
    ids = []
    for line in strip_ansi(text).splitlines():
        m = re.match(r"GPU\s+(\d+):", line.strip())
        if m:
            ids.append(int(m.group(1)))
    return ids


def parse_topo(text):
    """``nvidia-smi topo -m`` → 同挂一个 PCIe switch 的 GPU 组。

    矩阵解析在 ``comm.probe``。这里只保留本套件的输出：组内升序，只留至少
    2 张卡的组；没有 GPU 行时返回 ``None``。
    """
    from comm.probe import topo_components, topo_rows

    parsed = topo_rows(text)
    if parsed is None:
        return None
    ids, conns, _tails = parsed
    return [group for group in topo_components(ids, conns) if len(group) >= 2]


def apply_group_override(groups):
    a = os.environ.get("SW_A", "").strip()
    b = os.environ.get("SW_B", "").strip()
    if a and b:
        return [
            [int(x) for x in a.split(",") if x.strip()],
            [int(x) for x in b.split(",") if x.strip()],
        ]
    return groups


def parse_nvb(text):
    raw = text.strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        data = json.loads(raw[start:end + 1])
    except ValueError:
        return None
    cases = data.get("nvbandwidth", {}).get("testcases") or data.get("testcases") or []
    if not cases:
        return None
    case = cases[0]
    matrix = []
    for row in case.get("bandwidth_matrix") or []:
        nums = []
        for cell in row:
            try:
                nums.append(float(cell))
            except (TypeError, ValueError):
                nums.append(None)
        matrix.append(nums)
    flat = [v for row in matrix for v in row if v is not None]
    return {
        "name": case.get("name", ""),
        "status": case.get("status", ""),
        "matrix": matrix,
        "values": flat,
        "description": case.get("bandwidth_description", ""),
    }


def nccl_columns(header_line):
    # 同一表头里 time/algbw/busbw 出现两次：先 out-of-place，后 in-place。
    cols = []
    seen = {}
    for match in re.finditer(r"[A-Za-z#][\w#]*", header_line):
        name = match.group()
        if name == "#":
            continue
        seen[name] = seen.get(name, 0) + 1
        if seen[name] > 1 and name in ("time", "algbw", "busbw", "#wrong"):
            name = name + "_inplace"
        cols.append((name, match.end()))
    return cols


def parse_nccl_rows(text):
    # 表头按固定宽度右对齐。hypercube 的 redop 为空，不能按空格切列。
    cols = None
    rows = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") and "busbw" in stripped and "size" in stripped and "(B)" not in stripped:
            cols = nccl_columns(line)
            continue
        if not cols or not stripped or not stripped[0].isdigit():
            continue
        rec = {}
        for match in re.finditer(r"\S+", line):
            end = match.end()
            best = None
            dist = None
            for name, header_end in cols:
                gap = abs(end - header_end)
                if dist is None or gap < dist:
                    dist = gap
                    best = name
            if best and best not in rec:
                rec[best] = match.group()
        raw_bw = rec.get("busbw_inplace", rec.get("busbw"))
        if raw_bw is None or "size" not in rec:
            continue
        try:
            rows.append({
                "busbw": float(raw_bw),
                "algbw": float(rec["algbw_inplace"]) if "algbw_inplace" in rec else (float(rec["algbw"]) if "algbw" in rec else None),
                "size": int(float(rec["size"])),
                "line": stripped,
            })
        except ValueError:
            continue
    return rows


def choose_busbw(rows):
    # 取不小于 8MB、且不低于峰值 85% 的最大消息。末尾掉点不代表平台带宽。
    if not rows:
        return None
    floor_size = 8 * 1024 * 1024
    large = [row for row in rows if row["size"] >= floor_size and row["busbw"] > 0]
    pool = large or [row for row in rows if row["busbw"] > 0] or rows
    best = max(row["busbw"] for row in pool)
    near = [row for row in pool if row["busbw"] >= best * 0.85]
    return max(near, key=lambda row: row["size"])


def parse_nccl(text):
    return choose_busbw(parse_nccl_rows(text))


def matrix_after(text, title, stop_blank=True):
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if title not in line:
            continue
        rows = []
        for nxt in lines[i + 1:]:
            parts = nxt.split()
            if not parts:
                if rows and stop_blank:
                    break
                continue
            if parts[0] in ("D\\D", "GPU", "CPU") or parts[0].endswith("D\\D"):
                continue
            try:
                int(parts[0])
                nums = [float(x) for x in parts[1:]]
            except ValueError:
                if rows:
                    break
                continue
            rows.append(nums)
        return rows
    return None


def high_cluster(vals):
    # 链路刚训练上来时，矩阵里会混进几格 Gen1 数字。表上用已经跑满的那一档。
    vals = [v for v in vals if v is not None and v > 1.0]
    if not vals:
        return []
    top = max(vals)
    picked = [v for v in vals if v >= top * 0.75]
    return picked or vals


def spread_set(vals):
    raw = [v for v in vals if v]
    kept = high_cluster(vals)
    if kept and len(kept) * 2 >= len(raw):
        return kept
    return raw


def off_pairs(rows, gpus, groups, same):
    picked = []
    if not rows:
        return picked
    n = len(rows)
    group_of = {}
    for group in groups:
        for g in group:
            group_of[g] = id(group)
    for i in range(n):
        if i >= len(gpus) or i >= len(rows[i]):
            continue
        for j in range(len(rows[i])):
            if i == j or j >= len(gpus):
                continue
            gi, gj = gpus[i], gpus[j]
            together = group_of.get(gi) is not None and group_of.get(gi) == group_of.get(gj)
            if together == same:
                picked.append(rows[i][j])
    return picked


def snippet_lines(text, keys, limit=12):
    lines = []
    want = False
    for line in text.splitlines():
        if any(k in line for k in keys):
            want = True
        if want:
            if line.strip():
                lines.append(line.rstrip())
            elif lines:
                break
        if len(lines) >= limit:
            break
    return "\n".join(lines)


def nccl_snippet(text):
    # 表上的数字仍按峰值附近的最大消息判定，HTML 保留全部消息大小。
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        s = line.strip()
        if "out-of-place" in s or (s.startswith("#") and "busbw" in s and "size" in s and "(B)" not in s):
            start = i
            break
    if start is None:
        return ""
    kept = []
    for line in lines[start:]:
        s = line.strip()
        if not s:
            if kept:
                break
            continue
        if s.startswith("#") or s[0].isdigit():
            kept.append(s)
            continue
        if kept:
            break
    return "\n".join(kept)
