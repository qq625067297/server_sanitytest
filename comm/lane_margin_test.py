#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PCIe Switch Rx Lane Margin 测试。

流程：
  0. 开测前检查 fabric 是否已设置；未设置时默认按 auto 先 cs set。默认 auto 且 cs get 没有可用 port 时忽略；cs set 失败仍失败
  1. diagnostics --list / port all 获取 station、port、LinkSpeed
  2. 仅测链路 UP、协商 Gen4/Gen5、且 LTSSM 当前为 L0 的端口。
     linkdown、其它 Gen、或状态机不是 L0 的口直接跳过，不跑 lm，避免空等约 30s。
     NVIDIA GPU 默认锁频后再测
  3. 有串口：resolve_uart_map 绑定 /dev/ttyUSB*；先 ``help`` 探是否有 lm，再执行
     ``lm <stid> <portid> <rec>``（无 lm 则该片改带内 rxm）
  4. 没有串口（或 UART 映射为空）：带内 ``diagnostics -i N rxm -s <stn> -p <port> -l 0xff -r <rec>``
     USP/F-USP 默认 rec=6，DSP/F-DSP/Fab 默认 rec=1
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
  python3 sanitytest.py lane_margin_main HOST USER PASS --count 5
  python3 comm/lane_margin_test.py --host 192.168.10.175 --user root --password 1
  bash scripts/run_lane_margin.sh HOST USER PASS

