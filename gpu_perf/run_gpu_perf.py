#!/usr/bin/env python3
# GPU 性能测试：单 Switch 4 卡、双 Switch 8 卡（无 fabric / 有 fabric）。
# 带宽表对齐验收单：H2D/D2H、Pcie P2P 单向/双向，以及 NCCL 集合通信 busbw。
#
# Embedded copy under server_sanitytest ``gpu_perf/``（外置 /autotest/gpu_perf 仍独立可用）。
# 入口：``python3 sanitytest.py gpu_perf_main HOST USER PASS [--quick ...]``
import argparse
import datetime
import glob
import html
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time

import enflame

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

ROOT = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(ROOT, ".."))
ANSI = re.compile(r"\x1b\[[0-9;]*m")

# 不默认改通道数。NCCL_P2P_LEVEL=SYS 只在 fabric 场景加上，否则跨 Switch 不走 fabric。
NCCL_ENV_DEFAULTS = {}

PATH_KEYS = ("nccl_home", "nvbandwidth", "p2p_test", "diag_home", "crosslink_json")

NCCL_TESTS = [
    "all_reduce_perf",
    "all_gather_perf",
    "alltoall_perf",
]

SCENARIOS = [
    ("sw4", "单switch 4GPU"),
    ("nofabric", "双switch 8GPU (no fabric)"),
    ("fabric", "双switch 8GPU (fabric)"),
]

def now_stamp():
    # 与工程其它 run 目录一致：YYYYMMDDHHMMSS（无下划线）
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


class Log(object):
    def __init__(self, path):
        self.path = path
        self.fh = open(path, "w", encoding="utf-8", newline="\n")

    def write(self, text):
        if text and not text.endswith("\n"):
            text += "\n"
        self.fh.write(text)
        self.fh.flush()

    def close(self):
        self.fh.close()


def format_nccl_env(env):
    keys = [key for key in sorted(env) if key.startswith("NCCL_") or key == "CUDA_VISIBLE_DEVICES"]
    return " ".join("%s=%s" % (key, env[key]) for key in keys)


START_LINES = []


def announce(text=""):
    START_LINES.append(text)
    sys.stdout.write(text + "\n")
    try:
        sys.stdout.flush()
    except Exception:
        pass


def host_name():
    if hasattr(os, "uname"):
        try:
            return os.uname().nodename or "unknown"
        except OSError:
            pass
    return "unknown"


def banner(title, rows, mark="="):
    bar = mark * 64
    announce(bar)
    announce("  %s" % title)
    for label, value in rows:
        announce("  %s    %s" % (label, value))
    announce(bar)
    announce("")


def save_start_lines(logger):
    for text in START_LINES:
        record = logger.makeRecord(logger.name, logging.INFO, __file__, 0, text, (), None)
        for handler in logger.handlers:
            if isinstance(handler, logging.FileHandler):
                handler.handle(record)


def setup_logger(log_path):
    # 与 reboot comm/logger.py 统一格式，避免入口日志跳变。
    logger = logging.getLogger("gpu_perf")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(lineno)d - %(message)s"
    )
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    return logger


def clean_output(text):
    text = strip_ansi(text or "").replace("\r", "\n")
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)


def emit_lines(text, log, logger):
    lines = []
    for part in clean_output(text).splitlines():
        part = part.strip()
        if not part:
            continue
        lines.append(part)
        if log:
            log.write(part)
        if logger:
            logger.info("%s", part)
    return lines


