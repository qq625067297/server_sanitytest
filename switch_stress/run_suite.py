# -*- coding: utf-8 -*-
"""双 Switch、每侧 4 GPU、Fabric 互联的压测入口。

把本目录拷到待测 GPU 服务器后：

    ./run_suite.sh --list
    ./run_suite.sh --priority P0
    ./run_suite.sh --priority P0 --stress 1800
    ./run_suite.sh --priority all
    ./run_suite.sh --case TC-P0-08 --soak 43200

门禁是同一次运行里的相对值。环境变量可改默认比例，见 --list 上方说明和 测试用例.md。
"""
from __future__ import annotations

import argparse
import csv
import glob
import io
import json
import logging
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
LOG_NAME = "switch_stress"
LOG_FMT = "[%(levelname)s] %(asctime)s [%(name)s] - %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"
START_BANNER = "=========================================== switch stress test start ============================================"
ITER_BANNER = "======================================================================================"
RESULT_BANNER = "==================================== test result @ {case} ============================================"
SUMMARY_BANNER = "========================================= summary ================================================="
FINAL_SUMMARY_BANNER = "====================================== final run summary =========================================="
BANNER_END = "==================================================================================================="

THRESHOLDS = {
    "FABRIC_LINKS": 1,
    "RATIO_PORT": 0.75,
    "RATIO_SYMMETRY": 0.10,
    "RATIO_FABRIC_SINGLE": 0.90,
    "RATIO_BISECTION": 0.85,
    "RATIO_BIDI": 1.60,
    "RATIO_INCAST": 0.70,
    "RATIO_FAIR": 0.70,
    "RATIO_STRESS_MIN": 0.90,
    "RATIO_P2P": 1.30,
    "RATIO_MIX": 0.60,
    "RATIO_LATENCY": 10.0,
}

MATRIX_SEC = 8
CONN_RE = re.compile(r"^(X|PIX|PXB|PHB|NODE|SYS|NV\d+)$")
P2P_OK = {"X", "OK", "CNS", "GNS", "TNS", "NS"}
UE_FATAL = {"DLP", "SDES", "TLP", "FCP", "CmpltTO", "CmpltAbrt", "UnxCmplt", "RxOF", "MalfTLP", "ECRC"}
CE_BITS = {"RxErr", "BadTLP", "BadDLLP", "Rollover", "Timeout", "AdvNonFatalErr", "CorrIntErr", "HeaderOF"}
XID_RE = re.compile(r"xid", re.I)
ASSERT_RE = re.compile(r"nvAssertFailed|NVRM:.*[Aa]ssert")

DEPS = {
    "TC-P0-04": ["TC-P0-02"],
    "TC-P0-05": ["TC-P0-02"],
    "TC-P0-06": ["TC-P0-05"],
    "TC-P0-07": ["TC-P0-05"],
    "TC-P0-11": ["TC-P0-02"],
}


class FabricCfg(object):
    def __init__(self):
        self.mode = None
        self.links = None


FABRIC = FabricCfg()


def th(name):
    if name == "FABRIC_LINKS" and FABRIC.links is not None:
        return FABRIC.links
    raw = os.environ.get(name, "")
    if raw != "":
        if name == "FABRIC_LINKS":
            return int(raw)
        return float(raw)
    return THRESHOLDS[name]


def _link_ready(side):
    return isinstance(side, dict) and side.get("switch") is not None and side.get("port") is not None


def crosslink_count(obj):
    if not isinstance(obj, dict):
        raise ValueError("crosslink 配置不是对象")
    if "configs" in obj:
        count = 0
        for item in obj["configs"]:
            if not isinstance(item, dict):
                continue
            if _link_ready(item.get("usp")) and _link_ready(item.get("dsp")):
                count += 1
        if count < 1:
            raise ValueError("crosslink 配置里没有完整的 usp/dsp 通道")
        return count
    keys = (
        "usp_switch_index", "usp_port_index", "usp_clock_index",
        "dsp_switch_index", "dsp_port_index", "dsp_clock_index",
    )
    if all(key in obj for key in keys):
        return 1
    raise ValueError("无法识别的 crosslink 配置")


def load_crosslink(path):
    with open(path, encoding="utf-8") as fh:
        return crosslink_count(json.load(fh))


def parse_crosslink_arg(text, diag=None, diag_index=0):
    """Return ``(link_count, json_path_or_None, six_ints_or_None)``.

    统一三种写法：``auto`` / ``crosslink.json`` / ``"0 20 0 1 4 0"``。
    """
    from comm.crosslink_fun import (
        CROSSLINK_AUTO, CROSSLINK_JSON, CROSSLINK_SIX,
        classify_crosslink, resolve_crosslink_set_target,
    )

    text = (text or "").strip()
    if not text:
        raise ValueError("--crosslink 为空")
    kind = classify_crosslink(text, empty_means="none")
    if kind == CROSSLINK_AUTO:
        target = resolve_crosslink_set_target(
            text, empty_means="none",
            diag_bin=diag or "diagnostics", diag_index=int(diag_index or 0),
        )
        six = target.get("six") or []
        return 1, None, [int(x, 10) for x in six]
    if kind == CROSSLINK_SIX:
        parts = text.replace(",", " ").split()
        return 1, None, [int(part, 10) for part in parts]
    if kind == CROSSLINK_JSON:
        if os.path.isfile(text):
            return load_crosslink(text), text, None
        if os.path.sep in text or text.endswith(".json"):
            raise ValueError("找不到 crosslink 配置 %s" % text)
        raise ValueError(
            "--crosslink 需要 crosslink.json、六个整数，或 auto"
        )
    raise ValueError("--crosslink 需要 crosslink.json、六个整数，或 auto")


def diag_set_cmd(diag, index, config, indexes):
    cmd = [diag, "-i", str(index), "cs", "set"]
    if config:
        cmd.append(config)
    else:
        cmd.extend(str(n) for n in indexes)
    return cmd


def apply_fabric(mode, links):
    FABRIC.mode = mode
    FABRIC.links = links


def fabric_label():
    if FABRIC.mode is False:
        return "off"
    if FABRIC.mode is True:
        return "on"
    return "auto"


def parse_bytes(text):
    t = str(text).strip().upper()
    mul = 1
    if t.endswith("G"):
        mul = 1024 ** 3
        t = t[:-1]
    elif t.endswith("M"):
        mul = 1024 ** 2
        t = t[:-1]
    elif t.endswith("K"):
        mul = 1024
        t = t[:-1]
    return int(float(t) * mul)


