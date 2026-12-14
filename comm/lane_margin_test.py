#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PCIe Switch Rx Lane Margin 测试。

流程：
  1. diagnostics --list / port all 获取 station、port、LinkSpeed
  2. 仅测链路 UP 且协商 Gen4/Gen5 的端口；linkdown / 其它 Gen 直接跳过（无法做 lane margin）
     NVIDIA GPU 默认锁频后再测
  3. 有串口：resolve_uart_map 绑定 /dev/ttyUSB*，串口执行 ``lm <stid> <portid> <rec>``
  4. 没有串口（或 UART 映射为空）：带内 ``diagnostics -i N rxm -s <stn> -p <port> -l 0xff -r <rec>``
     USP 默认 rec=6，DSP/Fab 默认 rec=1
  5. 某 Switch 串口若回 ``input cmd not support``：仅该片改带内 rxm；有带内任务时默认串行
  6. 串口 portid = port % modulus + 1；带内 rxm 直接用 diagnostics 的 station/port
  7. 判定：timing/voltage 0 轴上下裕量任一侧 < 阈值 → fail
  8. 全串口 lm：默认按「不同 UART」并发；同一 ``/dev/ttyUSB*`` 上的多片必须串行
     （本机常出现 idx0/idx1 同 sid=0 却共用 ttyUSB1）。存在带内 rxm：默认串行。
     ``--parallel`` / ``--no-parallel`` 可强制。片内 station/port 始终串行

本机（DUT）直接跑：
  python3 comm/lane_margin_test.py --local

远端调试（默认 192.168.10.175）：
  python3 sanitytest.py lane_margin_main HOST USER PASS
  python3 comm/lane_margin_test.py --host 192.168.10.175 --user root --password 1
  bash scripts/run_lane_margin.sh HOST USER PASS