def run_cmd(cmd, timeout, env=None, cwd=None, log=None, logger=None):
    shown = " ".join(cmd)
    if log:
        log.write("$ " + shown)
    if logger:
        logger.info("%s", "$ " + shown)
    merged = os.environ.copy()
    merged["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    merged["LC_ALL"] = "C"
    if env:
        merged.update(env)
    launch = list(cmd)
    if launch and launch[0] != "stdbuf" and shutil.which("stdbuf"):
        launch = ["stdbuf", "-oL", "-eL"] + launch
    try:
        proc = subprocess.Popen(
            launch,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=merged,
            cwd=cwd,
            universal_newlines=True,
            bufsize=1,
        )
    except OSError as ex:
        if log:
            log.write(str(ex))
        if logger:
            logger.error("%s", ex)
        return 127, str(ex)
    pieces = []

    def reader():
        try:
            for line in proc.stdout:
                pieces.append(line)
                emit_lines(line, log, logger)
        except Exception as ex:
            pieces.append(str(ex))
            if logger:
                logger.error("%s", ex)

    thread = threading.Thread(target=reader)
    thread.daemon = True
    thread.start()
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        thread.join(5)
        out = clean_output("".join(pieces))
        if log:
            log.write("TIMEOUT %ss" % timeout)
        if logger:
            logger.error("TIMEOUT %ss" % timeout)
        return 124, out
    thread.join()
    out = clean_output("".join(pieces))
    if logger and code not in (0, None):
        logger.warning("命令退出码 %s" % code)
    return code, out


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


def configured_tool_errors(cfg, vendor, nccl_tests, check_diag=True):
    # 配置里写了路径却不能用时，不要等到测完才发现带宽和 P2P 是空的。
    # diagnostics 只用于查看和设置 fabric。--no-fabric 时不检查。
    cfg = cfg or {}
    errors = []

    def bad(label, path, reason):
        errors.append("%s %s: %s" % (label, reason, path))

    def need_exec(label, path):
        if not str(path or "").strip():
            return
        if not os.path.isfile(path):
            bad(label, path, "不存在")
        elif not os.access(path, os.X_OK):
            bad(label, path, "不可执行")

    def need_file(label, path):
        if not str(path or "").strip():
            return
        if not os.path.isfile(path):
            bad(label, path, "不存在")

    if vendor == "enflame":
        spec = cfg.get("enflame") or {}
        need_file("带宽脚本", spec.get("bw_script") or "")
        need_file("P2P 脚本", spec.get("p2p_script") or "")
        need_file("ECCL 脚本", spec.get("eccl_script") or "")
    else:
        need_exec("nvbandwidth", tool_value(cfg, "nvbandwidth"))
        need_exec("p2p", tool_value(cfg, "p2p_test"))
        home = tool_value(cfg, "nccl_home")
        if home:
            if not os.path.isdir(home):
                bad("NCCL", home, "目录不存在")
            else:
                for name in nccl_tests or ["all_reduce_perf"]:
                    need_exec("NCCL %s" % name, os.path.join(home, name))
    if check_diag:
        diag = tool_value(cfg, "diag_home")
        if diag:
            need_exec("diagnostics", os.path.join(diag, "diagnostics"))
        link = tool_value(cfg, "crosslink_json")
        if link:
            from comm.crosslink_fun import CROSSLINK_JSON, classify_crosslink
            if classify_crosslink(link, empty_means="none") == CROSSLINK_JSON:
                need_file("crosslink", link)
    return errors


def require_tools(cfg, vendor, nccl_tests, check_diag=True):
    errors = configured_tool_errors(cfg, vendor, nccl_tests, check_diag)
    if not errors:
        if check_diag:
            announce("工具路径检查通过")
        else:
            announce("工具路径检查通过，不设置 fabric，不检查 diagnostics")
        return
    announce("工具路径无效，退出测试")
    for line in errors:
        announce(line)
    raise SystemExit(1)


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


COMMAND_DEFAULTS = {
    "h2d_warmup": "-t host_to_device_memcpy_ce -b 256 -i 2 -s",
    "d2d_warmup": "-t device_to_device_memcpy_write_ce -b 64 -i 1 -s",
    "d2h": "-t device_to_host_memcpy_ce -b {buffer} -i {samples} -j -s",
    "h2d": "-t host_to_device_memcpy_ce -b {buffer} -i {samples} -j -s",
    "d2d": "-t device_to_device_memcpy_read_ce -b {buffer} -i {samples} -j -s",
    "d2d_write": "-t device_to_device_memcpy_write_ce -b {buffer} -i {samples} -j -s",
    "d2d_read": "-t device_to_device_memcpy_read_ce -b {buffer} -i {samples} -j -s",
    "p2p": "",
    "nccl_warmup": "-b 64M -e 256M -f 2 -g {gpus} -n 3 -w 2",
    "nccl_args": "-b 8 -e 4G -f 2 -g {gpus}",
    "nccl_tests": "all_reduce_perf all_gather_perf alltoall_perf",
    "buffer": "512",
    "samples": "3",
    "repeats": "3",
    "iters": "0",
    "warmup_iters": "1",
    "num_elems": "0",
}


def command_table(cfg):
    raw = (cfg or {}).get("commands") or {}
    return raw if isinstance(raw, dict) else {}


def command_text(cfg, key, allow_empty=False):
    table = command_table(cfg)
    if key not in table or table.get(key) is None:
        return COMMAND_DEFAULTS.get(key, "")
    text = str(table.get(key)).strip()
    if text == "" and not allow_empty:
        return COMMAND_DEFAULTS.get(key, "")
    return text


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


def report_rows(vendor, tests):
    rows = [
        ("bandwidth", "D2H", "d2h"),
        ("bandwidth", "H2D", "h2d"),
    ]
    if vendor != "enflame":
        rows.extend([
            ("nvbandwidth D2D", "写", "d2d_write"),
            ("nvbandwidth D2D", "读", "d2d_read"),
        ])
    rows.append(("Pcie p2p", "单向", "p2p_uni"))
    if vendor != "enflame":
        rows.append(("Pcie p2p", "双向", "p2p_bi"))
    return rows + [(name, "", name) for name in tests]


def detect_cards():
    nvidia = []
    enflame_ids = []
    code, out = run_cmd(["nvidia-smi", "-L"], 20)
    if code == 0:
        nvidia = parse_gpus(out)
    code, out = run_cmd(["efsmi"], 30)
    if code == 0:
        enflame_ids = [index for index, _bus in enflame.parse_devices(out)]
    return nvidia, enflame_ids


def choose_vendor(nvidia, enflame_ids, forced):
    forced = (forced or "").strip().lower()
    if forced:
        return forced
    if enflame_ids and not nvidia:
        return "enflame"
    if nvidia and not enflame_ids:
        return "nvidia"
    if enflame_ids and nvidia:
        raise SystemExit("同时发现 NVIDIA 和燧原 GPU，请用 --vendor 指定")
    raise SystemExit("没有发现 NVIDIA 或燧原 GPU")


def apply_vendor_profile(cfg, vendor):
    cfg = dict(cfg or {})
    if vendor != "enflame":
        return cfg
    spec = enflame.spec_of(cfg)
    cfg["enflame"] = spec
    if spec.get("diag_home"):
        cfg["diag_home"] = spec["diag_home"]
    if spec.get("crosslink_json"):
        cfg["crosslink_json"] = spec["crosslink_json"]
    return cfg


def apply_command_config(args):
    cfg = args.tools or {}
    if args.buffer is None:
        args.buffer = int(command_text(cfg, "buffer"))
    if args.samples is None:
        args.samples = int(command_text(cfg, "samples"))
    if args.repeats is None:
        args.repeats = int(command_text(cfg, "repeats"))
    if args.iters is None:
        args.iters = int(command_text(cfg, "iters"))
    if args.warmup is None:
        args.warmup = int(command_text(cfg, "warmup_iters"))
    if args.num_elems is None:
        args.num_elems = int(command_text(cfg, "num_elems") or "0")
    tests = shlex.split(command_text(cfg, "nccl_tests")) or list(NCCL_TESTS)
    args.cmd = {
        "h2d_warmup": command_text(cfg, "h2d_warmup", allow_empty=True),
        "d2d_warmup": command_text(cfg, "d2d_warmup", allow_empty=True),
        "d2h": command_text(cfg, "d2h"),
        "h2d": command_text(cfg, "h2d"),
        "d2d": command_text(cfg, "d2d"),
        "d2d_write": command_text(cfg, "d2d_write"),
        "d2d_read": command_text(cfg, "d2d_read") if "d2d_read" in command_table(cfg) else command_text(cfg, "d2d"),
        "p2p": command_text(cfg, "p2p", allow_empty=True),
        "nccl_warmup": command_text(cfg, "nccl_warmup", allow_empty=True),
        "nccl_args": command_text(cfg, "nccl_args"),
        "nccl_tests": tests,
    }


def parse_env_assignments(text):
    env = {}
    for part in re.split(r"[\s,]+", (text or "").strip()):
        if not part or "=" not in part:
            continue
        key, value = part.split("=", 1)
        if key:
            env[key] = value
    return env


def build_nccl_env(cfg, args):
    env = dict(NCCL_ENV_DEFAULTS)
    raw = (cfg or {}).get("nccl_env") or ""
    if isinstance(raw, dict):
        env.update(raw)
    else:
        env.update(parse_env_assignments(str(raw)))
    env.update(parse_env_assignments(getattr(args, "nccl_env", "") or ""))
    return {key: value for key, value in env.items() if value != ""}


def parse_gpus(text):
    ids = []
    for line in strip_ansi(text).splitlines():
        m = re.match(r"GPU\s+(\d+):", line.strip())
        if m:
            ids.append(int(m.group(1)))
    return ids


def parse_topo(text):
    rows = []
    for line in strip_ansi(text).splitlines():
        parts = line.split()
        if len(parts) < 2 or not re.fullmatch(r"GPU\d+", parts[0]):
            continue
        if parts[1] not in ("X", "PIX", "PXB", "PHB", "NODE", "SYS") and not parts[1].startswith("NV"):
            continue
        rows.append(parts)
    if not rows:
        return None
    n = len(rows)
    ids = []
    conns = []
    for parts in rows:
        if len(parts) < 1 + n:
            return None
        ids.append(int(parts[0][3:]))
        conns.append(parts[1:1 + n])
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
    groups = [sorted(v) for v in comp.values() if len(v) >= 2]
    groups.sort(key=lambda g: g[0])
    return groups


def apply_group_override(groups):
    a = os.environ.get("SW_A", "").strip()
    b = os.environ.get("SW_B", "").strip()
    if a and b:
        return [
            [int(x) for x in a.split(",") if x.strip()],
            [int(x) for x in b.split(",") if x.strip()],
        ]
    return groups


def read_mps(bus_id):
    bdf = bus_id.lower().replace("00000000:", "").replace("0000:", "")
    code, out = run_cmd(["lspci", "-s", bdf, "-vv"], 20)
    if code != 0:
        return ""
    devctl = ""
    for line in out.splitlines():
        if "MaxPayload" in line and "DevCap" not in line and "MaxReadReq" in line:
            m = re.search(r"MaxPayload\s+(\d+)\s+bytes", line)
            if m:
                devctl = m.group(1)
    return devctl


def query_bus(gpu):
    code, out = run_cmd(
        ["nvidia-smi", "--query-gpu=pci.bus_id", "--format=csv,noheader", "-i", str(gpu)],
        20,
    )
    if code != 0:
        return ""
    return out.strip().splitlines()[0].strip() if out.strip() else ""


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


def _default_log_base():
    """Prefer reboot artifacts/logs/gpu_perf when embedded; else gpu_perf/logs."""
    env = (os.environ.get("GPU_PERF_LOG_DIR") or "").strip()
    if env:
        return env
    try:
        if PROJECT_ROOT not in sys.path:
            sys.path.insert(0, PROJECT_ROOT)
        from comm.paths import get_logs_dir
        return os.path.join(get_logs_dir(), "gpu_perf")
    except Exception:
        return os.path.join(ROOT, "logs")


class Runner(object):
    def __init__(self, args):
        self.args = args
        # 目录名 gpu_perf_<ts>，与同级 gpu_perf_<ts>.log / 其它 step 命名一致
        self.logdir = os.path.join(_default_log_base(), "gpu_perf_%s" % now_stamp())
        self.detail_dir = os.path.join(self.logdir, "detail")
        os.makedirs(self.detail_dir, exist_ok=True)
        self.cfg = args.tools
        self.vendor = (getattr(args, "vendor", "") or "nvidia").strip().lower()
        self.nccl = find_nccl(self.cfg)
        self.nvb = find_nvb(self.cfg)
        self.p2p = find_p2p(self.cfg)
        self.diag = find_diag(self.cfg)
        self.nccl_env = build_nccl_env(self.cfg, self.args)
        self.nccl_tests = list(self.args.cmd["nccl_tests"])
        self.rows = report_rows(self.vendor, self.nccl_tests)
        self.gpus = []
        self.groups = []
        self.mps = ""
        self.results = {key: {} for key, _title in SCENARIOS}
        self.notes = []
        self.checks = []
        self.cross_was = None
        self.fabric_path = False
        self.logger = setup_logger(os.path.join(self.logdir, "run.log"))
        save_start_lines(self.logger)
        self.platform = {}
        self.logger.info("正在收集软硬件配置，日志 %s" % self.logdir)
        self.collect_platform()

    def sh(self, cmd, timeout, env=None, cwd=None, log=None):
        return run_cmd(cmd, timeout, env=env, cwd=cwd, log=log, logger=self.logger)

    def log_path(self, name):
        return os.path.join(self.detail_dir, name + ".log")

    def open_log(self, name):
        return Log(self.log_path(name))

    def collect_platform(self):
        try:
            import platform_info
            self.platform = platform_info.collect()
        except Exception as ex:
            self.note("软硬件配置收集失败: %s" % ex)
            return
        path = os.path.join(self.logdir, "platform.json")
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(self.platform, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        for line in platform_info.brief(self.platform):
            self.logger.info("%s", line)
        self.note("软硬件配置 %s" % path)

    def vendor_reason(self):
        name = "燧原" if self.vendor == "enflame" else "NVIDIA"
        if getattr(self.args, "vendor_forced", False):
            return "指定厂家 %s" % name
        return "按 GPU 识别为 %s" % name

    def note(self, text):
        self.notes.append(text)
        self.logger.info("%s", text)

    def note_tool(self, label, key, found):
        configured = tool_value(self.cfg, key)
        if found:
            self.note("%s %s" % (label, found))
        elif configured:
            self.note("%s 未找到，配置路径无效: %s" % (label, configured))
        else:
            self.note("%s 未找到" % label)

    def check(self, ok, text):
        self.checks.append((bool(ok), text))
        line = "%s %s" % ("PASS" if ok else "FAIL", text)
        if ok:
            self.logger.info("%s", line)
        else:
            self.logger.error("%s", line)

    def discover(self):
        if self.vendor == "enflame":
            self.discover_enflame()
            return
        code, out = self.sh(["nvidia-smi", "-L"], 30)
        if code != 0:
            raise SystemExit("nvidia-smi -L 失败")
        self.gpus = parse_gpus(out)
        code, topo = self.sh(["nvidia-smi", "topo", "-m"], 30)
        groups = parse_topo(topo) if code == 0 else None
        groups = apply_group_override(groups or [])
        if not groups and len(self.gpus) >= 8:
            groups = [self.gpus[:4], self.gpus[4:8]]
        self.groups = groups
        if self.gpus:
            bus = query_bus(self.gpus[0])
            if bus:
                self.mps = read_mps(bus)
        self.note("配置 %s" % (self.args.tools_file or "未使用，按内置路径查找"))
        self.note("GPU %s" % gpu_csv(self.gpus))
        self.note("Switch 分组 %s" % self.groups)
        self.note("PCIe MaxPayload %s" % (self.mps or "未知"))
        self.note_tool("NCCL", "nccl_home", self.nccl)
        self.note_tool("nvbandwidth", "nvbandwidth", self.nvb)
        self.note_tool("p2p", "p2p_test", self.p2p)
        self.note_tool("diagnostics", "diag_home", self.diag)
        written = getattr(self.args, "tools_written", []) or []
        if written:
            self.note("已写入配置: %s" % ", ".join("%s=%s" % (key, self.cfg.get(key, "")) for key in written))
        for key, paths in getattr(self.args, "tool_ambiguous", []) or []:
            self.note("%s 有多个相同优先级的候选，未写入配置: %s" % (key, " | ".join(paths)))
        self.note("%s，测试项 D2H、H2D、P2P 单向、P2P 双向、all_reduce、all_gather、alltoall" % self.vendor_reason())
        shown = " ".join("%s=%s" % (key, self.nccl_env[key]) for key in sorted(self.nccl_env))
        self.note("NCCL 环境 %s" % (shown or "不额外设置"))
        if "NCCL_P2P_LEVEL" not in self.nccl_env:
            self.note("fabric 场景另加 NCCL_P2P_LEVEL=SYS，否则不走 fabric")

    def discover_enflame(self):
        code, out = self.sh(["efsmi"], 40)
        if code != 0:
            raise SystemExit("efsmi 失败")
        devices = enflame.parse_devices(out)
        if not devices:
            raise SystemExit("efsmi 没有列出 GCU")
        self.gpus = [index for index, _bus in devices]
        groups = enflame.group_by_bus(devices)
        groups = apply_group_override(groups)
        if not groups and len(self.gpus) >= 8:
            groups = [self.gpus[:4], self.gpus[4:8]]
        self.groups = groups
        bus = ""
        for index, bdf in devices:
            if index == self.gpus[0]:
                bus = bdf
                break
        if bus:
            self.mps = read_mps(bus)
        image = enflame.spec_of(self.cfg).get("docker_image") or ""
        self.note("%s，带宽 run_gcu300_bw_test.sh，P2P test_p2p.sh，集合通信 test_eccl.sh" % self.vendor_reason())
        self.note("厂家 enflame，容器 %s" % (image or "未配置"))
        self.note("配置 %s" % (self.args.tools_file or "未使用"))
        self.note("GPU %s" % gpu_csv(self.gpus))
        self.note("Switch 分组 %s" % self.groups)
        self.note("PCIe MaxPayload %s" % (self.mps or "未知"))
        self.note_tool("diagnostics", "diag_home", self.diag)
        self.note("明细日志 %s" % self.detail_dir)

    def scenario_gpus(self, key):
        if key == "sw4":
            if self.args.sw4:
                return [int(x) for x in self.args.sw4.split(",") if x.strip()]
            if self.groups:
                return list(self.groups[0])
            return self.gpus[:4]
        gpus = []
        for group in self.groups:
            gpus.extend(group)
        if len(gpus) < 8:
            gpus = list(self.gpus)
        return gpus[:8] if len(gpus) >= 8 else gpus

    def detect_fabric_path(self, linked):
        # 有没有 crosslink，和 set 之后是否成功，都看 port all 的 F-USP / F-DSP。
        # cslinkedinfo、crosslink get 的 Port(sNpM) 不能当作已经有这条链路。
        if len(self.groups) < 2:
            return False, "GPU 不在两个 Switch 上"
        if not self.diag:
            return False, "未找到 diagnostics"
        found, errors = self.collect_fabric_ports("fabric_exist")
        if not found:
            if errors:
                return False, "无法用 port all 确认 crosslink: %s" % "; ".join(errors)
            extra = ""
            if linked is True:
                extra = "；cslinkedinfo 显示已连接，但 port all 没有 F-USP/F-DSP"
            return False, "port all 看不到 F-USP/F-DSP，crosslink 不存在" + extra
        kinds = {item["type"] for item in found}
        missing = [kind for kind in ("F-USP", "F-DSP") if kind not in kinds]
        notes = [
            "switch %s port %s %s %s" % (item["switch"], item["port"], item["type"], item["state"])
            for item in found
        ]
        detail = "、".join(notes)
        if missing:
            return False, "port all 缺少 %s（%s）" % ("、".join(missing), detail)
        return True, detail

    def crosslink_state(self):
        if not self.diag:
            return None, "未找到 diagnostics"
        exe = os.path.join(self.diag, "diagnostics")
        log = self.open_log("crosslink_get")
        code, out = self.sh([exe, "-i", "0", "cslinkedinfo"], 60, cwd=self.diag, log=log)
        log.close()
        if code != 0 and "no cross linked" not in out.lower():
            return None, "cslinkedinfo 退出码 %s" % code
        linked = "no cross linked" not in out.lower()
        return linked, out.strip().splitlines()[-1] if out.strip() else ""

    def crosslink_file(self):
        from comm.crosslink_fun import (
            CROSSLINK_AUTO, CROSSLINK_JSON, CROSSLINK_SIX,
            classify_crosslink, parse_crosslink_spec, resolve_auto_cs_set_six_local,
        )

        spec = (self.args.crosslink or "").strip() or str(tool_value(self.cfg, "crosslink_json") or "").strip()
        kind = classify_crosslink(spec, empty_means="none")
        if kind == CROSSLINK_AUTO:
            if not self.diag:
                return "", True
            six = resolve_auto_cs_set_six_local(os.path.join(self.diag, "diagnostics"))
            if not six:
                return "__AUTO_FAILED__", True
            return list(six), True
        if kind == CROSSLINK_SIX:
            six, _ = parse_crosslink_spec(spec, empty_means="none")
            return list(six), True
        if kind == CROSSLINK_JSON:
            path = spec
            if not os.path.isabs(path):
                path = os.path.abspath(path)
            return path, True
        if self.diag:
            return os.path.join(self.diag, "crosslink.json"), False
        return "", False

    def crosslink_set(self, enable):
        if not self.diag:
            return False, "未找到 diagnostics"
        exe = os.path.join(self.diag, "diagnostics")
        if enable:
            spec, explicit = self.crosslink_file()
            if spec == "__AUTO_FAILED__":
                return False, "crosslink=auto 失败：cs get 需要至少两片 Switch 且各有空闲口"
            if isinstance(spec, list):
                self.note("crosslink set 使用参数 %s" % " ".join(spec))
                cmd = [exe, "-i", "0", "crosslink", "set"] + spec
            elif not spec or not os.path.isfile(spec):
                if explicit:
                    return False, "指定的 crosslink.json 不存在: %s" % (spec or "")
                return False, "未指定 crosslink.json，diagnostics 目录下也没有"
            else:
                self.note("crosslink set 使用 %s" % spec)
                cmd = [exe, "-i", "0", "crosslink", "set", spec]
            label = "crosslink_set"
        else:
            cmd = [exe, "-i", "0", "crosslink", "clear"]
            label = "crosslink_clear"
        log = self.open_log(label)
        code, out = self.sh(cmd, 120, cwd=self.diag, log=log)
        log.close()
        time.sleep(2)
        linked, detail = self.crosslink_state()
        if enable and linked is not True:
            return False, "crosslink set 后仍未连接: %s" % detail
        if not enable and linked is not False:
            return False, "crosslink clear 后仍显示已连接: %s" % detail
        if not self.gpus_alive():
            return False, "切换 crosslink 后 GPU 数量不对"
        if enable:
            up, why = self.fabric_ports_up()
            if not up:
                return False, why
        return code == 0 or linked is not None, detail

    def collect_fabric_ports(self, log_name="fabric_link"):
        # F-USP / F-DSP 只在 crosslink 建起来之后出现在 port all。
        exe = os.path.join(self.diag, "diagnostics")
        log = self.open_log(log_name)
        _code, got = self.sh([exe, "-i", "0", "crosslink", "get"], 60, cwd=self.diag, log=log)
        switches = []
        for line in strip_ansi(got).splitlines():
            header = re.match(r"\s*(\d+)\)", line)
            if header and int(header.group(1)) not in switches:
                switches.append(int(header.group(1)))
        spec, _explicit = self.crosslink_file()
        json_text = ""
        if isinstance(spec, str) and spec and os.path.isfile(spec):
            with open(spec, encoding="utf-8", errors="replace") as fh:
                json_text = fh.read()
        for switch, _port in crosslink_endpoints(spec, json_text):
            if switch not in switches:
                switches.append(switch)
        for switch in (0, 1):
            if switch not in switches:
                switches.append(switch)
        found = []
        errors = []
        for switch in switches:
            code, out = self.sh([exe, "-i", str(switch), "port", "all"], 60, cwd=self.diag, log=log)
            ports = parse_fabric_ports(out)
            if code != 0 and not ports:
                errors.append("switch %s port all 退出码 %s" % (switch, code))
                continue
            for item in ports:
                item["switch"] = switch
                found.append(item)
        log.close()
        return found, errors

    def fabric_ports_up(self):
        # cslinkedinfo 只说明配置写上了。线是否起来看 port all：
        # F-USP / F-DSP 都在，且 State 都是 UP。
        found, errors = self.collect_fabric_ports("fabric_link")
        if not found:
            if errors:
                return False, "无法用 port all 确认 fabric: %s" % "; ".join(errors)
            return False, "port all 看不到 F-USP/F-DSP，fabric 未建立，不能作为 fabric 结果"
        problems = []
        kinds = {item["type"] for item in found}
        for kind in ("F-USP", "F-DSP"):
            if kind not in kinds:
                problems.append("看不到 %s" % kind)
        for item in found:
            if item["state"] != "UP":
                problems.append(
                    "switch %s port %s %s State %s" % (item["switch"], item["port"], item["type"], item["state"])
                )
        if problems:
            return False, "fabric 未 link，不能作为 fabric 结果: %s" % "; ".join(problems)
        notes = [
            "switch %s port %s %s UP" % (item["switch"], item["port"], item["type"])
            for item in found
        ]
        return True, "、".join(notes)

    def gpus_alive(self):
        if self.vendor == "enflame":
            code, out = self.sh(["efsmi"], 30)
            if code != 0:
                return False
            found = [index for index, _bus in enflame.parse_devices(out)]
            return len(found) >= len(self.gpus) and set(self.gpus).issubset(set(found))
        code, out = self.sh(["nvidia-smi", "-L"], 30)
        if code != 0:
            return False
        found = parse_gpus(out)
        return len(found) >= len(self.gpus) and set(self.gpus).issubset(set(found))

    def ensure_fabric(self, enable):
        linked, detail = self.crosslink_state()
        if linked is None:
            return False, detail
        if linked == enable:
            if enable:
                up, why = self.fabric_ports_up()
                if not up:
                    return False, why
                return True, "crosslink 已是开，%s" % why
            return True, "crosslink 已是关"
        if self.args.no_toggle:
            return False, "当前 crosslink=%s，未允许切换" % ("开" if linked else "关")
        ok, msg = self.crosslink_set(enable)
        return ok, msg

    def restore_crosslink(self):
        if self.cross_was is None or self.args.no_toggle or not self.diag:
            return
        linked, _detail = self.crosslink_state()
        if linked == self.cross_was:
            return
        self.note("恢复 crosslink 到测试前状态: %s" % ("开" if self.cross_was else "关"))
        ok, msg = self.crosslink_set(self.cross_was)
        if not ok:
            self.note("恢复 crosslink 失败: %s" % msg)

    def cell(self, scenario, key, value, snippet, detail=""):
        self.results[scenario][key] = {
            "value": value,
            "snippet": snippet or "",
            "detail": detail or "",
        }

    def argv(self, template, gpus, end=""):
        return format_cmd(
            template,
            buffer=self.args.buffer,
            samples=self.args.samples,
            gpus=len(gpus),
            end=end,
            num_elems=self.args.num_elems or "",
        )

    def warmup(self, scenario, gpus):
        # 空闲时链路会降到 Gen1。先做一轮 H2D，再测带宽。
        if self.vendor == "enflame":
            self.run_enflame_bw(scenario, gpus, "h2d", warmup=True)
            return
        if not self.nvb or not self.args.cmd["h2d_warmup"]:
            return
        env = {"CUDA_VISIBLE_DEVICES": gpu_csv(gpus)}
        cmd = [self.nvb] + self.argv(self.args.cmd["h2d_warmup"], gpus)
        log = self.open_log("%s_warmup" % scenario)
        self.logger.info("[%s] warmup H2D" % scenario)
        self.sh(cmd, 300, env=env, log=log)
        log.close()

    def run_nvb(self, scenario, gpus, key):
        if self.vendor == "enflame":
            self.run_enflame_bw(scenario, gpus, key, warmup=False)
            return
        if not self.nvb:
            self.cell(scenario, key, None, "", "未找到 nvbandwidth")
            return
        env = {"CUDA_VISIBLE_DEVICES": gpu_csv(gpus)}
        cmd = [self.nvb] + self.argv(self.args.cmd[key], gpus)
        test = key
        if "-t" in cmd:
            test = cmd[cmd.index("-t") + 1]
        log = self.open_log("%s_%s" % (scenario, key))
        self.logger.info("[%s] %s" % (scenario, test))
        code, out = self.sh(cmd, self.args.nvb_timeout, env=env, log=log)
        parsed = parse_nvb(out)
        if parsed is None:
            self.logger.info("[%s] %s 重试" % (scenario, test))
            code, out = self.sh(cmd, self.args.nvb_timeout, env=env, log=log)
            parsed = parse_nvb(out)
        log.close()
        if code != 0 or not parsed or parsed["status"].lower() not in ("passed", "pass", ""):
            self.cell(scenario, key, None, out[-500:], "nvbandwidth 退出码 %s" % code)
            return
        vals = parsed["values"]
        self.cell(
            scenario, key, mean(vals),
            "%s\n%s" % (parsed["description"], " ".join("%.2f" % v for v in vals)),
            "per-GPU %s" % ", ".join("%.2f" % v for v in vals),
        )
        self.results[scenario][key]["samples"] = vals
        self.results[scenario][key]["matrix"] = parsed["matrix"]

    def run_d2d(self, scenario, gpus):
        if self.vendor == "enflame" or not self.nvb or self.args.skip_d2d:
            return
        self.run_one_d2d(scenario, gpus, "d2d_write", "写")
        self.run_one_d2d(scenario, gpus, "d2d_read", "读")

    def run_one_d2d(self, scenario, gpus, key, label):
        env = {"CUDA_VISIBLE_DEVICES": gpu_csv(gpus)}
        cmd = [self.nvb] + self.argv(self.args.cmd[key], gpus)
        test = cmd[cmd.index("-t") + 1] if "-t" in cmd else key
        log = self.open_log("%s_%s" % (scenario, key))
        self.logger.info("[%s] %s" % (scenario, test))
        code, out = self.sh(cmd, self.args.d2d_timeout, env=env, log=log)
        parsed = parse_nvb(out)
        if parsed is None:
            self.logger.info("[%s] %s 重试" % (scenario, test))
            code, out = self.sh(cmd, self.args.d2d_timeout, env=env, log=log)
            parsed = parse_nvb(out)
        log.close()
        if code != 0 or not parsed or str(parsed.get("status") or "").lower() not in ("passed", "pass", ""):
            self.cell(scenario, key, None, (out or "")[-500:], "nvbandwidth D2D %s 退出码 %s" % (label, code))
            return
        same = [v for v in off_pairs(parsed["matrix"], gpus, self.groups, True) if v]
        cross = [v for v in off_pairs(parsed["matrix"], gpus, self.groups, False) if v]
        samples = same or cross
        detail = "同 Switch %d 对" % len(same)
        if cross:
            detail += "，跨 Switch %.2f" % (mean(cross) or 0)
        snippet = "%s\n%s" % (
            parsed.get("description") or test,
            " ".join("%.2f" % v for v in samples),
        )
        self.cell(scenario, key, mean(samples), snippet, detail)
        self.results[scenario][key]["samples"] = samples
        self.results[scenario][key]["matrix"] = parsed["matrix"]
        if key == "d2d_read":
            self.results[scenario]["d2d"] = {
                "ok": bool(samples),
                "matrix": parsed["matrix"],
                "same": mean(same),
                "same_samples": same,
            }

    def selected_scenarios(self):
        return [part.strip() for part in self.args.scenarios.split(",") if part.strip()]

    def eight_p2p_will_run(self):
        # 8 卡矩阵里含有同 Switch 的 4 卡，单 Switch 不必再跑一遍。
        if self.vendor == "enflame":
            return False
        selected = self.selected_scenarios()
        if "nofabric" in selected and len(self.scenario_gpus("nofabric")) >= 8:
            return True
        if (
            "fabric" in selected
            and not self.args.no_fabric
            and self.fabric_path
            and len(self.scenario_gpus("fabric")) >= 8
        ):
            return True
        return False

    def fill_sw4_p2p(self, gpus, uni_rows, bi_rows, lat_rows, code, conn):
        if "sw4" not in self.selected_scenarios() or self.results["sw4"].get("p2p_meta"):
            return
        sw = self.results["sw4"].get("gpus") or []
        if len(sw) < 4:
            return
        group = [sw]
        uni = off_pairs(uni_rows, gpus, group, True)
        bi = off_pairs(bi_rows, gpus, group, True)
        lat = off_pairs(lat_rows, gpus, group, True)
        uni_show = high_cluster(uni)
        bi_show = high_cluster(bi)
        access_bad = []
        sw_set = set(sw)
        if conn:
            for i, row in enumerate(conn):
                if i >= len(gpus) or gpus[i] not in sw_set:
                    continue
                for j, val in enumerate(row):
                    if j >= len(gpus) or i == j or gpus[j] not in sw_set:
                        continue
                    if val < 1:
                        access_bad.append("%d->%d" % (gpus[i], gpus[j]))
        uni_value, bi_value = mean(uni_show), mean(bi_show)
        self.cell(
            "sw4", "p2p_uni", uni_value,
            "8 卡矩阵中的同 Switch\n" + " ".join("%.2f" % v for v in uni_show),
            "8 卡中 GPU %s 同 Switch 跑满 %d/%d" % (gpu_csv(sw), len(uni_show), len(uni)),
        )
        self.cell(
            "sw4", "p2p_bi", bi_value,
            "8 卡矩阵中的同 Switch\n" + " ".join("%.2f" % v for v in bi_show),
            "8 卡中 GPU %s 同 Switch 跑满 %d/%d" % (gpu_csv(sw), len(bi_show), len(bi)),
        )
        self.results["sw4"]["p2p_meta"] = {
            "ok": code == 0 and uni_rows is not None and bi_rows is not None,
            "code": code,
            "uni_samples": uni,
            "bi_samples": bi,
            "cross_uni": None,
            "cross_bi": None,
            "cross_uni_samples": [],
            "latency": mean(lat),
            "latency_samples": lat,
            "access_bad": access_bad,
        }
        self.note("单switch 4GPU P2P 取自 8 卡同 Switch  GPU %s" % gpu_csv(sw))

    def run_p2p(self, scenario, gpus, force=False):
        if self.vendor == "enflame":
            self.run_enflame_p2p(scenario, gpus)
            return
        if scenario == "sw4" and not force and self.eight_p2p_will_run():
            self.note("单switch 4GPU 的 P2P 含在 8 卡矩阵里，不再单独跑")
            return
        if not self.p2p:
            self.cell(scenario, "p2p_uni", None, "", "未找到 p2pBandwidthLatencyTest")
            self.cell(scenario, "p2p_bi", None, "", "未找到 p2pBandwidthLatencyTest")
            return
        env = {"CUDA_VISIBLE_DEVICES": gpu_csv(gpus)}
        if self.nvb and self.args.cmd["d2d_warmup"]:
            warm = [self.nvb] + self.argv(self.args.cmd["d2d_warmup"], gpus)
            wlog = self.open_log("%s_p2p_warmup" % scenario)
            self.logger.info("[%s] warmup D2D" % scenario)
            self.sh(warm, 300, env=env, log=wlog)
            wlog.close()
        extra = self.argv(self.args.cmd["p2p"], gpus)
        if self.args.num_elems and not any(str(item).startswith("--numElems") for item in extra):
            extra.append("--numElems=%d" % self.args.num_elems)
        cmd = [self.p2p] + extra
        log = self.open_log("%s_p2p" % scenario)
        self.logger.info("[%s] p2pBandwidthLatencyTest %s" % (scenario, gpu_csv(gpus)))
        code, out = self.sh(cmd, self.args.p2p_timeout, env=env, log=log)
        log.close()
        uni_rows = matrix_after(out, "Unidirectional P2P=Enabled Bandwidth (P2P Writes) Matrix (GB/s)")
        bi_rows = matrix_after(out, "Bidirectional P2P=Enabled Bandwidth Matrix (GB/s)")
        lat_rows = matrix_after(out, "P2P=Enabled Latency (P2P Writes) Matrix (us)")
        conn = matrix_after(out, "P2P Connectivity Matrix")
        uni = off_pairs(uni_rows, gpus, self.groups, True)
        bi = off_pairs(bi_rows, gpus, self.groups, True)
        cross_uni = off_pairs(uni_rows, gpus, self.groups, False)
        cross_bi = off_pairs(bi_rows, gpus, self.groups, False)
        lat = off_pairs(lat_rows, gpus, self.groups, True)
        access_bad = []
        if conn:
            for i, row in enumerate(conn):
                for j, val in enumerate(row):
                    if i != j and val < 1:
                        access_bad.append("%d->%d" % (i, j))
        # 标题一行、列头一行，再加每张卡一行。少一行会把最后一张卡裁掉。
        snippet = snippet_lines(out, ["Unidirectional P2P=Enabled Bandwidth (P2P Writes)"], 2 + len(gpus))
        bi_snip = snippet_lines(out, ["Bidirectional P2P=Enabled Bandwidth Matrix"], 2 + len(gpus))
        uni_show = high_cluster(uni)
        bi_show = high_cluster(bi)
        cross_uni_vals = [v for v in cross_uni if v]
        cross_bi_vals = [v for v in cross_bi if v]
        if scenario == "sw4":
            uni_value, bi_value = mean(uni_show), mean(bi_show)
            uni_detail = "同 Switch 跑满 %d/%d" % (len(uni_show), len(uni))
            bi_detail = "同 Switch 跑满 %d/%d" % (len(bi_show), len(bi))
        else:
            uni_value, bi_value = mean(cross_uni_vals), mean(cross_bi_vals)
            uni_detail = "跨 Switch %d 对" % len(cross_uni_vals)
            bi_detail = "跨 Switch %d 对" % len(cross_bi_vals)
        self.cell(scenario, "p2p_uni", uni_value, snippet, uni_detail)
        self.cell(scenario, "p2p_bi", bi_value, bi_snip, bi_detail)
        self.results[scenario]["p2p_meta"] = {
            "ok": code == 0 and uni_rows is not None and bi_rows is not None,
            "code": code,
            "uni_samples": uni,
            "bi_samples": bi,
            "cross_uni": mean(cross_uni_vals),
            "cross_bi": mean(cross_bi_vals),
            "cross_uni_samples": cross_uni,
            "latency": mean(lat),
            "latency_samples": lat,
            "access_bad": access_bad,
        }
        if len(gpus) >= 8:
            self.fill_sw4_p2p(gpus, uni_rows, bi_rows, lat_rows, code, conn)

    def warmup_nccl(self, scenario, gpus):
        if not self.nccl:
            return
        if not self.args.cmd["nccl_warmup"]:
            return
        exe = os.path.join(self.nccl, "all_reduce_perf")
        if not os.path.isfile(exe):
            return
        env = {"CUDA_VISIBLE_DEVICES": gpu_csv(gpus)}
        env.update(self.nccl_env_for(scenario))
        cmd = [exe] + self.argv(self.args.cmd["nccl_warmup"], gpus)
        log = self.open_log("%s_warmup_nccl" % scenario)
        self.logger.info("%s", "[%s] warmup allreduce" % scenario)
        self.logger.info("%s", "env " + format_nccl_env(env))
        log.write("env " + format_nccl_env(env))
        self.sh(cmd, 240, env=env, log=log)
        log.close()

    def run_enflame_bw(self, scenario, gpus, key, warmup):
        mode = "dtoh" if key == "d2h" else "htod"
        if warmup or self.args.quick:
            self.run_enflame_bw_quick(scenario, gpus, key, warmup)
            return
        spec = enflame.spec_of(self.cfg)
        script = spec.get("bw_script") or ""
        log = self.open_log("%s_%s" % (scenario, key))
        if not script or not os.path.isfile(script):
            log.close()
            self.cell(scenario, key, None, "", "未找到 run_gcu300_bw_test.sh: %s" % script)
            return
        self.logger.info("[%s] TEST_MODE=%s %s %s" % (scenario, mode, script, gpu_csv(gpus)))
        cmd = enflame.script_cmd(self.cfg, script, gpus, {"TEST_MODE": mode})
        code, out = self.sh(cmd, max(self.args.nvb_timeout, 600) * max(len(gpus), 1), log=log)
        logdir = enflame.bw_log_dir(out)
        samples = []
        errors = []
        snippets = []
        if code != 0 or not logdir:
            errors.append("run_gcu300_bw_test.sh 退出码 %s" % code)
        for device in gpus:
            path = os.path.join(logdir, "gpu%s_%s.log" % (device, mode)) if logdir else ""
            text = ""
            if path and os.path.isfile(path):
                with open(path, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                log.write("\n----- %s -----\n%s\n" % (path, text))
            value = enflame.parse_bandwidth(text)
            if value is None:
                errors.append("GCU %s 没有带宽" % device)
                continue
            samples.append(value)
            snippets.append("GCU %s  %.2f" % (device, value))
        log.close()
        detail = "run_gcu300_bw_test.sh TEST_MODE=%s，per-GCU %s" % (mode, ", ".join("%.2f" % v for v in samples))
        if errors:
            detail += "；" + "; ".join(errors)
        self.cell(scenario, key, mean(samples) if samples and not errors else None, "\n".join(snippets), detail)
        self.results[scenario][key]["samples"] = samples

    def run_enflame_bw_quick(self, scenario, gpus, key, warmup):
        mode = "dtoh" if key == "d2h" else "htod"
        label = "warmup" if warmup else key
        samples = []
        errors = []
        snippets = []
        for device in gpus:
            cmd = enflame.docker_cmd(self.cfg, {}, enflame.bandwidth_argv(self.cfg, mode, device, True))
            log = self.open_log("%s_%s_gcu%s" % (scenario, label, device))
            self.logger.info("[%s] %s GCU %s" % (scenario, label, device))
            code, out = self.sh(cmd, 300, log=log)
            log.close()
            value = enflame.parse_bandwidth(out)
            if code != 0 or value is None:
                errors.append("GCU %s 退出码 %s" % (device, code))
                continue
            samples.append(value)
            snippets.append("GCU %s  %.2f" % (device, value))
        if warmup:
            if errors:
                self.note("%s warmup 未完成: %s" % (scenario, "; ".join(errors)))
            return
        detail = "quick per-GCU %s" % ", ".join("%.2f" % v for v in samples)
        if errors:
            detail += "；" + "; ".join(errors)
        self.cell(scenario, key, mean(samples) if samples and not errors else None, "\n".join(snippets), detail)
        self.results[scenario][key]["samples"] = samples

    def run_enflame_p2p(self, scenario, gpus):
        spec = enflame.spec_of(self.cfg)
        script = spec.get("p2p_script") or ""
        group = enflame.p2p_group_name(gpus)
        log = self.open_log("%s_p2p" % scenario)
        if not script or not os.path.isfile(script):
            log.close()
            self.cell(scenario, "p2p_uni", None, "", "未找到 test_p2p.sh: %s" % script)
            self.results[scenario]["p2p_meta"] = {"ok": False, "latency_supported": False, "bi_supported": False}
            return
        if not group:
            log.close()
            self.cell(scenario, "p2p_uni", None, "", "test_p2p.sh 只覆盖 0-3、4-7、0-7，当前 GPU %s" % gpu_csv(gpus))
            self.results[scenario]["p2p_meta"] = {"ok": False, "latency_supported": False, "bi_supported": False}
            return
        self.logger.info("[%s] test_p2p.sh 取卡组 %s" % (scenario, group))
        cmd = enflame.script_cmd(self.cfg, script, [])
        code, out = self.sh(cmd, max(self.args.p2p_timeout, 3600) * 2, log=log)
        log.close()
        runs = enflame.split_p2p_runs(out)
        write = enflame.parse_gcu_matrix(runs.get((group, "write"), ""), "Results of P2P Write:")
        read = enflame.parse_gcu_matrix(runs.get((group, "read"), ""), "Results of P2P Read:")
        index = list(range(len(write or [])))
        uni = off_pairs(write, index, self.groups, True)
        cross = off_pairs(write, index, self.groups, False)
        read_index = list(range(len(read or [])))
        read_uni = off_pairs(read, read_index, self.groups, True)
        read_cross = off_pairs(read, read_index, self.groups, False)
        uni_show = high_cluster(uni)
        read_show = high_cluster(read_uni)
        cross_vals = [v for v in cross if v]
        read_cross_vals = [v for v in read_cross if v]
        snippet = snippet_lines(runs.get((group, "write"), ""), ["Results of P2P Write:"], 12)
        if scenario == "sw4":
            shown = uni_show
            detail = "test_p2p.sh 卡组 %s，同 Switch 写 %s，读 %s" % (
                group,
                ", ".join("%.2f" % v for v in uni_show),
                ", ".join("%.2f" % v for v in read_show),
            )
        else:
            shown = cross_vals
            detail = "test_p2p.sh 卡组 %s，跨 Switch 写 %s，读 %s" % (
                group,
                ", ".join("%.2f" % v for v in cross_vals),
                ", ".join("%.2f" % v for v in read_cross_vals),
            )
        self.cell(scenario, "p2p_uni", mean(shown), snippet, detail)
        self.results[scenario]["p2p_meta"] = {
            "ok": code == 0 and write is not None,
            "code": code,
            "uni_samples": uni,
            "bi_samples": [],
            "read_uni": mean(read_show),
            "read_samples": read_uni,
            "cross_uni": mean(cross_vals),
            "cross_uni_samples": cross,
            "cross_bi": None,
            "latency": None,
            "latency_supported": False,
            "bi_supported": False,
            "access_bad": [],
        }
        scope = "同 Switch" if scenario == "sw4" else "跨 Switch"
        self.note("%s test_p2p.sh 读和写都测了，表上单向用%s的 P2P write" % (scenario, scope))

    def run_enflame_eccl(self, scenario, gpus):
        spec = enflame.spec_of(self.cfg)
        script = spec.get("eccl_script") or ""
        count = len(gpus)
        if not script or not os.path.isfile(script):
            for name in self.nccl_tests:
                self.cell(scenario, name, None, "", "未找到 test_eccl.sh: %s" % script)
            return
        if count not in (4, 8):
            for name in self.nccl_tests:
                self.cell(scenario, name, None, "", "test_eccl.sh 只跑 4 卡和 8 卡，当前 %d 张" % count)
            return
        if count == 4 and list(gpus) != [0, 1, 2, 3]:
            self.note("%s test_eccl.sh 的 4 卡固定是设备 0-3，当前场景是 %s" % (scenario, gpu_csv(gpus)))
        buckets = {name: [] for name in self.nccl_tests}
        sizes = {name: [] for name in self.nccl_tests}
        snippets = {name: [] for name in self.nccl_tests}
        errors = {name: [] for name in self.nccl_tests}
        env = {"OMPI_ALLOW_RUN_AS_ROOT": "1", "OMPI_ALLOW_RUN_AS_ROOT_CONFIRM": "1"}
        for repeat in range(self.args.repeats):
            self.logger.info("[%s] test_eccl.sh %d/%d" % (scenario, repeat + 1, self.args.repeats))
            cmd = enflame.script_cmd(self.cfg, script, [], env)
            log = self.open_log("%s_eccl_r%d" % (scenario, repeat + 1))
            code, out = self.sh(cmd, max(self.args.nccl_timeout, 600) * 4, log=log)
            paths = enflame.eccl_log_paths(out)
            for name in self.nccl_tests:
                if "all_reduce" in name:
                    kind = "allreduce"
                elif "all_gather" in name or "allgather" in name:
                    kind = "allgather"
                else:
                    kind = "alltoall"
                path = paths.get((kind, count), "")
                text = ""
                if path and os.path.isfile(path):
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        text = fh.read()
                    log.write("\n----- %s -----\n%s\n" % (path, text))
                rec = parse_nccl(text)
                if rec is not None and rec["busbw"] > 0:
                    buckets[name].append(rec["busbw"])
                    sizes[name].append(rec["size"])
                    snippets[name].append(nccl_snippet(text))
                else:
                    why = "第 %d 次没有 %s %d 卡结果" % (repeat + 1, kind, count)
                    if code != 0:
                        why += "，脚本退出码 %s" % code
                    errors[name].append(why)
            log.close()
        for name in self.nccl_tests:
            samples = buckets[name]
            self.cell(
                scenario, name, mean(samples) if samples and not errors[name] else None,
                "\n".join(snippets[name][-1:]),
                "test_eccl.sh -b 2M -e 2G -f 2，%d 卡 in-place busbw %s，消息 %s" % (
                    count,
                    ", ".join("%.2f" % v for v in samples),
                    ", ".join(str(sz) for sz in sizes[name]),
                ),
            )
            self.results[scenario][name]["samples"] = samples
            self.results[scenario][name]["errors"] = errors[name]

    def nccl_env_for(self, scenario):
        env = dict(self.nccl_env)
        if scenario == "fabric" and "NCCL_P2P_LEVEL" not in env:
            env["NCCL_P2P_LEVEL"] = "SYS"
        return env

    def run_nccl_one(self, scenario, gpus, name, repeat):
        exe = os.path.join(self.nccl, name)
        env = {"CUDA_VISIBLE_DEVICES": gpu_csv(gpus)}
        env.update(self.nccl_env_for(scenario))
        argv = replace_flag(self.argv(self.args.cmd["nccl_args"], gpus), "-e", self.args.nccl_end)
        cmd = [exe] + apply_nccl_iters(argv, self.args.iters, self.args.warmup)
        log = self.open_log("%s_%s_r%d" % (scenario, name, repeat))
        self.logger.info("%s", "env " + format_nccl_env(env))
        log.write("env " + format_nccl_env(env))
        code, out = self.sh(cmd, self.args.nccl_timeout, env=env, log=log)
        log.close()
        rec = parse_nccl(out)
        return code, rec, nccl_snippet(out), out

    def run_nccl(self, scenario, gpus, name):
        if self.vendor != "enflame" and (not self.nccl or not os.path.isfile(os.path.join(self.nccl, name))):
            self.cell(scenario, name, None, "", "未找到 %s" % name)
            return
        samples = []
        sizes = []
        snippets = []
        errors = []
        for i in range(self.args.repeats):
            self.logger.info("[%s] %s %d/%d" % (scenario, name, i + 1, self.args.repeats))
            code, rec, snip, out = self.run_nccl_one(scenario, gpus, name, i + 1)
            if snip:
                snippets.append(snip)
            good = rec is not None and rec["busbw"] > 0
            if good:
                samples.append(rec["busbw"])
                sizes.append(rec["size"])
            if code != 0 or not good:
                why = "第 %d 次退出码 %s" % (i + 1, code)
                if "FAILED" in out or "Test failure" in out:
                    why += "（数据校验失败）"
                elif code < 0:
                    why += "（进程被杀掉）"
                errors.append(why)
                if code < 0:
                    self.logger.info("[%s] %s 被信号杀掉，重试" % (scenario, name))
                    code, rec, snip, out = self.run_nccl_one(scenario, gpus, name, i + 1)
                    if snip:
                        snippets.append(snip)
                    if rec is not None and rec["busbw"] > 0:
                        samples.append(rec["busbw"])
                        sizes.append(rec["size"])
                        errors.pop()
        self.cell(
            scenario, name, mean(samples),
            "\n".join(snippets[-1:]),
            "in-place busbw %s，消息 %s" % (
                ", ".join("%.2f" % v for v in samples),
                ", ".join(str(sz) for sz in sizes),
            ),
        )
        self.results[scenario][name]["samples"] = samples
        self.results[scenario][name]["errors"] = errors

    def run_scenario(self, key):
        gpus = self.scenario_gpus(key)
        if key == "sw4" and len(gpus) < 4:
            self.note("%s GPU 不足 4 张，跳过" % key)
            return
        if key != "sw4" and len(gpus) < 8:
            self.note("%s GPU 不足 8 张，跳过" % key)
            return
        if key == "nofabric":
            if not self.fabric_path:
                self.note("no fabric: 两个 Switch 没有 fabric 通路，不设置 fabric")
            else:
                ok, msg = self.ensure_fabric(False)
                if self.args.no_fabric:
                    self.note("no fabric: 不设置 fabric，%s" % msg)
                else:
                    self.note("no fabric: %s" % msg)
                if not ok:
                    self.results[key]["blocked"] = msg
                    return
        if key == "fabric":
            if self.args.no_fabric or not self.fabric_path:
                why = "已指定 --no-fabric" if self.args.no_fabric else "两个 Switch 没有 fabric 通路"
                self.note("跳过 fabric：%s，不设置 fabric" % why)
                return
            ok, msg = self.ensure_fabric(True)
            self.note("fabric: %s" % msg)
            if not ok:
                self.results[key]["blocked"] = msg
                return
        self.note("开始 %s  GPU %s" % (key, gpu_csv(gpus)))
        self.results[key]["gpus"] = gpus
        self.warmup(key, gpus)
        self.run_nvb(key, gpus, "d2h")
        self.run_nvb(key, gpus, "h2d")
        self.run_d2d(key, gpus)
        self.run_p2p(key, gpus)
        if self.vendor == "enflame":
            self.run_enflame_eccl(key, gpus)
        else:
            self.warmup_nccl(key, gpus)
            for name in self.nccl_tests:
                self.run_nccl(key, gpus, name)

    def value(self, scenario, key):
        rec = self.results.get(scenario, {}).get(key) or {}
        return rec.get("value")

    def judge(self):
        dev = self.args.dev_pct
        for key, title in SCENARIOS:
            blocked = self.results[key].get("blocked")
            if blocked:
                self.check(False, "%s 未执行: %s" % (title, blocked))
                continue
            if not self.results[key].get("gpus"):
                continue
            for metric, label, floor in (
                ("h2d", "H2D", self.args.h2d_min),
                ("d2h", "D2H", self.args.d2h_min),
            ):
                rec = self.results[key].get(metric) or {}
                samples = rec.get("samples") or []
                if not samples:
                    self.check(False, "%s %s 没有带宽数据" % (title, label))
                    continue
                low = [v for v in samples if v < floor]
                self.check(
                    not low,
                    "%s %s 每卡 >= %.0f GB/s，最低 %.2f" % (title, label, floor, min(samples)),
                )
                gap = spread_pct(samples)
                self.check(gap <= dev, "%s %s 卡间偏差 %.2f%%（门限 %.0f%%）" % (title, label, gap, dev))
            if self.vendor != "enflame" and not self.args.skip_d2d:
                for metric, label in (("d2d_write", "D2D 写"), ("d2d_read", "D2D 读")):
                    rec = self.results[key].get(metric) or {}
                    if not rec:
                        continue
                    samples = rec.get("samples") or []
                    if rec.get("value") is None or not samples:
                        self.check(False, "%s %s 没有同 Switch 数据" % (title, label))
                        continue
                    low = [v for v in samples if v < self.args.d2d_min]
                    gap = spread_pct(samples)
                    self.check(not low, "%s %s 同 Switch >= %.0f GB/s，最低 %.2f" % (title, label, self.args.d2d_min, min(samples)))
                    self.check(gap <= dev, "%s %s 同 Switch 偏差 %.2f%%" % (title, label, gap))
            meta = self.results[key].get("p2p_meta") or {}
            if not meta:
                self.check(False, "%s 没有 P2P 结果" % title)
            else:
                self.check(meta.get("ok"), "%s P2P 完成" % title)
                self.check(not meta.get("access_bad"), "%s P2P Access 全开 %s" % (title, meta.get("access_bad") or ""))
                uni = self.value(key, "p2p_uni")
                bi = self.value(key, "p2p_bi")
                cross_case = key != "sw4"
                if cross_case:
                    uni_s = [v for v in (meta.get("cross_uni_samples") or []) if v]
                    place = "跨 Switch"
                    self.check(uni is not None and uni > 0, "%s %s 单向 %.2f GB/s" % (title, place, uni or 0))
                else:
                    uni_s = spread_set(meta.get("uni_samples") or [])
                    place = "同 Switch"
                    self.check(uni is not None and uni >= self.args.p2p_min, "%s %s 单向 %.2f GB/s" % (title, place, uni or 0))
                if uni_s:
                    self.check(spread_pct(uni_s) <= dev, "%s %s 单向偏差 %.2f%%" % (title, place, spread_pct(uni_s)))
                if uni and bi and meta.get("bi_supported", True):
                    ratio = bi / uni
                    self.check(ratio >= self.args.bidi_ratio, "%s 双向/单向 = %.2f（门限 %.1f）" % (title, ratio, self.args.bidi_ratio))
                if meta.get("latency_supported", True):
                    lat = meta.get("latency")
                    self.check(
                        lat is not None and 0 < lat <= self.args.latency_max,
                        "%s 同 Switch P2P 延迟 %s us" % (title, fmt(lat)),
                    )
            for name in self.nccl_tests:
                rec = self.results[key].get(name) or {}
                samples = rec.get("samples") or []
                errors = rec.get("errors") or []
                if errors or len(samples) < self.args.repeats:
                    extra = ""
                    if samples:
                        extra = "，in-place busbw %.2f" % mean(samples)
                    self.check(False, "%s %s 未完成 %s%s" % (title, name, "; ".join(errors), extra))
                    continue
                self.check(mean(samples) > 0, "%s %s in-place busbw %.2f GB/s" % (title, name, mean(samples)))
                if self.args.repeats >= 3:
                    gap = spread_pct(samples)
                    self.check(gap <= self.args.repeat_pct, "%s %s 三次偏差 %.2f%%（门限 %.0f%%）" % (title, name, gap, self.args.repeat_pct))
        self.compare_fabric()
        self.compare_baseline()

    def scenario_ran(self, key):
        rec = self.results.get(key) or {}
        return bool(rec.get("gpus") or rec.get("blocked"))

    def compare_fabric(self):
        if self.args.no_fabric:
            self.note("已指定 --no-fabric，不设置 fabric，不做 fabric 对比")
            return
        if not self.fabric_path:
            self.note("两个 Switch 没有 fabric 通路，不设置 fabric，不做 fabric 对比")
            return
        if not (self.scenario_ran("fabric") and self.scenario_ran("nofabric")):
            self.note("未同时跑 fabric 和 no fabric，跳过这两列的对比")
            return
        if (self.results.get("fabric") or {}).get("blocked"):
            self.note("fabric 未执行，不做 fabric 对比")
            return
        ratio = self.args.fabric_ratio
        for name in ("all_reduce_perf", "all_gather_perf", "alltoall_perf"):
            if name not in self.nccl_tests:
                continue
            a = self.value("nofabric", name)
            b = self.value("fabric", name)
            if a is None or b is None or a <= 0:
                self.check(False, "无法比较 fabric / no fabric 的 %s" % name)
                continue
            self.check(b >= a * ratio, "fabric %s %.2f >= no fabric %.2f x %.1f" % (name, b, a, ratio))
        fa = (self.results.get("fabric") or {}).get("p2p_meta") or {}
        nb = (self.results.get("nofabric") or {}).get("p2p_meta") or {}
        cu, nu = fa.get("cross_uni"), nb.get("cross_uni")
        if cu is None or nu is None or nu <= 0:
            self.check(False, "无法比较跨 Switch P2P")
        else:
            self.check(
                cu >= nu * ratio,
                "跨 Switch 单向 fabric %.2f >= no fabric %.2f x %.1f" % (cu, nu, ratio),
            )
            self.note("跨 Switch 单向 no fabric %s，fabric %s" % (fmt(nu), fmt(cu)))
            self.note("跨 Switch 双向 no fabric %s，fabric %s" % (fmt(nb.get("cross_bi")), fmt(fa.get("cross_bi"))))

    def compare_baseline(self):
        path = self.args.baseline
        if not path:
            self.note("未提供基线文件，跳过“持平或更优”比较")
            return
        try:
            with open(path, encoding="utf-8") as fh:
                base = json.load(fh)
        except (OSError, ValueError) as ex:
            self.check(False, "基线文件不可读: %s" % ex)
            return
        numbers = base.get("numbers") or base
        for key, _title in SCENARIOS:
            for _group, _label, metric in self.rows:
                old = (numbers.get(key) or {}).get(metric)
                new = self.value(key, metric)
                if old is None or new is None:
                    continue
                try:
                    old = float(old)
                except (TypeError, ValueError):
                    continue
                self.check(new + 1e-6 >= old, "%s %s %.2f >= 基线 %.2f" % (key, metric, new, old))

    def table_numbers(self):
        data = {}
        for key, _title in SCENARIOS:
            data[key] = {}
            for _g, _l, metric in self.rows:
                data[key][metric] = self.value(key, metric)
        return data

    def result_payload(self):
        scenarios = {}
        for key, title in SCENARIOS:
            rec = self.results.get(key) or {}
            items = []
            for group, label, metric in self.rows:
                item = rec.get(metric) or {}
                items.append({
                    "group": group,
                    "label": label,
                    "metric": metric,
                    "gbps": item.get("value"),
                    "samples_gbps": item.get("samples") or [],
                    "detail": item.get("detail") or "",
                    "snippet": item.get("snippet") or "",
                    "errors": item.get("errors") or [],
                })
            meta = rec.get("p2p_meta") or {}
            entry = {
                "title": title,
                "gpus": rec.get("gpus") or [],
                "blocked": rec.get("blocked") or "",
                "items": items,
            }
            if meta:
                entry["p2p"] = {
                    "ok": meta.get("ok"),
                    "latency_us": meta.get("latency"),
                    "cross_uni_gbps": meta.get("cross_uni"),
                    "cross_bi_gbps": meta.get("cross_bi"),
                    "read_uni_gbps": meta.get("read_uni"),
                    "uni_samples_gbps": meta.get("uni_samples") or [],
                    "bi_samples_gbps": meta.get("bi_samples") or [],
                    "access_bad": meta.get("access_bad") or [],
                }
            d2d = rec.get("d2d") or {}
            if d2d:
                entry["d2d"] = {
                    "ok": d2d.get("ok"),
                    "same_gbps": d2d.get("same"),
                    "samples_gbps": d2d.get("same_samples") or [],
                }
            scenarios[key] = entry
        failed = [item for item in self.checks if not item[0]]
        return {
            "platform": self.platform,
            "logdir": self.logdir,
            "buffer_mib": self.args.buffer,
            "pcie_mps": self.mps,
            "gpus": self.gpus,
            "groups": self.groups,
            "pass": not failed,
            "notes": list(self.notes),
            "checks": [{"ok": ok, "text": text} for ok, text in self.checks],
            "scenarios": scenarios,
            "numbers": self.table_numbers(),
            "cross_p2p": {
                key: {
                    "uni": (self.results[key].get("p2p_meta") or {}).get("cross_uni"),
                    "bi": (self.results[key].get("p2p_meta") or {}).get("cross_bi"),
                }
                for key, _title in SCENARIOS
            },
        }

    def write_reports(self):
        text = self.render_text()
        page = self.render_html()
        text_path = os.path.join(self.logdir, "report.txt")
        html_path = os.path.join(self.logdir, "report.html")
        json_path = os.path.join(self.logdir, "summary.json")
        with open(text_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        with open(html_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(page)
        with open(json_path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(round_json(self.result_payload()), fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        for line in text.splitlines():
            self.logger.info("%s", line)
        self.logger.info("%s", "报告 %s" % html_path)
        self.logger.info("%s", "结果 %s" % json_path)
        self.logger.info("%s", "文本 %s" % text_path)
        self.logger.info("%s", "运行日志 %s" % os.path.join(self.logdir, "run.log"))
        self.logger.info("%s", "明细日志 %s" % self.detail_dir)
        failed = [item for item in self.checks if not item[0]]
        return 1 if failed else 0

    def render_text(self):
        headers = ["测试项", "子项"] + [title for _k, title in SCENARIOS]
        lines = []
        lines.append("软硬件配置")
        try:
            import platform_info
            lines.extend(platform_info.brief(self.platform))
        except Exception:
            pass
        lines.append("")
        lines.append("MPS=%s 字节    nvbandwidth 缓冲=%s MiB" % (self.mps or "未知", self.args.buffer))
        lines.append("日志 %s" % self.logdir)
        lines.append("明细 %s" % self.detail_dir)
        for note in self.notes:
            lines.append(note)
        width = [28, 8, 28, 32, 28]
        head = " ".join(h.ljust(width[i]) for i, h in enumerate(headers))
        lines.append(head)
        lines.append("-" * len(head))
        for group, label, metric in self.rows:
            vals = [fmt(self.value(key, metric)) for key, _t in SCENARIOS]
            cols = [group, label] + vals
            lines.append(" ".join(cols[i].ljust(width[i]) for i in range(5)))
        lines.append("")
        lines.append("判定")
        for ok, text in self.checks:
            lines.append("%s  %s" % ("PASS" if ok else "FAIL", text))
        lines.append("")
        return "\n".join(lines) + "\n"

    def render_html(self):
        def td(text, cls=""):
            return '<td class="%s">%s</td>' % (cls, html.escape(text))

        body = []
        body.append("<tr><th>MPS=%s</th><th></th>" % html.escape(self.mps or "未知"))
        for _key, title in SCENARIOS:
            body.append('<th colspan="2">%s</th>' % html.escape(title))
        body.append("</tr>")
        body.append("<tr><th>GPU数量</th><th></th>")
        for key, _title in SCENARIOS:
            gpus = self.results[key].get("gpus") or []
            body.append('<th>带宽 (GB/s)<div class="sub">%s</div></th><th>输出</th>' % html.escape(gpu_csv(gpus)))
        body.append("</tr>")
        i = 0
        while i < len(self.rows):
            group, label, metric = self.rows[i]
            span = 1
            while i + span < len(self.rows) and self.rows[i + span][0] == group and group in ("bandwidth", "nvbandwidth D2D", "Pcie p2p"):
                span += 1
            for j in range(span):
                g, lab, met = self.rows[i + j]
                body.append("<tr>")
                if j == 0:
                    body.append('<th rowspan="%d" class="grp">%s</th>' % (span, html.escape(g)))
                body.append(td(lab, "lab"))
                for key, _title in SCENARIOS:
                    rec = self.results[key].get(met) or {}
                    body.append(td(fmt(rec.get("value")), "num"))
                    snip = rec.get("snippet") or rec.get("detail") or ""
                    body.append('<td class="shot"><pre>%s</pre></td>' % html.escape(snip))
                body.append("</tr>")
            i += span
        checks = []
        for ok, text in self.checks:
            cls = "pass" if ok else "fail"
            checks.append('<li class="%s">%s %s</li>' % (cls, "PASS" if ok else "FAIL", html.escape(text)))
        notes = "".join("<li>%s</li>" % html.escape(n) for n in self.notes)
        try:
            import platform_info
            plat_html = platform_info.html_section(self.platform)
        except Exception:
            plat_html = ""
        return """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>GPU 性能 MPS=%s</title>
<style>
body { font-family: "Noto Sans CJK SC", "Microsoft YaHei", sans-serif; margin: 24px; color: #142018; }
h1 { font-size: 20px; margin: 0 0 8px; }
.meta { color: #355; margin-bottom: 16px; }
table { border-collapse: collapse; width: 100%%; }
th, td { border: 1px solid #9db8a2; padding: 6px 8px; vertical-align: top; font-size: 13px; }
th { background: #1f7a45; color: #fff; }
th.grp { background: #e7f6ea; color: #145232; text-align: left; }
td.lab { background: #f4fbf6; width: 72px; }
td.num { font-variant-numeric: tabular-nums; font-weight: 650; text-align: right; width: 88px; background: #fbfffb; }
td.shot { background: #111; width: 280px; }
td.shot pre { margin: 0; color: #b6f5c2; font-size: 11px; line-height: 1.35; white-space: pre; overflow: auto; }
table.cfg { width: auto; min-width: 720px; margin: 0 0 18px; }
table.cfg td:first-child { width: 140px; background: #e7f6ea; white-space: nowrap; }
.sub { font-weight: 400; color: #e7ffe9; font-size: 11px; }
ul { padding-left: 18px; }
li.pass { color: #146c36; }
li.fail { color: #a12622; }
</style>
</head>
<body>
<h1>GPU 性能</h1>
<p class="meta">PCIe MaxPayload（MPS）%s 字节。nvbandwidth 缓冲 %s MiB。日志 %s</p>
%s
<table>
%s
</table>
<h2>说明</h2>
<ul>%s</ul>
<h2>判定</h2>
<ul>%s</ul>
</body>
</html>
""" % (
            html.escape(self.mps or "未知"),
            html.escape(self.mps or "未知"),
            html.escape(str(self.args.buffer)),
            html.escape(self.logdir),
            plat_html,
            "".join(body),
            notes,
            "".join(checks),
        )


def build_parser():
    parser = argparse.ArgumentParser(description="4 卡 / 8 卡 GPU 性能测试，结果表含无 fabric 与 fabric")
    parser.add_argument("--config", default="", help="工具路径配置文件，默认使用脚本目录下的 tools.json")
    parser.add_argument("--vendor", default="", help="nvidia 或 enflame。不填则根据本机 GPU 自动选择")
    parser.add_argument("--scenarios", default="sw4,nofabric,fabric", help="sw4,nofabric,fabric")
    parser.add_argument("--sw4", default="", help="单 Switch 的 GPU 列表，默认第一组")
    parser.add_argument("--buffer", type=int, default=None, help="覆盖 commands.buffer，nvbandwidth 缓冲 MiB")
    parser.add_argument("--samples", type=int, default=None, help="覆盖 commands.samples")
    parser.add_argument("--repeats", type=int, default=None, help="覆盖 commands.repeats，每个 NCCL 用例重复次数")
    parser.add_argument("--iters", type=int, default=None, help="覆盖 NCCL -n。0 表示沿用 commands.nccl_args")
    parser.add_argument("--warmup", type=int, default=None, help="和 --iters 一起用的 -w")
    parser.add_argument("--nccl-end", default="", help="覆盖 nccl_args 里的 -e")
    parser.add_argument("--nccl-env", default="", help="额外 NCCL 环境，如 NCCL_P2P_LEVEL=SYS。默认不设置")
    parser.add_argument("--num-elems", type=int, default=None, help="覆盖 p2p 的 --numElems。0 表示沿用 commands.p2p")
    parser.add_argument("--skip-d2d", action="store_true", help="不跑 nvbandwidth D2D 写和读")
    parser.add_argument("--no-fabric", action="store_true", help="不设置 fabric，跳过 fabric 场景")
    parser.add_argument(
        "--crosslink", default="",
        help='fabric：auto、crosslink.json、或六个整数如 "0 20 0 1 4 0"。指定后不再使用 diagnostics 目录下的默认文件',
    )
    parser.add_argument("--no-toggle", action="store_true", help="不调用 diagnostics 切换 crosslink")
    parser.add_argument("--baseline", default="", help="上一轮 summary.json，用于持平或更优")
    parser.add_argument("--h2d-min", type=float, default=40.0)
    parser.add_argument("--d2h-min", type=float, default=40.0)
    parser.add_argument("--d2d-min", type=float, default=40.0)
    parser.add_argument("--p2p-min", type=float, default=40.0)
    parser.add_argument("--dev-pct", type=float, default=5.0, help="卡间或同 Switch 对偏差上限")
    parser.add_argument("--repeat-pct", type=float, default=3.0, help="NCCL 三次偏差上限")
    parser.add_argument("--bidi-ratio", type=float, default=1.6, help="双向不低于单向的倍数")
    parser.add_argument("--latency-max", type=float, default=20.0, help="同 Switch P2P 延迟上限 us")
    parser.add_argument("--fabric-ratio", type=float, default=1.3, help="fabric 相对 no fabric 的下限")
    parser.add_argument("--nvb-timeout", type=int, default=900)
    parser.add_argument("--d2d-timeout", type=int, default=2400)
    parser.add_argument("--p2p-timeout", type=int, default=2400)
    parser.add_argument("--nccl-timeout", type=int, default=2400)
    parser.add_argument("--quick", action="store_true", help="短测：1 次、128MiB、NCCL 到 128M、较小 P2P")
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    banner("GPU 性能测试", [
        ("时间", datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        ("主机", host_name()),
        ("参数", " ".join(sys.argv[1:]) or "默认参数"),
    ])
    announce("正在识别 GPU")
    config_path = args.config
    if not config_path:
        default_cfg = os.path.join(ROOT, "tools.json")
        config_path = default_cfg if os.path.isfile(default_cfg) else ""
    elif not os.path.isabs(config_path):
        config_path = os.path.abspath(config_path)
    args.tools, args.tools_file = load_tools(config_path)
    nvidia_ids, enflame_ids = detect_cards()
    if nvidia_ids:
        announce("识别到 NVIDIA %d 张" % len(nvidia_ids))
    elif enflame_ids:
        announce("识别到燧原 %d 张" % len(enflame_ids))
    forced = (args.vendor or "").strip()
    args.vendor_forced = bool(forced)
    args.vendor = choose_vendor(nvidia_ids, enflame_ids, forced)
    args.tools = apply_vendor_profile(args.tools, args.vendor)
    if args.vendor == "enflame":
        args.tools_written, args.tool_ambiguous = [], []
        if not str(args.tools.get("diag_home") or "").strip():
            found = find_diag(args.tools)
            if found:
                args.tools["diag_home"] = found
    else:
        args.tools, args.tools_file, args.tools_written, args.tool_ambiguous = resolve_tools(args.tools, args.tools_file)
    apply_command_config(args)
    require_tools(args.tools, args.vendor, args.cmd["nccl_tests"], check_diag=not args.no_fabric)
    if args.quick:
        args.repeats = 1
        args.buffer = min(args.buffer, 128)
        args.samples = 1
        args.nccl_end = args.nccl_end or "128M"
        args.iters = args.iters or 5
        args.warmup = 1
        args.num_elems = args.num_elems or 2000000
        args.skip_d2d = True
    names = dict(SCENARIOS)
    chosen = []
    for key in [part.strip() for part in args.scenarios.split(",") if part.strip()]:
        if key == "fabric" and args.no_fabric:
            continue
        chosen.append(names.get(key, key))
    if args.no_fabric:
        mode = "不设置 fabric"
    else:
        mode = "按通路设置 fabric"
    run_desc = "%s 次，缓冲 %s MiB" % (args.repeats, args.buffer)
    if args.quick:
        run_desc += "，短测"
    vendor_name = "燧原" if args.vendor == "enflame" else "NVIDIA"
    card_ids = enflame_ids if args.vendor == "enflame" else nvidia_ids
    banner("本次测试", [
        ("厂家", "%s    %d 张    %s" % (vendor_name, len(card_ids), gpu_csv(card_ids))),
        ("场景", "，".join(chosen) or "无"),
        ("模式", mode),
        ("重复", run_desc),
    ], mark="-")
    runner = Runner(args)
    runner.discover()
    linked, detail = runner.crosslink_state()
    runner.cross_was = linked
    runner.fabric_path, path_detail = runner.detect_fabric_path(linked)
    runner.note("测试前 crosslink: %s %s" % (linked, detail))
    if args.no_fabric:
        runner.note("参数 --no-fabric：不设置 fabric，跳过 fabric 场景")
    elif runner.fabric_path:
        runner.note("两个 Switch 有 fabric 通路: %s" % path_detail)
    else:
        runner.note("两个 Switch 没有 fabric 通路（%s），不设置 fabric" % path_detail)
    selected = [x.strip() for x in args.scenarios.split(",") if x.strip()]
    known = [k for k, _t in SCENARIOS]
    for key in selected:
        if key not in known:
            raise SystemExit("未知场景 %s" % key)
    # 与 net_perf 同口径：测带宽前尽量切 performance，失败不影响开跑
    cpu_saved = []
    try:
        from comm.cpu_governor import boost as _cpu_boost, restore as _cpu_restore
        cpu_saved = _cpu_boost(log=announce)
    except Exception:
        cpu_saved = []
    code = 1
    try:
        for key in selected:
            runner.run_scenario(key)
        if (
            runner.results["sw4"].get("gpus")
            and not runner.results["sw4"].get("p2p_meta")
            and "sw4" in runner.selected_scenarios()
            and runner.eight_p2p_will_run()
        ):
            runner.note("8 卡 P2P 没有结果，改为单跑 4 卡")
            runner.run_p2p("sw4", runner.results["sw4"]["gpus"], force=True)
        runner.judge()
        code = runner.write_reports()
    finally:
        try:
            from comm.cpu_governor import restore as _cpu_restore
            _cpu_restore(cpu_saved, log=announce)
        except Exception:
            pass
        runner.restore_crosslink()
    return code


if __name__ == "__main__":
    sys.exit(main())