def median(values):
    ys = sorted(values)
    n = len(ys)
    if n == 0:
        return 0.0
    if n % 2:
        return float(ys[n // 2])
    return 0.5 * (ys[n // 2 - 1] + ys[n // 2])


def gpu_csv(gpus):
    return ",".join(str(g) for g in gpus)


def map_str(pairs):
    return ",".join("%d:%d" % (a, b) for a, b in pairs)


def spread(a, b):
    top = max(a, b)
    if top <= 0:
        return 1.0
    return abs(a - b) / top


class Topo(object):
    def __init__(self):
        self.groups = []
        self.cross = ""
        self.numa = {}
        self.override = False


class Result(object):
    def __init__(self, status, detail):
        self.status = status
        self.detail = detail


def ok(detail):
    return Result("PASS", detail)


def fail(detail):
    return Result("FAIL", detail)


def skip(detail):
    return Result("SKIP", detail)


def parse_topo(text):
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2 or not re.fullmatch(r"GPU\d+", parts[0]):
            continue
        if not CONN_RE.match(parts[1]):
            continue
        rows.append(parts)
    if not rows:
        return None
    n = len(rows)
    ids = []
    conns = []
    numa = {}
    for parts in rows:
        gid = int(parts[0][3:])
        if len(parts) < 1 + n:
            return None
        ids.append(gid)
        conns.append(parts[1 : 1 + n])
        rest = parts[1 + n :]
        numa[gid] = rest[1] if len(rest) > 1 else ""
    parent = {g: g for g in ids}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for a in range(n):
        for b in range(n):
            if conns[a][b] == "PIX":
                union(ids[a], ids[b])
    comp = {}
    for g in ids:
        comp.setdefault(find(g), []).append(g)
    groups = [sorted(v) for v in comp.values()]
    groups.sort(key=lambda g: g[0])
    multi = [g for g in groups if len(g) >= 2]
    if len(multi) != 2:
        by_numa = {}
        for g in ids:
            key = numa.get(g, "")
            if key == "":
                continue
            by_numa.setdefault(key, []).append(g)
        ng = [sorted(v) for v in by_numa.values() if v]
        ng.sort(key=lambda g: g[0])
        if len(ng) >= 2:
            groups = ng
    topo = Topo()
    topo.groups = groups
    topo.numa = numa
    if len(groups) >= 2:
        pos = {g: i for i, g in enumerate(ids)}
        cross = []
        for a in groups[0]:
            for b in groups[1]:
                if a in pos and b in pos:
                    cross.append(conns[pos[a]][pos[b]])
        if cross:
            topo.cross = max(set(cross), key=cross.count)
    return topo


def sw_name(index):
    return "SW-%d" % index


def _env_group(name, legacy):
    raw = os.environ.get(name, "").strip()
    if not raw:
        raw = os.environ.get(legacy, "").strip()
    return raw


def apply_override(topo):
    a = _env_group("SW_0", "SW_A")
    b = _env_group("SW_1", "SW_B")
    if a and b:
        topo.groups = [
            [int(x) for x in a.split(",") if x.strip() != ""],
            [int(x) for x in b.split(",") if x.strip() != ""],
        ]
        topo.override = True
    else:
        topo.override = False
    return topo


def has_fabric(topo):
    if FABRIC.mode is False:
        return False
    if FABRIC.mode is True:
        return True
    return bool(topo) and topo.cross == "PXB"


def groups_ok(topo):
    if topo is None or len(topo.groups) != 2:
        return False
    if topo.override:
        return all(len(g) >= 1 for g in topo.groups)
    return [len(g) for g in topo.groups] == [4, 4]


def parse_p2p(text):
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2 or not re.fullmatch(r"GPU\d+", parts[0]):
            continue
        if parts[1] not in P2P_OK:
            continue
        rows.append(parts)
    if not rows:
        return {}
    ids = [int(p[0][3:]) for p in rows]
    matrix = {}
    for parts, src in zip(rows, ids):
        cells = parts[1 : 1 + len(ids)]
        if len(cells) < len(ids):
            continue
        for dst, tok in zip(ids, cells):
            matrix[(src, dst)] = tok
    return matrix


def parse_done(text):
    last = None
    for line in text.splitlines():
        if not line.startswith("DONE "):
            continue
        item = {}
        for tok in line.split()[1:]:
            if "=" in tok:
                k, v = tok.split("=", 1)
                item[k] = v
        last = item
    if not last or "agg_med" not in last:
        return None
    try:
        return {
            "kind": last.get("kind", ""),
            "dir": last.get("dir", ""),
            "samples": int(float(last.get("samples", "0"))),
            "agg_min": float(last["agg_min"]),
            "agg_med": float(last["agg_med"]),
            "agg_max": float(last["agg_max"]),
            "fair": float(last.get("fair", "1")),
            "flow_min": float(last.get("flow_min", "0")),
            "flow_max": float(last.get("flow_max", "0")),
        }
    except ValueError:
        return None


def parse_nccl(text):
    cols = None
    last = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#") and "busbw" in s and "size" in s:
            cols = s.lstrip("#").split()
            continue
        if not cols or not s or not s[0].isdigit():
            continue
        vals = s.split()
        if len(vals) < len(cols):
            continue
        rec = {}
        for i, name in enumerate(cols):
            if name not in rec:
                rec[name] = vals[i]
        last = rec
    if not last or "busbw" not in last:
        return None
    try:
        return {
            "busbw": float(last["busbw"]),
            "time": float(last.get("time", "0")),
            "size": int(float(last.get("size", "0"))),
        }
    except ValueError:
        return None


def parse_bits(line):
    return {m.group(1): m.group(2) for m in re.finditer(r"([A-Za-z0-9]+)\s*([+-])", line)}


def parse_uesta(text):
    cur = ""
    out = {}
    for line in text.splitlines():
        m = re.match(r"^([0-9a-fA-F]{4}:[0-9a-fA-F:.]+)\s", line)
        if m:
            cur = m.group(1)
            out.setdefault(cur, {})
            continue
        if cur and ("UESta" in line or "CESta" in line):
            out[cur].update(parse_bits(line))
    return out


def new_bits(before, after, names):
    found = []
    for bdf, bits in after.items():
        prev = before.get(bdf, {})
        for name, sign in bits.items():
            if name in names and sign == "+" and prev.get(name) != "+":
                found.append("%s %s+" % (bdf, name))
    return found


def new_fatal(before, after):
    return new_bits(before, after, UE_FATAL)


def new_correctable(before, after):
    return new_bits(before, after, CE_BITS)


def show_bits(items):
    shown = ", ".join(items[:8])
    if len(items) > 8:
        shown += " 等 %d 项" % len(items)
    return shown


def _log_formatter():
    return logging.Formatter(LOG_FMT, datefmt=LOG_DATEFMT)


def setup_run_logger(logdir):
    logger = logging.getLogger(LOG_NAME)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    formatter = _log_formatter()
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.INFO)
    console.setFormatter(formatter)
    logger.addHandler(console)
    run_log = logging.FileHandler(os.path.join(logdir, "run.log"), encoding="utf-8")
    run_log.setLevel(logging.INFO)
    run_log.setFormatter(formatter)
    logger.addHandler(run_log)
    return logger


def open_case_logger(logdir, case_id):
    logger = logging.getLogger("%s.%s" % (LOG_NAME, case_id))
    logger.setLevel(logging.DEBUG)
    logger.propagate = True
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    case_log = logging.FileHandler(os.path.join(logdir, case_id + ".log"), encoding="utf-8")
    case_log.setLevel(logging.DEBUG)
    case_log.setFormatter(_log_formatter())
    logger.addHandler(case_log)
    return logger


class Ctx(object):
    def __init__(self, args):
        self.args = args
        self.dry = args.dry_run
        self.logdir = ""
        self.case_log = None
        self.pattern = ""
        self.nccl = ""
        self.nvb = ""
        self.topo = None
        self.state = {}
        self.hop = ""
        self.pci_before = {}
        self.xid_before = None
        self.assert_before = None

    def _logger(self):
        return self.case_log or logging.getLogger(LOG_NAME)

    def begin(self, case_id):
        self.hop = ""
        self.end()
        self.case_log = open_case_logger(self.logdir, case_id)

    def end(self):
        if self.case_log is None:
            return
        for handler in list(self.case_log.handlers):
            self.case_log.removeHandler(handler)
            handler.close()
        self.case_log = None

    def _emit(self, level, text):
        logger = self._logger()
        for line in str(text).splitlines() or [""]:
            getattr(logger, level)(line)

    def write(self, text):
        self._emit("debug", text)

    def info(self, text):
        self._emit("info", text)

    def error(self, text):
        self._emit("error", text)


def note(ctx, text):
    ctx.info(text)


def human_bytes(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024.0 or unit == "GB":
            if unit == "B":
                return "%d%s" % (int(n), unit)
            text = "%.1f" % n
            if text.endswith(".0"):
                text = text[:-2]
            return text + unit
        n /= 1024.0
    return "%.1fGB" % n


def live_line(text, quiet, show_sample=True, hop="", emit=None):
    line = text.rstrip("\n")
    if not line:
        return

    def say(msg, level="info"):
        if emit:
            emit(msg, level)
        else:
            print(msg, flush=True)

    if line.startswith(("CUDA_FAIL ", "PEER_FAIL ", "DATA_MISMATCH ")):
        say("[FAIL] " + line, "error")
        return
    if line.startswith("VERIFY "):
        say("校验通过 " + line.split(" ", 1)[1])
        return
    if line.startswith("PAIR_BEGIN ") or line.startswith("BEGIN ") or line.startswith("DONE "):
        return
    if line.startswith("SAMPLE ") and not show_sample:
        return
    pair = re.match(r"PAIR (\d+)->(\d+) dir=(\S+) GBps=([\d.]+)", line)
    if pair:
        way = "写" if pair.group(3) == "write" else "读"
        body = "GPU%s->GPU%s %s  %s GB/s" % (pair.group(1), pair.group(2), way, pair.group(4))
        say("%s%s" % ((hop + "  ") if hop else "", body))
        return
    sample = re.match(r"SAMPLE wall_GBps=([\d.]+).*fair=([\d.]+)", line)
    if sample:
        body = "采样 %s GB/s  公平 %s" % (sample.group(1), sample.group(2))
        say("%s%s" % ((hop + "  ") if hop else "", body))
        return
    if line.startswith("NCCL_SAMPLE "):
        say("采样 " + line.split(" ", 1)[1])
        return
    if quiet:
        return
    vals = line.split()
    if len(vals) < 8 or not vals[0].isdigit() or vals[2] not in ("float", "half", "int", "double", "bf16"):
        return
    try:
        size = int(float(vals[0]))
        busbw = float(vals[7])
    except ValueError:
        return
    say("NCCL %s  %.2f GB/s" % (human_bytes(size), busbw))


def execute(ctx, cmd, timeout, env=None, quiet=False):
    ctx.write("$ " + " ".join(cmd))
    show_sample = "--mode" not in cmd or "matrix" not in cmd
    hop = getattr(ctx, "hop", "")

    def emit(msg, level="info"):
        getattr(ctx, level)(msg)
    env2 = os.environ.copy()
    env2["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    env2["LC_ALL"] = "C"
    if env:
        env2.update(env)
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env2,
            universal_newlines=True,
            bufsize=1,
        )
    except OSError as ex:
        ctx.write(str(ex))
        emit("启动失败 %s" % ex, "error")
        return 127, str(ex)

    lines = queue.Queue()

    def read_stdout():
        try:
            for line in proc.stdout:
                lines.put(line)
        finally:
            lines.put(None)

    threading.Thread(target=read_stdout, daemon=True).start()
    chunks = []
    started = time.time()
    timed_out = False
    while True:
        remain = timeout - (time.time() - started)
        if remain <= 0:
            timed_out = True
            break
        try:
            line = lines.get(timeout=min(15.0, remain))
        except queue.Empty:
            if proc.poll() is None:
                msg = "等待输出，已运行 %.0f 秒" % (time.time() - started)
                ctx.write(msg.strip())
                emit(msg)
                continue
            try:
                line = lines.get(timeout=2)
            except queue.Empty:
                break
        if line is None:
            break
        chunks.append(line)
        if not quiet:
            ctx.write(line)
            live_line(line, False, show_sample, hop, emit)
    text = "".join(chunks)
    if timed_out:
        proc.kill()
        proc.wait()
        if quiet:
            ctx.write(text)
        ctx.write("TIMEOUT %ss" % timeout)
        emit("TIMEOUT %ss" % timeout, "error")
        return 124, text
    if quiet:
        ctx.write("(完整输出省略，%d 字节)" % len(text))
        for line in text.splitlines():
            live_line(line, True, show_sample, hop, emit)
    code = proc.wait()
    return code, text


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
    # Prefer unified resolve (basename walk) when available.
    try:
        from comm.tool_resolve import expand_tool_field
        resolved = expand_tool_field("nccl_home", prefer="path")
        if _nccl_home_ok(resolved):
            return os.path.abspath(resolved)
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


def nccl_exe(ctx, names):
    if not ctx.nccl:
        return ""
    for name in names:
        path = os.path.join(ctx.nccl, name)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
        # 个别构建产物无执行位，仍可尝试
        if os.path.isfile(path):
            return path
    # PATH 上的短名兜底
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return ""


def find_nvb():
    env = (os.environ.get("NVBANDWIDTH") or "").strip()
    try:
        from comm.tool_resolve import expand_tool_field
        resolved = expand_tool_field("nvbandwidth", prefer="binary")
        if resolved and os.path.isfile(resolved) and os.access(resolved, os.X_OK):
            return os.path.abspath(resolved)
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


def load_topo(ctx):
    if ctx.topo is not None:
        return ctx.topo
    code, out = execute(ctx, ["nvidia-smi", "topo", "-m"], 60)
    if code != 0:
        return None
    topo = parse_topo(out)
    if topo is None:
        return None
    apply_override(topo)
    ctx.topo = topo
    return topo


def need_pattern(ctx):
    if ctx.pattern:
        return None
    return fail("没有 pcie_pattern。在这台机器上安装 nvcc 后执行 ./build_pattern.sh")


def need_groups(ctx):
    topo = load_topo(ctx)
    if not groups_ok(topo):
        shown = [] if topo is None else topo.groups
        return None, fail("分组不是两颗 Switch 各 4 卡，当前 %s。可设置 SW_0 和 SW_1" % shown)
    return topo.groups[0], topo.groups[1], None


def pattern_result(code, out):
    if code == 124:
        return None, "pcie_pattern 超时"
    for line in out.splitlines():
        if "PEER_FAIL" in line or "DATA_MISMATCH" in line or line.startswith("CUDA_FAIL"):
            return None, line.strip()
    if code != 0:
        return None, "pcie_pattern 退出码 %s" % code
    done = parse_done(out)
    if done is None:
        return None, "pcie_pattern 没有 DONE 行"
    return done, ""


def run_pattern(ctx, argv, timeout, check_fair, check_stress):
    err = need_pattern(ctx)
    if err:
        ctx.hop = ""
        return None, err
    nbytes = str(parse_bytes(ctx.args.bytes))
    cmd = [ctx.pattern] + argv + ["--bytes", nbytes]
    try:
        code, out = execute(ctx, cmd, timeout)
    finally:
        ctx.hop = ""
    done, msg = pattern_result(code, out)
    if done is None:
        return None, fail(msg)
    if check_fair and done["kind"] == "concurrent" and done["fair"] < th("RATIO_FAIR"):
        return done, fail("公平性 %.2f 低于 %.2f（最慢 %.2f / 最快 %.2f GB/s）" % (
            done["fair"], th("RATIO_FAIR"), done["flow_min"], done["flow_max"]))
    if check_stress and done["kind"] == "concurrent" and done["agg_med"] > 0:
        floor = th("RATIO_STRESS_MIN") * done["agg_med"]
        if done["agg_min"] < floor:
            return done, fail("采样最低 %.2f GB/s 低于中位 %.2f 的 %.0f%%" % (
                done["agg_min"], done["agg_med"], th("RATIO_STRESS_MIN") * 100))
    return done, None


def parse_nvb_matrix(text):
    values = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        saw_mark = False
        row = []
        for tok in parts[1:]:
            if tok.upper() == "N/A":
                saw_mark = True
                continue
            try:
                val = float(tok)
            except ValueError:
                row = []
                break
            if "." in tok:
                saw_mark = True
            row.append(val)
        if saw_mark:
            values.extend(row)
    return values


def check_ce(ctx, gpus, direction, pattern_med):
    if not ctx.nvb:
        return fail("未找到 nvbandwidth，无法核对拷贝引擎")
    test = "device_to_device_memcpy_%s_ce" % direction
    # -b 单位是 MiB，默认 512。用大块和 pcie_pattern 的 256MiB 对拍。
    code, out = execute(
        ctx,
        [ctx.nvb, "-t", test, "-b", "512", "-i", "3"],
        900,
        {"CUDA_VISIBLE_DEVICES": gpu_csv(gpus)},
    )
    if code != 0:
        return fail("nvbandwidth %s 退出码 %s" % (test, code))
    vals = parse_nvb_matrix(out)
    if not vals:
        return fail("nvbandwidth %s 没有解析到带宽" % test)
    med = median(vals)
    gap = spread(med, pattern_med)
    way = "写" if direction == "write" else "读"
    detail = "拷贝引擎%s：nvbandwidth 中位 %.2f GB/s，pcie_pattern %.2f GB/s，相差 %.1f%%" % (
        way, med, pattern_med, gap * 100)
    if pattern_med <= 0 or gap > (1.0 - th("RATIO_PORT")):
        return fail(detail)
    return ok(detail)


def query_links():
    cmd = [
        "nvidia-smi",
        "--query-gpu=index,pcie.link.gen.current,pcie.link.gen.max,pcie.link.width.current,pcie.link.width.max",
        "--format=csv,noheader",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          universal_newlines=True, timeout=30, env=child_env())
    rows = []
    for line in (proc.stdout or "").splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) >= 5:
            rows.append(parts)
    return proc.returncode, rows, proc.stdout or ""


def norm_metric(text):
    try:
        return str(int(float(text)))
    except ValueError:
        return text.strip()


def bad_links(rows, want):
    bad = []
    seen = set()
    for parts in rows:
        try:
            idx = int(parts[0])
        except ValueError:
            continue
        if idx not in want:
            continue
        seen.add(idx)
        gen_c, gen_m = norm_metric(parts[1]), norm_metric(parts[2])
        w_c, w_m = norm_metric(parts[3]), norm_metric(parts[4])
        if gen_c != gen_m or w_c != w_m:
            bad.append("GPU%d Gen%s/%s x%s/%s" % (idx, parts[1].strip(), parts[2].strip(), parts[3].strip(), parts[4].strip()))
    missing = [i for i in sorted(want) if i not in seen]
    return bad, missing


def load_and_sample_links(ctx, mode, gpus, seconds):
    err = need_pattern(ctx)
    if err:
        return err, [], ""
    argv = [ctx.pattern, "--mode", mode, "--gpus", gpu_csv(gpus),
            "--seconds", str(seconds), "--sample", "4", "--bytes", "67108864"]
    load_log = os.path.join(ctx.logdir, "load_%s.log" % mode)
    load_fh = open(load_log, "w", encoding="utf-8", newline="\n")
    proc = subprocess.Popen(argv, stdout=load_fh, stderr=subprocess.STDOUT, env=child_env())
    time.sleep(min(4.0, max(2.0, seconds * 0.4)))
    _code, rows, text = query_links()
    ctx.write(text)
    bad, missing = bad_links(rows, set(gpus))
    if bad or missing:
        time.sleep(2.0)
        _code, rows, text = query_links()
        ctx.write(text)
    try:
        proc.wait(timeout=seconds + 90)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        load_fh.close()
        out = open(load_log, encoding="utf-8", errors="replace").read()
        ctx.write(out)
        return fail("加压进程超时"), rows, out
    load_fh.close()
    out = open(load_log, encoding="utf-8", errors="replace").read()
    ctx.write(out)
    if proc.returncode != 0:
        return fail("加压进程退出码 %s" % proc.returncode), rows, out
    return None, rows, out


def base_min(ctx, key_a, key_b):
    a = ctx.state.get(key_a)
    b = ctx.state.get(key_b)
    if a is None or b is None:
        return None
    return min(a, b)


def run_nccl(ctx, exe, gpus, begin, end, iters, timeout, extra=None, quiet=False):
    env = {"CUDA_VISIBLE_DEVICES": gpu_csv(gpus), "NCCL_P2P_LEVEL": "SYS"}
    if extra:
        env.update(extra)
    cmd = [exe, "-b", begin, "-e", end, "-f", "2", "-g", str(len(gpus)), "-n", str(iters), "-c", "1"]
    return execute(ctx, cmd, timeout, env, quiet=quiet)


def nccl_once(ctx, exe, gpus, begin, end, iters, timeout, extra=None):
    code, out = run_nccl(ctx, exe, gpus, begin, end, iters, timeout, extra)
    if code == 124:
        return None, "NCCL 超时"
    if code != 0:
        return None, "NCCL 退出码 %s" % code
    rec = parse_nccl(out)
    if rec is None:
        return None, "NCCL 输出里没有 busbw"
    return rec, ""


def stress_nccl(ctx, exe, gpus, size, seconds):
    samples = []
    deadline = time.time() + seconds
    loops = 0
    while time.time() < deadline and loops < 100000:
        loops += 1
        code, out = run_nccl(ctx, exe, gpus, size, size, 3, 240, quiet=(loops > 2 and loops % 10 != 0))
        if code != 0:
            return None, "第 %d 轮退出码 %s" % (loops, code)
        rec = parse_nccl(out)
        if rec is None:
            return None, "第 %d 轮没有 busbw" % loops
        samples.append(rec["busbw"])
        prefix = (ctx.hop + "  ") if getattr(ctx, "hop", "") else ""
        note(ctx, "%s采样 %.2f GB/s" % (prefix, rec["busbw"]))
    if not samples:
        return None, "没有采样"
    return samples, ""


def case_topo(ctx):
    code, _out = execute(ctx, ["nvidia-smi", "-L"], 30)
    if code != 0:
        return fail("nvidia-smi -L 失败")
    topo = load_topo(ctx)
    if topo is None:
        return fail("解析不到 nvidia-smi topo -m")
    ctx.write("groups=%s cross=%s override=%s" % (topo.groups, topo.cross, topo.override))
    messages = []
    if not groups_ok(topo):
        messages.append("分组不是 4+4，当前 %s" % topo.groups)
    else:
        messages.append("SW-0 %s  SW-1 %s  跨域标记 %s" % (gpu_csv(topo.groups[0]), gpu_csv(topo.groups[1]), topo.cross or "未知"))
    if FABRIC.mode is False:
        messages.append("已指定无 fabric，单流不按同 Switch 带宽考核")
    elif FABRIC.mode is True:
        messages.append("已指定有 fabric，单流按同 Switch 的 %.0f%% 考核" % (th("RATIO_FABRIC_SINGLE") * 100))
    elif topo.cross and not has_fabric(topo):
        messages.append("跨域标记是 %s，没有 fabric，单流不按同 Switch 带宽考核" % topo.cross)
    err = need_pattern(ctx)
    if err:
        messages.append(err.detail)
        return fail("；".join(messages))
    if not groups_ok(topo):
        return fail("；".join(messages))
    gpus = topo.groups[0] + topo.groups[1]
    link_err, rows, _out = load_and_sample_links(ctx, "h2d", gpus, 8)
    if link_err:
        messages.append(link_err.detail)
        return fail("；".join(messages))
    bad, missing = bad_links(rows, set(gpus))
    if missing:
        messages.append("加压时读不到链路 GPU %s" % missing)
    if bad:
        messages.append("加压后未回到最大宽度 " + ", ".join(bad))
    if missing or bad:
        return fail("；".join(messages))
    return ok("；".join(messages))


def case_p2p(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    bad = []
    for flag in ("r", "w"):
        _code, out = execute(ctx, ["nvidia-smi", "topo", "-p2p", flag], 30)
        matrix = parse_p2p(out)
        if not matrix:
            return fail("解析不到 P2P %s 矩阵" % flag)
        pairs = []
        for group in groups:
            for i in group:
                for j in group:
                    if i != j:
                        pairs.append((i, j))
        for i in groups[0]:
            for j in groups[1]:
                pairs.append((i, j))
                pairs.append((j, i))
        for i, j in pairs:
            tok = matrix.get((i, j), "缺失")
            if tok != "OK":
                bad.append("%s GPU%d->GPU%d %s" % (flag, i, j, tok))
    if bad:
        shown = "，".join(bad[:12])
        if len(bad) > 12:
            shown += " 等 %d 对" % len(bad)
        return fail(shown)
    return ok("SW-0 内部、SW-1 内部和跨 SW 的读写 P2P 都是 OK")


def _groups_or_err(ctx, topo):
    if not groups_ok(topo):
        shown = [] if topo is None else topo.groups
        return None, fail("分组不可用 %s" % shown)
    return topo.groups, None


def case_matrix(ctx, index, direction, state_key):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    gpus = groups[index]
    side = sw_name(index)
    way = "写" if direction == "write" else "读"
    ctx.hop = "同 %s" % side
    note(ctx, "开始 同 %s %s  GPU %s" % (side, way, gpu_csv(gpus)))
    timeout = MATRIX_SEC * len(gpus) * (len(gpus) - 1) + 240
    done, err = run_pattern(
        ctx,
        ["--mode", "matrix", "--gpus", gpu_csv(gpus), "--dir", direction,
         "--seconds", str(MATRIX_SEC), "--sample", str(MATRIX_SEC)],
        timeout,
        False,
        False,
    )
    if err:
        return err
    if done["fair"] < th("RATIO_PORT"):
        return fail("口间离散 %.2f，最低 %.2f 最高 %.2f GB/s" % (done["fair"], done["flow_min"], done["flow_max"]))
    ctx.state[state_key] = done["agg_med"]
    note(ctx, "核对 同 %s %s 拷贝引擎" % (side, way))
    ce = check_ce(ctx, gpus, direction, done["agg_med"])
    detail = "同 %s %s 中位 %.2f GB/s，最低 %.2f，最高 %.2f；%s" % (
        side, way, done["agg_med"], done["flow_min"], done["flow_max"], ce.detail)
    if ce.status != "PASS":
        return fail(detail)
    return ok(detail)


def case_symmetry(ctx):
    a = ctx.state.get("swa_write")
    b = ctx.state.get("swb_write")
    if a is None or b is None:
        return fail("缺少两颗 Switch 的写基线")
    gap = spread(a, b)
    detail = "SW-0 %.2f GB/s，SW-1 %.2f GB/s，相差 %.1f%%" % (a, b, gap * 100)
    ra = ctx.state.get("swa_read")
    rb = ctx.state.get("swb_read")
    if ra is not None and rb is not None:
        detail += "；读方向相差 %.1f%%" % (spread(ra, rb) * 100)
    if gap > th("RATIO_SYMMETRY"):
        return fail(detail)
    return ok(detail)


def case_alltoall_sw(ctx, index):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["alltoall_perf", "all_to_all_perf"])
    if not exe:
        return fail("未找到 alltoall_perf，设置 NCCL_HOME")
    side = sw_name(index)
    key = "alltoall_0" if index == 0 else "alltoall_1"
    ctx.hop = "同 %s" % side
    note(ctx, "开始 同 %s Alltoall  GPU %s" % (side, gpu_csv(groups[index])))
    rec, msg = nccl_once(ctx, exe, groups[index], "8M", "256M", 10, 600)
    ctx.hop = ""
    if rec is None:
        return fail(msg)
    ctx.state[key] = rec["busbw"]
    detail = "同 %s Alltoall busbw %.2f GB/s（%d 字节）" % (side, rec["busbw"], rec["size"])
    if index == 1 and ctx.state.get("alltoall_0"):
        gap = spread(ctx.state["alltoall_0"], rec["busbw"])
        detail += "，与 SW-0 相差 %.1f%%" % (gap * 100)
        if gap > th("RATIO_SYMMETRY"):
            return fail(detail)
    if rec["busbw"] <= 0:
        return fail(detail)
    return ok(detail)


def pick_same_switch_incast(gpus, rng=None):
    chooser = rng if rng is not None else random
    gpus = list(gpus)
    dst = chooser.choice(gpus)
    srcs = [g for g in gpus if g != dst]
    return srcs, dst


def case_incast(ctx, index, cross):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    if cross:
        srcs = groups[0]
        dst = groups[1][0]
        base = ctx.state.get("fabric_write")
        base_name = "跨 SW 单流"
        ctx.hop = "跨 SW-0→SW-1"
        note(ctx, "开始 跨 SW-0→SW-1 四打一  GPU %s -> GPU%d" % (gpu_csv(srcs), dst))
    else:
        srcs, dst = pick_same_switch_incast(groups[index])
        key = "swa_write" if index == 0 else "swb_write"
        base = ctx.state.get(key)
        side = sw_name(index)
        base_name = "同 %s 写中位" % side
        ctx.hop = "同 %s" % side
        note(ctx, "开始 同 %s 三打一  GPU %s -> GPU%d" % (side, gpu_csv(srcs), dst))
    if base is None:
        return fail("缺少%s基线" % base_name)
    sec = ctx.args.stress if ctx.args.stress else 20
    done, err = run_pattern(
        ctx,
        ["--mode", "incast", "--src", gpu_csv(srcs), "--dst", str(dst),
         "--seconds", str(sec), "--sample", "5"],
        sec + 180,
        True,
        True,
    )
    if err:
        return err
    floor = th("RATIO_INCAST") * base
    detail = "%s  GPU %s -> GPU%d 聚合 %.2f GB/s，门禁 %.2f（%.0f%% x %s %.2f），公平性 %.2f" % (
        "跨 SW-0→SW-1" if cross else ("同 %s" % sw_name(index)),
        gpu_csv(srcs), dst, done["agg_med"], floor, th("RATIO_INCAST") * 100, base_name, base, done["fair"])
    if done["agg_med"] < floor:
        return fail(detail)
    return ok(detail)


def case_incast7(ctx, dst_index):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    dst_group = groups[dst_index]
    other = groups[1 - dst_index]
    dst = dst_group[0]
    srcs = [g for g in dst_group if g != dst] + list(other)
    key = "swa_write" if dst_index == 0 else "swb_write"
    side = sw_name(dst_index)
    base = ctx.state.get(key)
    if base is None:
        return fail("缺少同 %s 写基线" % side)
    sec = ctx.args.stress if ctx.args.stress else 20
    ctx.hop = "七打一→%s" % side
    note(ctx, "开始 七打一  GPU %s -> GPU%d（同 %s 三张加对侧四张）" % (gpu_csv(srcs), dst, side))
    done, err = run_pattern(
        ctx,
        ["--mode", "incast", "--src", gpu_csv(srcs), "--dst", str(dst),
         "--seconds", str(sec), "--sample", "5"],
        sec + 180,
        False,
        True,
    )
    if err:
        return err
    floor = th("RATIO_INCAST") * base
    detail = "七打一 -> %s GPU%d 聚合 %.2f GB/s，门禁 %.2f（%.0f%% x 同 %s 写中位 %.2f），公平性 %.2f" % (
        side, dst, done["agg_med"], floor, th("RATIO_INCAST") * 100, side, base, done["fair"])
    if done["agg_med"] < floor:
        return fail(detail)
    return ok(detail)


def case_fabric_single(ctx, direction):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    src, dst = groups[0][0], groups[1][0]
    way = "写" if direction == "write" else "读"
    ctx.hop = "跨 SW-0→SW-1"
    note(ctx, "开始 跨 SW-0→SW-1 %s  GPU%d->GPU%d" % (way, src, dst))
    done, err = run_pattern(
        ctx,
        ["--mode", "pairs", "--map", "%d:%d" % (src, dst), "--dir", direction,
         "--seconds", "10", "--sample", "5"],
        180,
        False,
        False,
    )
    if err:
        return err
    if direction == "write":
        base = base_min(ctx, "swa_write", "swb_write")
        ctx.state["fabric_write"] = done["agg_med"]
        base_name = "SW-0 与 SW-1 写基线的较小值"
    else:
        base = base_min(ctx, "swa_read", "swb_read")
        ctx.state["fabric_read"] = done["agg_med"]
        base_name = "SW-0 与 SW-1 读基线的较小值"
    if base is None:
        return fail("缺少同 Switch 基线")
    if not has_fabric(topo):
        why = "指定无 fabric" if FABRIC.mode is False else "跨域 %s" % (topo.cross or "未知")
        detail = "无 fabric（%s），跨 SW-0→SW-1  GPU%d->GPU%d %s %.2f GB/s，同 Switch 基线 %.2f，不按 %.0f%% 考核" % (
            why, src, dst, way, done["agg_med"], base, th("RATIO_FABRIC_SINGLE") * 100)
        return ok(detail)
    floor = th("RATIO_FABRIC_SINGLE") * base
    detail = "跨 SW-0→SW-1  GPU%d->GPU%d %s %.2f GB/s，门禁 %.2f（%.0f%% x %s %.2f）" % (
        src, dst, way, done["agg_med"], floor, th("RATIO_FABRIC_SINGLE") * 100, base_name, base)
    if done["agg_med"] < floor:
        return fail(detail)
    return ok(detail)


def case_fabric_uni(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    single = ctx.state.get("fabric_write")
    if single is None:
        return fail("缺少 Fabric 单流写")
    pairs = list(zip(groups[0], groups[1]))
    sec = ctx.args.stress if ctx.args.stress else 20
    ctx.hop = "跨 SW-0→SW-1"
    note(ctx, "开始 跨 SW-0→SW-1 四对同向  %s" % " ".join("GPU%d->GPU%d" % pair for pair in pairs))
    done, err = run_pattern(
        ctx,
        ["--mode", "pairs", "--map", map_str(pairs), "--dir", "write",
         "--seconds", str(sec), "--sample", "5"],
        sec + 180,
        True,
        True,
    )
    if err:
        return err
    links = th("FABRIC_LINKS")
    floor = th("RATIO_BISECTION") * single * links
    ctx.state["fabric_uni"] = done["agg_med"]
    detail = "跨 SW-0→SW-1 四对同向聚合 %.2f GB/s，门禁 %.2f（%.2f x 单流 %.2f x %d 条）。每条流约 %.2f GB/s" % (
        done["agg_med"], floor, th("RATIO_BISECTION"), single, links, done["agg_med"] / max(1, len(pairs)))
    if done["agg_med"] < floor:
        return fail(detail)
    return ok(detail)


def case_fabric_bidi(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    uni = ctx.state.get("fabric_uni")
    if uni is None:
        return fail("缺少四对单向聚合")
    pairs = list(zip(groups[0], groups[1]))
    sec = ctx.args.stress if ctx.args.stress else 20
    ctx.hop = "跨 SW-0↔SW-1"
    note(ctx, "开始 跨 SW-0↔SW-1 四对双向  %s" % " ".join("GPU%d↔GPU%d" % pair for pair in pairs))
    done, err = run_pattern(
        ctx,
        ["--mode", "bidi", "--map", map_str(pairs), "--dir", "write",
         "--seconds", str(sec), "--sample", "5"],
        sec + 180,
        True,
        True,
    )
    if err:
        return err
    floor = th("RATIO_BIDI") * uni
    detail = "跨 SW-0↔SW-1 四对双向聚合 %.2f GB/s，门禁 %.2f（%.2f x 单向 %.2f）" % (
        done["agg_med"], floor, th("RATIO_BIDI"), uni)
    if done["agg_med"] < floor:
        return fail(detail)
    return ok(detail)


def case_alltoall8(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["alltoall_perf", "all_to_all_perf"])
    if not exe:
        return fail("未找到 alltoall_perf，设置 NCCL_HOME")
    gpus = groups[0] + groups[1]
    dump = os.path.join(ctx.logdir, "nccl_topo.xml")
    ctx.hop = "跨 SW-0/SW-1"
    note(ctx, "开始 八卡 Alltoall，含跨 SW-0 与 SW-1  GPU %s" % gpu_csv(gpus))
    rec, msg = nccl_once(ctx, exe, gpus, "8M", "256M", 10, 900, {"NCCL_TOPO_DUMP_FILE": dump})
    ctx.hop = ""
    if rec is None:
        return fail(msg)
    ctx.state["alltoall8"] = rec["busbw"]
    if rec["busbw"] <= 0:
        return fail("busbw %.2f" % rec["busbw"])
    return ok("跨 SW-0/SW-1 八卡 Alltoall busbw %.2f GB/s（%d 字节），拓扑文件 %s" % (rec["busbw"], rec["size"], dump))


def case_alltoall_stress(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["alltoall_perf", "all_to_all_perf"])
    if not exe:
        return fail("未找到 alltoall_perf，设置 NCCL_HOME")
    if ctx.args.soak:
        sec = ctx.args.soak
    elif ctx.args.stress:
        sec = ctx.args.stress
    else:
        sec = 60
    gpus = groups[0] + groups[1]
    ctx.hop = "跨 SW-0/SW-1"
    note(ctx, "开始 八卡 Alltoall 持续，含跨 SW-0 与 SW-1  GPU %s" % gpu_csv(gpus))
    samples, msg = stress_nccl(ctx, exe, gpus, "64M", sec)
    ctx.hop = ""
    if samples is None:
        return fail(msg)
    lo, mid = min(samples), median(samples)
    detail = "跨 SW-0/SW-1 %d 秒，%d 个采样，最低 %.2f，中位 %.2f GB/s" % (sec, len(samples), lo, mid)
    if mid <= 0 or lo < th("RATIO_STRESS_MIN") * mid:
        return fail(detail)
    return ok(detail)


def case_p2p_off(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["alltoall_perf", "all_to_all_perf"])
    if not exe:
        return fail("未找到 alltoall_perf，设置 NCCL_HOME")
    gpus = groups[0] + groups[1]
    on, msg = nccl_once(ctx, exe, gpus, "64M", "64M", 8, 300)
    if on is None:
        return fail("打开 P2P：" + msg)
    code, out = run_nccl(ctx, exe, gpus, "64M", "64M", 8, 300, {"NCCL_P2P_DISABLE": "1"})
    if code == 124:
        return ok("打开 P2P busbw %.2f GB/s；关闭 P2P 后超时，P2P 路径在干活" % on["busbw"])
    if code != 0:
        return fail("关闭 P2P 退出码 %s" % code)
    rec = parse_nccl(out)
    if rec is None:
        return fail("关闭 P2P 后没有 busbw")
    floor = th("RATIO_P2P") * rec["busbw"]
    detail = "打开 %.2f GB/s，关闭 %.2f GB/s，门禁打开 >= %.2f" % (on["busbw"], rec["busbw"], floor)
    if not has_fabric(topo):
        return ok(detail + "。没有 fabric，关闭 P2P 可以更高，不按这个比例判失败")
    if on["busbw"] < floor:
        return fail(detail + "。流量没有走 P2P")
    return ok(detail)


def case_aer(ctx):
    after = parse_uesta(pci_blob())
    fatal = new_fatal(ctx.pci_before, after) if ctx.pci_before else []
    correctable = new_correctable(ctx.pci_before, after) if ctx.pci_before else []
    dmesg_after = dmesg_text()
    xid_after = dmesg_hits(dmesg_after, XID_RE) if dmesg_after is not None else None
    assert_after = dmesg_hits(dmesg_after, ASSERT_RE) if dmesg_after is not None else None
    notes = []
    failed = False
    if not ctx.pci_before:
        notes.append("开始时没有采到 lspci，AER 跳过")
    else:
        if fatal:
            failed = True
            notes.append("新的不可纠正错误 " + show_bits(fatal))
        else:
            notes.append("UESta 没有新增致命位")
        if correctable:
            failed = True
            notes.append("新的可纠正错误 " + show_bits(correctable))
        else:
            notes.append("CESta 没有新增可纠正位")
    if ctx.xid_before is None or xid_after is None:
        notes.append("dmesg 不可读，Xid 跳过")
    else:
        fresh = sorted(xid_after - ctx.xid_before)
        if fresh:
            failed = True
            notes.append("新的 Xid " + " | ".join(fresh[:4]))
        else:
            notes.append("没有新的 Xid")
    if ctx.assert_before is None or assert_after is None:
        notes.append("dmesg 不可读，NVRM assert 跳过")
    else:
        fresh_assert = sorted(assert_after - ctx.assert_before)
        if fresh_assert:
            failed = True
            notes.append("新的 NVRM assert %d 种：%s" % (len(fresh_assert), " | ".join(fresh_assert[:2])))
        else:
            notes.append("没有新的 NVRM assert")
    detail = "；".join(notes)
    if not ctx.pci_before and xid_after is None:
        return skip(detail)
    if failed:
        return fail(detail)
    return ok(detail)


def case_allreduce8(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["all_reduce_perf"])
    if not exe:
        return fail("未找到 all_reduce_perf，设置 NCCL_HOME")
    gpus = groups[0] + groups[1]
    ctx.hop = "跨 SW-0/SW-1"
    note(ctx, "开始 八卡 Allreduce，含跨 SW-0 与 SW-1  GPU %s" % gpu_csv(gpus))
    rec, msg = nccl_once(ctx, exe, gpus, "8M", "256M", 10, 900)
    ctx.hop = ""
    if rec is None:
        return fail(msg)
    if rec["busbw"] <= 0:
        return fail("busbw %.2f" % rec["busbw"])
    return ok("跨 SW-0/SW-1 八卡 Allreduce busbw %.2f GB/s（%d 字节）。这是数据并行数字，不与拷贝引擎基线比较" % (rec["busbw"], rec["size"]))


def case_allreduce_sw(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["all_reduce_perf"])
    if not exe:
        return fail("未找到 all_reduce_perf，设置 NCCL_HOME")
    vals = []
    for index, group in enumerate(groups):
        side = sw_name(index)
        ctx.hop = "同 %s" % side
        note(ctx, "开始 同 %s Allreduce  GPU %s" % (side, gpu_csv(group)))
        rec, msg = nccl_once(ctx, exe, group, "8M", "256M", 10, 600)
        ctx.hop = ""
        if rec is None:
            return fail(msg)
        vals.append(rec["busbw"])
    gap = spread(vals[0], vals[1])
    detail = "SW-0 %.2f GB/s，SW-1 %.2f GB/s，相差 %.1f%%" % (vals[0], vals[1], gap * 100)
    if min(vals) <= 0 or gap > th("RATIO_SYMMETRY"):
        return fail(detail)
    return ok(detail)


def case_pp(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["sendrecv_perf"])
    if not exe:
        return fail("未找到 sendrecv_perf，设置 NCCL_HOME")
    pairs = list(zip(groups[0], groups[1]))
    note(ctx, "开始 跨 SW-0→SW-1 四对 Send/Recv  %s" % " ".join("GPU%d->GPU%d" % pair for pair in pairs))
    procs = []
    logs = []
    for idx, (a, b) in enumerate(pairs):
        path = os.path.join(ctx.logdir, "pp.pair%d.log" % idx)
        fh = open(path, "w", encoding="utf-8", newline="\n")
        env = child_env({"CUDA_VISIBLE_DEVICES": "%d,%d" % (a, b), "NCCL_P2P_LEVEL": "SYS"})
        cmd = [exe, "-b", "64M", "-e", "64M", "-g", "2", "-n", "10", "-c", "1"]
        fh.write("$ " + " ".join(cmd) + "\n")
        fh.flush()
        proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT, env=env)
        procs.append(proc)
        logs.append((fh, path, a, b))
    bus = []
    failed = ""
    for proc, (fh, path, a, b) in zip(procs, logs):
        try:
            proc.wait(timeout=240)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            failed = "GPU%d 与 GPU%d Send/Recv 超时" % (a, b)
        fh.close()
        text = open(path, encoding="utf-8", errors="replace").read()
        ctx.write("--- GPU%d GPU%d ---\n%s" % (a, b, text))
        rec = parse_nccl(text)
        if failed:
            continue
        if proc.returncode != 0 or rec is None:
            failed = "GPU%d 与 GPU%d Send/Recv 失败" % (a, b)
            continue
        bus.append(rec["busbw"])
    for proc, _item in zip(procs, logs):
        if proc.poll() is None:
            proc.kill()
    if failed or not bus:
        return fail(failed or "没有 Send/Recv 结果")
    gap = min(bus) / max(bus) if max(bus) > 0 else 0
    detail = "四对 busbw %s，最低/最高 %.2f" % (", ".join("%.2f" % v for v in bus), gap)
    if gap < th("RATIO_FAIR"):
        return fail(detail)
    return ok(detail)


def case_mix(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    err = need_pattern(ctx)
    if err:
        return err
    exe = nccl_exe(ctx, ["alltoall_perf", "all_to_all_perf"])
    if not exe:
        return fail("未找到 alltoall_perf，设置 NCCL_HOME")
    gpus = groups[0] + groups[1]
    note(ctx, "开始 跨 SW-0/SW-1 八卡 Alltoall，同时八卡 H2D  GPU %s" % gpu_csv(gpus))
    solo, msg = nccl_once(ctx, exe, gpus, "64M", "64M", 5, 300)
    if solo is None:
        return fail("单独 Alltoall：" + msg)
    sec = 40
    argv = [ctx.pattern, "--mode", "h2d", "--gpus", gpu_csv(gpus),
            "--seconds", str(sec), "--sample", "5", "--bytes", "67108864"]
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            universal_newlines=True, env=child_env())
    time.sleep(2)
    mixed, msg = nccl_once(ctx, exe, gpus, "64M", "64M", 5, 300)
    try:
        proc.wait(timeout=sec + 30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    out, _ = "", ""
    if proc.stdout:
        out = proc.stdout.read()
    ctx.write(out or "")
    if proc.returncode not in (0, None):
        return fail("H2D 退出码 %s" % proc.returncode)
    if mixed is None:
        return fail("混合时 Alltoall：" + msg)
    floor = th("RATIO_MIX") * solo["busbw"]
    detail = "单独 %.2f GB/s，混合 %.2f GB/s，门禁 %.2f" % (solo["busbw"], mixed["busbw"], floor)
    if mixed["busbw"] < floor:
        return fail(detail)
    return ok(detail)


def case_small_allreduce(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["all_reduce_perf"])
    if not exe:
        return fail("未找到 all_reduce_perf，设置 NCCL_HOME")
    gpus = groups[0] + groups[1]
    ctx.hop = "跨 SW-0/SW-1"
    note(ctx, "开始 八卡小包 Allreduce，含跨 SW-0 与 SW-1  GPU %s" % gpu_csv(gpus))
    rec, msg = nccl_once(ctx, exe, gpus, "256", "8K", 50, 300)
    ctx.hop = ""
    if rec is None:
        return fail(msg)
    return ok("最大档 %d 字节 time %.2f us，busbw %.3f GB/s。不设带宽下限" % (rec["size"], rec["time"], rec["busbw"]))


def case_latency(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["sendrecv_perf"])
    if not exe:
        return fail("未找到 sendrecv_perf，设置 NCCL_HOME")
    ctx.hop = "同 SW-0"
    note(ctx, "开始 同 SW-0 延迟  GPU%d->GPU%d" % (groups[0][0], groups[0][1]))
    same, msg = nccl_once(ctx, exe, groups[0][:2], "256", "256", 200, 180)
    ctx.hop = ""
    if same is None:
        return fail("同 SW-0：" + msg)
    ctx.hop = "跨 SW-0→SW-1"
    note(ctx, "开始 跨 SW-0→SW-1 延迟  GPU%d->GPU%d" % (groups[0][0], groups[1][0]))
    cross, msg = nccl_once(ctx, exe, [groups[0][0], groups[1][0]], "256", "256", 200, 180)
    ctx.hop = ""
    if cross is None:
        return fail("跨 SW-0→SW-1：" + msg)
    limit = th("RATIO_LATENCY") * same["time"]
    detail = "同 SW-0 %.2f us，跨 SW-0→SW-1 %.2f us，门禁 %.2f us" % (same["time"], cross["time"], limit)
    if same["time"] <= 0 or cross["time"] > limit:
        return fail(detail)
    return ok(detail)


def case_tp8(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["all_reduce_perf"])
    if not exe:
        return fail("未找到 all_reduce_perf，设置 NCCL_HOME")
    gpus = groups[0] + groups[1]
    ctx.hop = "跨 SW-0/SW-1"
    note(ctx, "开始 八卡小包 Allreduce 反例，含跨 SW-0 与 SW-1  GPU %s" % gpu_csv(gpus))
    rec, msg = nccl_once(ctx, exe, gpus, "256", "1M", 20, 300)
    ctx.hop = ""
    if rec is None:
        return fail(msg)
    return ok("反例跑完。最大档 %d 字节 time %.2f us，busbw %.3f GB/s。不设带宽门禁" % (rec["size"], rec["time"], rec["busbw"]))


def case_host(ctx, mode):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    err = need_pattern(ctx)
    if err:
        return err
    gpus = groups[0] + groups[1]
    sec = ctx.args.stress if ctx.args.stress else 20
    link_err, rows, _out = load_and_sample_links(ctx, mode, gpus, sec)
    if link_err:
        return link_err
    bad, missing = bad_links(rows, set(gpus))
    if missing or bad:
        return fail("链路 %s %s" % (missing, ", ".join(bad)))
    done = parse_done(_out)
    extra = ""
    if done:
        extra = "，聚合 %.2f GB/s，公平性 %.2f" % (done["agg_med"], done["fair"])
    return ok("%s 跑完，加压期间链路保持最大宽度%s" % (mode.upper(), extra))


def pci_blob():
    if not shutil.which("lspci"):
        return ""
    try:
        proc = subprocess.run(["lspci", "-D", "-vv"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout or ""


def dmesg_text():
    try:
        proc = subprocess.run(["dmesg", "-T"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout or ""


def dmesg_hits(text, pattern):
    if text is None:
        return None
    found = set()
    for line in text.splitlines():
        if pattern.search(line):
            found.add(re.sub(r"^\[[^\]]+\]\s*", "", line).strip())
    return found


def join_results(results, ctx):
    for item in results:
        line = "[%s] %s" % (item.status, item.detail)
        if item.status == "FAIL":
            ctx.error(line)
        else:
            ctx.info(line)
    text = "；".join(item.detail for item in results if item.detail)
    if any(item.status == "FAIL" for item in results):
        result = fail(text)
    elif results and all(item.status == "SKIP" for item in results):
        result = skip(text)
    else:
        result = ok(text)
    result.shown = True
    return result


def case_env(ctx):
    return join_results([case_topo(ctx), case_p2p(ctx)], ctx)


def case_matrices(ctx):
    parts = [
        case_matrix(ctx, 0, "write", "swa_write"),
        case_matrix(ctx, 0, "read", "swa_read"),
        case_matrix(ctx, 1, "write", "swb_write"),
        case_matrix(ctx, 1, "read", "swb_read"),
    ]
    if ctx.state.get("swa_write") is not None and ctx.state.get("swb_write") is not None:
        parts.append(case_symmetry(ctx))
    return join_results(parts, ctx)


def case_alltoall_both(ctx):
    return join_results([case_alltoall_sw(ctx, 0), case_alltoall_sw(ctx, 1)], ctx)


def case_incast_both(ctx):
    return join_results([case_incast(ctx, 0, False), case_incast(ctx, 1, False)], ctx)


def case_incast7_both(ctx):
    return join_results([case_incast7(ctx, 0), case_incast7(ctx, 1)], ctx)


def case_fabric_rw(ctx):
    return join_results([
        case_fabric_single(ctx, "write"),
        case_fabric_single(ctx, "read"),
    ], ctx)


def case_fabric_load(ctx):
    uni = case_fabric_uni(ctx)
    if uni.status != "PASS":
        return uni
    return join_results([uni, case_fabric_bidi(ctx)], ctx)


def case_alltoall_full(ctx):
    scan = case_alltoall8(ctx)
    if scan.status != "PASS":
        return scan
    return join_results([scan, case_alltoall_stress(ctx)], ctx)


def case_allreduce(ctx):
    return join_results([case_allreduce8(ctx), case_allreduce_sw(ctx)], ctx)


def case_small(ctx):
    return join_results([case_small_allreduce(ctx), case_latency(ctx)], ctx)


def case_uplink(ctx):
    return join_results([case_host(ctx, "h2d"), case_host(ctx, "d2h")], ctx)


class Case(object):
    def __init__(self, cid, pri, title, purpose, traffic, rule, fn, stress=False, soak=False):
        self.id = cid
        self.pri = pri
        self.title = title
        self.purpose = purpose
        self.traffic = traffic
        self.rule = rule
        self.fn = fn
        self.stress = stress
        self.soak = soak


def build_cases():
    return [
        Case("TC-P0-01", "P0", "拓扑、链路与 P2P",
             "确认 4+4 分组、加压后链路回到最大宽度，并且同域和跨域都能 P2P",
             "八卡同时 H2D；再读 P2P 读写能力位",
             "分组为 4+4 或与 SW_0/SW_1 一致；每张卡 Current Gen 和 Width 等于 Max；同组与跨组 r/w 都是 OK",
             case_env),
        Case("TC-P0-02", "P0", "同 Switch 读写矩阵",
             "两颗芯片各自建立读写基线，并比较是否对称",
             "每颗 Switch 内串行一对一 CE 写和读",
             "每颗最慢一对不低于最快一对的 RATIO_PORT；两颗写中位相差不超过 RATIO_SYMMETRY。读方向相差只记录。nvbandwidth 的 CE 读写中位与 pcie_pattern 相差不超过 25%",
             case_matrices),
        Case("TC-P0-03", "P0", "同 Switch 四卡 Alltoall",
             "两颗 Switch 各自满交叉，对应 MoE 落在一颗 Switch 里",
             "两颗 Switch 各自 NCCL Alltoall，4 卡同时",
             "两边都成功且 busbw 大于 0，相差不超过 RATIO_SYMMETRY",
             case_alltoall_both),
        Case("TC-P0-04", "P0", "同 Switch 三打一",
             "打两颗芯片各自单个出口的缓冲和 credit",
             "每颗 Switch 内随机抽一张做目的卡，其余三张同时写它",
             "两边聚合都不低于 RATIO_INCAST x 该 Switch 写中位；公平性和采样抖动同时达标",
             case_incast_both, stress=True),
        Case("TC-P0-05", "P0", "Fabric 单流读写",
             "一条跨 Switch 的写和读，应当接近同 Switch 单流",
             "SW-0 第一张卡与 SW-1 第一张卡，先写再读",
             "有 fabric（跨域 PXB，或 diagnostics cs set 配了通道）时，写不低于 RATIO_FABRIC_SINGLE x 两颗写基线的较小值，读用读基线。没有 fabric（跨域不是 PXB，或 --no-fabric）时只记录带宽，不按这个比例判失败",
             case_fabric_rw),
        Case("TC-P0-06", "P0", "Fabric 四对单向与双向",
             "四张卡同时挤过 fabric，并看全双工",
             "0-4、1-5、2-6、3-7 先同时写，再同时双向写",
             "单向聚合不低于 RATIO_BISECTION x 单流写 x FABRIC_LINKS；双向聚合不低于 RATIO_BIDI x 单向聚合",
             case_fabric_load, stress=True),
        Case("TC-P0-07", "P0", "跨 Switch 四打一",
             "对侧四张卡同时写一张卡，打 fabric 出口热点",
             "SW-0 四卡同时写 SW-1 第一张卡",
             "聚合不低于 RATIO_INCAST x Fabric 单流写；公平性和采样抖动同时达标",
             lambda ctx: case_incast(ctx, 0, True), stress=True),
        Case("TC-P0-11", "P0", "七打一",
             "同侧三张卡和对侧四张卡同时写一张卡，压这颗 Switch 的出口",
             "其余七张卡写 SW-0 第一张卡，再写 SW-1 第一张卡",
             "聚合不低于 RATIO_INCAST x 目标所在 Switch 的写中位。本地流和对侧流速率不同，不卡公平性",
             case_incast7_both, stress=True),
        Case("TC-P0-08", "P0", "八卡 Alltoall",
             "MoE 全卡通信，先扫描再固定大块压测",
             "8 卡 Alltoall，先 8MB 到 256MB，再 64MB 持续",
             "扫描 busbw 大于 0；压测采样最低不低于中位的 RATIO_STRESS_MIN。压测默认 60 秒，--stress 或 --soak 加长",
             case_alltoall_full, stress=True, soak=True),
        Case("TC-P0-09", "P0", "关闭 P2P 对照",
             "确认八卡 Alltoall 走的是 P2P，而不是主机内存来回搬",
             "64MB Alltoall，先以 NCCL_P2P_LEVEL=SYS 打开 P2P，再关闭",
             "有 fabric 时，打开的 busbw 不低于 RATIO_P2P x 关闭时的 busbw。没有 fabric 时两次都跑完即过，不比高低",
             case_p2p_off),
        Case("TC-P0-10", "P0", "结束 AER 与 Xid",
             "整轮压测没有留下不可纠正错误、可纠正错误或驱动 assert",
             "比较开跑前和结束时的 UESta、CESta、dmesg Xid 和 NVRM assert",
             "致命 UESta 和 CESta 都没有新的加号；dmesg 没有新的 Xid，也没有新的 NVRM assert",
             case_aer),
        Case("TC-P1-01", "P1", "Allreduce",
             "客户数据并行，以及 TP=4 锁在一颗 Switch 里的层间集合通信",
             "先 8 卡 Allreduce，再两颗 Switch 各自 4 卡 Allreduce，8MB 到 256MB",
             "都成功且 busbw 大于 0。八卡不与 CE 基线比较；两颗 4 卡相差不超过 RATIO_SYMMETRY",
             case_allreduce),
        Case("TC-P1-02", "P1", "PP 四对 Send/Recv",
             "两阶段流水：每张卡把激活送给对侧对应卡",
             "四对独立 sendrecv，同时跑",
             "四对都成功，busbw 最低不低于最高的 RATIO_FAIR",
             case_pp),
        Case("TC-P1-03", "P1", "Alltoall 同时 H2D",
             "训练一步里通信和数据加载叠在一起",
             "八卡 H2D 进行时再跑 64MB Alltoall",
             "混合 busbw 不低于 RATIO_MIX x 同大小单独 Alltoall",
             case_mix),
        Case("TC-P1-04", "P1", "小包集合通信与跨域延迟",
             "Decode 短消息，以及跨 fabric 多一跳的延迟",
             "8 卡 Allreduce，256B 到 8KB；再 256B Send/Recv，同 Switch 一对和跨 Switch 一对",
             "小包 Allreduce 跑完即可。跨 Switch time 不高于 RATIO_LATENCY x 同 Switch time",
             case_small),
        Case("TC-P2-01", "P2", "TP=8 小包反例",
             "每层都跨 fabric 的切法，只用来说明代价",
             "8 卡 Allreduce，256B 到 1MB",
             "跑完即通过，不设带宽门禁",
             case_tp8),
        Case("TC-P2-02", "P2", "八卡并发 H2D 与 D2H",
             "数据加载和 Checkpoint 打上联，不打 fabric",
             "八卡同时 Host 到 Device，再 Device 到 Host",
             "两个方向都跑完，加压期间链路保持 Max",
             case_uplink, stress=True),
    ]


CASES = build_cases()


def format_case_list():
    """用例表文本。``--list`` 与 sanitytest ``switch_stress_main --list`` 共用。"""
    lines = [
        "优先级 P0 验 Switch / fabric，P1 客户场景，P2 上联和反例",
        "%-10s %-3s %s" % ("编号", "级", "用例"),
    ]
    for case in CASES:
        mark = ""
        if case.stress:
            mark += "  --stress"
        if case.soak:
            mark += "  --soak"
        lines.append("%-10s %-3s %s%s" % (case.id, case.pri, case.title, mark))
    return lines


def render_md():
    lines = []
    lines.append("# 双 Switch 八卡压测用例")
    lines.append("")
    lines.append("适用拓扑：两颗 PCIe Switch，各接 4 张 GPU，两颗之间用 fabric 互联。脚本按没有 NVLink 的 GPU 来判。GPU 下标与 `nvidia-smi` 一致，进程里会设置 `CUDA_DEVICE_ORDER=PCI_BUS_ID`。")
    lines.append("")
    lines.append("## 优先级")
    lines.append("")
    lines.append("| 优先级 | 做什么 | 什么时候必须过 |")
    lines.append("| --- | --- | --- |")
    lines.append("| P0 | 证明两颗芯片内部交叉、fabric、P2P 路径和 AER | 板卡或交换固件发布前 |")
    lines.append("| P1 | 客户会跑的集合通信和训练一步的叠法 | 给客户出数、签收整机 |")
    lines.append("| P2 | 上联，以及不推荐的 TP=8 切法 | 需要时补测。TP=8 跑完即过，不设带宽门禁 |")
    lines.append("")
    lines.append("按优先级运行时会自动带上 `TC-P0-01`，并在结束时跑 `TC-P0-10`。只点一个编号时用 `--case`，依赖项仍会补上；`--no-deps` 则只跑点名的那条。同一条用例里的检查一起通过才算通过。")
    lines.append("")
    lines.append("## 通过线")
    lines.append("")
    lines.append("带宽门禁都是这一次运行内部的相对值。同 Switch 串行大块写的中位数当作 1.0x，不跟 PCIe 线速理论值比较。")
    lines.append("")
    lines.append("| 变量 | 默认 | 含义 |")
    lines.append("| --- | --- | --- |")
    for key in [
        "RATIO_PORT", "RATIO_SYMMETRY", "RATIO_FABRIC_SINGLE", "RATIO_BISECTION",
        "RATIO_BIDI", "RATIO_INCAST", "RATIO_FAIR", "RATIO_STRESS_MIN",
        "RATIO_P2P", "RATIO_MIX", "RATIO_LATENCY", "FABRIC_LINKS",
    ]:
        lines.append("| `%s` | %s | 可用同名环境变量覆盖 |" % (key, THRESHOLDS[key]))
    lines.append("")
    lines.append("`FABRIC_LINKS` 是两颗 Switch 之间同时能走的 fabric 条数。默认 1，也就是四对同向一起跑时，聚合接近一条单流，每条流大约变成四分之一。这是过订阅。聚合低于 `0.85 x 单流 x 条数` 才算 fabric 没喂饱。条数数完再导出变量，少设一条会把单链路故障放过去。")
    lines.append("")
    lines.append("没写下面的参数时，按 `nvidia-smi` 的跨域标记自动判断，只有 `PXB` 才按有 fabric 考核。要在开跑前用 diagnostics 配 fabric，用 `--crosslink`。值可以是 crosslink.json、引号里的 6 个整数，或 `auto`（`cs get` 自动选两片各一口）。通道条数取配置里完整的 usp/dsp 对数；6 个数字 / auto 算 1 条。`--fabric-links` 可以改这个条数。`--no-fabric` 表示这台机器没有 fabric，不调用 diagnostics，`TC-P0-05` 不按同 Switch 比例判失败。")
    lines.append("")
    lines.append("```bash")
    lines.append("./run_suite.sh --priority P0 --crosslink crosslink.json")
    lines.append("./run_suite.sh --priority P0 --crosslink \"0 0 0 1 4 0\"")
    lines.append("./run_suite.sh --priority P0 --crosslink auto")
    lines.append("./run_suite.sh --priority P0 --no-fabric")
    lines.append("```")
    lines.append("")
    lines.append("对应的 diagnostics 命令是 `diagnostics -i 0 cs set crosslink.json`，或者 `diagnostics -i 0 cs set 0 0 0 1 4 0`。6 个数字依次是 usp switch、usp port、usp clock、dsp switch、dsp port、dsp clock。工具不在 PATH 上时用 `--diag` 指到可执行文件，设备号用 `--diag-index`。")
    lines.append("")
    lines.append("分组识别错了时：")
    lines.append("")
    lines.append("```bash")
    lines.append("export SW_0=0,1,2,3")
    lines.append("export SW_1=4,5,6,7")
    lines.append("```")
    lines.append("")
    lines.append("## 用例")
    lines.append("")
    lines.append("| 编号 | 优先级 | 用例 | 目的 | 流量 | 通过准则 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for case in CASES:
        lines.append("| %s | %s | %s | %s | %s | %s |" % (
            case.id, case.pri, case.title, case.purpose, case.traffic, case.rule))
    lines.append("")
    lines.append("`--stress 秒数` 加长三打一、四对单向与双向、跨 Switch 四打一、七打一、八卡 Alltoall 的压测段，以及 P2 的并发 H2D/D2H。读写矩阵和单流保持短测。")
    lines.append("")
    lines.append("`--soak 秒数` 只加长 `TC-P0-08` 里的 64MB 压测段。发布前用 43200（12 小时）或 86400（24 小时）。")
    lines.append("")
    lines.append("## 执行")
    lines.append("")
    lines.append("把本目录拷到待测机，例如 `/autotest/switch_stress`，在待测机上直接跑。待测机需要 nvidia-smi 和 nvcc。NCCL / nvbandwidth 会自动搜索常见路径（含 `/home/*/nccl-tests*/build`、`/opt/...`），与 `gpu_perf` / `tool_resolve` 口径一致；别处安装时再设 `NCCL_HOME`、`NVBANDWIDTH`。第一次运行会编译 `pcie_pattern`。")
    lines.append("")
    lines.append("NCCL 进程设置 `NCCL_P2P_LEVEL=SYS`，并加 `-c 1` 核对结果。跨域标记是 SYS 时，默认档往往只允许同 Switch 的 P2P，跨 SW-0 与 SW-1 会改走主机内存，busbw 偏低。SYS 允许跨 CPU 的 GPUDirect P2P，集合通信数字会高一档。`TC-P0-09` 的对照仍用 `NCCL_P2P_DISABLE=1` 关掉 P2P。")
    lines.append("")
    lines.append("`pcie_pattern` 在计时结束后把每条流的整段目的缓冲和源数据逐字节比对，不只看开头几 KB。比对失败退出码是 3。")
    lines.append("")
    lines.append("```bash")
    lines.append("cd /autotest/switch_stress")
    lines.append("./run_suite.sh --priority P0")
    lines.append("./run_suite.sh --priority P0 --stress 1800")
    lines.append("./run_suite.sh --priority P0,P1")
    lines.append("./run_suite.sh --case TC-P0-08 --soak 43200")
    lines.append("```")
    lines.append("")
    lines.append("日志在 `logs/时间戳/`。控制台和 `run.log` 同一份，每行带时间戳。每个用例另有一个 log，里面保留命令的完整输出。`summary.tsv` 是汇总，`RESULT.txt` 首行是 PASS 或 FAIL。`TC-P0-02` 每个方向再用 nvbandwidth 的拷贝引擎矩阵核对一次，中位和 pcie_pattern 相差超过 25% 算失败。")
    lines.append("")
    lines.append("开跑前按本次选中的用例打印计时段和合计。合计只含写死秒数的段：读写矩阵、Fabric 单流、三打一、四对单向与双向、四打一、七打一、八卡 Alltoall 的 64MB 段，以及选中时的并发 H2D/D2H。NCCL 扫描、拷贝引擎核对、拓扑和 AER 不在合计里。`--stress 1800` 时，每个压测段是 30 分钟，不是整次运行 30 分钟。")
    lines.append("")
    lines.append("## 结果怎么读")
    lines.append("")
    lines.append("- 没有 fabric 时，`TC-P0-05` 只记录跨 Switch 带宽，不要求达到同 Switch 的 `RATIO_FABRIC_SINGLE`。没写参数时，跨域标记不是 `PXB` 即视为没有 fabric。`--no-fabric` 同样按没有 fabric。`--crosslink` 配过通道后按有 fabric，条数给 `TC-P0-06`。测到的单流仍作为 `TC-P0-06`、`TC-P0-07` 的基线。")
    lines.append("- `TC-P0-06` 单向聚合接近 `TC-P0-05` 的单流写，说明 fabric 是一条 x16 被四张卡分。这是预期。")
    lines.append("- `TC-P0-06` 单向聚合明显低于单流，或双向不到单向的 1.6 倍，再查 fabric 的 credit 和仲裁。")
    lines.append("- 有 fabric 时，`TC-P0-09` 打开达不到关闭的 `RATIO_P2P` 倍，说明这轮 Alltoall 没有走 P2P，前面的集合通信不能拿来给 fabric 下结论。没有 fabric 时跨 Switch 本来就进 CPU，关闭 P2P 可以更高，只记录两个数，不判失败。")
    lines.append("- `TC-P1-01` 的八卡 Allreduce 带宽好看，只说明同 Switch 的环大致正常。fabric 看 `TC-P0-06` 和 `TC-P0-08`。")
    lines.append("")
    return "\n".join(lines) + "\n"


def render_csv():
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["编号", "优先级", "用例名称", "目的", "流量", "通过准则", "stress加长", "soak加长"])
    for case in CASES:
        writer.writerow([
            case.id, case.pri, case.title, case.purpose, case.traffic, case.rule,
            "是" if case.stress else "否",
            "是" if case.soak else "否",
        ])
    return buf.getvalue()


def fmt_span(seconds):
    seconds = int(seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if hours:
        parts.append("%d 小时" % hours)
    if minutes:
        parts.append("%d 分" % minutes)
    if secs or not parts:
        parts.append("%d 秒" % secs)
    return " ".join(parts)


def timed_segments(case_ids, args):
    have = set(case_ids)
    stress = args.stress if args.stress else 0

    def paced(default):
        return stress if stress else default

    rows = []
    if "TC-P0-02" in have:
        rows.append(("TC-P0-02", "同 SW 读写矩阵", MATRIX_SEC, 4 * 12))
    if "TC-P0-04" in have:
        rows.append(("TC-P0-04", "同 SW 三打一", paced(20), 2))
    if "TC-P0-05" in have:
        rows.append(("TC-P0-05", "Fabric 单流读写", 10, 2))
    if "TC-P0-06" in have:
        rows.append(("TC-P0-06", "四对单向", paced(20), 1))
        rows.append(("TC-P0-06", "四对双向", paced(20), 1))
    if "TC-P0-07" in have:
        rows.append(("TC-P0-07", "跨 SW 四打一", paced(20), 1))
    if "TC-P0-11" in have:
        rows.append(("TC-P0-11", "七打一", paced(20), 2))
    if "TC-P0-08" in have:
        if args.soak:
            alltoall = args.soak
        elif stress:
            alltoall = stress
        else:
            alltoall = 60
        rows.append(("TC-P0-08", "八卡 Alltoall 64MB", alltoall, 1))
    if "TC-P2-02" in have:
        rows.append(("TC-P2-02", "八卡 H2D", paced(20), 1))
        rows.append(("TC-P2-02", "八卡 D2H", paced(20), 1))
    return rows


def duration_lines(selected, args):
    rows = timed_segments([case.id for case in selected], args)
    lines = ["预计计时:"]
    total = 0
    for case_id, name, each, count in rows:
        sub = each * count
        total += sub
        if count == 1:
            lines.append("  %s %s  %s" % (case_id, name, fmt_span(each)))
        else:
            lines.append("  %s %s  %d 段 x %s = %s" % (case_id, name, count, fmt_span(each), fmt_span(sub)))
    lines.append("计时合计: %s" % fmt_span(total))
    lines.append("未计入 NCCL 扫描、拷贝引擎核对、拓扑和 AER")
    return lines, total


def select_cases(args):
    by_id = {case.id: case for case in CASES}
    order = {case.id: i for i, case in enumerate(CASES)}

    def expand(ids, use_deps):
        chosen = []
        seen = set()

        def add(cid):
            if cid in seen:
                return
            if cid not in by_id:
                raise SystemExit("未知用例 %s" % cid)
            if use_deps:
                for dep in DEPS.get(cid, []):
                    add(dep)
            seen.add(cid)
            chosen.append(cid)

        for cid in ids:
            add(cid)
        chosen.sort(key=lambda item: order[item])
        ordered = [by_id[item] for item in chosen if item != "TC-P0-10"]
        if "TC-P0-10" in chosen:
            ordered.append(by_id["TC-P0-10"])
        return ordered

    if args.case:
        ids = [x.strip() for x in args.case.split(",") if x.strip()]
        return expand(ids, not args.no_deps)
    pris = [x.strip().upper() for x in args.priority.split(",") if x.strip()]
    if "ALL" in pris:
        pris = ["P0", "P1", "P2"]
    ids = [case.id for case in CASES if case.pri in pris]
    if "TC-P0-01" not in ids:
        ids.insert(0, "TC-P0-01")
    if "TC-P0-10" not in ids:
        ids.append("TC-P0-10")
    return expand(ids, not args.no_deps)


def topo_fixture(cross):
    lines = []
    conns = []
    for i in range(8):
        row = []
        for j in range(8):
            if i == j:
                row.append("X")
            elif i < 4 and j < 4 or i >= 4 and j >= 4:
                row.append("PIX")
            else:
                row.append(cross)
        conns.append(row)
    for i, row in enumerate(conns):
        numa = 0 if i < 4 else 1
        lines.append("GPU%d %s 0-%d %d" % (i, " ".join(row), 23 + numa, numa))
    return "\n".join(lines)


def self_test():
    topo = parse_topo(topo_fixture("PXB"))
    assert topo is not None
    assert topo.groups == [[0, 1, 2, 3], [4, 5, 6, 7]], topo.groups
    assert topo.cross == "PXB", topo.cross
    assert groups_ok(topo)

    sys_topo = parse_topo(topo_fixture("SYS"))
    assert sys_topo.cross == "SYS"
    assert has_fabric(topo)
    assert not has_fabric(sys_topo)
    saved_mode, saved_links = FABRIC.mode, FABRIC.links
    try:
        apply_fabric(False, None)
        assert not has_fabric(topo)
        apply_fabric(True, None)
        assert has_fabric(sys_topo)
        apply_fabric(None, 2)
        assert th("FABRIC_LINKS") == 2
        new_cfg = {
            "configs": [
                {"usp": {"switch": 0, "port": 8}, "dsp": {"switch": 1, "port": 40}},
                {"usp": {"switch": 0, "port": None}, "dsp": {"switch": 1, "port": 0}},
                {"usp": {"switch": 0, "port": 0}, "dsp": {"switch": 1, "port": 0}},
            ]
        }
        assert crosslink_count(new_cfg) == 2
        old_cfg = {
            "usp_switch_index": 0, "usp_port_index": 0, "usp_clock_index": 0,
            "dsp_switch_index": 1, "dsp_port_index": 4, "dsp_clock_index": 0,
        }
        assert crosslink_count(old_cfg) == 1
        assert diag_set_cmd("diagnostics", 0, "crosslink.json", None) == [
            "diagnostics", "-i", "0", "cs", "set", "crosslink.json"]
        assert diag_set_cmd("diagnostics", 0, "", [0, 0, 0, 1, 4, 0]) == [
            "diagnostics", "-i", "0", "cs", "set", "0", "0", "0", "1", "4", "0"]
        count, path, indexes = parse_crosslink_arg("0 0 0 1 4 0")
        assert count == 1 and path is None and indexes == [0, 0, 0, 1, 4, 0]
        count, path, indexes = parse_crosslink_arg("0,0,0,1,4,0")
        assert count == 1 and indexes == [0, 0, 0, 1, 4, 0]
        # auto 需真实 diag；这里只断言入口接受关键字（失败信息含 auto）
        try:
            parse_crosslink_arg("auto", diag="/nonexistent/diagnostics")
            assert False, "auto without usable cs get should fail"
        except ValueError as ex:
            assert "auto" in str(ex).lower()
    finally:
        apply_fabric(saved_mode, saved_links)

    # 没有 PIX 时按 NUMA 分成两组。
    lines = []
    for i in range(8):
        row = ["X" if i == j else "SYS" for j in range(8)]
        numa = 0 if i < 4 else 1
        lines.append("GPU%d %s 0-23 %d" % (i, " ".join(row), numa))
    numa_topo = parse_topo("\n".join(lines))
    assert numa_topo.groups == [[0, 1, 2, 3], [4, 5, 6, 7]], numa_topo.groups

    p2p_text = "\n".join([
        "GPU0 GPU1",
        "GPU0 X OK",
        "GPU1 OK X",
    ])
    matrix = parse_p2p(p2p_text)
    assert matrix[(0, 1)] == "OK"
    assert matrix[(1, 0)] == "OK"

    done = parse_done("DONE mode=pairs dir=write kind=concurrent samples=4 agg_min=22.5 agg_med=26.0 agg_max=27.0 flow_min=5.5 flow_max=6.6 fair=0.83\n")
    assert done["agg_med"] == 26.0 and done["fair"] == 0.83

    sample = """
memcpy CE GPU(row) <- GPU(column) bandwidth (GB/s)
           0         1
 0       N/A     26.40
 1     22.10       N/A
SUM device_to_device_memcpy_write_ce 48.50
"""
    vals = parse_nvb_matrix(sample)
    assert vals == [26.40, 22.10], vals
    assert abs(median(vals) - 24.25) < 1e-6

    nccl = parse_nccl(
        "#       size         count      type   redop    root     time   algbw   busbw\n"
        "    67108864   16777216     float     sum      -1    1200.0   55.00   96.00\n"
    )
    assert nccl["busbw"] == 96.0 and nccl["size"] == 67108864

    before = parse_uesta(
        "0000:16:00.0 PCI bridge\n"
        "\t\tUESta:\tDLP- SDES- TLP-\n"
        "\t\tCEMsk:\tRxErr+ BadTLP+\n"
        "\t\tCESta:\tRxErr- BadTLP- BadDLLP-\n"
    )
    after = parse_uesta(
        "0000:16:00.0 PCI bridge\n"
        "\t\tUESta:\tDLP- SDES- TLP+\n"
        "\t\tCEMsk:\tRxErr+ BadTLP+\n"
        "\t\tCESta:\tRxErr+ BadTLP- BadDLLP-\n"
    )
    fatal = new_fatal(before, after)
    assert fatal == ["0000:16:00.0 TLP+"], fatal
    assert new_fatal(after, after) == []
    correctable = new_correctable(before, after)
    assert correctable == ["0000:16:00.0 RxErr+"], correctable
    assert new_correctable(after, after) == []
    masked = parse_uesta("0000:16:00.0 PCI bridge\n\t\tCEMsk:\tRxErr+ BadTLP+\n")
    assert "RxErr" not in masked.get("0000:16:00.0", {}), masked
    sample_dmesg = "[Tue Oct 27 13:42:30 2026] NVRM: nvAssertFailedNoLog pIOVAS != NULL\n"
    asserts = dmesg_hits(sample_dmesg, ASSERT_RE)
    assert asserts == {"NVRM: nvAssertFailedNoLog pIOVAS != NULL"}, asserts
    assert dmesg_hits(sample_dmesg, XID_RE) == set()

    ids = [case.id for case in CASES]
    assert len(ids) == len(set(ids))
    assert ids[0] == "TC-P0-01" and ids[-1] == "TC-P2-02"
    assert len(ids) == 17
    for dep, needs in DEPS.items():
        assert dep in ids
        for item in needs:
            assert item in ids
            assert ids.index(item) < ids.index(dep)
    text = render_md()
    for case in CASES:
        assert case.id in text
        assert case.pri in ("P0", "P1", "P2")
    assert "FABRIC_LINKS" in text
    p04 = next(case for case in CASES if case.id == "TC-P0-04")
    assert "随机" in p04.traffic
    rng = random.Random(0)
    seen = set()
    for _ in range(80):
        srcs, dst = pick_same_switch_incast([0, 1, 2, 3], rng)
        assert sorted(srcs + [dst]) == [0, 1, 2, 3]
        assert dst not in srcs
        seen.add(dst)
    assert seen == {0, 1, 2, 3}
    class _Args(object):
        stress = 7200
        soak = 0
    p0_ids = [case.id for case in CASES if case.pri == "P0"]
    _rows, total = duration_lines([case for case in CASES if case.id in p0_ids], _Args())
    expect = MATRIX_SEC * 48 + 7200 * 2 + 20 + 7200 * 2 + 7200 + 7200 * 2 + 7200
    assert total == expect, (total, expect)
    print("self-test ok, %d cases" % len(CASES))
    return 0


def write_exports():
    md_path = os.path.join(ROOT, "测试用例.md")
    csv_path = os.path.join(ROOT, "测试用例.csv")
    with open(md_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(render_md())
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as fh:
        fh.write(render_csv())
    print(md_path)
    print(csv_path)


def capture_start(ctx):
    ctx.pci_before = parse_uesta(pci_blob())
    dmesg_before = dmesg_text()
    ctx.xid_before = dmesg_hits(dmesg_before, XID_RE)
    ctx.assert_before = dmesg_hits(dmesg_before, ASSERT_RE)
    ctx.begin("00_env")
    ctx.write("thresholds %s" % THRESHOLDS)
    ctx.write("fabric=%s" % fabric_label())
    ctx.write("FABRIC_LINKS=%s" % th("FABRIC_LINKS"))
    ctx.write("pattern=%s" % ctx.pattern)
    ctx.write("nccl=%s" % ctx.nccl)
    ctx.write("nvbandwidth=%s" % ctx.nvb)
    ctx.write("NCCL_P2P_LEVEL=SYS")
    execute(ctx, ["uname", "-a"], 15)
    if shutil.which("nvidia-smi"):
        execute(ctx, ["nvidia-smi", "--query-gpu=index,name,driver_version,pci.bus_id", "--format=csv"], 30)
    ctx.end()


def main(argv):
    parser = argparse.ArgumentParser(description="双 Switch fabric 压测")
    parser.add_argument("--priority", default="P0", help="P0,P1,P2 或 all，逗号分隔")
    parser.add_argument("--case", default="", help="只跑这些编号，逗号分隔。会覆盖 --priority")
    parser.add_argument("--no-deps", action="store_true", help="不自动补依赖用例")
    parser.add_argument("--stress", type=int, default=0, help="加长并发图案和 Alltoall 压测，单位秒")
    parser.add_argument("--soak", type=int, default=0, help="把 TC-P0-08 的压测段跑这么多秒")
    parser.add_argument("--bytes", default="256M", help="P2P 拷贝大小，默认 256M")
    parser.add_argument("--log-dir", default="")
    parser.add_argument("--diag", default="diagnostics", help="diagnostics 可执行文件")
    parser.add_argument("--diag-index", type=int, default=0, help="diagnostics -i 的设备号，默认 0")
    parser.add_argument("--fabric-links", type=int, default=None, help="fabric 条数，覆盖配置里的通道数和 FABRIC_LINKS")
    fabric_group = parser.add_mutually_exclusive_group()
    fabric_group.add_argument(
        "--crosslink", default=None,
        help="crosslink.json、六个整数，或 auto（cs get 自动选口）。开跑前 diagnostics -i N cs set",
    )
    fabric_group.add_argument("--no-fabric", action="store_true", help="这台机器没有 fabric，不调用 diagnostics，TC-P0-05 不按同 Switch 比例判失败")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--export-md", action="store_true")
    parser.add_argument("--build", action="store_true")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()
    if args.export_md:
        write_exports()
        return 0
    if args.list:
        for line in format_case_list():
            print(line)
        return 0
    if args.build:
        path = ensure_pattern()
        if not path:
            sys.stderr.write("编译失败。需要 nvcc。\n")
            return 2
        print(path)
        return 0
    diag_cmd = None
    try:
        if args.fabric_links is not None and args.fabric_links < 1:
            raise ValueError("fabric-links 至少为 1")
        if args.no_fabric:
            apply_fabric(False, args.fabric_links)
        elif args.crosslink:
            count, path, indexes = parse_crosslink_arg(
                args.crosslink, diag=args.diag, diag_index=args.diag_index,
            )
            apply_fabric(True, args.fabric_links if args.fabric_links is not None else count)
            diag_cmd = diag_set_cmd(args.diag, args.diag_index, path, indexes)
            if str(args.crosslink).strip().lower() == "auto" and indexes:
                print("crosslink auto -> cs set %s" % " ".join(str(n) for n in indexes))
        else:
            apply_fabric(None, args.fabric_links)
    except (OSError, ValueError) as ex:
        sys.stderr.write("fabric 配置错误: %s\n" % ex)
        return 2
    if args.dry_run:
        selected = select_cases(args)
        for case in selected:
            print("DRY %s %s %s" % (case.id, case.pri, case.title))
        lines, _total = duration_lines(selected, args)
        for line in lines:
            print(line)
        print("fabric: %s" % fabric_label())
        print("FABRIC_LINKS: %s" % th("FABRIC_LINKS"))
        if diag_cmd:
            print("diag: %s" % " ".join(diag_cmd))
        return 0
    if not shutil.which("nvidia-smi"):
        sys.stderr.write("未找到 nvidia-smi。请在 8 卡 Linux 服务器上运行。\n")
        return 2

    ctx = Ctx(args)
    ctx.pattern = ensure_pattern()
    ctx.nccl = find_nccl()
    ctx.nvb = find_nvb()
    # 与 server_sanitytest 契约一致：YYYYMMDDHHMMSS（禁止 %Y%m%d_%H%M%S）
    stamp = time.strftime("%Y%m%d%H%M%S")
    ctx.logdir = args.log_dir or os.path.join(ROOT, "logs", stamp)
    os.makedirs(ctx.logdir, exist_ok=True)
    latest = os.path.join(ROOT, "logs", "latest.txt")
    os.makedirs(os.path.dirname(latest), exist_ok=True)
    with open(latest, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(ctx.logdir + "\n")
    setup_run_logger(ctx.logdir)
    selected = select_cases(args)
    root = logging.getLogger(LOG_NAME)
    root.info(START_BANNER)
    root.info("switch stress test start")
    root.info("  log: %s" % ctx.logdir)
    root.info("  cases: %d" % len(selected))
    root.info("  NCCL_P2P_LEVEL: SYS")
    root.info("  fabric: %s" % fabric_label())
    root.info("  FABRIC_LINKS: %s" % th("FABRIC_LINKS"))
    # 与 net_perf 同口径：测带宽前尽量切 performance，失败不影响开跑
    cpu_saved = []
    try:
        from comm.cpu_governor import boost as _cpu_boost, restore as _cpu_restore
        cpu_saved = _cpu_boost(log=root.info)
    except Exception:
        cpu_saved = []
    try:
        if diag_cmd:
            root.info("  diag: %s" % " ".join(diag_cmd))
            ctx.begin("00_diag")
            code, _out = execute(ctx, diag_cmd, 180)
            ctx.end()
            if code != 0:
                root.error("diagnostics 设置 fabric 失败，退出码 %s" % code)
                return 2
        for line in duration_lines(selected, args)[0]:
            root.info(line)
        root.info(BANNER_END)
        capture_start(ctx)
        summary_path = os.path.join(ctx.logdir, "summary.tsv")
        counts = {"PASS": 0, "FAIL": 0, "SKIP": 0}
        with open(summary_path, "w", encoding="utf-8", newline="\n") as summary:
            summary.write("id\tpriority\tstatus\tdetail\n")
            for case in selected:
                ctx.begin(case.id)
                ctx.info(ITER_BANNER)
                ctx.info("Case %s: %s %s --------------------------------------------------- [start]" % (case.id, case.pri, case.title))
                ctx.info(ITER_BANNER)
                started = time.time()
                try:
                    result = case.fn(ctx)
                except KeyboardInterrupt:
                    ctx.end()
                    raise
                except Exception as ex:
                    result = fail("异常 %s" % ex)
                detail = result.detail.replace("\t", " ").replace("\n", " ")
                ctx.write("[%s] %s" % (result.status, detail))
                if not getattr(result, "shown", False):
                    line = "[%s] %s" % (result.status, detail)
                    if result.status == "FAIL":
                        ctx.error(line)
                    else:
                        ctx.info(line)
                elapsed = time.time() - started
                ctx.info(RESULT_BANNER.format(case=case.id))
                ctx.info("Case %s: %s ------------------------------------------- [%s]  %.0fs" % (
                    case.id, case.title, result.status, elapsed))
                if result.status == "FAIL":
                    ctx.error("failure detail: %s" % detail)
                ctx.info(BANNER_END)
                ctx.end()
                counts[result.status] = counts.get(result.status, 0) + 1
                summary.write("%s\t%s\t%s\t%s\n" % (case.id, case.pri, result.status, detail))
                summary.flush()

        root.info(SUMMARY_BANNER)
        root.info("success=%d, fail=%d, skip=%d" % (counts["PASS"], counts["FAIL"], counts["SKIP"]))
        root.info(BANNER_END)
        root.info(FINAL_SUMMARY_BANNER)
        root.info("success_total=%d, fail_total=%d, skip_total=%d, total=%d" % (
            counts["PASS"], counts["FAIL"], counts["SKIP"], len(selected)))
        root.info("  file: %s" % summary_path)
        root.info(BANNER_END)
        result_status = "FAIL" if counts["FAIL"] else "PASS"
        result_path = os.path.join(ctx.logdir, "RESULT.txt")
        with open(result_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(result_status + "\n")
            fh.write("success=%d\n" % counts["PASS"])
            fh.write("fail=%d\n" % counts["FAIL"])
            fh.write("skip=%d\n" % counts["SKIP"])
            fh.write("summary=%s\n" % summary_path)
        return 1 if counts["FAIL"] else 0
    finally:
        try:
            from comm.cpu_governor import restore as _cpu_restore
            _cpu_restore(cpu_saved, log=root.info)
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