``--count N``：独立入口重复测 N 次（默认 1；N>1 时结果在 ``iter_1..iter_N/``）。
reboot 压测内：``--lane-margin`` 每轮自动收集（次数跟 reboot ``--count``）。
外置 ``/autotest/lane_margin_test`` 为独立副本，与本文件互不影响。
"""
from __future__ import annotations

import argparse
import datetime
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

# Lane margin 解析/判定逻辑（DUT 单文件拷贝时退回同目录顶层模块）。
try:
    from comm.lane_margin_parse import *  # noqa: F401,F403
except ImportError:
    from lane_margin_parse import *  # noqa: F401,F403

# Lane margin 结果聚合/文本渲染（已抽出；此处再导出，调用点不变）。
try:
    from comm.lane_margin_report import *  # noqa: F401,F403
except ImportError:
    from lane_margin_report import *  # noqa: F401,F403

# Lane margin 端口/链路分类（已抽出；此处再导出，调用点不变）。
try:
    from comm.lane_margin_ports import *  # noqa: F401,F403
except ImportError:
    from lane_margin_ports import *  # noqa: F401,F403
DEFAULT_HOST = "192.168.10.175"
DEFAULT_USER = "root"
DEFAULT_PASSWORD = "1"
# lm 固件常先打 “Please wait for about 30 seconds...” 再出 lane 表。
# 238 出表约 30s；211 DSP 约 60s。40s 截断时表还没出来。
DEFAULT_SERIAL_TIMEOUT = 120
# 单次 lm 的等待上限。出表并回到 cmd> 会提前结束。
# 低于 120s 时，DSP 在 Please wait 之后可能还没出表就被截断。
LM_SERIAL_MIN_TIMEOUT = 120
LM_REC_CHOICES = (1, 6)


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
    """Snapshot identity + live speed/state; append live-only ports (fabric after crosslink)."""
    try:
        from comm.port_bdf_snapshot import overlay_live_link as _shared
    except ImportError:
        try:
            from port_bdf_snapshot import overlay_live_link as _shared  # type: ignore
        except ImportError:
            _shared = None  # type: ignore
    if _shared is not None:
        out = _shared(identity_ports, live_ports)
        # Preserve lt_his_modulus from snapshot rows when present.
        mod_by = {}
        for row in identity_ports or []:
            try:
                port_n = int(row.get("port"))
                mod = int(row.get("lt_his_modulus"))
            except (TypeError, ValueError):
                continue
            if mod in (4, 8):
                mod_by[port_n] = mod
        for item in out:
            try:
                port_n = int(item.get("port"))
            except (TypeError, ValueError):
                continue
            if port_n in mod_by:
                item["lt_his_modulus"] = mod_by[port_n]
        return out
    # Minimal fallback if snapshot helper missing on DUT.
    live_by: Dict[int, dict] = {}
    for row in live_ports or []:
        try:
            live_by[int(row.get("port"))] = row
        except (TypeError, ValueError):
            continue
    out: List[Dict[str, str]] = []
    seen = set()
    for row in identity_ports or []:
        try:
            port_n = int(row.get("port"))
        except (TypeError, ValueError):
            continue
        seen.add(port_n)
        live = live_by.get(port_n) or {}
        stn = row.get("stn")
        snap_type = str(row.get("type") or "")
        live_type = str(live.get("type") or "")
        use_type = live_type if live_type.upper().startswith("F-") else snap_type
        item = {
            "stn": "" if stn is None else str(stn),
            "port": str(port_n),
            "type": use_type or live_type or snap_type,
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
    for port_n in sorted(live_by.keys()):
        if port_n in seen:
            continue
        live = live_by[port_n]
        stn = live.get("stn")
        out.append({
            "stn": "" if stn is None else str(stn),
            "port": str(port_n),
            "type": str(live.get("type") or ""),
            "speed": str(live.get("speed") or ""),
            "pbus": str(live.get("pbus") or ""),
            "state": str(live.get("state") or ""),
        })
    return out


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
    found = []
    for root in ("/home", "/opt", "/root"):
        if not os.path.isdir(root):
            continue
        for name in os.listdir(root):
            cand = os.path.join(root, name, "diagnostics")
            if name.startswith("diagnostics") and _ok(cand):
                found.append(os.path.abspath(os.path.join(root, name)))
    if found:
        try:
            from comm.tool_resolve import _score_diag_pkg
        except Exception:
            found.sort()
            return os.path.join(found[-1], "diagnostics")
        found.sort(key=_score_diag_pkg, reverse=True)
        if _score_diag_pkg(found[0]) >= 0:
            return os.path.join(found[0], "diagnostics")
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
            "switch_id": "",
            "sn": "",
            "fw": "",
            "mep_bdf": "",
            "type": "Switch",
        })
    return found


def _import_switch_list_guard():
    import importlib

    here = os.path.dirname(os.path.abspath(__file__))
    last_error = None
    for name in ("comm.switch_list_guard", "switch_list_guard"):
        try:
            return importlib.import_module(name)
        except ImportError as exc:
            last_error = exc
    for folder in (here, os.path.join(here, "comm"), os.path.dirname(here), "/home"):
        if folder and os.path.isdir(folder) and folder not in sys.path:
            sys.path.insert(0, folder)
        for name in ("comm.switch_list_guard", "switch_list_guard"):
            try:
                return importlib.import_module(name)
            except ImportError as exc:
                last_error = exc
    raise last_error or ImportError("switch_list_guard")


def list_switches(
    diag: str,
    logger: Optional[logging.Logger] = None,
    retries: int = 3,
    retry_delay: float = 5.0,
) -> List[Dict[str, str]]:
    """列 Switch；``--list`` 瞬时失败（被其它 diagnostics 占用 / not-in-link）时重试并探测。"""
    last_text = ""
    rows: List[Dict[str, str]] = []
    guard = None
    try:
        guard = _import_switch_list_guard()
    except ImportError:
        guard = None
    if guard is not None:
        def _run_list():
            rc, out, err = run_local([diag, "--list"], timeout=60, cwd=os.path.dirname(diag))
            return ((out or "") + "\n" + (err or "")).strip()

        rows = guard.collect_complete_switch_list(
            _run_list,
            parse_diagnostics_list,
            retries=retries,
            retry_delay=retry_delay,
            log=(lambda msg: logger.warning("%s", msg)) if logger else None,
        )
        if rows:
            return rows
    for attempt in range(1, max(1, int(retries)) + 1):
        if guard is not None:
            break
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
_LINK_WIDTH_RE = re.compile(
    r"((?:x\d+|-)\s*/\s*(?:x\d+|-))",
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
        wm = _LINK_WIDTH_RE.search(s)
        width = wm.group(1) if wm else ""
        ports.append({
            "stn": parts[0],
            "port": parts[1],
            "type": parts[2],
            "speed": speed,
            "width": width,
            "width_lanes": negotiated_width_lanes(width),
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


def read_port_ltssm(diag: str, index: int, port: int) -> str:
    """Read one port LTSSM. ``port`` is the diagnostics port number, not lm portid."""
    rc, out, err = run_local(
        [diag, "-i", str(index), "ltssm", "-p", str(int(port)), "-c", "1"],
        timeout=30,
        cwd=os.path.dirname(diag) or None,
    )
    text = (out or "") + "\n" + (err or "")
    if rc != 0 and not parse_ltssm_current_state(text):
        return text
    return text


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
        try:
            from comm.ensure_deps import install_python_package
        except ImportError:
            try:
                from ensure_deps import install_python_package
            except ImportError:
                install_python_package = None
        if install_python_package is not None:
            install_python_package("pyserial", timeout=60)
        else:
            # 断网时不要去 pip。有外网才用清华源，失败再 apt。
            ping_rc, _out, _err = run_shell("ping -c 1 -W 2 www.baidu.com >/dev/null 2>&1", timeout=5)
            if ping_rc == 0:
                run_shell(
                    "pip install -i https://pypi.tuna.tsinghua.edu.cn/simple pyserial >/dev/null 2>&1",
                    timeout=60,
                )
                try:
                    import serial as _serial  # type: ignore  # noqa: F401
                except ImportError:
                    run_shell("apt-get install -y python3-serial >/dev/null 2>&1", timeout=60)
        import serial  # type: ignore

    import glob as _glob

    for port in sorted(_glob.glob("/dev/ttyUSB*") + _glob.glob("/dev/ttyACM*")):
        try:
            try:
                from comm.serial_open import open_serial_timed
            except ImportError:
                from serial_open import open_serial_timed
            ser = open_serial_timed(
                lambda: serial.Serial(port, 230400, timeout=0.1, write_timeout=5),
                timeout_s=10.0,
            )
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


def probe_serial_lm_via_help(
    uart: str,
    board: str,
    serial_py: str,
    save_path: str,
    logger: logging.Logger,
    timeout: int = 12,
) -> Optional[bool]:
    """Ask Switch CLI ``help`` whether ``lm`` exists (fast vs full lm probe).

    Returns True/False/None — see ``serial_help_has_lm``.
    """
    attempt_timeout = max(8, int(timeout or 12))
    with _uart_lock(uart):
        if os.path.isfile(save_path):
            try:
                os.remove(save_path)
            except Exception:
                pass
        argv = [
            "python3", serial_py,
            "--timeout", str(int(attempt_timeout)),
            "--early-exit",
            "--save", save_path,
            uart, board, "help",
        ]
        logger.info(
            "[%s] probe serial lm via help (timeout=%ss) uart=%s",
            board, attempt_timeout, uart,
        )
        rc, out, err = run_local(argv, timeout=float(attempt_timeout) + 20)
        raw = ""
        if os.path.isfile(save_path):
            with open(save_path, "rb") as f:
                raw = f.read().decode(errors="ignore").replace("\x00", "")
        text = raw or (out + "\n" + err)
        hit = serial_help_has_lm(text)
        if hit is True:
            logger.info("[%s] help lists lm → keep serial", board)
        elif hit is False:
            logger.warning("[%s] help has no lm → in-band rxm", board)
        else:
            logger.warning(
                "[%s] help probe inconclusive rc=%s; keep serial (collect will decide)",
                board, rc,
            )
        return hit


def _serial_text_has_lane_table(text: str) -> bool:
    low = (text or "").lower()
    return "lane" in low and "timing" in low


def _read_serial_save(save_path: str, out: str, err: str) -> str:
    raw = ""
    if os.path.isfile(save_path):
        with open(save_path, "rb") as f:
            raw = f.read().decode(errors="ignore").replace("\x00", "")
    return raw or ((out or "") + "\n" + (err or ""))


def _listen_lm_serial(
    uart: str,
    board: str,
    serial_py: str,
    timeout: int,
    save_path: str,
    logger: logging.Logger,
) -> Tuple[int, str]:
    """Collect a lane table that is still being printed. Do not send ``lm`` again."""
    if os.path.isfile(save_path):
        try:
            os.remove(save_path)
        except Exception:
            pass
    argv = [
        "python3", serial_py,
        "--timeout", str(int(timeout)),
        "--early-exit",
        "--listen",
        "--save", save_path,
        uart, board,
    ]
    logger.info(
        "%s listen for in-flight lm (timeout=%ss), not resending",
        board, timeout,
    )
    rc, out, err = run_local(argv, timeout=float(timeout) + 45)
    return rc, _read_serial_save(save_path, out, err)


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
) -> Tuple[int, str]:
    """Send ``lm`` once and wait for the lane table.

    A second ``lm`` is not sent. If the reader returns before ``cmd>`` and the
    table is still missing, keep listening for the rest of the same wait.
    """
    cmd = "lm %s %s %s" % (int(stid), int(portid), int(rec))
    # 这是等待上限。lm 异步执行，结束时出现 cmd>；出表后会提前结束。
    attempt_timeout = max(LM_SERIAL_MIN_TIMEOUT, int(timeout or DEFAULT_SERIAL_TIMEOUT))
    with _uart_lock(uart):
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
            "serial lm (timeout=%ss): %s",
            attempt_timeout,
            " ".join(shlex.quote(a) for a in argv),
        )
        started = time.time()
        # 捕获 serial_check 输出，避免刷屏；细节只落 raw 文件
        rc, out, err = run_local(argv, timeout=float(attempt_timeout) + 45)
        text = _read_serial_save(save_path, out, err)
        if _serial_text_has_lane_table(text):
            return rc, text
        prompt_back = "cmd>" in text.lower()
        waited_only = "please wait" in text.lower()
        # lm 异步执行，结束时出现 cmd>。已经回到 cmd> 就不再等，也不重发。
        # 提示还没回来时，把这次测量继续听完。
        remain = int(attempt_timeout - (time.time() - started))
        if (waited_only or rc == 124) and not prompt_back and remain >= 5:
            listen_rc, listen_text = _listen_lm_serial(
                uart, board, serial_py, remain, save_path, logger,
            )
            if _serial_text_has_lane_table(listen_text):
                return listen_rc, listen_text
            rc, text = listen_rc, listen_text or text
            prompt_back = "cmd>" in text.lower()
        if not _serial_text_has_lane_table(text):
            logger.warning(
                "%s %s 无 lane 表 rc=%s%s",
                board, cmd, rc,
                " (已回到 cmd>)" if prompt_back else (
                    " (仅 Please wait)" if waited_only else ""
                ),
            )
        return rc, text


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
    wanted = {_port_kind(x) for x in include_types}
    targets = []
    for p in ports:
        kind = _port_kind(p.get("type"))
        if kind not in wanted:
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
            # F-USP→USP / F-DSP→DSP：后续 rec 与汇总按归一类型
            "type": kind,
            "speed": p.get("speed"),
            "width": p.get("width"),
            "width_lanes": p.get("width_lanes") or negotiated_width_lanes(p.get("width")),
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
                "width": t.get("width"),
                "width_lanes": t.get("width_lanes"),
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
                if diag and not inband:
                    ltssm_now = ltssm_skip_reason(
                        read_port_ltssm(diag, index, int(t["port"]))
                    )
                    if ltssm_now:
                        why = "%s; after lm %s" % (why, ltssm_now)
                    else:
                        why = "%s; after lm ltssm=L0" % why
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
            expect_lanes = t.get("width_lanes")
            # 带内 rxm 在部分固件上只回 lane0 摘要，不能按 x16 卡 lane 数。
            if inband and n_all == 1 and (parsed.get("lanes") or [{}])[0].get("lane") == 0:
                expect_lanes = None
            why = lane_result_error(parsed, expect_lanes)
            status = "FAIL" if (n_fail > 0 or rc != 0 or why) else "PASS"
            if status == "FAIL":
                fails += 1
            logger.info(
                "[collect] %s %s  %s  (%s/%s lanes)%s",
                board, cmd, status, n_pass, n_all,
                ("  " + why) if why else "",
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
            reused = False
            snap_uart = str(getattr(args, "uart_map_json", "") or "").strip()
            if snap_uart:
                try:
                    from uart_map_snapshot import (  # type: ignore
                        load_uart_map, uart_map_usable,
                    )
                except ImportError:
                    try:
                        from comm.uart_map_snapshot import load_uart_map, uart_map_usable
                    except ImportError:
                        load_uart_map = None  # type: ignore
                        uart_map_usable = lambda _p: False  # type: ignore
                if load_uart_map is not None:
                    try:
                        cand = load_uart_map(snap_uart)
                        if uart_map_usable(cand):
                            uart_payload = cand or {}
                            reused = True
                            logger.info(
                                "UART map reused from %s (skip re-probe)", snap_uart,
                            )
                        else:
                            logger.warning(
                                "UART map %s unusable; will re-probe", snap_uart,
                            )
                    except Exception as e:
                        logger.warning(
                            "UART map snapshot unreadable (%s); will re-probe", e,
                        )
            if not reused:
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

        # lm/rxm 只认当次 port all（UP/速率/类型含 F-USP/F-DSP）。
        # 不复用 port_bdf：init 快照常在 crosslink 前，会丢 fabric 口。
        snap = str(getattr(args, "port_bdf_json", "") or "").strip()
        if snap:
            logger.info(
                "ignore --port-bdf-json for target select (lm uses live port all); snap=%s",
                snap,
            )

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

            ports = get_switch_ports(diag, idx)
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
            ltssm_skip = {}
            for p in ports:
                pid = (
                    resolve_portid(int(p["port"]), modulus)
                    if str(p.get("port", "")).isdigit() else "?"
                )
                skip = port_skip_reason(
                    p, min_gen=args.min_gen, max_gen=max_gen, include_types=types,
                )
                if not skip and str(p.get("port", "")).isdigit():
                    ltssm_text = read_port_ltssm(diag, idx, int(p["port"]))
                    skip = ltssm_skip_reason(ltssm_text)
                    ltssm_skip[int(p["port"])] = skip
                    if skip == "ltssm unread":
                        overall_fail += 1
                        logger.error(
                            "[%s] port %s LTSSM 读不到，不跑 lm",
                            board, p.get("port"),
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
            kept = []
            for target in targets:
                if ltssm_skip.get(int(target["port"])):
                    continue
                kept.append(target)
            if targets and not kept:
                overall_fail += 1
                logger.error(
                    "[%s] 有 UP+Gen%s-%s 端口，但 LTSSM 都不是 L0，不跑 lm",
                    board, args.min_gen, max_gen,
                )
            targets = kept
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
                    "[%s] 无 UP+Gen%s-%s+L0 端口可测（linkdown/非Gen4-5/非L0 已跳过）",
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

        # 逐 UART 用 help 探 lm（秒级）；勿再跑完整 lm（每片可达数十秒）。
        help_by_uart: Dict[str, Optional[bool]] = {}
        for j in jobs:
            if j.get("inband") or not j.get("uart") or not j.get("targets"):
                continue
            uart = str(j.get("uart") or "")
            if uart in help_by_uart:
                hit = help_by_uart[uart]
            else:
                probe_path = os.path.join(
                    out_dir, "raw",
                    "lm_help_%s.txt" % re.sub(r"[^\w.-]+", "_", uart),
                )
                os.makedirs(os.path.dirname(probe_path), exist_ok=True)
                hit = probe_serial_lm_via_help(
                    uart, j["board"], serial_py, probe_path, logger, timeout=12,
                )
                help_by_uart[uart] = hit
            if hit is False:
                j["inband"] = True
                board = str(j.get("board") or "")
                for sw in summary.get("switches") or []:
                    if board and str(sw.get("board") or "") == board:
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

_SSH_ALIVE = [
    "-o", "ConnectTimeout=15",
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=3",
]


def _ssh_base(args: argparse.Namespace) -> List[str]:
    # ServerAlive：host 掉线约 45s 内结束 SSH，避免控制端无限 hang。
    return [
        "sshpass", "-p", args.password,
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        *_SSH_ALIVE,
        "%s@%s" % (args.user, args.host),
    ]


def _scp_to(args: argparse.Namespace, local: str, remote: str) -> None:
    cmd = [
        "sshpass", "-p", args.password,
        "scp",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        *_SSH_ALIVE,
        local, "%s@%s:%s" % (args.user, args.host, remote),
    ]
    p = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=120)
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
    ssh = None
    try:
        ssh = subprocess.Popen(
            tar_remote, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        local = subprocess.run(
            ["tar", "-C", local_dir, "-xf", "-"],
            stdin=ssh.stdout,
            capture_output=True,
            check=False,
            timeout=180,
        )
        if ssh.stdout:
            ssh.stdout.close()
        try:
            ssh_rc = ssh.wait(timeout=180)
        except subprocess.TimeoutExpired:
            ssh.kill()
            try:
                ssh.wait(timeout=5)
            except Exception:
                pass
            raise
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
        try:
            if ssh is not None and ssh.poll() is None:
                ssh.kill()
                try:
                    ssh.wait(timeout=5)
                except Exception:
                    pass
        except Exception:
            pass

    # Fallback: legacy SCP protocol (-O), copy dir then flatten basename
    parent = os.path.dirname(local_dir.rstrip("/")) or "."
    base = os.path.basename(remote_dir.rstrip("/")) or "remote_out"
    staging_parent = parent
    pull = [
        "sshpass", "-p", args.password,
        "scp", "-O", "-r",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        *_SSH_ALIVE,
        "%s@%s:%s" % (args.user, args.host, remote_dir),
        staging_parent + "/",
    ]
    pr = subprocess.run(pull, capture_output=True, text=True, check=False, timeout=180)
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
        timeout=60,
    )
    for name in (
        "serial_check.py", "resolve_uart_map.py", "ensure_deps.py", "serial_open.py", "uart_map_snapshot.py",
        "port_bdf_snapshot.py", "switch_list_guard.py",
        "lane_margin_test.py",
        "lane_margin_parse.py", "lane_margin_report.py", "lane_margin_ports.py",
        "crosslink_fun.py",
    ):
        src = find_support_script(name) if name != "lane_margin_test.py" else os.path.abspath(__file__)
        if name == "lane_margin_test.py":
            _scp_to(args, src, "%s/lane_margin_test.py" % remote_dir)
        else:
            # 远端包内 + /home 各放一份，本机 --local 与兼容路径都能找到
            if not src or not os.path.isfile(src):
                logger.warning("skip missing support script %s", name)
                continue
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
    crosslink = str(getattr(args, "crosslink", "") or "").strip()
    if crosslink:
        remote_args += ["--crosslink", crosslink]
    if args.no_lock_gpu:
        remote_args.append("--no-lock-gpu")
    if args.keep_gpu_lock:
        remote_args.append("--keep-gpu-lock")
    if args.timing_threshold is not None:
        remote_args += ["--timing-threshold", str(args.timing_threshold)]
    if args.voltage_threshold is not None:
        remote_args += ["--voltage-threshold", str(args.voltage_threshold)]
    # --port-bdf-json：兼容保留在 argv，但 DUT 侧选口只用 live port all，不必再上传。
    uart_snap = str(getattr(args, "uart_map_json", "") or "").strip()
    if uart_snap and os.path.isfile(uart_snap):
        _scp_to(args, uart_snap, "/home/uart_map.json")
        remote_args += ["--uart-map-json", "/home/uart_map.json"]
        logger.info("uploaded UART map snapshot -> /home/uart_map.json")

    remote_cmd = " ".join(shlex.quote(a) for a in remote_args)
    logger.info("remote exec: %s", remote_cmd)
    rc = _stream_remote_cmd(args, remote_cmd, logger)
    if not _remote_has_summary(args, remote_out):
        _wait_for_remote_summary(args, remote_out, logger)

    # 把远端本次结果拉回本地同一 run 目录（勿用 scp …:path/. ）
    pulled = _pull_remote_dir(args, remote_out, run_dir, logger)
    if not pulled:
        logger.warning("results not pulled; remote still at %s", remote_out)
    summary_path = os.path.join(run_dir, "summary.json")
    summary = {}
    if not os.path.isfile(summary_path):
        try:
            from comm.lane_margin_report import ensure_lane_margin_summary
        except ImportError:
            from lane_margin_report import ensure_lane_margin_summary  # type: ignore
        summary = ensure_lane_margin_summary(run_dir) or {}
        if os.path.isfile(summary_path):
            logger.warning(
                "summary.json missing after pull; rebuilt from raw (%s ports)",
                len(summary.get("ports") or []),
            )
        else:
            logger.error("summary.json missing and raw captures could not rebuild it")
    elif rc == 124:
        try:
            with open(summary_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                summary = loaded
        except (OSError, ValueError):
            summary = {}
    # 控制端先超时、DUT 随后写完 summary 时，用实测结果代替 rc=124。
    # 仅从 raw 重建的 summary 可能缺端口，不能据此改判。
    if rc == 124 and summary and not (
        summary.get("rebuilt_from_raw")
        or (summary.get("overview") or {}).get("rebuilt_from_raw")
    ):
        result = str(
            (summary.get("overview") or {}).get("result") or summary.get("result") or ""
        )
        if result in ("PASS", "SKIP"):
            rc = 0
        elif result == "FAIL":
            rc = 1
        if rc != 124:
            logger.warning(
                "controller wait ended before DUT summary; verdict taken from summary.json: %s",
                result,
            )
    if rc == 0 and not os.path.isfile(summary_path):
        logger.error("lane margin finished without this-run summary.json")
        rc = 1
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


def _serial_timeout_s(args: argparse.Namespace) -> int:
    try:
        requested = int(getattr(args, "timeout", DEFAULT_SERIAL_TIMEOUT) or DEFAULT_SERIAL_TIMEOUT)
    except (TypeError, ValueError):
        requested = DEFAULT_SERIAL_TIMEOUT
    return max(LM_SERIAL_MIN_TIMEOUT, requested)


def _port_stall_s(args: argparse.Namespace) -> int:
    """Longest silence still expected while one port finishes its single lm wait."""
    to = _serial_timeout_s(args)
    # One lm wait, plus a listen for the remaining window, each with local slack.
    return (to + 45) + (to + 45) + 60


def _remote_stream_timeout(args: argparse.Namespace) -> int:
    """SSH wall budget for one lane-margin round.

    Port count is not known before the run, and a later machine may have more
    ports than this one. The controller stays attached for up to a day; a host
    drop still ends earlier through ServerAlive. If this ceiling is hit while
    the DUT is still writing results, the caller waits for progress instead of
    pulling immediately.
    """
    try:
        count = max(1, int(getattr(args, "count", 1) or 1))
    except (TypeError, ValueError):
        count = 1
    return 86400 * count


def lane_margin_controller_budget(timeout: int = DEFAULT_SERIAL_TIMEOUT, count: int = 1) -> int:
    """Outer wait used by reboot: stream ceiling plus one follow-up wait."""
    args = argparse.Namespace(timeout=timeout, count=count)
    return _remote_stream_timeout(args) + 86400 + _port_stall_s(args)


def _remote_has_summary(args: argparse.Namespace, remote_out: str) -> bool:
    path = remote_out.rstrip("/") + "/summary.json"
    try:
        proc = subprocess.run(
            _ssh_base(args) + ["test -f %s" % shlex.quote(path)],
            capture_output=True, text=True, check=False, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def _remote_lane_margin_running(args: argparse.Namespace, remote_out: str) -> bool:
    needle = remote_out.rstrip("/")
    try:
        proc = subprocess.run(
            _ssh_base(args) + ["pgrep -af lane_margin_test.py || true"],
            capture_output=True, text=True, check=False, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return needle in (proc.stdout or "")


def _remote_progress_token(args: argparse.Namespace, remote_out: str) -> str:
    root = remote_out.rstrip("/")
    script = (
        "wc -c < %s/run.log 2>/dev/null || echo 0; "
        "find %s/raw -type f 2>/dev/null | wc -l"
        % (shlex.quote(root), shlex.quote(root))
    )
    try:
        proc = subprocess.run(
            _ssh_base(args) + [script],
            capture_output=True, text=True, check=False, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def _wait_for_remote_summary(
    args: argparse.Namespace, remote_out: str, logger: logging.Logger,
) -> bool:
    """Keep waiting while the DUT is still collecting and results are growing."""
    if _remote_has_summary(args, remote_out):
        return True
    if not _remote_lane_margin_running(args, remote_out):
        return False
    stall_s = _port_stall_s(args)
    logger.warning(
        "remote lane_margin still running after controller wait; "
        "waiting for summary.json while run.log or raw/ keeps growing "
        "(stall %ss)",
        stall_s,
    )
    deadline = time.time() + 86400
    last_token = _remote_progress_token(args, remote_out)
    last_change = time.time()
    while time.time() < deadline:
        time.sleep(15)
        if _remote_has_summary(args, remote_out):
            logger.info("remote summary.json ready: %s", remote_out)
            return True
        if not _remote_lane_margin_running(args, remote_out):
            return _remote_has_summary(args, remote_out)
        token = _remote_progress_token(args, remote_out)
        if token and token != last_token:
            last_token = token
            last_change = time.time()
        elif time.time() - last_change > stall_s:
            logger.error(
                "remote lane_margin made no progress for %ss; stop waiting for %s",
                stall_s, remote_out,
            )
            return _remote_has_summary(args, remote_out)
    logger.error("remote summary.json still missing: %s", remote_out)
    return _remote_has_summary(args, remote_out)


def _stream_remote_cmd(
    args: argparse.Namespace, remote_cmd: str, logger: logging.Logger,
) -> int:
    """SSH 跑远端命令并转发输出；带总超时 + ServerAlive，host 断开不会无限 hang。"""
    try:
        from comm.remote_run import stream_command
    except ImportError:
        from remote_run import stream_command  # type: ignore

    overall = _remote_stream_timeout(args)
    buf = {"line": ""}

    def emit(chunk: str) -> None:
        text = buf["line"] + (chunk or "")
        parts = text.split("\n")
        buf["line"] = parts.pop() if parts else ""
        for part in parts:
            _emit_dut_line(logger, part + "\n")

    logger.info("remote stream timeout=%ss (host drop → ServerAlive ~45s)", overall)
    try:
        rc = stream_command(_ssh_base(args) + [remote_cmd], overall, emit)
    except subprocess.TimeoutExpired:
        logger.error(
            "remote lane_margin timed out after %ss (DUT hang or host unreachable)",
            overall,
        )
        rc = 124
    if buf["line"]:
        _emit_dut_line(logger, buf["line"])
    return int(rc if rc is not None else 124)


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
        help="强制所有端口使用相同 rec；默认：USP/F-USP=--rec-usp，DSP/F-DSP/Fab=--rec-dsp",
    )
    p.add_argument(
        "--rec-usp", type=int, default=6, choices=LM_REC_CHOICES,
        help="USP/F-USP 端口 lm rec_num，默认 6",
    )
    p.add_argument(
        "--rec-dsp", type=int, default=1, choices=LM_REC_CHOICES,
        help="DSP/F-DSP/Fab 端口 lm rec_num，默认 1",
    )
    p.add_argument("--min-gen", type=int, default=MIN_GEN, help="最低协商 Gen，默认 4")
    p.add_argument(
        "--max-gen", type=int, default=5,
        help="最高协商 Gen，默认 5（仅 Gen4/Gen5 可获取 lane margin）",
    )
    p.add_argument("--modulus", type=int, choices=(4, 8), default=None, help="强制 port%%mod；默认自动推断")
    p.add_argument(
        "--port-types", default="DSP,USP,Fab",
        help="参测端口类型（逗号分隔）；F-USP 按 USP、F-DSP 按 DSP 纳入",
    )
    p.add_argument("--stid", type=int, default=None, help="只测指定 station")
    p.add_argument("--port", type=int, default=None, help="只测指定 diagnostics port 号")
    p.add_argument("--no-lock-gpu", action="store_true", help="不锁 NVIDIA GPU 频率")
    p.add_argument("--keep-gpu-lock", action="store_true", help="结束后保持锁频")
    p.add_argument("--output", default="", help="结果目录")
    p.add_argument(
        "--port-bdf-json", default="",
        help="兼容保留；lm 目标口只用当次 port all，不再按 port_bdf 身份筛选",
    )
    p.add_argument(
        "--uart-map-json", default="",
        help="当次 uart_map.json（reboot/flash 已扫口结果）；有则跳过二次 UART 探测",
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
    p.add_argument(
        "--count", type=int, default=1,
        help="重复测试次数，默认 1；>1 时结果写入 output/iter_1..iter_N/",
    )
    p.add_argument(
        "--crosslink", default="",
        help="fabric 配置：auto、crosslink.json 或六个整数。不写则默认 auto。已设置则不改；未设置时先 cs set。默认 auto 时，cs get 没有可用 port 则忽略；cs set 失败仍失败",
    )
    p.add_argument(
        "--keep-fabric", action="store_true",
        help="不检查、不配置 fabric。reboot 收集且本轮未配置 crosslink 时使用",
    )
    return p


def _normalize_count(raw: Any) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return 1
    return n if n >= 1 else 1


def _run_once(args: argparse.Namespace, logger: logging.Logger, use_local: bool) -> int:
    if use_local:
        logger.info("mode=local")
        return run_on_dut(args, logger)
    logger.info("mode=remote host=%s", args.host)
    return run_remote(args, logger)


def _write_multi_round_summary(
    parent_dir: str,
    rounds: List[Dict[str, Any]],
    logger: logging.Logger,
) -> None:
    """Parent-dir summary when ``--count`` > 1 (each round keeps its own summary.json)."""
    n_ok = sum(1 for r in rounds if int(r.get("rc") or 0) == 0)
    n_fail = len(rounds) - n_ok
    payload = {
        "count": len(rounds),
        "rounds_pass": n_ok,
        "rounds_fail": n_fail,
        "result": "PASS" if n_fail == 0 and rounds else "FAIL",
        "overview": {
            "result": "PASS" if n_fail == 0 and rounds else "FAIL",
            "rounds_total": len(rounds),
            "rounds_pass": n_ok,
            "rounds_fail": n_fail,
        },
        "rounds": rounds,
        "run_dir": parent_dir,
    }
    path = os.path.join(parent_dir, "summary.json")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        logger.info(
            "multi-round summary  pass=%s/%s  %s",
            n_ok, len(rounds), path,
        )
    except OSError as e:
        logger.warning("write multi-round summary failed: %s", e)


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    count = _normalize_count(getattr(args, "count", 1))
    args.count = count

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
    logger.info("lane_margin_test  run_dir=%s  count=%s", run_dir, count)

    try:
        from comm.crosslink_fun import ensure_fabric_before_lane_margin
    except ImportError:
        try:
            from crosslink_fun import ensure_fabric_before_lane_margin  # type: ignore
        except ImportError:
            ensure_fabric_before_lane_margin = None
    if getattr(args, "keep_fabric", False):
        logger.info("keep fabric: skip fabric check and cs set")
    elif ensure_fabric_before_lane_margin is None:
        logger.error("fabric check unavailable: crosslink_fun.py missing")
        return 2
    else:
        diag = str(getattr(args, "diagnostics", "") or "").strip()
        if use_local and not diag:
            try:
                diag = find_diagnostics("")
            except Exception as e:
                logger.error("fabric check needs diagnostics: %s", e)
                return 2
        try:
            ensure_fabric_before_lane_margin(
                logger, diag or "diagnostics", getattr(args, "crosslink", ""),
                local=use_local,
                host=None if use_local else args.host,
                username=None if use_local else args.user,
                password=None if use_local else args.password,
            )
        except Exception as e:
            logger.error("lane margin fabric check failed: %s", e)
            return 2

    # 默认 1 次：结果仍直接落在 run_dir（不套 iter_1，兼容旧路径）
    if count == 1:
        return _run_once(args, logger, use_local)

    import copy

    rounds: List[Dict[str, Any]] = []
    worst_rc = 0
    for i in range(1, count + 1):
        iter_dir = os.path.join(run_dir, "iter_%d" % i)
        os.makedirs(os.path.join(iter_dir, "raw"), exist_ok=True)
        iter_args = copy.copy(args)
        iter_args.count = 1
        iter_args.output = iter_dir
        iter_args.run_dir = iter_dir
        iter_logger = setup_logger(iter_dir)
        logger.info("===== lane_margin round %s/%s  dir=%s =====", i, count, iter_dir)
        rc = int(_run_once(iter_args, iter_logger, use_local) or 0)
        rounds.append({"iter": i, "rc": rc, "dir": iter_dir})
        if rc != 0 and worst_rc == 0:
            worst_rc = rc
        logger.info("===== lane_margin round %s/%s done rc=%s =====", i, count, rc)

    _write_multi_round_summary(run_dir, rounds, logger)
    logger.info(
        "lane_margin_test multi-round done  pass=%s/%s  worst_rc=%s  dir=%s",
        sum(1 for r in rounds if r["rc"] == 0),
        count,
        worst_rc,
        run_dir,
    )
    return worst_rc


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as e:
        sys.stderr.write("FATAL: %s\n" % e)
        sys.exit(2)
