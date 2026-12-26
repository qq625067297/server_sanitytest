# -*- coding: utf-8 -*-
"""switch_stress 解析 / 判定原语与结果类型。

从 ``switch_stress/run_suite.py`` 抽出无副作用部分（阈值常量、字节/数值原语、
crosslink 参数解析、nvidia-smi / pcie_pattern / NCCL / UESta 等文本解析、
``Topo`` / ``Result`` 数据类与 ok/fail/skip 构造）。``run_suite`` 以
``from ... import *`` 再导出这些名字，既有调用点保持不变。

注意：``run_suite.py`` 会被部署到 DUT 单文件运行（远端 ``remote_runner`` 上传
``run_suite.py`` + 同级文件），故调用方采用双模式导入（``switch_stress.suite_parse``
失败时退回同目录顶层模块），并在上传清单里带上本文件。需要 ``comm.*`` 的解析
（如 ``parse_crosslink_arg``）仍在使用时惰性导入，DUT 侧由 remote_runner 挂载。
"""
from __future__ import annotations

import json
import os
import re
import sys


def _ensure_comm_importable():
    """让套件目录启动和 DUT 扁平目录都能导入工程 ``comm``。"""
    here = os.path.dirname(os.path.abspath(__file__))
    chosen = ""
    for root in (here, os.path.dirname(here)):
        if os.path.isfile(os.path.join(root, "comm", "probe.py")):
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
    "THRESHOLDS",
    "MATRIX_SEC",
    "CONN_RE",
    "P2P_OK",
    "UE_FATAL",
    "CE_BITS",
    "XID_RE",
    "ASSERT_RE",
    "DEPS",
    "P0_STRESS",
    "parse_bytes",
    "median",
    "gpu_csv",
    "map_str",
    "spread",
    "norm_metric",
    "human_bytes",
    "fmt_span",
    "Topo",
    "Result",
    "ok",
    "fail",
    "skip",
    "sw_name",
    "crosslink_count",
    "load_crosslink",
    "parse_crosslink_arg",
    "diag_set_cmd",
    "parse_topo",
    "groups_ok",
    "parse_p2p",
    "parse_done",
    "parse_nccl",
    "parse_bits",
    "parse_uesta",
    "new_bits",
    "new_fatal",
    "new_correctable",
    "show_bits",
    "parse_nvb_matrix",
    "pattern_result",
    "dmesg_hits",
    "bad_links",
]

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

# 默认 --priority P0：开跑条件、相对基线、Switch 压测、结束 AER。
# TC-P0-03 / TC-P0-09 以及 P1、P2 不在默认集合里。
P0_STRESS = (
    "TC-P0-01",
    "TC-P0-02",
    "TC-P0-04",
    "TC-P0-05",
    "TC-P0-06",
    "TC-P0-07",
    "TC-P0-11",
    "TC-P0-08",
    "TC-P0-10",
)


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


def _crosslink_fun():
    """Load ``comm/crosslink_fun.py`` beside the suite or from the repo root.

    A site-packages module named ``comm`` must not shadow the project package
    when ``run_suite.py`` is started from the ``switch_stress`` directory.
    """
    import importlib.util

    cached = getattr(_crosslink_fun, "_mod", None)
    if cached is not None:
        return cached
    here = os.path.dirname(os.path.abspath(__file__))
    for root in (here, os.path.dirname(here)):
        path = os.path.join(root, "comm", "crosslink_fun.py")
        if not os.path.isfile(path):
            continue
        spec = importlib.util.spec_from_file_location(
            "server_sanitytest_crosslink_fun", path,
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _crosslink_fun._mod = mod
        return mod
    from comm import crosslink_fun
    _crosslink_fun._mod = crosslink_fun
    return crosslink_fun


def parse_crosslink_arg(text, diag=None, diag_index=0):
    """Return ``(link_count, json_path_or_None, six_ints_or_None)``.

    统一三种写法：``auto`` / ``crosslink.json`` / ``"0 20 0 1 4 0"``。
    """
    crosslink_fun = _crosslink_fun()
    CROSSLINK_AUTO = crosslink_fun.CROSSLINK_AUTO
    CROSSLINK_JSON = crosslink_fun.CROSSLINK_JSON
    CROSSLINK_SIX = crosslink_fun.CROSSLINK_SIX
    classify_crosslink = crosslink_fun.classify_crosslink
    resolve_crosslink_set_target = crosslink_fun.resolve_crosslink_set_target

    text = (text or "").strip()
    if not text:
        raise ValueError("--crosslink 为空")
    kind = classify_crosslink(text, empty_means="none")
    if kind == CROSSLINK_AUTO:
        try:
            target = resolve_crosslink_set_target(
                text, empty_means="none",
                diag_bin=diag or "diagnostics", diag_index=int(diag_index or 0),
            )
        except RuntimeError as ex:
            raise ValueError(str(ex)) from ex
        six = target.get("six") or []
        if not six:
            raise ValueError(
                "crosslink=auto failed: need >=2 switches with free ports in cs get"
            )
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


def norm_metric(text):
    try:
        return str(int(float(text)))
    except ValueError:
        return text.strip()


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


def sw_name(index):
    return "SW-%d" % index


def parse_topo(text):
    """``nvidia-smi topo -m`` → ``Topo``。

    矩阵解析在 ``comm.probe``。这里保留本套件判定：PIX 分组，多组不是 2 组
    时按 NUMA 再分，cross 取两组之间出现最多的互连标记。
    """
    from comm.probe import topo_components, topo_rows

    parsed = topo_rows(text)
    if parsed is None:
        return None
    ids, conns, tails = parsed
    numa = {}
    for index, gid in enumerate(ids):
        rest = tails[index]
        numa[gid] = rest[1] if len(rest) > 1 else ""
    groups = topo_components(ids, conns)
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


def dmesg_hits(text, pattern):
    if text is None:
        return None
    found = set()
    for line in text.splitlines():
        if pattern.search(line):
            found.add(re.sub(r"^\[[^\]]+\]\s*", "", line).strip())
    return found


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
