#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Map host UART devices to Switch ID via diagnostics -uart ... devinfo.

Maps Switch ID 0..3 → uart_sw0..uart_sw3 (up to 4 ports). After each switch
reset/reboot the CLI login is cleared; first connect may need password
(default sudo@2025). Login state is on the switch — once unlocked,
subsequent diagnostics -uart sessions usually do not ask again until next reset.

选口（串口对应，级联）：
  1. SwitchID —— 能唯一判定才用
  2. SID 无法判定（缺失 / 同 sid 多口）→ 芯片 SN（全 0 / 空 / 非唯一则跳过）
  3. SN 不行 → MEP BDF（PCIAddr；禁止用非唯一 SN 反填污染）
  4. 仍不行 → FW（仅兜底；双 die 同 sid 且 SN 全 0 时靠 FW 区分，如 .238）
板名（编号）：
  - SID 唯一且可知 → ``sw-{sid}``
  - SID 相同或无法判定 → ``sw-{index}-b{bus}``（index+MEP，如 ``sw-0-b0a`` / ``sw-1-b90``），再 ``sw-i{Index}``
  - ``expand_uart_slots`` 把同 sid 多余口填进空的 uart_swN

Usage (on DUT):
  python3 resolve_uart_map.py --diag ./diagnostics
  python3 resolve_uart_map.py --diag ./diagnostics --candidates /dev/ttyUSB0,/dev/ttyUSB1,/dev/ttyUSB2,/dev/ttyUSB3
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time