reboot 压测内：``--lane-margin`` 每轮自动收集。
外置 ``/autotest/lane_margin_test`` 为独立副本，与本文件互不影响。
"""
from __future__ import annotations

import argparse
import datetime
import json
import logging
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict, Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

# 同一 UART 禁止并发 open（parallel 漏判或同口多 job 时兜底）
_UART_LOCKS: Dict[str, threading.Lock] = {}
_UART_LOCKS_GUARD = threading.Lock()


def _uart_lock(uart: str) -> threading.Lock:
    key = os.path.normpath(uart or "")
    with _UART_LOCKS_GUARD:
        lock = _UART_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _UART_LOCKS[key] = lock
        return lock


def _uart_group_key(job: Dict[str, Any]) -> str:
    """Jobs that share a serial device must run in one serial group."""
    if job.get("inband") or not job.get("uart"):
        return "inband:%s" % job.get("index", "?")
    return "uart:%s" % os.path.normpath(str(job.get("uart")))


def _board_label(sw: Dict[str, str], sid_counts: Counter) -> str:
    """Stable board name. SID 唯一→sw-{sid}；同 sid/未知→sw-{index}-b{bus} / sw-i{Index}。"""
    try:
        from comm.resolve_uart_map import board_label_for_switch
        return board_label_for_switch(sw, sid_counts)
    except ImportError:
        sid = str(sw.get("switch_id", "")).strip()
        if sid.isdigit():
            sid = str(int(sid))
        if sid and sid_counts.get(sid, 1) <= 1:
            return "sw-%s" % sid
        bdf = str(sw.get("mep_bdf") or "")
        parts = bdf.lower().split(":")
        bus = parts[1] if len(parts) >= 3 else ""
        idx = sw.get("index", "?")
        if idx is not None and str(idx).strip() != "" and bus:
            return "sw-%s-b%s" % (idx, bus)
        if bus:
            return "sw-b%s" % bus
        return "sw-i%s" % idx

# Embedded in server_sanitytest as a shared tool under ``comm/``.
ROOT = os.path.dirname(os.path.abspath(__file__))  # .../comm
PROJECT_ROOT = os.path.abspath(os.path.join(ROOT, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
REBOOT_COMM = ROOT  # serial_check.py / resolve_uart_map.py live here
DEFAULT_HOST = "192.168.10.175"
DEFAULT_USER = "root"
DEFAULT_PASSWORD = "1"
# lm 固件常先打 “Please wait for about 30 seconds...” 再出 lane 表；
# 40s 边界上偶发只收到 wait 行 → NO_DATA（端口本身 Gen4/5+UP 已满足准入）。
DEFAULT_SERIAL_TIMEOUT = 70
LM_REC_CHOICES = (1, 6)
MIN_GEN = 4
# 判定：0 轴上下 (below=|neg|, above=pos) 任一侧 < 阈值 → fail。
# 默认按实测 lane 眼图量级选取（固件头 timing_threshold:0.30 更像 opening=两侧之和）。
DEFAULT_TIMING_THRESHOLD = 0.10
DEFAULT_VOLTAGE_THRESHOLD = 30.0

LANE_RE = re.compile(
    r"lane\s+(\d+)\s*:\s*timing\s*\[([^\]]+)\]\s*--(pass|fail)\s*,\s*"
    r"voltage\s*\[([^\]]+)\]\s*--(pass|fail)",
    re.I,
)
SID_HDR_RE = re.compile(
    r"sid\s*:\s*(\d+)\s*,\s*pid\s*:\s*(\d+)\s*,\s*rec_num\s*:\s*(\d+)"
    r"(?:\s*,\s*timing_threshold\s*:\s*([0-9.]+))?"
    r"(?:\s*,\s*vol_threshold\s*:\s*([0-9.]+))?",
    re.I,
)
GEN_RE = re.compile(r"Gen\s*(\d+)", re.I)
PAIR_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*$")


def now_stamp() -> str:
    """YYYYMMDDHHMMSS（禁止带下划线的日期时间戳）。"""
    try:
        from comm.logger import run_stamp
        return run_stamp()
    except Exception:
        return datetime.datetime.now().strftime("%Y%m%d%H%M%S")


def host_tag(host: str) -> str:
    """目录名用的 DUT 标识，去掉路径不安全字符。"""
    return re.sub(r"[^\w.\-]", "_", (host or "").strip())


def _remote_result_dirname(run_dir: str) -> str:
    """DUT 上本次结果叶子名。禁止只用 ``iter_N``：reboot 多轮会撞名，旧 run.log 追加串味。

    约定：``lane_margin_iter_<n>_<stamp>``（stamp 取上级 ``*_YYYYMMDDHHMMSS``，否则现取）。
    """
    run_dir = os.path.abspath((run_dir or "").rstrip("/") or ".")
    base = os.path.basename(run_dir) or "run"
    if not re.fullmatch(r"iter_\d+", base):
        return base
    stamp = ""
    probe = run_dir
    for _ in range(4):
        probe = os.path.dirname(probe)
        if not probe or probe == os.path.dirname(probe):
            break
        leaf = os.path.basename(probe)
        m = re.search(r"(20\d{12})$", leaf)
        if m:
            stamp = m.group(1)
            break
    if not stamp:
        stamp = now_stamp()
    return "lane_margin_%s_%s" % (base, stamp)


def prepare_run_dir(explicit: str = "", host: str = "") -> str:
    """一次执行一个目录：``artifacts/logs/lane_margin/lane_margin[_<ip>]_<stamp>/``。

    入口 ``lane_margin_main`` 应传入 ``--output`` 指向 ``resolve_run_log_dirs`` 的当次目录，
    避免再生成第二套 ``run_*`` 目录。
    """
    if explicit:
        run_dir = os.path.abspath(os.path.expanduser(explicit))
    else:
        stamp = now_stamp()
        tag = host_tag(host)
        name = (
            "lane_margin_%s_%s" % (tag, stamp) if tag else "lane_margin_%s" % stamp
        )
        base = os.path.join(PROJECT_ROOT, "artifacts", "logs", "lane_margin")
        try:
            from comm.paths import get_logs_dir
            base = os.path.join(get_logs_dir(), "lane_margin")
        except Exception:
            pass
        run_dir = os.path.join(base, name)
    os.makedirs(os.path.join(run_dir, "raw"), exist_ok=True)
    return run_dir


# 与 comm/logger.py / reboottest 统一，避免子进程日志格式跳变
_LOG_FMT = "%(asctime)s - %(name)s - %(levelname)s - %(lineno)d - %(message)s"


def setup_logger(run_dir: str) -> logging.Logger:
    os.makedirs(run_dir, exist_ok=True)
    logger = logging.getLogger("lane_margin")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()
    formatter = logging.Formatter(_LOG_FMT)
    sh = logging.StreamHandler(sys.stdout)
    sh.setLevel(logging.INFO)
    sh.setFormatter(formatter)
    # mode=w：同目录重跑不能追加旧 fail；远端同名目录也必须先 rm 再建（见 run_remote）
    fh = logging.FileHandler(
        os.path.join(run_dir, "run.log"), mode="w", encoding="utf-8",
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(formatter)
    logger.addHandler(sh)
    logger.addHandler(fh)
    return logger


def log_banner(logger: logging.Logger, title: str) -> None:
    logger.info("---- %s ----", title)


# ---------------------------------------------------------------------------
# modulus / portid（与 lt_loop lt_his 一致：port%mod+1）
# ---------------------------------------------------------------------------

def infer_modulus(stn_ports: List[Tuple[int, int]]) -> int:
    if not stn_ports:
        return 4
    by_stn: Dict[int, List[int]] = {}
    for stn, port in stn_ports:
        by_stn.setdefault(int(stn), []).append(int(port))
    if not by_stn:
        return 4
    max_per = max(len(v) for v in by_stn.values())
    if max_per > 4:
        return 8
    if max_per >= 2:
        return 4
    ordered = sorted((s, min(ports)) for s, ports in by_stn.items())
    if len(ordered) < 2:
        return 4
    gaps = [ordered[i + 1][1] - ordered[i][1] for i in range(len(ordered) - 1)]
    gaps = [g for g in gaps if g > 0]
    if not gaps:
        return 4
    g = gaps[0]
    for x in gaps[1:]:
        g = math.gcd(g, x)
    if g <= 0:
        return 4
    return 8 if (g % 8 == 0) else 4


def resolve_portid(port: int, modulus: int) -> int:
    """串口 lm 的 portid：port % {4|8} + 1（与截图 lm 2 1 6 / lt_his 一致）。"""
    mod = 8 if int(modulus) == 8 else 4
    return (int(port) % mod) + 1


def modulus_for_ports(ports: List[Dict[str, Any]], pairs: List[Tuple[int, int]]) -> int:
    """Prefer the modulus stamped when the snapshot was built.

    That value comes from the full station/port list (4 ports per station, or
    8). Re-inferring from only the links that are UP right now can turn an
    8-port station into 4.
    """
    mods = []
    for row in ports or []:
        try:
            mod = int(row.get("lt_his_modulus"))
        except (TypeError, ValueError, AttributeError):
            continue
        if mod in (4, 8):
            mods.append(mod)
    uniq = set(mods)
    if len(uniq) == 1:
        return uniq.pop()
    return infer_modulus(pairs)


def _read_port_bdf(path: str) -> Optional[dict]:
    if not path or not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else None


def _snapshot_ports(payload: Optional[dict], switch_index: int) -> Optional[List[dict]]:
    if not isinstance(payload, dict):
        return None
    for item in payload.get("maps") or []:
        if not isinstance(item, dict):
            continue
        try:
            if int(item.get("switch_index")) != int(switch_index):
                continue
        except (TypeError, ValueError):
            continue
        return [p for p in (item.get("ports") or []) if isinstance(p, dict)]
    return None


def _overlay_live_link(identity_ports: List[dict], live_ports: List[dict]) -> List[Dict[str, str]]:
    """Identity from the snapshot; speed and state only from the live port all."""
    live_by: Dict[int, dict] = {}
    for row in live_ports or []:
        try:
            live_by[int(row.get("port"))] = row
        except (TypeError, ValueError):
            continue
    out: List[Dict[str, str]] = []
    for row in identity_ports or []:
        try:
            port_n = int(row.get("port"))
        except (TypeError, ValueError):
            continue
        live = live_by.get(port_n) or {}
        stn = row.get("stn")
        item = {
            "stn": "" if stn is None else str(stn),
            "port": str(port_n),
            "type": str(row.get("type") or ""),
            "speed": str(live.get("speed") or ""),
            "pbus": str(live.get("pbus") or ""),
            "state": str(live.get("state") or ""),
        }
        try:
            mod = int(row.get("lt_his_modulus"))
        except (TypeError, ValueError):
            mod = 0
        if mod in (4, 8):
            item["lt_his_modulus"] = mod
        out.append(item)
    return out


def parse_gen(speed: str) -> Optional[int]:
    m = GEN_RE.search(speed or "")
    return int(m.group(1)) if m else None


_SPEED_SIDES_RE = re.compile(
    r"^\s*(Gen\s*(\d+)|-)\s*/\s*(Gen\s*(\d+)|-)\s*$",
    re.I,
)


def negotiated_gen(speed: str) -> Optional[int]:
    """取协商速率（``GenX / GenY`` 左侧）。``- / Gen5`` → None，不能做 lane margin。"""
    text = (speed or "").strip()
    if not text:
        return None
    m = _SPEED_SIDES_RE.match(text)
    if m:
        return int(m.group(2)) if m.group(2) else None
    # 兼容只有单个 GenN 的写法
    return parse_gen(text)


def link_is_up(state: Any) -> bool:
    """仅 ``UP`` 可测；Down / linkdown / 空状态一律不可获取 lane margin。"""
    s = str(state or "").strip().lower()
    if not s:
        return False
    if s == "up":
        return True
    return False


def port_skip_reason(
    port: Dict[str, Any],
    min_gen: int = MIN_GEN,
    max_gen: int = 5,
    include_types: Optional[set] = None,
) -> Optional[str]:
    """不可测原因；返回 None 表示可采集。"""
    include_types = include_types or {"DSP", "USP", "Fab"}
    ptype = port.get("type")
    if ptype not in include_types:
        return "type=%s" % ptype
    if not link_is_up(port.get("state")):
        return "linkdown/state=%s" % (port.get("state") or "")
    nego = negotiated_gen(port.get("speed") or "")
    if nego is None:
        return "no negotiated gen (%s)" % (port.get("speed") or "-")
    if nego < int(min_gen) or nego > int(max_gen):
        return "gen%s not in Gen%s-Gen%s" % (nego, min_gen, max_gen)
    return None


# ---------------------------------------------------------------------------
# local helpers
# ---------------------------------------------------------------------------

def run_local(
    cmd: List[str],
    timeout: float = 120,
    cwd: Optional[str] = None,
    env: Optional[dict] = None,
) -> Tuple[int, str, str]:
    p = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return p.returncode, p.stdout or "", p.stderr or ""


def run_shell(cmd: str, timeout: float = 120) -> Tuple[int, str, str]:
    p = subprocess.run(
        cmd,
        shell=True,
        executable="/bin/bash",
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return p.returncode, p.stdout or "", p.stderr or ""


def find_diagnostics(explicit: str = "") -> str:
    """Resolve diagnostics binary.

    ``explicit`` may be:
      - absolute path to the binary
      - package dir name under ``/home/<name>/diagnostics`` (same as reboot ``--tool``)
      - path ending with package dir (appends ``/diagnostics``)
    """
    def _ok(path: str) -> Optional[str]:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return os.path.abspath(path)
        return None

    text = (explicit or "").strip()
    if text:
        # Absolute / relative binary path
        hit = _ok(os.path.expanduser(text))
        if hit:
            return hit
        # Package name or dir → /home/<pkg>/diagnostics (reboot --tool style)
        pkg = text.rstrip("/")
        if pkg.endswith("/diagnostics"):
            hit = _ok(pkg)
            if hit:
                return hit
        else:
            base = pkg if os.path.isabs(pkg) else os.path.join("/home", os.path.basename(pkg))
            for cand in (
                os.path.join(base, "diagnostics"),
                os.path.join("/home", os.path.basename(pkg), "diagnostics"),
            ):
                hit = _ok(cand)
                if hit:
                    return hit
        raise FileNotFoundError(
            "diagnostics not found for %r (want binary path or reboot --tool package)"
            % text
        )
    env = os.environ.get("DIAGNOSTICS_BIN", "").strip()
    if env:
        hit = _ok(env)
        if hit:
            return hit
    for root in ("/opt", "/home", "/root"):
        if not os.path.isdir(root):
            continue
        for name in sorted(os.listdir(root)):
            cand = os.path.join(root, name, "diagnostics")
            if name.startswith("diagnostics") and _ok(cand):
                return os.path.abspath(cand)
    raise FileNotFoundError("diagnostics not found; pass --diagnostics / --tool")


def parse_diagnostics_list(text: str) -> List[Dict[str, str]]:
    """Parse ``diagnostics --list`` table rows."""
    rows: List[Dict[str, str]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("Index/") or ("FwVersion" in line and "SwitchID" in line):
            continue
        # 工具忙时常见：Find N Switch but not in link state …
        if line.startswith("[ERROR]") or line.startswith("[WARN]"):
            continue
        parts = line.split()
        if len(parts) < 8 or not parts[0].endswith(")"):
            continue
        idx = parts[0].rstrip(")")
        if not idx.isdigit():
            continue
        rows.append({
            "index": idx,
            "name": parts[1],
            "switch_id": parts[2],
            "sn": parts[3],
            "fw": parts[4],
            "mep_bdf": parts[6].lower(),
            "type": parts[7],
        })
    return rows


def _probe_switches_by_port_all(diag: str, probe_max: int = 8) -> List[Dict[str, str]]:
    """``--list`` 空时用 ``-i N port all`` 探测仍在线的 Switch（与 map_port_bdf 同思路）。"""
    found: List[Dict[str, str]] = []
    for idx in range(int(probe_max)):
        try:
            ports = get_switch_ports(diag, idx)
        except Exception:
            continue
        if not ports:
            continue
        found.append({
            "index": str(idx),
            "name": "sw-%s" % idx,
            "switch_id": str(idx),
            "sn": "",
            "fw": "",
            "mep_bdf": "",
            "type": "Switch",
        })
    return found


def list_switches(
    diag: str,
    logger: Optional[logging.Logger] = None,
    retries: int = 3,
    retry_delay: float = 5.0,
) -> List[Dict[str, str]]:
    """列 Switch；``--list`` 瞬时失败（被其它 diagnostics 占用 / not-in-link）时重试并探测。"""
    last_text = ""
    rows: List[Dict[str, str]] = []
    for attempt in range(1, max(1, int(retries)) + 1):
        rc, out, err = run_local([diag, "--list"], timeout=60, cwd=os.path.dirname(diag))
        last_text = ((out or "") + "\n" + (err or "")).strip()
        rows = parse_diagnostics_list(last_text)
        if rows:
            return rows
        hint = ""
        for line in last_text.splitlines():
            s = line.strip()
            if s:
                hint = s
                break
        if logger:
            logger.warning(
                "diagnostics --list attempt %s/%s rc=%s rows=0  %s",
                attempt, retries, rc, hint[:200] or "<empty>",
            )
        if attempt < retries:
            time.sleep(max(0.0, float(retry_delay)))
    # --list 仍空：按 index 探测（硬件在，只是 list 被占/未 link）
    probed = _probe_switches_by_port_all(diag)
    if probed:
        if logger:
            logger.warning(
                "diagnostics --list 无表，改用 port all 探测到 %s 片: %s",
                len(probed),
                ",".join(r["index"] for r in probed),
            )
        return probed
    if logger and last_text:
        logger.error("diagnostics --list raw:\n%s", last_text[-800:])
    return rows


_LINK_SPEED_RE = re.compile(
    r"((?:Gen\d+|-)\s*/\s*(?:Gen\d+|-))",
    re.I,
)


def parse_port_all(text: str) -> List[Dict[str, str]]:
    """Parse ``diagnostics -i N port all`` rows; skip dashed underlines."""
    ports = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("Stn") or s.startswith("Type:"):
            continue
        if s.startswith("Host Ports") or s == "Ports" or s.startswith("Ports "):
            break
        if set(s) <= {"-", "=", " "} or s.startswith("---"):
            continue
        parts = s.split()
        if len(parts) < 8 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        # LinkSpeed 形如 "Gen5 / Gen5" 或 "- / Gen5"；取第一个匹配即可。
        m = _LINK_SPEED_RE.search(s)
        speed = m.group(1) if m else ""
        ports.append({
            "stn": parts[0],
            "port": parts[1],
            "type": parts[2],
            "speed": speed,
            "pbus": parts[-2].lower(),
            "state": parts[-1],
        })
    return ports


def get_switch_ports(diag: str, index: int) -> List[Dict[str, str]]:
    rc, out, err = run_local(
        [diag, "-i", str(index), "port", "all"],
        timeout=90,
        cwd=os.path.dirname(diag),
    )
    text = out + "\n" + err
    low = text.lower()
    if "unsupportted project" in low or "unsupported project" in low:
        raise RuntimeError(
            "port all unsupported project index=%s: %s"
            % (index, text.strip().splitlines()[0][:200] if text.strip() else "(empty)")
        )
    ports = parse_port_all(text)
    if not ports and (rc != 0 or "[error]" in low):
        raise RuntimeError("port all failed index=%s rc=%s" % (index, rc))
    return ports


def host_has_nvidia() -> bool:
    if not shutil.which("nvidia-smi"):
        return False
    rc, out, _ = run_local(["nvidia-smi", "-L"], timeout=20)
    return rc == 0 and bool(out.strip())


def lock_nvidia_clocks(logger: logging.Logger) -> bool:
    if not host_has_nvidia():
        logger.info("无 NVIDIA GPU，跳过锁频")
        return False
    rc, out, err = run_local(["nvidia-smi", "-pm", "1"], timeout=30)
    logger.debug("nvidia-smi -pm 1 rc=%s %s", rc, (out or err).strip()[:120])
    rc, out, err = run_local(
        [
            "nvidia-smi",
            "--query-gpu=index,clocks.max.graphics,clocks.max.memory",
            "--format=csv,noheader,nounits",
        ],
        timeout=20,
    )
    if rc != 0 or not out.strip():
        logger.warning("查询 GPU max clocks 失败，跳过 -lgc/-lmc")
        return False
    locked_n = 0
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3 or not parts[1].isdigit() or not parts[2].isdigit():
            continue
        idx, gmax, mmax = parts[0], parts[1], parts[2]
        r1, _, _ = run_local(["nvidia-smi", "-i", idx, "-lgc", gmax], timeout=15)
        r2, _, _ = run_local(["nvidia-smi", "-i", idx, "-lmc", mmax], timeout=15)
        logger.debug("锁频 GPU%s: -lgc %s rc=%s -lmc %s rc=%s", idx, gmax, r1, mmax, r2)
        if r1 == 0 and r2 == 0:
            locked_n += 1
    logger.info("GPU 锁频完成  (%s cards)", locked_n)
    time.sleep(2)
    return True


def unlock_nvidia_clocks(logger: logging.Logger) -> None:
    if not host_has_nvidia():
        return
    run_local(["nvidia-smi", "-rgc"], timeout=20)
    run_local(["nvidia-smi", "-rmc"], timeout=20)
    logger.info("已解除 GPU 锁频 (-rgc/-rmc)")


def find_support_script(name: str) -> str:
    """查找辅助脚本：comm/（本工程）> /home/<name>。"""
    candidates = [
        os.path.join(ROOT, name),
        os.path.join(REBOOT_COMM, name),
        os.path.join("/home", name),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return os.path.abspath(path)
    raise FileNotFoundError(
        "missing %s; expected under reboot comm/ (%s)" % (name, ROOT)
    )


def ensure_support_scripts(logger: logging.Logger) -> Tuple[str, str]:
    """定位 serial_check.py / resolve_uart_map.py（与 reboot 共用 comm/）。"""
    serial_py = find_support_script("serial_check.py")
    map_py = find_support_script("resolve_uart_map.py")
    logger.info("serial_check   %s", serial_py)
    logger.info("resolve_uart   %s", map_py)
    return serial_py, map_py


def unlock_uarts(logger: logging.Logger, password: str = "sudo@2025") -> None:
    """烧写/复位后 CLI 需密码；先逐口解锁，避免 resolve_uart_map 漏 Switch。"""
    try:
        import serial  # type: ignore
    except ImportError:
        run_shell("pip install pyserial >/dev/null 2>&1", timeout=60)
        import serial  # type: ignore

    import glob as _glob

    for port in sorted(_glob.glob("/dev/ttyUSB*") + _glob.glob("/dev/ttyACM*")):
        try:
            ser = serial.Serial(port, 230400, timeout=0.1, write_timeout=5)
        except Exception as e:
            logger.warning("UART open %s failed: %s", port, e)
            continue
        try:
            try:
                ser.reset_input_buffer()
            except Exception:
                pass
            ser.write(b"\r")
            time.sleep(0.4)
            buf = ser.read(4096)
            text = buf.decode(errors="ignore").lower()
            if "password" in text:
                ser.write((password + "\r").encode("utf-8"))
                time.sleep(0.6)
                buf += ser.read(4096)
                logger.debug("UART %s unlocked", port)
            else:
                logger.debug("UART %s ready", port)
            ser.write(b"\r")
            time.sleep(0.2)
        finally:
            try:
                ser.close()
            except Exception:
                pass


def resolve_uart_map(diag: str, logger: logging.Logger, map_py: str) -> Dict[str, Any]:
    unlock_uarts(logger)
    last_err = ""
    payload = None
    for attempt in range(1, 4):
        rc, out, err = run_local(
            ["python3", map_py, "--diag", diag, "--timeout", "30"],
            timeout=150,
        )
        text = (out or "").strip()
        payload = None
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{") and "by_switch_id" in line:
                payload = json.loads(line)
                break
        if payload is None and text:
            try:
                payload = json.loads(text[text.rfind("{"):])
            except Exception as e:
                last_err = str(e)
                payload = None
        by_id = (payload or {}).get("by_switch_id") or {}
        ok_n = sum(
            1 for p in ((payload or {}).get("probes") or [])
            if p.get("ok") and p.get("port")
        )
        if by_id or ok_n:
            logger.debug(
                "UART map attempt %s: by_sid=%s ok_probes=%s",
                attempt, by_id, ok_n,
            )
            return payload
        last_err = (err or out or "")[-300:]
        logger.warning("UART map empty attempt %s/%s", attempt, 3)
        unlock_uarts(logger)
        time.sleep(2)
    raise RuntimeError("resolve_uart_map failed: %s" % last_err)


def _pick_uart_for_switch(
    sw: Dict[str, str],
    uart_payload: Dict[str, Any],
    used_ports: set,
) -> Tuple[str, str]:
    """Delegate to shared ``comm.resolve_uart_map.pick_uart_for_switch``."""
    try:
        from comm.resolve_uart_map import pick_uart_for_switch as _pick
    except ImportError:
        # DUT 单文件拷贝：与 resolve_uart_map.py 同目录
        import importlib.util
        map_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "resolve_uart_map.py")
        spec = importlib.util.spec_from_file_location("resolve_uart_map", map_py)
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)
        _pick = mod.pick_uart_for_switch
    return _pick(sw, uart_payload, used_ports)


def run_lm_serial(
    uart: str,
    board: str,
    stid: int,
    portid: int,
    rec: int,
    serial_py: str,
    timeout: int,
    save_path: str,
    logger: logging.Logger,
    retries: int = 2,
) -> Tuple[int, str]:
    cmd = "lm %s %s %s" % (int(stid), int(portid), int(rec))
    last_rc, text = 1, ""
    # 首轮用调用方 timeout；若只收到 Please wait / 超时，加长再试一次
    attempt_timeout = max(35, int(timeout or DEFAULT_SERIAL_TIMEOUT))
    with _uart_lock(uart):
        for attempt in range(1, max(1, int(retries)) + 1):
            if os.path.isfile(save_path):
                try:
                    os.remove(save_path)
                except Exception:
                    pass
            argv = [
                "python3", serial_py,
                "--timeout", str(int(attempt_timeout)),
                # early-exit：出表后见 cmd>/idle 即返回；Please wait 静默窗内不提前退出
                "--early-exit",
                "--save", save_path,
                uart, board, cmd,
            ]
            logger.debug(
                "serial attempt %s/%s (timeout=%ss): %s",
                attempt, retries, attempt_timeout,
                " ".join(shlex.quote(a) for a in argv),
            )
            # 捕获 serial_check 输出，避免刷屏；细节只落 raw 文件
            rc, out, err = run_local(argv, timeout=float(attempt_timeout) + 45)

            raw = ""
            if os.path.isfile(save_path):
                with open(save_path, "rb") as f:
                    raw = f.read().decode(errors="ignore").replace("\x00", "")
            text = raw or (out + "\n" + err)
            last_rc = rc
            if "lane" in text.lower() and "timing" in text.lower():
                return rc, text
            if attempt < retries:
                waited_only = "please wait" in text.lower()
                # 固件已应答 wait 但未出表：多半是 40s 不够，而不是端口不满足 Gen/UP
                attempt_timeout = max(attempt_timeout + 30, 90)
                logger.warning(
                    "%s %s 无 lane 表 rc=%s%s，%ss 后重试 (timeout→%ss)",
                    board, cmd, rc,
                    " (仅 Please wait，端口准入已满足)" if waited_only else "",
                    2, attempt_timeout,
                )
                time.sleep(2)
    return last_rc, text


def serial_ports_present() -> bool:
    import glob as _glob
    return bool(_glob.glob("/dev/ttyUSB*") + _glob.glob("/dev/ttyACM*"))


def run_rxm_inband(
    diag: str,
    index: int,
    stn: int,
    port: int,
    rec: int,
    timeout: int,
    save_path: str,
    logger: logging.Logger,
    retries: int = 2,
) -> Tuple[int, str]:
    """带内 rx margin：``diagnostics -i N rxm -s stn -p port -l 0xff -r rec``。"""
    argv = [
        diag, "-i", str(int(index)),
        "rxm",
        "-s", str(int(stn)),
        "-p", str(int(port)),
        "-l", "0xff",
        "-r", str(int(rec)),
    ]
    last_rc, text = 1, ""
    for attempt in range(1, max(1, int(retries)) + 1):
        logger.debug(
            "rxm attempt %s/%s: %s",
            attempt, retries, " ".join(shlex.quote(a) for a in argv),
        )
        rc, out, err = run_local(
            argv, timeout=float(timeout) + 45, cwd=os.path.dirname(diag) or None,
        )
        text = ((out or "") + "\n" + (err or "")).replace("\x00", "")
        last_rc = rc
        try:
            with open(save_path, "w", encoding="utf-8", errors="replace") as fh:
                fh.write(text)
        except OSError as e:
            logger.warning("rxm save %s failed: %s", save_path, e)
        if parse_rxm_rows(text) or parse_rxm_summary_kv(text):
            return rc, text
        low = (text or "").lower()
        if "[error]" in low and (
            "not in link state" in low or "at least 256 bytes" in low
        ):
            # MEP/固件环境问题，再试也难出表
            return last_rc, text
        if attempt < retries:
            logger.warning("rxm 无 lane 表 rc=%s，2s 后重试", rc)
            time.sleep(2)
    return last_rc, text


def parse_rxm_rows(text: str) -> List[Tuple[int, float, float, float, float]]:
    """解析 rxm 表：index timing_p timing_n margin_t voltage_p voltage_n margin_v。"""
    rows = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) < 7 or not parts[0].isdigit():
            continue
        lane = int(parts[0])
        if lane < 0 or lane > 15:
            continue
        try:
            timing_p = float(parts[1])
            timing_n = float(parts[2])
            voltage_p = float(parts[4])
            voltage_n = float(parts[5])
        except ValueError:
            continue
        rows.append((lane, timing_p, timing_n, voltage_p, voltage_n))
    return rows


_RXM_KV_RE = re.compile(
    r"^\s*(timing_p|timing_n|voltage_p|voltage_n)\s*:\s*([-+0-9.eE]+)\s*$",
    re.IGNORECASE,
)


def parse_rxm_summary_kv(
    text: str,
) -> List[Tuple[int, float, float, float, float]]:
    """部分 diagnostics/固件对 ``-l 0xff`` 只吐 key:value 摘要，无 per-lane 表。

    例::
        timing_p: 0.28
        timing_n: -0.37
        voltage_p: 162.8
        voltage_n: -153.5

    收成一条 synthetic lane=0，便于与串口 lm 同一套判定。
    """
    vals: Dict[str, float] = {}
    for line in (text or "").splitlines():
        m = _RXM_KV_RE.match(line.replace("\x00", ""))
        if not m:
            continue
        try:
            vals[m.group(1).lower()] = float(m.group(2))
        except ValueError:
            continue
    need = ("timing_p", "timing_n", "voltage_p", "voltage_n")
    if not all(k in vals for k in need):
        return []
    return [(0, vals["timing_p"], vals["timing_n"], vals["voltage_p"], vals["voltage_n"])]


def parse_rxm_output(
    text: str,
    timing_thr: Optional[float] = None,
    voltage_thr: Optional[float] = None,
) -> Dict[str, Any]:
    """把带内 rxm 表（或 key:value 摘要）收成与串口 lm 相同的 lane 判定结构。"""
    thr_t = DEFAULT_TIMING_THRESHOLD if timing_thr is None else float(timing_thr)
    thr_v = DEFAULT_VOLTAGE_THRESHOLD if voltage_thr is None else float(voltage_thr)
    rows = parse_rxm_rows(text)
    if not rows:
        rows = parse_rxm_summary_kv(text)
    lanes = []
    for lane, timing_p, timing_n, voltage_p, voltage_n in rows:
        judged = judge_lane(
            "%s, %s" % (timing_n, timing_p),
            "%s, %s" % (voltage_n, voltage_p),
            thr_t,
            thr_v,
        )
        judged["lane"] = lane
        lanes.append(judged)
    clean = (text or "").replace("\x00", "")
    low = clean.lower()
    unsupported = "input cmd not support" in low or (
        "not support" in low and not lanes
    )
    # MEP/固件环境失败：有 ERROR 且无 lane，不算 unsupported 命令，留给上层 NO_DATA/FAIL
    return {
        "header": None,
        "timing_threshold": thr_t,
        "voltage_threshold": thr_v,
        "lanes": lanes,
        "unsupported": unsupported,
        "pass_count": sum(1 for L in lanes if L.get("result") == "pass"),
        "fail_count": sum(1 for L in lanes if L.get("result") != "pass"),
        "raw_tail": clean[-2000:],
        "env_error": (
            ("[error]" in low or "not in link state" in low or "at least 256 bytes" in low)
            and not lanes
        ),
    }


def parse_pair(text: str) -> Optional[Tuple[float, float]]:
    """解析 ``[-0.23, 0.14]`` → (neg, pos)。"""
    m = PAIR_RE.match((text or "").strip())
    if not m:
        return None
    return float(m.group(1)), float(m.group(2))


def margin_sides_ok(lo: float, hi: float, threshold: float) -> Tuple[bool, float, float]:
    """0 轴上下裕量：below=|lo|、above=hi；任一侧 < threshold → fail。"""
    below = abs(float(lo))
    above = abs(float(hi))
    # 约定区间为 [负侧, 正侧]；正侧取绝对值以防符号异常
    if float(hi) < 0:
        above = abs(float(hi))
    ok = (below >= float(threshold)) and (above >= float(threshold))
    return ok, below, above


def judge_lane(
    timing_text: str,
    voltage_text: str,
    timing_thr: float,
    voltage_thr: float,
    fw_timing: str = "",
    fw_voltage: str = "",
) -> Dict[str, Any]:
    """按阈值判定；同时保留固件自带 --pass/--fail 供对照。"""
    t_pair = parse_pair(timing_text)
    v_pair = parse_pair(voltage_text)
    out: Dict[str, Any] = {
        "timing": timing_text,
        "voltage": voltage_text,
        "fw_timing_result": (fw_timing or "").lower(),
        "fw_voltage_result": (fw_voltage or "").lower(),
        "timing_threshold": float(timing_thr),
        "voltage_threshold": float(voltage_thr),
    }
    if t_pair is None:
        out.update({
            "timing_result": "fail",
            "timing_below": None,
            "timing_above": None,
            "timing_reason": "parse_error",
        })
    else:
        ok, below, above = margin_sides_ok(t_pair[0], t_pair[1], timing_thr)
        out.update({
            "timing_neg": t_pair[0],
            "timing_pos": t_pair[1],
            "timing_below": below,
            "timing_above": above,
            "timing_result": "pass" if ok else "fail",
            "timing_reason": (
                "ok" if ok else "below<%s or above<%s" % (timing_thr, timing_thr)
            ),
        })
    if v_pair is None:
        out.update({
            "voltage_result": "fail",
            "voltage_below": None,
            "voltage_above": None,
            "voltage_reason": "parse_error",
        })
    else:
        ok, below, above = margin_sides_ok(v_pair[0], v_pair[1], voltage_thr)
        out.update({
            "voltage_neg": v_pair[0],
            "voltage_pos": v_pair[1],
            "voltage_below": below,
            "voltage_above": above,
            "voltage_result": "pass" if ok else "fail",
            "voltage_reason": (
                "ok" if ok else "below<%s or above<%s" % (voltage_thr, voltage_thr)
            ),
        })
    out["result"] = (
        "pass"
        if out.get("timing_result") == "pass" and out.get("voltage_result") == "pass"
        else "fail"
    )
    return out


def parse_lm_output(
    text: str,
    timing_thr: Optional[float] = None,
    voltage_thr: Optional[float] = None,
) -> Dict[str, Any]:
    """解析串口 lm 回显，并用 0 轴上下阈值判定 pass/fail。

    判定：timing/voltage 区间 [neg, pos]，若 abs(neg)<thr 或 pos<thr → fail。
    默认 thr 取 CLI / 头里的 timing_threshold、vol_threshold（0.30 / 30）。
    """
    clean = (text or "").replace("\x00", "")
    hdr = SID_HDR_RE.search(clean)
    header = None
    # 固件头 timing_threshold:0.30 更像 opening（两侧之和），不做单侧默认。
    thr_t = DEFAULT_TIMING_THRESHOLD if timing_thr is None else float(timing_thr)
    thr_v = DEFAULT_VOLTAGE_THRESHOLD if voltage_thr is None else float(voltage_thr)
    if hdr:
        header = {
            "sid": int(hdr.group(1)),
            "pid": int(hdr.group(2)),
            "rec_num": int(hdr.group(3)),
        }
        if hdr.group(4) is not None:
            header["fw_timing_threshold"] = float(hdr.group(4))
        if hdr.group(5) is not None:
            header["fw_vol_threshold"] = float(hdr.group(5))

    lanes = []
    for m in LANE_RE.finditer(clean):
        judged = judge_lane(
            m.group(2).strip(),
            m.group(4).strip(),
            thr_t,
            thr_v,
            fw_timing=m.group(3),
            fw_voltage=m.group(5),
        )
        judged["lane"] = int(m.group(1))
        # 兼容旧字段名
        judged["timing_result"] = judged["timing_result"]
        judged["voltage_result"] = judged["voltage_result"]
        lanes.append(judged)

    unsupported = "input cmd not support" in clean.lower() or (
        "not support" in clean.lower() and "lane" not in clean.lower()
    )
    return {
        "header": header,
        "timing_threshold": thr_t,
        "voltage_threshold": thr_v,
        "lanes": lanes,
        "unsupported": unsupported,
        "pass_count": sum(1 for L in lanes if L.get("result") == "pass"),
        "fail_count": sum(1 for L in lanes if L.get("result") != "pass"),
        "raw_tail": clean[-2000:],
    }


def recs_for_port(ptype: str, args: argparse.Namespace) -> List[int]:
    """USP 默认 rec=6，DSP/Fab 默认 rec=1；``--rec`` 显式指定时对所有类型生效。"""
    if args.rec:
        return [int(x) for x in args.rec]
    if str(ptype).upper() == "USP":
        return [int(args.rec_usp)]
    return [int(args.rec_dsp)]


def format_lane_line(lane: Dict[str, Any]) -> str:
    """与串口/截图一致：``lane N: timing [...]--pass/fail, voltage [...]--pass/fail``。"""
    return "lane %s: timing [%s]--%s, voltage [%s]--%s" % (
        lane.get("lane"),
        lane.get("timing"),
        lane.get("timing_result"),
        lane.get("voltage"),
        lane.get("voltage_result"),
    )


def _port_kind(ptype: Any) -> str:
    t = str(ptype or "").strip().upper()
    if t == "USP":
        return "USP"
    if t == "DSP":
        return "DSP"
    if t in ("FAB", "FABRIC"):
        return "Fab"
    return t or "UNK"


def _type_stats(port_rows: List[Dict[str, Any]], kind: str) -> Dict[str, int]:
    rows = [p for p in port_rows if _port_kind(p.get("type") or p.get("USP/DSP")) == kind]
    return {
        "total": len(rows),
        "pass": sum(1 for p in rows if p.get("result") == "PASS"),
        "fail": sum(1 for p in rows if p.get("result") != "PASS"),
    }


def compact_port_result(item: Dict[str, Any], parsed: Dict[str, Any]) -> Dict[str, Any]:
    """端口级紧凑结果：一眼看 result + 每 lane 一行，不塞碎字段。"""
    lines = [format_lane_line(L) for L in (parsed.get("lanes") or [])]
    fail_lines = [
        format_lane_line(L)
        for L in (parsed.get("lanes") or [])
        if L.get("result") != "pass"
    ]
    if parsed.get("unsupported"):
        status = "UNSUPPORTED"
    elif not lines:
        status = "NO_DATA"
    elif parsed.get("fail_count", 0) > 0 or int(item.get("serial_rc") or 0) != 0:
        status = "FAIL"
    else:
        status = "PASS"
    kind = _port_kind(item.get("type"))
    return {
        "switch_id": item["switch_id"],
        "board": item["board"],
        "USP/DSP": kind,  # USP | DSP | Fab
        "type": kind,
        "USP": kind == "USP",
        "DSP": kind == "DSP",
        "stn": item["stn"],
        "port": item["port"],
        "portid": item["portid"],
        "rec": item["rec"],
        "gen": item["gen"],
        "cmd": item.get("cmd") or (
            "lm %s %s %s" % (item["stn"], item["portid"], item["rec"])
        ),
        "result": status,
        "pass_lanes": parsed.get("pass_count", 0),
        "fail_lanes": parsed.get("fail_count", 0),
        "timing_threshold": parsed.get("timing_threshold"),
        "voltage_threshold": parsed.get("voltage_threshold"),
        "lanes": lines,
        "failed": fail_lines,
        "raw": item.get("save"),
    }


def _board_sort_key(board: str):
    """Sort ``sw-0``, ``sw-0-b0a``, ``sw-i1`` stably."""
    s = str(board or "")
    m = re.match(r"^sw-(?:i)?(\d+)(?:-b([0-9a-fA-F]+))?$", s)
    if m:
        return (int(m.group(1)), m.group(2) or "")
    return (10**9, s)


def _fallback_board_name(p: Dict[str, Any]) -> str:
    """SID 无法唯一区分时用 index+BDF；与采集期 board_label 对齐。"""
    sid = str(p.get("switch_id", "?")).strip()
    bdf = str(p.get("mep_bdf") or p.get("pci_addr") or "")
    parts = bdf.lower().split(":")
    bus = parts[1] if len(parts) >= 3 else ""
    idx = p.get("index", p.get("switch_index"))
    if idx is not None and str(idx).strip() != "" and bus:
        return "sw-%s-b%s" % (idx, bus)
    if idx is not None and str(idx).strip() != "":
        return "sw-i%s" % idx
    if bus:
        return "sw-b%s" % bus
    return "sw-%s" % (sid or "?")


def group_ports_by_switch(port_rows: List[Dict[str, Any]]) -> List[Tuple[str, str, List[Dict[str, Any]]]]:
    """按采集时 ``board`` 分组（同 sid 多片保留 sw-0-b0a / sw-0-b90，勿合并成 sw-0）。"""
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    sid_of: Dict[str, str] = {}
    for p in port_rows:
        board = str(p.get("board") or "").strip() or _fallback_board_name(p)
        sid = str(p.get("switch_id", "?"))
        buckets.setdefault(board, []).append(p)
        sid_of.setdefault(board, sid)
    ordered = []
    for board in sorted(buckets.keys(), key=_board_sort_key):
        rows = sorted(
            buckets[board],
            key=lambda p: (
                0 if _port_kind(p.get("USP/DSP") or p.get("type")) == "USP" else
                1 if _port_kind(p.get("USP/DSP") or p.get("type")) == "DSP" else 2,
                int(p.get("stn") or 0),
                int(p.get("port") or 0),
            ),
        )
        ordered.append((board, sid_of.get(board, "?"), rows))
    return ordered


def build_by_switch(port_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """reboot 友好结构：按 board 名汇总 PASS/FAIL + 端口明细。"""
    by_sw = {}
    for board, sid, rows in group_ports_by_switch(port_rows):
        n_pass = sum(1 for p in rows if p.get("result") == "PASS")
        n_fail = len(rows) - n_pass
        usp = _type_stats(rows, "USP")
        dsp = _type_stats(rows, "DSP")
        by_sw[board] = {
            "switch_id": sid,
            "board": board,
            "result": "PASS" if n_fail == 0 and rows else ("FAIL" if rows else "SKIP"),
            "ports_total": len(rows),
            "ports_pass": n_pass,
            "ports_fail": n_fail,
            "USP": usp,
            "DSP": dsp,
            "ports": [
                {
                    "USP/DSP": p.get("USP/DSP") or p.get("type"),
                    "stn": p.get("stn"),
                    "port": p.get("port"),
                    "portid": p.get("portid"),
                    "rec": p.get("rec"),
                    "gen": p.get("gen"),
                    "cmd": p.get("cmd"),
                    "result": p.get("result"),
                    "pass_lanes": p.get("pass_lanes"),
                    "fail_lanes": p.get("fail_lanes"),
                    "failed": p.get("failed") or [],
                    "lanes": p.get("lanes") or [],
                }
                for p in rows
            ],
        }
    return by_sw


def format_full_result_text(
    by_switch: Dict[str, Any],
    overview: Dict[str, Any],
) -> str:
    """完整结果文本：每个 SW 的每个端口打印全部 lane（含 PASS），供控制台/reboot 日志采集。

    带稳定标记，reboot 可用 awk/sed 按块截取，不必翻 JSON。
    """
    lines = []
    lines.append("### LANE_MARGIN_BEGIN ###")
    lines.append(
        "overall result=%s ports=%s pass=%s fail=%s | USP %s/%s DSP %s/%s | thr T>=%s V>=%s | rec_usp=%s rec_dsp=%s"
        % (
            overview.get("result"),
            overview.get("ports_total"),
            overview.get("ports_pass"),
            overview.get("ports_fail"),
            (overview.get("USP") or {}).get("pass"),
            (overview.get("USP") or {}).get("total"),
            (overview.get("DSP") or {}).get("pass"),
            (overview.get("DSP") or {}).get("total"),
            overview.get("timing_threshold"),
            overview.get("voltage_threshold"),
            overview.get("rec_usp"),
            overview.get("rec_dsp"),
        )
    )
    lines.append("switches: %s" % ", ".join(overview.get("switches") or sorted(by_switch.keys())))
    lines.append("")

    for board in sorted(by_switch.keys(), key=_board_sort_key):
        sw = by_switch[board]
        lines.append("### LANE_MARGIN_SW %s BEGIN result=%s ###" % (board, sw.get("result")))
        lines.append(
            "%s  ports_pass=%s ports_total=%s  USP_pass=%s/%s  DSP_pass=%s/%s"
            % (
                board,
                sw.get("ports_pass"),
                sw.get("ports_total"),
                (sw.get("USP") or {}).get("pass"),
                (sw.get("USP") or {}).get("total"),
                (sw.get("DSP") or {}).get("pass"),
                (sw.get("DSP") or {}).get("total"),
            )
        )
        for p in sw.get("ports") or []:
            kind = p.get("USP/DSP")
            n_all = int(p.get("pass_lanes") or 0) + int(p.get("fail_lanes") or 0)
            lines.append(
                "--- %s  USP/DSP=%s  Stn%s Port%s portid=%s Gen%s  %s  result=%s  lanes_pass=%s/%s ---"
                % (
                    board, kind, p.get("stn"), p.get("port"), p.get("portid"),
                    p.get("gen"), p.get("cmd"), p.get("result"),
                    p.get("pass_lanes"), n_all,
                )
            )
            lane_lines = p.get("lanes") or []
            if lane_lines:
                for ln in lane_lines:
                    lines.append(ln)
            else:
                # 与 SKIP(linkdown/非Gen4-5) 区分：能跑到这里说明准入已过，是采集空/超时
                lines.append(
                    "(no lane data; port eligible Gen%s — lm/rxm empty or serial timeout)"
                    % (p.get("gen") or "?")
                )
            lines.append("")
        lines.append("### LANE_MARGIN_SW %s END ###" % board)
        lines.append("")

    lines.append("### LANE_MARGIN_END result=%s ###" % overview.get("result"))
    return "\n".join(lines).rstrip() + "\n"


def print_results(
    logger: logging.Logger,
    by_switch: Dict[str, Any],
    overview: Dict[str, Any],
    out_dir: Optional[str] = None,
) -> str:
    """全部端口采集完成后，一次性打印完整结果。

    落盘只写 ``console_result.txt``（端口头已带 USP/DSP）；不再拆
    sw-N_result / sw-N_USP_result / report，避免同内容多份。
    """
    text = format_full_result_text(by_switch, overview)
    console_path = ""
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        console_path = os.path.join(out_dir, "console_result.txt")
        with open(console_path, "w", encoding="utf-8") as f:
            f.write(text)

    log_banner(logger, "全部采集完成，打印完整结果")
    if console_path:
        logger.info("console_result  %s", console_path)

    # 只输出一次完整块；人读看 console_result.txt，run.log 只留采集过程
    sys.stdout.write("\n")
    sys.stdout.write(text)
    sys.stdout.flush()
    return console_path


def write_reports(
    out_dir: str,
    summary: Dict[str, Any],
    port_rows: List[Dict[str, Any]],
    logger: logging.Logger,
) -> Tuple[str, str]:
    """写 summary.json + console_result.txt（含 by_switch）；不再写 report/按SW拆分。"""
    usp = _type_stats(port_rows, "USP")
    dsp = _type_stats(port_rows, "DSP")
    fab = _type_stats(port_rows, "Fab")
    by_switch = build_by_switch(port_rows)
    overall_ok = all(
        (sw.get("result") == "PASS") for sw in by_switch.values()
    ) if by_switch else False
    overview = {
        "host": summary.get("host"),
        "diag": summary.get("diag"),
        "min_gen": summary.get("min_gen"),
        "rec_usp": summary.get("rec_usp"),
        "rec_dsp": summary.get("rec_dsp"),
        "timing_threshold": next(
            (p.get("timing_threshold") for p in port_rows if p.get("timing_threshold") is not None),
            DEFAULT_TIMING_THRESHOLD,
        ),
        "voltage_threshold": next(
            (p.get("voltage_threshold") for p in port_rows if p.get("voltage_threshold") is not None),
            DEFAULT_VOLTAGE_THRESHOLD,
        ),
        "result": "PASS" if overall_ok and port_rows else ("FAIL" if port_rows else "SKIP"),
        "ports_total": len(port_rows),
        "ports_pass": sum(1 for p in port_rows if p.get("result") == "PASS"),
        "ports_fail": sum(1 for p in port_rows if p.get("result") != "PASS"),
        "USP": usp,
        "DSP": dsp,
        "Fab": fab,
        "switches": sorted(by_switch.keys(), key=_board_sort_key),
    }
    # reboot 接入优先读 by_switch / result
    compact = {
        "result": overview["result"],
        "overview": overview,
        "by_switch": by_switch,
        "ports": port_rows,
    }

    summary_path = os.path.join(out_dir, "summary.json")
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(compact, f, indent=2, ensure_ascii=False)

    # 人读完整结果只落 console_result.txt；不再写 report.txt / 按 SW 拆分文件
    console_path = print_results(logger, by_switch, overview, out_dir=out_dir)
    logger.info("summary  %s", summary_path)
    logger.info("console  %s", console_path or os.path.join(out_dir, "console_result.txt"))
    return summary_path, console_path or os.path.join(out_dir, "console_result.txt")


def select_targets(
    ports: List[Dict[str, str]],
    modulus: int,
    min_gen: int,
    include_types: Optional[set] = None,
    only_up: bool = True,
    max_gen: int = 5,
) -> List[Dict[str, Any]]:
    """只选可获取 lane margin 的端口：UP + 协商 Gen 在 [min_gen, max_gen]（默认 Gen4–Gen5）。

    linkdown、``- / Gen5``、Gen3 等一律不采集（硬件无法出有效 lane margin）。
    """
    include_types = include_types or {"DSP", "USP", "Fab"}
    targets = []
    for p in ports:
        if p.get("type") not in include_types:
            continue
        if only_up and not link_is_up(p.get("state")):
            continue
        nego = negotiated_gen(p.get("speed") or "")
        if nego is None or nego < int(min_gen) or nego > int(max_gen):
            continue
        stn = int(p["stn"])
        port = int(p["port"])
        portid = resolve_portid(port, modulus)
        targets.append({
            "stn": stn,
            "port": port,
            "portid": portid,
            "type": p["type"],
            "speed": p.get("speed"),
            "state": p.get("state"),
            "gen": nego,
            "lm_cmd": "lm %s %s" % (stn, portid),
        })
    return targets


# ---------------------------------------------------------------------------
# DUT-local main
# ---------------------------------------------------------------------------

def run_one_switch_lm(
    job: Dict[str, Any],
    args: argparse.Namespace,
    serial_py: str,
    out_dir: str,
    logger: logging.Logger,
) -> Tuple[List[Dict[str, Any]], int, bool]:
    """同一 Switch 内 station/port 串行采集；跨 Switch 的并发在外层 ThreadPool。"""
    sid = job["switch_id"]
    uart = job.get("uart") or ""
    inband = bool(job.get("inband"))
    diag = job.get("diag") or ""
    index = int(job.get("index") or 0)
    board = job["board"]
    targets = job["targets"]
    rows: List[Dict[str, Any]] = []
    fails = 0
    unsupported = False

    for t in targets:
        stop_switch = False
        for rec in recs_for_port(t["type"], args):
            kind = _port_kind(t["type"])
            # idx 进文件名：同 sid 多片（idx0/idx1 都报 sid=0）避免互相覆盖
            tag = "idx%s_sid%s_%s_stn%s_port%s_pid%s_rec%s" % (
                index, sid, kind, t["stn"], t["port"], t["portid"], rec,
            )
            raw_dir = os.path.join(out_dir, "raw")
            os.makedirs(raw_dir, exist_ok=True)
            if inband:
                cmd = "rxm -s %s -p %s -l 0xff -r %s" % (t["stn"], t["port"], rec)
                save_path = os.path.join(raw_dir, "rxm_%s.txt" % tag)
            else:
                cmd = "lm %s %s %s" % (t["stn"], t["portid"], rec)
                save_path = os.path.join(raw_dir, "lm_%s.txt" % tag)
            # 采集中：只记进度，不打印 lane；全部收齐后再统一 dump
            logger.info(
                "[collect] %s %-3s Stn%s Port%s  %s ...",
                board, kind, t["stn"], t["port"], cmd,
            )
            if inband:
                rc, text = run_rxm_inband(
                    diag, index, t["stn"], t["port"], rec,
                    args.timeout, save_path, logger,
                )
                parsed = parse_rxm_output(
                    text,
                    timing_thr=args.timing_threshold,
                    voltage_thr=args.voltage_threshold,
                )
            else:
                rc, text = run_lm_serial(
                    uart, board, t["stn"], t["portid"], rec,
                    serial_py, args.timeout, save_path, logger,
                )
                parsed = parse_lm_output(
                    text,
                    timing_thr=args.timing_threshold,
                    voltage_thr=args.voltage_threshold,
                )
                # 串口无 lm 命令（如 "input cmd not support"）→ 本片改带内 rxm
                if parsed.get("unsupported") and diag:
                    logger.warning(
                        "[collect] %s serial %s unsupported; fallback to in-band rxm "
                        "for this switch",
                        board, cmd,
                    )
                    inband = True
                    job["inband"] = True
                    cmd = "rxm -s %s -p %s -l 0xff -r %s" % (t["stn"], t["port"], rec)
                    save_path = os.path.join(raw_dir, "rxm_%s.txt" % tag)
                    logger.info(
                        "[collect] %s %-3s Stn%s Port%s  %s ...",
                        board, kind, t["stn"], t["port"], cmd,
                    )
                    rc, text = run_rxm_inband(
                        diag, index, t["stn"], t["port"], rec,
                        args.timeout, save_path, logger,
                    )
                    parsed = parse_rxm_output(
                        text,
                        timing_thr=args.timing_threshold,
                        voltage_thr=args.voltage_threshold,
                    )
            item = {
                "switch_id": sid,
                "uart": uart,
                "board": board,
                "stn": t["stn"],
                "port": t["port"],
                "portid": t["portid"],
                "rec": rec,
                "type": t["type"],
                "gen": t["gen"],
                "speed": t["speed"],
                "serial_rc": rc,
                "save": save_path,
                "cmd": cmd,
                "mode": "inband" if inband else "serial",
            }
            row = compact_port_result(item, parsed)
            rows.append(row)

            if parsed["unsupported"]:
                logger.error("[collect] %s %s  UNSUPPORTED", board, cmd)
                fails += 1
                unsupported = True
                stop_switch = True
                break
            if not parsed["lanes"]:
                why = "no lane table / summary"
                if parsed.get("env_error"):
                    why = "MEP/env error in rxm output (link state / raw length)"
                logger.error(
                    "[collect] %s %s  NO_DATA rc=%s "
                    "(eligible Gen%s UP — %s)",
                    board, cmd, rc, t.get("gen") or "?", why,
                )
                fails += 1
                time.sleep(1.5)
                continue
            n_pass = parsed["pass_count"]
            n_fail = parsed["fail_count"]
            n_all = n_pass + n_fail
            status = "FAIL" if (n_fail > 0 or rc != 0) else "PASS"
            if status == "FAIL":
                fails += 1
            logger.info(
                "[collect] %s %s  %s  (%s/%s lanes)",
                board, cmd, status, n_pass, n_all,
            )
            time.sleep(1.5)  # 同 tty / 同 diag 连续采样间隔
        if stop_switch:
            break
    return rows, fails, unsupported


def run_on_dut(args: argparse.Namespace, logger: logging.Logger) -> int:
    out_dir = getattr(args, "run_dir", None) or prepare_run_dir(args.output)
    args.run_dir = out_dir
    os.makedirs(os.path.join(out_dir, "raw"), exist_ok=True)

    diag = find_diagnostics(args.diagnostics)
    log_banner(logger, "setup")
    logger.info("run_dir     %s", out_dir)
    logger.info("diagnostics %s", diag)
    serial_py, map_py = ensure_support_scripts(logger)

    locked = False
    if not args.no_lock_gpu:
        locked = lock_nvidia_clocks(logger)

    try:
        switches = list_switches(diag, logger=logger)
        if not switches:
            logger.error("diagnostics --list 无 switch（含 port all 探测）")
            return 2
        log_banner(logger, "inventory")
        for sw in switches:
            logger.info(
                "switch idx=%s sid=%s sn=%s fw=%s",
                sw.get("index"), sw.get("switch_id"), sw.get("sn"), sw.get("fw"),
            )

        uart_payload: Dict[str, Any] = {}
        use_inband = not serial_ports_present()
        if use_inband:
            logger.info("无串口设备，lane margin 使用带内 rxm")
        else:
            try:
                uart_payload = resolve_uart_map(diag, logger, map_py)
            except Exception as e:
                logger.warning("UART 映射失败，改用带内 rxm: %s", e)
                uart_payload = {}
            by_sid = {
                str(k): v
                for k, v in (uart_payload.get("by_switch_id") or {}).items()
                if v
            }
            ok_probes = [
                p for p in (uart_payload.get("probes") or [])
                if p.get("ok") and p.get("port")
            ]
            if not by_sid and not ok_probes:
                use_inband = True
                logger.info("UART 映射为空，lane margin 使用带内 rxm")
            else:
                for sid, tty in sorted(
                    by_sid.items(),
                    key=lambda x: int(x[0]) if str(x[0]).isdigit() else str(x[0]),
                ):
                    logger.info("uart sw-%s -> %s (legacy sid first-win)", sid, tty)
                for p in ok_probes:
                    logger.info(
                        "uart probe %s ok sid=%s sn=%s fw=%s",
                        p.get("port"), p.get("switch_id"),
                        p.get("sn") or "-", p.get("fw") or "-",
                    )

        summary: Dict[str, Any] = {
            "host": os.uname().nodename if hasattr(os, "uname") else "",
            "diag": diag,
            "min_gen": args.min_gen,
            "rec": list(args.rec) if args.rec else None,
            "rec_usp": int(args.rec_usp),
            "rec_dsp": int(args.rec_dsp),
            "parallel": args.parallel,  # None=auto；落地前再写成实际值
            "mode": "inband" if use_inband else "serial",
            "run_dir": out_dir,
            "switches": [],
        }

        # 身份（switch/station/port/type）用当次 port_bdf.json。速率和 UP/DOWN 仍读现场 port all。
        # 本脚本会单独拷到 DUT 执行，这里不依赖控制器上的 comm 包。
        frozen_payload = None
        snap = str(getattr(args, "port_bdf_json", "") or "").strip()
        if snap:
            try:
                frozen_payload = _read_port_bdf(snap)
                if frozen_payload is None:
                    raise ValueError("not a json object")
                logger.info("port↔bdf identity from %s", snap)
            except Exception as e:
                logger.warning("port_bdf snapshot unreadable (%s); use live port all", e)
                frozen_payload = None

        # diagnostics 非并发安全：先串行建图，再按「不同 UART」并发跑 lm
        jobs: List[Dict[str, Any]] = []
        overall_fail = 0
        sid_counts = Counter(str(sw["switch_id"]) for sw in switches)
        used_uarts = set()  # type: set
        for sw in switches:
            idx = int(sw["index"])
            sid = str(sw["switch_id"])
            uart = ""
            uart_how = ""
            if not use_inband:
                uart, uart_how = _pick_uart_for_switch(sw, uart_payload, used_uarts)
                if uart:
                    used_uarts.add(uart)
            # 同 sid 多片：MEP BDF(PCI bus) 兜底板名
            board = _board_label(sw, sid_counts)
            bdf = str(sw.get("mep_bdf") or "")
            if sid_counts[sid] > 1:
                logger.info(
                    "switch idx=%s sid=%s bdf=%s fw=%s → board=%s (sid 冲突，MEP BDF 兜底)",
                    idx, sid, bdf or "-", sw.get("fw") or "-", board,
                )
            if uart:
                logger.info("[%s] uart=%s via %s", board, uart, uart_how or "?")
            inband = use_inband or not uart
            if not use_inband and not uart:
                logger.info("Switch ID %s 无 UART，该片改用带内 rxm", sid)
                inband = True

            live_ports = get_switch_ports(diag, idx)
            ports = live_ports
            if frozen_payload is not None:
                identity = _snapshot_ports(frozen_payload, idx)
                if identity:
                    ports = _overlay_live_link(identity, live_ports)
                    logger.info(
                        "[%s] station/port/type from snapshot; speed/state from live port all",
                        board,
                    )
                else:
                    logger.warning("[%s] snapshot has no switch %s; use live port all", board, idx)
            pairs = []
            for p in ports:
                try:
                    pairs.append((int(p["stn"]), int(p["port"])))
                except (KeyError, ValueError):
                    continue
            if args.modulus in (4, 8):
                modulus = args.modulus
            else:
                modulus = modulus_for_ports(ports, pairs)
            logger.info(
                "[%s] mode=%s uart=%s modulus=%s  (Stn Port Type Speed State -> pid)",
                board, "inband" if inband else "serial", uart or "-", modulus,
            )
            types = set(x.strip() for x in args.port_types.split(",") if x.strip())
            max_gen = int(getattr(args, "max_gen", 5) or 5)
            for p in ports:
                pid = (
                    resolve_portid(int(p["port"]), modulus)
                    if str(p.get("port", "")).isdigit() else "?"
                )
                skip = port_skip_reason(
                    p, min_gen=args.min_gen, max_gen=max_gen, include_types=types,
                )
                mark = "SKIP(%s)" % skip if skip else ("pid=%s" % pid)
                logger.info(
                    "  %s %4s %-4s %-14s %-4s -> %s",
                    p.get("stn"), p.get("port"), p.get("type"),
                    p.get("speed"), p.get("state"), mark,
                )

            targets = select_targets(
                ports, modulus, args.min_gen,
                include_types=types, max_gen=max_gen,
            )
            if args.stid is not None:
                targets = [t for t in targets if t["stn"] == int(args.stid)]
            if args.port is not None:
                targets = [t for t in targets if t["port"] == int(args.port)]
            summary["switches"].append({
                "index": idx, "switch_id": sid, "uart": uart,
                "mode": "inband" if inband else "serial",
                "modulus": modulus, "ports": ports, "targets": targets,
            })
            if not targets:
                logger.warning(
                    "[%s] 无 UP+Gen%s-%s 端口可测（linkdown/非Gen4-5 已跳过）",
                    board, args.min_gen, max_gen,
                )
                continue
            jobs.append({
                "switch_id": sid,
                "uart": uart,
                "board": board,
                "targets": targets,
                "inband": inband,
                "diag": diag,
                "index": idx,
            })

        port_rows: List[Dict[str, Any]] = []
        if not jobs:
            write_reports(out_dir, summary, port_rows, logger)
            return 1 if overall_fail else 0

        # 逐片探测串口 lm：不支持则仅该 Switch 改带内（其它片仍可走串口）。
        probe_timeout = min(40, int(getattr(args, "timeout", 40) or 40))
        for j in jobs:
            if j.get("inband") or not j.get("uart") or not j.get("targets"):
                continue
            t0 = j["targets"][0]
            recs0 = recs_for_port(t0["type"], args)
            rec0 = int(recs0[0]) if recs0 else 1
            probe_path = os.path.join(
                out_dir, "raw",
                "lm_probe_idx%s_sid%s.txt" % (j.get("index"), j.get("switch_id")),
            )
            os.makedirs(os.path.dirname(probe_path), exist_ok=True)
            _rc, probe_txt = run_lm_serial(
                j["uart"], j["board"],
                int(t0["stn"]), int(t0["portid"]), rec0,
                serial_py, probe_timeout, probe_path, logger, retries=1,
            )
            if parse_lm_output(probe_txt).get("unsupported"):
                logger.warning(
                    "[%s] serial lm unsupported; this switch -> in-band rxm",
                    j.get("board"),
                )
                j["inband"] = True
                sid = str(j.get("switch_id"))
                for sw in summary.get("switches") or []:
                    if str(sw.get("switch_id")) == sid:
                        sw["mode"] = "inband"
                        break

        # 全串口 lm → 按「不同 UART」并发；同一 tty 上多 job（同 sid 双 idx）必须串行。
        # 任一片带内 rxm → 默认串行（diag 非并发安全）。--parallel / --no-parallel 可强制。
        all_uart = all(not bool(j.get("inband")) for j in jobs)
        groups: "OrderedDict[str, List[Dict[str, Any]]]" = OrderedDict()
        for j in jobs:
            groups.setdefault(_uart_group_key(j), []).append(j)
        n_uart_groups = sum(1 for k in groups if k.startswith("uart:"))
        if args.parallel is None:
            want_parallel = all_uart and n_uart_groups > 1
            auto_note = "auto=%s" % (
                "uart-parallel" if want_parallel else (
                    "same-uart-serial" if all_uart else "inband-serial"
                )
            )
        else:
            want_parallel = bool(args.parallel)
            auto_note = "forced"
            if want_parallel and not all_uart:
                logger.warning(
                    "--parallel forced while in-band rxm in use; "
                    "diagnostics is not concurrency-safe"
                )
            if want_parallel and all_uart and n_uart_groups <= 1:
                logger.warning(
                    "--parallel forced but %s job(s) share one UART; "
                    "locking serializes them",
                    len(jobs),
                )
        parallel = bool(want_parallel) and len(groups) > 1
        workers = min(len(groups), max(1, int(args.jobs))) if parallel else 1
        summary["parallel"] = parallel
        summary["mode"] = "serial" if all_uart else (
            "mixed" if any(not j.get("inband") for j in jobs) else "inband"
        )
        log_banner(
            logger,
            "lm test  switches=%s  uart_groups=%s  parallel=%s  workers=%s  mode=%s  (%s)"
            % (len(jobs), len(groups), parallel, workers, summary["mode"], auto_note),
        )

        def _run_job_group(group_jobs: List[Dict[str, Any]]):
            g_rows: List[Dict[str, Any]] = []
            g_fails = 0
            for job in group_jobs:
                rows, fails, _ = run_one_switch_lm(
                    job, args, serial_py, out_dir, logger,
                )
                g_rows.extend(rows)
                g_fails += fails
            return g_rows, g_fails

        if workers == 1:
            for group_jobs in groups.values():
                rows, fails = _run_job_group(group_jobs)
                port_rows.extend(rows)
                overall_fail += fails
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = {
                    pool.submit(_run_job_group, group_jobs): key
                    for key, group_jobs in groups.items()
                }
                by_group_rows: Dict[str, List[Dict[str, Any]]] = {}
                for fut in as_completed(futs):
                    gkey = futs[fut]
                    try:
                        rows, fails = fut.result()
                    except Exception as e:
                        logger.error("[%s] 并发异常: %s", gkey, e)
                        overall_fail += 1
                        continue
                    by_group_rows[gkey] = rows
                    overall_fail += fails
                for gkey in groups.keys():
                    port_rows.extend(by_group_rows.get(gkey) or [])

        log_banner(logger, "collect done, dump all results")
        write_reports(out_dir, summary, port_rows, logger)
        logger.info(
            "done  ports=%s  fail=%s  dir=%s",
            len(port_rows), overall_fail, out_dir,
        )
        return 1 if overall_fail else 0
    finally:
        if locked and not args.keep_gpu_lock:
            unlock_nvidia_clocks(logger)


# ---------------------------------------------------------------------------
# remote launcher
# ---------------------------------------------------------------------------

def _ssh_base(args: argparse.Namespace) -> List[str]:
    return [
        "sshpass", "-p", args.password,
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "ConnectTimeout=15",
        "%s@%s" % (args.user, args.host),
    ]


def _scp_to(args: argparse.Namespace, local: str, remote: str) -> None:
    cmd = [
        "sshpass", "-p", args.password,
        "scp",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        local, "%s@%s:%s" % (args.user, args.host, remote),
    ]
    p = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if p.returncode != 0:
        raise RuntimeError("scp failed %s -> %s: %s" % (local, remote, p.stderr))


def _pull_remote_dir(
    args: argparse.Namespace, remote_dir: str, local_dir: str, logger: logging.Logger,
) -> bool:
    """Pull remote result dir into local_dir.

    Avoid ``scp …:path/.`` — OpenSSH SFTP backend errors with
    ``unexpected filename: .``. Prefer tar-over-ssh; fall back to ``scp -O -r``.
    """
    os.makedirs(local_dir, exist_ok=True)
    remote_q = shlex.quote(remote_dir)
    tar_remote = _ssh_base(args) + [
        "tar -C %s -cf - . 2>/dev/null" % remote_q,
    ]
    try:
        ssh = subprocess.Popen(
            tar_remote, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        local = subprocess.run(
            ["tar", "-C", local_dir, "-xf", "-"],
            stdin=ssh.stdout,
            capture_output=True,
            check=False,
        )
        if ssh.stdout:
            ssh.stdout.close()
        ssh_rc = ssh.wait(timeout=120)
        err = (ssh.stderr.read().decode("utf-8", "replace") if ssh.stderr else "")
        if ssh_rc == 0 and local.returncode == 0:
            # Sanity: at least one artifact present
            if any(os.scandir(local_dir)):
                logger.info("pulled results (tar) -> %s", local_dir)
                return True
            logger.warning("pull tar ok but local dir empty: %s", local_dir)
        else:
            local_err = (
                local.stderr.decode("utf-8", "replace") if local.stderr else ""
            )
            logger.warning(
                "pull tar failed ssh_rc=%s tar_rc=%s stderr=%s",
                ssh_rc, local.returncode, (err or local_err)[:300],
            )
    except Exception as e:
        logger.warning("pull tar exception: %s", e)

    # Fallback: legacy SCP protocol (-O), copy dir then flatten basename
    parent = os.path.dirname(local_dir.rstrip("/")) or "."
    base = os.path.basename(remote_dir.rstrip("/")) or "remote_out"
    staging_parent = parent
    pull = [
        "sshpass", "-p", args.password,
        "scp", "-O", "-r",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "%s@%s:%s" % (args.user, args.host, remote_dir),
        staging_parent + "/",
    ]
    pr = subprocess.run(pull, capture_output=True, text=True, check=False)
    staged = os.path.join(staging_parent, base)
    if pr.returncode == 0 and os.path.isdir(staged):
        # Move contents into local_dir (may already be local_dir if names match)
        if os.path.abspath(staged) != os.path.abspath(local_dir):
            for name in os.listdir(staged):
                src = os.path.join(staged, name)
                dst = os.path.join(local_dir, name)
                if os.path.exists(dst):
                    if os.path.isdir(dst) and not os.path.islink(dst):
                        shutil.rmtree(dst)
                    else:
                        os.remove(dst)
                shutil.move(src, dst)
            try:
                os.rmdir(staged)
            except OSError:
                pass
        logger.info("pulled results (scp -O) -> %s", local_dir)
        return True
    logger.warning(
        "pull results failed: %s",
        ((pr.stderr or pr.stdout or "")[:400] or "scp rc=%s" % pr.returncode),
    )
    return False


def run_remote(args: argparse.Namespace, logger: logging.Logger) -> int:
    remote_dir = args.remote_dir or "/home/lane_margin_test"
    run_dir = getattr(args, "run_dir", None) or prepare_run_dir(args.output)
    args.run_dir = run_dir
    run_name = _remote_result_dirname(run_dir)
    remote_out = "%s/logs/%s" % (remote_dir.rstrip("/"), run_name)

    log_banner(logger, "remote")
    logger.info("host    %s@%s", args.user, args.host)
    logger.info("local   %s", run_dir)
    logger.info("remote  %s", remote_out)

    # 先删再建：杜绝复用旧 iter_N / 旧 run.log（summary 被覆盖、run.log 追加 → grep fail 串昨天）
    subprocess.run(
        _ssh_base(args) + [
            "rm -rf %s && mkdir -p %s %s/raw"
            % (
                shlex.quote(remote_out),
                shlex.quote("%s/logs" % remote_dir.rstrip("/")),
                shlex.quote(remote_out),
            ),
        ],
        check=False,
    )
    for name in ("serial_check.py", "resolve_uart_map.py", "lane_margin_test.py"):
        src = find_support_script(name) if name != "lane_margin_test.py" else os.path.abspath(__file__)
        if name == "lane_margin_test.py":
            _scp_to(args, src, "%s/lane_margin_test.py" % remote_dir)
        else:
            # 远端包内 + /home 各放一份，本机 --local 与兼容路径都能找到
            _scp_to(args, src, "%s/%s" % (remote_dir, name))
            _scp_to(args, src, "/home/%s" % name)
            logger.debug("uploaded %s", name)

    remote_args = [
        "python3", "%s/lane_margin_test.py" % remote_dir,
        "--local",
        "--output", remote_out,
        "--timeout", str(args.timeout),
        "--min-gen", str(args.min_gen),
        "--max-gen", str(getattr(args, "max_gen", 5) or 5),
        "--port-types", args.port_types,
        "--rec-usp", str(args.rec_usp),
        "--rec-dsp", str(args.rec_dsp),
        "--jobs", str(args.jobs),
    ]
    # None → 远端按串口/带内自动选默认；显式才透传
    if args.parallel is True:
        remote_args.append("--parallel")
    elif args.parallel is False:
        remote_args.append("--no-parallel")
    if args.rec:
        remote_args += ["--rec", *[str(r) for r in args.rec]]
    if args.diagnostics:
        remote_args += ["--diagnostics", args.diagnostics]
    if args.modulus:
        remote_args += ["--modulus", str(args.modulus)]
    if args.stid is not None:
        remote_args += ["--stid", str(args.stid)]
    if args.port is not None:
        remote_args += ["--port", str(args.port)]
    if args.no_lock_gpu:
        remote_args.append("--no-lock-gpu")
    if args.keep_gpu_lock:
        remote_args.append("--keep-gpu-lock")
    if args.timing_threshold is not None:
        remote_args += ["--timing-threshold", str(args.timing_threshold)]
    if args.voltage_threshold is not None:
        remote_args += ["--voltage-threshold", str(args.voltage_threshold)]
    snap = str(getattr(args, "port_bdf_json", "") or "").strip()
    if snap and os.path.isfile(snap):
        _scp_to(args, snap, "/home/port_bdf.json")
        remote_args += ["--port-bdf-json", "/home/port_bdf.json"]
        logger.info("uploaded port↔bdf snapshot -> /home/port_bdf.json")

    remote_cmd = " ".join(shlex.quote(a) for a in remote_args)
    logger.info("remote exec: %s", remote_cmd)
    rc = _stream_remote_cmd(args, remote_cmd, logger)

    # 把远端本次结果拉回本地同一 run 目录（勿用 scp …:path/. ）
    pulled = _pull_remote_dir(args, remote_out, run_dir, logger)
    if not pulled:
        logger.warning("results not pulled; remote still at %s", remote_out)
    logger.info("done  rc=%s  dir=%s", rc, run_dir)
    return rc


def _emit_dut_line(logger: logging.Logger, line: str) -> None:
    """Forward one DUT stdout/stderr line without nested timestamp/level."""
    text = (line or "").rstrip("\n")
    if not text:
        return
    try:
        from comm.ssh import unwrap_remote_log_line
    except ImportError:
        try:
            from ssh import unwrap_remote_log_line  # type: ignore
        except ImportError:
            unwrap_remote_log_line = None  # type: ignore
    if unwrap_remote_log_line is not None:
        text = unwrap_remote_log_line(text)
    if text:
        logger.info("[dut] %s", text)


def _stream_remote_cmd(
    args: argparse.Namespace, remote_cmd: str, logger: logging.Logger,
) -> int:
    """SSH 跑远端命令并逐行转发 stdout/stderr，避免本地只在结束时才看到进度。"""
    import select

    proc = subprocess.Popen(
        _ssh_base(args) + [remote_cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    streams = [proc.stdout, proc.stderr]
    while streams:
        try:
            ready, _, _ = select.select(streams, [], [], 1.0)
        except (ValueError, InterruptedError):
            break
        for pipe in ready:
            line = pipe.readline()
            if line == "":
                streams = [s for s in streams if s is not pipe]
                continue
            _emit_dut_line(logger, line)
        if proc.poll() is not None and not ready:
            # drain leftovers
            for pipe in list(streams):
                for line in pipe.readlines() or []:
                    _emit_dut_line(logger, line)
            break
    return int(proc.wait())


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="PCIe Switch Rx Lane Margin（有串口走 lm，无串口走带内 rxm）",
    )
    p.add_argument("--host", default=None, help="远端 DUT IP；省略且无 --local 时默认 %s" % DEFAULT_HOST)
    p.add_argument("--user", default=DEFAULT_USER)
    p.add_argument("--password", default=DEFAULT_PASSWORD)
    p.add_argument("--local", action="store_true", help="本机（DUT）直接执行，不 SSH")
    p.add_argument("--remote-dir", default="/home/lane_margin_test")
    p.add_argument(
        "--diagnostics", default="",
        help="diagnostics 二进制路径，或 reboot --tool 包名（→ /home/<pkg>/diagnostics）",
    )
    p.add_argument(
        "--timeout", type=int, default=DEFAULT_SERIAL_TIMEOUT,
        help="lm 串口超时秒（默认 %s；须覆盖 Please wait~30s + lane 表）"
        % DEFAULT_SERIAL_TIMEOUT,
    )
    p.add_argument(
        "--rec", nargs="+", type=int, default=None, choices=LM_REC_CHOICES,
        help="强制所有端口使用相同 rec；默认不设，按类型：USP=--rec-usp，DSP/Fab=--rec-dsp",
    )
    p.add_argument(
        "--rec-usp", type=int, default=6, choices=LM_REC_CHOICES,
        help="USP 端口 lm rec_num，默认 6",
    )
    p.add_argument(
        "--rec-dsp", type=int, default=1, choices=LM_REC_CHOICES,
        help="DSP/Fab 端口 lm rec_num，默认 1",
    )
    p.add_argument("--min-gen", type=int, default=MIN_GEN, help="最低协商 Gen，默认 4")
    p.add_argument(
        "--max-gen", type=int, default=5,
        help="最高协商 Gen，默认 5（仅 Gen4/Gen5 可获取 lane margin）",
    )
    p.add_argument("--modulus", type=int, choices=(4, 8), default=None, help="强制 port%%mod；默认自动推断")
    p.add_argument("--port-types", default="DSP,USP,Fab", help="参测端口类型，逗号分隔")
    p.add_argument("--stid", type=int, default=None, help="只测指定 station")
    p.add_argument("--port", type=int, default=None, help="只测指定 diagnostics port 号")
    p.add_argument("--no-lock-gpu", action="store_true", help="不锁 NVIDIA GPU 频率")
    p.add_argument("--keep-gpu-lock", action="store_true", help="结束后保持锁频")
    p.add_argument("--output", default="", help="结果目录")
    p.add_argument(
        "--port-bdf-json", default="",
        help="当次 workflow 的 port_bdf.json。station/port/type 用这份，速率和状态仍读 port all",
    )
    p.add_argument(
        "--timing-threshold", type=float, default=None,
        help="timing 0轴上下最小裕量，默认 0.10",
    )
    p.add_argument(
        "--voltage-threshold", type=float, default=None,
        help="voltage 0轴上下最小裕量，默认 30",
    )
    p.add_argument(
        "--parallel", dest="parallel", action="store_const", const=True, default=None,
        help="强制按 Switch 并发（默认：串口 lm 并发，带内 rxm 串行；片内始终串行）",
    )
    p.add_argument(
        "--no-parallel", dest="parallel", action="store_const", const=False,
        help="强制串行采集（覆盖串口默认并发）",
    )
    p.add_argument(
        "--jobs", type=int, default=4,
        help="并发时最大 Switch 数，默认 4（仅串口默认并发 / --parallel 时生效）",
    )
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    # 先判定 local/remote，远程目录名带上 DUT IP
    use_local = bool(args.local) or (
        args.host is None and os.path.exists("/dev/ttyUSB0")
    )
    if not use_local and args.host is None:
        args.host = DEFAULT_HOST

    run_dir = prepare_run_dir(
        args.output,
        host="" if use_local else (args.host or ""),
    )
    args.run_dir = run_dir
    args.output = run_dir
    logger = setup_logger(run_dir)
    logger.info("lane_margin_test  run_dir=%s", run_dir)

    # 默认：在开发机上对 175 做远端调试；DUT 上显式 --local
    if use_local:
        logger.info("mode=local")
        return run_on_dut(args, logger)

    logger.info("mode=remote host=%s", args.host)
    return run_remote(args, logger)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as e:
        sys.stderr.write("FATAL: %s\n" % e)
        sys.exit(2)