def _install_pyserial() -> None:
    """DUT 单文件运行时也能装 pyserial：先探外网，再用清华源，失败则 apt。"""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (here, os.path.dirname(here)):
        if path and path not in sys.path:
            sys.path.insert(0, path)
    try:
        from comm.ensure_deps import install_python_package
    except ImportError:
        try:
            from ensure_deps import install_python_package
        except ImportError:
            install_python_package = None
    if install_python_package is not None:
        install_python_package("pyserial", timeout=120)
        return
    # 旧部署可能只拷了本文件。逻辑与 ensure_deps 保持一致。
    try:
        ping = subprocess.run(
            ["ping", "-c", "1", "-W", "2", "www.baidu.com"],
            timeout=5, check=False,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if int(ping.returncode or 0) != 0:
            return
        subprocess.run(
            [
                sys.executable, "-m", "pip", "install",
                "-i", "https://pypi.tuna.tsinghua.edu.cn/simple", "pyserial",
            ],
            timeout=120,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass
    try:
        import serial as _serial  # noqa: F401
        return
    except ImportError:
        pass
    try:
        subprocess.run(
            ["apt-get", "install", "-y", "python3-serial"],
            timeout=120, check=False,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


try:
    import serial
except ImportError:
    # pip 卡住时不能一直等。装不上就在下面 import 失败。
    _install_pyserial()
    import serial

BAUDRATE = 230400
DEFAULT_PASSWORD = "sudo@2025"
SWITCH_ID_RE = re.compile(r"Switch\s*ID\s*:\s*(\d+)", re.I)
SN_RE = re.compile(r"^\s*SN\s*:\s*(\S+)", re.I | re.M)
FW_RE = re.compile(r"FW\s*Version\s*:\s*(\S+)", re.I)


def _drain(ser, overall_timeout=2.0, idle_settle=0.25):
    deadline = time.time() + float(overall_timeout)
    chunks = []
    last_rx = time.time()
    got = False
    while time.time() < deadline:
        n = ser.in_waiting
        if n > 0:
            chunks.append(ser.read(min(n, 65536)))
            last_rx = time.time()
            got = True
            continue
        if got and (time.time() - last_rx) >= idle_settle:
            break
        time.sleep(0.02)
    return b"".join(chunks)


def unlock_switch_cli(port, password=DEFAULT_PASSWORD, timeout=5.0):
    """Open UART, send password if prompted, leave CLI logged in until next reset."""
    try:
        from comm.serial_open import open_serial_timed
    except ImportError:
        from serial_open import open_serial_timed
    ser = open_serial_timed(
        lambda: serial.Serial(port, BAUDRATE, timeout=0.1, write_timeout=5),
        timeout_s=10.0,
    )
    try:
        try:
            ser.reset_input_buffer()
        except Exception:
            pass
        ser.write(b"\r")
        buf = _drain(ser, overall_timeout=min(2.0, timeout), idle_settle=0.2)
        text = buf.decode(errors="ignore").lower()
        if "password" in text:
            ser.write((password + "\r").encode("utf-8"))
            buf += _drain(ser, overall_timeout=timeout, idle_settle=0.25)
        # Nudge prompt once more so FW session is clearly active.
        ser.write(b"\r")
        buf += _drain(ser, overall_timeout=1.5, idle_settle=0.2)
        return buf.decode(errors="ignore")
    finally:
        try:
            ser.close()
        except Exception:
            pass


def run_devinfo(diag, port, timeout=30):
    cmd = [str(diag), "-uart", str(port), "-b", str(BAUDRATE), "devinfo"]
    p = subprocess.run(
        cmd,
        cwd=os.path.dirname(os.path.abspath(str(diag))) or None,
        capture_output=True,
        text=True,
        timeout=float(timeout),
        check=False,
    )
    out = (p.stdout or "") + ("\n" + p.stderr if p.stderr else "")
    return p.returncode, out


def clean_tok(s):
    """Strip NULs/whitespace from UART/devinfo tokens (FW 常带 \\0 填充)."""
    if s is None:
        return None
    return str(s).replace("\x00", "").strip() or None


def parse_devinfo(text):
    # diagnostics UART 输出常夹杂 NUL，先清掉再解析，避免 FW key 带 \\0 对不上 --list
    text = (text or "").replace("\x00", "")
    sid = None
    m = SWITCH_ID_RE.search(text)
    if m:
        sid = int(m.group(1))
    sn = None
    m2 = SN_RE.search(text)
    if m2:
        sn = clean_tok(m2.group(1))
    fw = None
    m3 = FW_RE.search(text)
    if m3:
        fw = clean_tok(m3.group(1))
    return sid, sn, fw


def _norm_fw(s):
    return clean_tok(s) or ""


def switch_fw_from_row(sw):
    """Accept lane_margin / inventory / flash row field aliases."""
    if not isinstance(sw, dict):
        return ""
    for key in ("fw", "fw_version", "FwVersion"):
        v = _norm_fw(sw.get(key))
        if v:
            return v
    return ""


def _pci_bus_tag(mep_bdf):
    """From ``0000:0a:00.0`` / ``0a:00.0`` → ``0a``; empty if unparsable."""
    s = (mep_bdf or "").strip().lower().replace("\x00", "")
    if not s:
        return ""
    parts = s.split(":")
    if len(parts) >= 3:
        return parts[1]
    if len(parts) == 2 and "." in parts[1]:
        return parts[0]
    return ""


def _norm_sn(s):
    return clean_tok(s) or ""


def _norm_bdf(s):
    return (clean_tok(s) or "").lower()


def _sn_usable(sn):
    """Reject empty / all-zero placeholder SNs (双 die 常同填 0，不能当身份)。"""
    s = _norm_sn(sn)
    if not s:
        return False
    body = s.replace("0", "").replace("x", "").replace("X", "")
    if not body:
        return False
    return True


def _sid_key(sw):
    """Normalized SwitchID string, or empty if unknown."""
    if not isinstance(sw, dict):
        return ""
    raw = sw.get("switch_id")
    if raw is None:
        return ""
    s = str(raw).strip()
    if not s or s in ("?", "None", "none"):
        return ""
    if s.isdigit():
        return str(int(s))
    return s


def sid_ports_from_probes(payload):
    """Group successful probe ports by normalized Switch ID."""
    grouped = {}
    for probe in (payload or {}).get("probes") or []:
        if not isinstance(probe, dict) or not probe.get("ok") or not probe.get("port"):
            continue
        sid = _sid_key(probe)
        if not sid:
            continue
        ports = grouped.setdefault(sid, [])
        if probe["port"] not in ports:
            ports.append(probe["port"])
    return grouped


def ensure_switch_id_all(payload):
    """Fill ``by_switch_id_all`` from probes when a snapshot only kept first-win SID."""
    payload = payload if isinstance(payload, dict) else {}
    current = payload.get("by_switch_id_all") or {}
    if any(current.get(key) for key in current):
        return payload
    rebuilt = sid_ports_from_probes(payload)
    if rebuilt:
        payload["by_switch_id_all"] = rebuilt
    return payload


def _sid_candidates(sid, payload):
    if not sid:
        return []
    payload = ensure_switch_id_all(payload or {})
    by_id = payload.get("by_switch_id") or {}
    by_all = payload.get("by_switch_id_all") or {}
    candidates = list(by_all.get(sid) or [])
    if not candidates and by_id.get(sid):
        candidates = [by_id[sid]]
    if not candidates and sid.isdigit() and by_id.get(str(int(sid))):
        candidates = [by_id[str(int(sid))]]
    return [p for p in candidates if p]


def pick_uart_for_switch(sw, uart_payload, used_ports=None):
    """为单片选 UART：SID → SN → MEP BDF → FW（末级兜底）。

    SID/SN/FW 均须能**唯一**对应到未占用口；占位 SN（全 0）直接跳过。

    ``sw``: ``switch_id`` / ``sn`` / ``mep_bdf``（或 ``pci_addr``）/ ``fw``。
    Returns (uart_path, reason).
    """
    used_ports = used_ports if used_ports is not None else set()
    sw = sw or {}
    payload = uart_payload or {}
    probes = [
        p for p in (payload.get("probes") or [])
        if p.get("ok") and p.get("port")
    ]
    sid = _sid_key(sw)
    sid_cands = _sid_candidates(sid, payload)
    sid_unused = [p for p in sid_cands if p not in used_ports]

    # 1) SwitchID：唯一未占用口才算「能判定」
    if len(sid_unused) == 1:
        return sid_unused[0], "sid=%s" % sid

    def _unique_port(hits, reason):
        ports = []
        for port in hits:
            if port and port not in used_ports and port not in ports:
                ports.append(port)
        if len(ports) == 1:
            return ports[0], reason
        return None

    def _match_sn(pool):
        want = _norm_sn(sw.get("sn"))
        if not _sn_usable(want):
            return None
        hits = [
            p.get("port") for p in pool
            if p.get("port") and _norm_sn(p.get("sn")) == want
        ]
        return _unique_port(hits, "sn=%s" % want)

    def _match_mep(pool):
        want = _norm_bdf(sw.get("mep_bdf") or sw.get("pci_addr") or "")
        if not want:
            return None
        want_bus = _pci_bus_tag(want)
        by_mep = payload.get("by_mep_bdf") or {}
        for key in (want, want_bus):
            if key and by_mep.get(key) and by_mep[key] not in used_ports:
                return by_mep[key], "mep=%s" % key
        hits = []
        for p in pool:
            port = p.get("port")
            if not port or port in used_ports:
                continue
            got = _norm_bdf(p.get("mep_bdf") or p.get("pci_addr") or "")
            if got and got == want:
                hits.append(port)
            elif want_bus and _pci_bus_tag(got) == want_bus:
                hits.append(port)
        return _unique_port(hits, "mep=%s" % (want_bus or want))

    def _match_fw(pool):
        # 末级兜底：.238 双 die 同 sid、SN 全 0，仅 FW 不同
        want = switch_fw_from_row(sw) or _norm_fw(sw.get("fw"))
        if not want:
            return None
        hits = [
            p.get("port") for p in pool
            if p.get("port") and _norm_fw(p.get("fw")) == want
        ]
        return _unique_port(hits, "fw=%s" % want)

    # 同 sid 多口时优先在 sid 候选里消歧
    narrow = None
    if len(sid_unused) > 1:
        cand_set = set(sid_unused)
        narrow = [p for p in probes if p.get("port") in cand_set]

    pool = narrow or probes
    for matcher in (_match_sn, _match_mep, _match_fw):
        hit = matcher(pool)
        if hit:
            return hit

    # SID/SN/MEP/FW 都不能唯一判定时不猜口。猜口会把另一片的镜像或测试绑过去。
    if sid_unused:
        return "", "sid=%s-ambiguous" % sid
    return "", "none"


def expand_uart_slots(payload, max_slots=4):
    """Fill uart_sw0..N with unique ok ports (sid-aligned first, then overflow).

    同 sid 双口时 legacy first-win 只占一格；把第二口填进空 slot，
    供 reboottest serial_check 扫到两片 console。
    """
    payload = payload or {}
    by_id = payload.get("by_switch_id") or {}
    by_all = payload.get("by_switch_id_all") or {}
    slots = [None] * int(max_slots)
    for i in range(int(max_slots)):
        slots[i] = payload.get("uart_sw%d" % i) or by_id.get(str(i)) or None
    used = {p for p in slots if p}
    extras = []
    for sid in sorted(
        by_all.keys(),
        key=lambda x: int(x) if str(x).isdigit() else str(x),
    ):
        for port in by_all.get(sid) or []:
            if port and port not in used and port not in extras:
                extras.append(port)
    for p in payload.get("probes") or []:
        port = p.get("port") if p.get("ok") else None
        if port and port not in used and port not in extras:
            extras.append(port)
    for port in extras:
        placed = False
        for i in range(int(max_slots)):
            if slots[i] is None:
                slots[i] = port
                used.add(port)
                placed = True
                break
        if not placed:
            break
    return slots


def ok_uart_ports(payload):
    """Deduped list of usable UART paths from a resolve payload."""
    ports = []
    for p in (payload or {}).get("probes") or []:
        if p.get("ok") and p.get("port") and p["port"] not in ports:
            ports.append(p["port"])
    if ports:
        return ports
    for port in expand_uart_slots(payload):
        if port and port not in ports:
            ports.append(port)
    return ports


def board_label_for_switch(sw, sid_counts):
    """SID 唯一可知 → ``sw-{sid}``；SID 相同/无法判定 → ``sw-{index}-b{bus}``，再 ``sw-i{Index}``。"""
    sw = sw or {}
    sid = _sid_key(sw)
    counts = sid_counts or {}
    bus = _pci_bus_tag(str(sw.get("mep_bdf") or sw.get("pci_addr") or ""))
    idx = sw.get("index", "?")
    # SID 唯一（或 counts 未统计到时按单片）→ 直接用 sid 编号
    if sid and counts.get(sid, 1) <= 1:
        return "sw-%s" % sid
    # SID 相同或无法判定：按 Index + MEP bus（勿再用 sid 当前缀，两片都会变成 sw-0-*）
    if idx is not None and str(idx).strip() != "" and bus:
        return "sw-%s-b%s" % (idx, bus)
    if bus:
        return "sw-b%s" % bus
    if idx is not None and str(idx).strip() != "":
        return "sw-i%s" % idx
    if idx is not None and str(idx).strip() != "":
        return "sw-i%s" % idx
    return "sw-?"


def inventory_row_as_sw(row):
    """Normalize diagnostics --list / lane_margin / flash inventory row."""
    row = row or {}
    fw = row.get("fw_version") or row.get("fw") or ""
    return {
        "switch_id": str(row.get("switch_id", "")),
        "sn": row.get("sn") or "",
        "fw": fw,
        "fw_version": fw,
        "index": row.get("index"),
        "mep_bdf": row.get("pci_addr") or row.get("mep_bdf") or "",
    }


def parse_diagnostics_list_rows(text):
    """Minimal ``diagnostics --list`` parser → inventory rows."""
    rows = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("Index/") or (
            "FwVersion" in line and "SwitchID" in line
        ):
            continue
        if line.startswith("[ERROR]") or line.startswith("[WARN]"):
            continue
        parts = line.split()
        if len(parts) < 8 or not parts[0].endswith(")"):
            continue
        idx = parts[0].rstrip(")")
        if not idx.isdigit():
            continue
        rows.append({
            "index": int(idx),
            "name": parts[1],
            "switch_id": parts[2],
            "sn": parts[3],
            "fw_version": parts[4],
            "fw": parts[4],
            "nvme_name": parts[5],
            "pci_addr": parts[6].lower(),
            "mep_bdf": parts[6].lower(),
            "type": parts[7],
        })
    return rows


def collect_diag_inventory(diag, timeout=60):
    """Run ``diagnostics --list`` next to the binary; return inventory rows."""
    diag = os.path.abspath(str(diag))
    if not os.path.isfile(diag):
        return []

    def _run_list():
        p = subprocess.run(
            [diag, "--list"],
            cwd=os.path.dirname(diag) or None,
            capture_output=True,
            text=True,
            timeout=float(timeout),
            check=False,
        )
        return (p.stdout or "") + ("\n" + p.stderr if p.stderr else "")

    try:
        import importlib
        here = os.path.dirname(os.path.abspath(__file__))
        guard = None
        last_error = None
        for name in ("comm.switch_list_guard", "switch_list_guard"):
            try:
                guard = importlib.import_module(name)
                break
            except ImportError as exc:
                last_error = exc
        if guard is None:
            for folder in (here, os.path.join(os.path.dirname(here), "comm"), os.path.dirname(here), "/home"):
                if folder and os.path.isdir(folder) and folder not in sys.path:
                    sys.path.insert(0, folder)
                for name in ("comm.switch_list_guard", "switch_list_guard"):
                    try:
                        guard = importlib.import_module(name)
                        break
                    except ImportError as exc:
                        last_error = exc
                if guard is not None:
                    break
        if guard is None:
            raise last_error or ImportError("switch_list_guard")
        IncompleteSwitchList = guard.IncompleteSwitchList
        collect_complete_switch_list = guard.collect_complete_switch_list
    except Exception:
        IncompleteSwitchList = None
        collect_complete_switch_list = None
    if collect_complete_switch_list is not None:
        try:
            return collect_complete_switch_list(_run_list, parse_diagnostics_list_rows)
        except Exception as exc:
            if IncompleteSwitchList is not None and isinstance(exc, IncompleteSwitchList):
                raise
    try:
        return parse_diagnostics_list_rows(_run_list())
    except Exception:
        return []


def active_uart_boards(payload, inventory_rows=None):
    """[(uart, board_label), ...]；选口 SID→SN→MEP→FW；板名同 sid 用 ``sw-{index}-b{bus}``。"""
    from collections import Counter

    payload = payload or {}
    rows = list(inventory_rows or payload.get("inventory") or [])
    if rows:
        sid_counts = Counter(_sid_key(r) for r in rows if _sid_key(r))

        def _idx_key(r):
            try:
                return int(r.get("index"))
            except (TypeError, ValueError):
                return 10**9

        used = set()
        out = []
        for row in sorted(rows, key=_idx_key):
            sw = inventory_row_as_sw(row)
            port, _how = pick_uart_for_switch(sw, payload, used)
            if not port:
                continue
            used.add(port)
            out.append((port, board_label_for_switch(sw, sid_counts)))
        if out:
            return out

    # 无 inventory：SID 唯一仍用 sw-{sid}；同一 SID 出现多次时不用 sid 当前缀。
    slots = expand_uart_slots(payload)
    probes = [p for p in (payload.get("probes") or []) if p.get("ok") and p.get("port")]
    sid_counts = Counter(_sid_key(p) for p in probes if _sid_key(p))
    out = []
    used = set()
    for i, port in enumerate(slots):
        if not port or port in used:
            continue
        used.add(port)
        probe = None
        for item in probes:
            if item.get("port") == port:
                probe = item
                break
        sw = dict(probe or {})
        sw.setdefault("index", i)
        board = board_label_for_switch(sw, sid_counts)
        out.append((port, board))
    return out


def list_candidates(extra=None):
    found = []
    for pat in ("/dev/ttyUSB*", "/dev/ttyACM*"):
        found.extend(sorted(glob.glob(pat)))
    for c in extra or []:
        c = str(c or "").strip()
        if c and os.path.exists(c) and c not in found:
            found.append(c)
    # Prefer realpath de-dupe (by-id / by-path / ttyUSB aliases).
    out = []
    seen = set()
    for p in found:
        try:
            key = os.path.realpath(p)
        except Exception:
            key = p
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def probe_port(diag, port, password=DEFAULT_PASSWORD, timeout=30):
    info = {
        "port": port, "ok": False,
        "switch_id": None, "sn": None, "fw": None, "error": None,
    }
    try:
        unlock_switch_cli(port, password=password, timeout=min(8.0, float(timeout)))
    except Exception as e:
        info["error"] = "unlock_failed: %s" % e
        return info
    try:
        rc, text = run_devinfo(diag, port, timeout=timeout)
        sid, sn, fw = parse_devinfo(text)
        # If still password-gated, unlock again and retry once.
        if sid is None and "password" in (text or "").lower():
            unlock_switch_cli(port, password=password, timeout=min(8.0, float(timeout)))
            rc, text = run_devinfo(diag, port, timeout=timeout)
            sid, sn, fw = parse_devinfo(text)
        info["switch_id"] = sid
        info["sn"] = sn
        info["fw"] = fw
        info["rc"] = rc
        # SID 缺失时仍可用 SN 做串口对应，故有 SN 也算 probe 可用
        if sid is not None or sn:
            info["ok"] = True
            if sid is None:
                info["error"] = "switch_id_not_found"
                info["snippet"] = (text or "")[-400:]
        else:
            info["error"] = "switch_id_not_found"
            info["snippet"] = (text or "")[-400:]
    except subprocess.TimeoutExpired:
        info["error"] = "devinfo_timeout"
    except Exception as e:
        info["error"] = "devinfo_failed: %s" % e
    return info


def main():
    ap = argparse.ArgumentParser(description="Resolve UART <-> Switch ID map")
    ap.add_argument("--diag", required=True, help="path to diagnostics binary")
    ap.add_argument(
        "--candidates",
        default="",
        help="comma-separated UART paths; default: scan /dev/ttyUSB* /dev/ttyACM*",
    )
    ap.add_argument("--password", default=DEFAULT_PASSWORD)
    ap.add_argument("--timeout", type=int, default=30)
    args = ap.parse_args()

    diag = os.path.abspath(args.diag)
    if not os.path.isfile(diag) or not os.access(diag, os.X_OK):
        print(json.dumps({"error": "diagnostics_missing", "diag": diag}))
        return 2

    extra = [x.strip() for x in str(args.candidates).split(",") if x.strip()]
    ports = list_candidates(extra)
    probes = []
    by_id = {}
    by_id_all = {}
    by_sn = {}
    for port in ports:
        info = probe_port(diag, port, password=args.password, timeout=args.timeout)
        probes.append(info)
        if not info.get("ok"):
            continue
        if info.get("switch_id") is not None:
            sid = str(int(info["switch_id"]))
            by_id_all.setdefault(sid, [])
            if info["port"] not in by_id_all[sid]:
                by_id_all[sid].append(info["port"])
            # First win for legacy uart_swN / by_switch_id (单 sid 多口时不够用).
            if sid not in by_id:
                by_id[sid] = info["port"]
        sn = _norm_sn(info.get("sn"))
        if _sn_usable(sn) and sn not in by_sn:
            by_sn[sn] = info["port"]

    inventory = collect_diag_inventory(diag, timeout=max(30, int(args.timeout or 30)))
    # 仅当 SN 在 inventory 中唯一时，才用 SN→MEP 给 probe 补 mep_bdf（防全 0 SN 污染）
    from collections import Counter
    inv_sn_counts = Counter(
        _norm_sn(r.get("sn")) for r in inventory
        if _sn_usable(_norm_sn(r.get("sn")))
    )
    sn_to_mep = {}
    for row in inventory:
        rsn = _norm_sn(row.get("sn"))
        rbdf = _norm_bdf(row.get("mep_bdf") or row.get("pci_addr") or "")
        if _sn_usable(rsn) and inv_sn_counts.get(rsn) == 1 and rbdf:
            sn_to_mep[rsn] = rbdf
    by_mep = {}
    for info in probes:
        if not info.get("ok"):
            continue
        if not info.get("mep_bdf"):
            rsn = _norm_sn(info.get("sn"))
            if rsn in sn_to_mep:
                info["mep_bdf"] = sn_to_mep[rsn]
        mb = _norm_bdf(info.get("mep_bdf") or "")
        if not mb:
            continue
        if mb not in by_mep:
            by_mep[mb] = info["port"]
        bus = _pci_bus_tag(mb)
        if bus and bus not in by_mep:
            by_mep[bus] = info["port"]

    payload = {
        "diag": diag,
        "candidates": ports,
        "by_switch_id": by_id,
        # 同 SwitchID 多片时保留全部口；选口 SID→SN→MEP
        "by_switch_id_all": by_id_all,
        "by_sn": by_sn,
        "by_mep_bdf": by_mep,
        "probes": probes,
        "inventory": inventory,
    }
    # uart_swN：sid 对齐 + 溢出填空（双片同 sid=0 时两口都进 slot）
    slots = expand_uart_slots(payload, max_slots=4)
    for i, port in enumerate(slots):
        payload["uart_sw%d" % i] = port
    # 板名：sid 唯一 → sw-{sid}；冲突 → sw-{index}-b{bus} / sw-i{Index}
    payload["active_boards"] = [
        {"uart": u, "board": b} for u, b in active_uart_boards(payload, inventory)
    ]
    print(json.dumps(payload, ensure_ascii=False))
    if by_id or by_sn or any(slots):
        return 0
    return 3


if __name__ == "__main__":
    sys.exit(main())
