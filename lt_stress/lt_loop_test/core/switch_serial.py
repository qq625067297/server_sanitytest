#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Switch UART：配置串口后优先用 ``lt_his`` 读 LTSSM。

对齐 ``LT_LOOP/Lib/serial_check.py`` + ``resolve_uart_map``：
  - 扫 ``/dev/ttyUSB*`` / ``/dev/ttyACM*``
  - 解锁（password 默认 sudo@2025）
  - 建图可用 ``diagnostics -uart … devinfo`` 认 Switch ID
  - 读 LTSSM：**直连 pyserial** 发 ``lt_his <station> <id>``（同 serial_check.sersend，
    不进 ``cli``、不用 diagnostics -uart 跑 lt_his）
  - station 用 ``port all`` 的 Stn；id=port%modulus+1（modulus 4 或 8）
"""

from __future__ import annotations

import glob
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

# 同一 tty 禁止并行；不同 tty（两颗 Switch 两根线）可并行。
_SERIAL_LOCKS_GUARD = threading.Lock()
_SERIAL_LOCKS: Dict[str, threading.Lock] = {}

try:
    import serial as _pyserial  # type: ignore
except ImportError:  # pragma: no cover
    _pyserial = None


def _lock_for_uart_device(dev: str) -> threading.Lock:
    try:
        key = os.path.realpath(dev) if os.path.exists(dev) else str(dev)
    except Exception:
        key = str(dev)
    with _SERIAL_LOCKS_GUARD:
        lk = _SERIAL_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _SERIAL_LOCKS[key] = lk
        return lk

BAUDRATE_DEFAULT = 230400
DEFAULT_PASSWORD = "sudo@2025"
SWITCH_ID_RE = re.compile(r"Switch\s*ID\s*:\s*(\d+)", re.I)
SN_RE = re.compile(r"^\s*SN\s*:\s*(\S+)", re.I | re.M)
DEFAULT_IDLE_SETTLE = 0.35


def port_to_station_id(port: int) -> Tuple[int, int]:
    """无 Stn 时的旧公式回退：station=port//4，id=port%4+1。"""
    p = int(port)
    return p // 4, (p % 4) + 1


def infer_lt_his_modulus(stn_ports: List[Tuple[int, int]]) -> int:
    """由 (stn, port) 列表推断站内槽位取模基数 ∈ {4, 8}。

    - 同 Stn 已出现 >4 个 port → 8（x2 八槽）
    - 同 Stn 出现 2..4 个 port → 4（x4 四槽）
    - 每站仅 1 个 port：对按 Stn 排序的站 port 相邻差求 gcd；
      g%8==0 → 8，否则 → 4
    """
    if not stn_ports:
        return 4
    by_stn: Dict[int, List[int]] = {}
    for stn, port in stn_ports:
        try:
            s, p = int(stn), int(port)
        except (TypeError, ValueError):
            continue
        by_stn.setdefault(s, []).append(p)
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


def resolve_lt_his(
    port: int,
    *,
    stn: Optional[Any] = None,
    modulus: Optional[int] = None,
    port_id: Optional[int] = None,
) -> Tuple[int, int, int]:
    """返回 (station, id, modulus)。优先用 port all 的 Stn。"""
    p = int(port)
    mod = int(modulus) if modulus in (4, 8) else None
    if stn is not None and str(stn).strip() != "":
        try:
            station = int(stn)
        except (TypeError, ValueError):
            station, idx = port_to_station_id(p)
            return station, idx, 4
        if mod is None:
            mod = 4
        idx = int(port_id) if port_id is not None else ((p % mod) + 1)
        return station, idx, mod
    station, idx = port_to_station_id(p)
    if port_id is not None:
        idx = int(port_id)
    return station, idx, mod if mod is not None else 4


def annotate_lt_his_fields(ports: List[Dict]) -> int:
    """就地写入 lt_his_station / lt_his_id / lt_his_modulus，返回本 Switch modulus。"""
    pairs: List[Tuple[int, int]] = []
    for row in ports or []:
        try:
            pairs.append((int(row["stn"]), int(row["port"])))
        except (KeyError, TypeError, ValueError):
            continue
    modulus = infer_lt_his_modulus(pairs)
    for row in ports or []:
        try:
            port_n = int(row["port"])
        except (KeyError, TypeError, ValueError):
            continue
        stn_raw = row.get("stn")
        if stn_raw is None or str(stn_raw).strip() == "":
            stn, idx = port_to_station_id(port_n)
            row["lt_his_station"] = stn
            row["lt_his_id"] = idx
            row["lt_his_modulus"] = 4
            row["lt_his_fallback"] = True
            continue
        stn, idx, mod = resolve_lt_his(port_n, stn=stn_raw, modulus=modulus)
        row["lt_his_station"] = stn
        row["lt_his_id"] = idx
        row["lt_his_modulus"] = mod
        row.pop("lt_his_fallback", None)
    return modulus


def lt_his_cmd(station: int, port_id: int) -> str:
    return "lt_his %s %s" % (int(station), int(port_id))


def normalize_uart_text(text: str) -> str:
    """串口固件常夹 ``\\x00``；去掉后再解析 ``[nn] - Name, GENx``。"""
    if not text:
        return ""
    # NUL 不是空白，会打断 ``]\\s*-`` 一类正则
    t = text.replace("\x00", "")
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    return t


def lt_his_cmd_for_port(
    port: int,
    *,
    stn: Optional[Any] = None,
    modulus: Optional[int] = None,
    port_id: Optional[int] = None,
) -> str:
    station, idx, _ = resolve_lt_his(port, stn=stn, modulus=modulus, port_id=port_id)
    return lt_his_cmd(station, idx)


def _ensure_pyserial():
    global _pyserial
    if _pyserial is not None:
        return _pyserial
    try:
        import serial as _s  # type: ignore
        _pyserial = _s
        return _pyserial
    except ImportError as e:
        raise RuntimeError(
            "未安装 pyserial（pip install -i https://pypi.tuna.tsinghua.edu.cn/simple pyserial"
            " 或 apt-get install -y python3-serial）"
        ) from e


def list_uart_candidates(extra: Optional[List[str]] = None) -> List[str]:
    found: List[str] = []
    for pat in ("/dev/ttyUSB*", "/dev/ttyACM*"):
        found.extend(sorted(glob.glob(pat)))
    for c in extra or []:
        c = str(c or "").strip()
        if c and c.lower() != "auto" and os.path.exists(c) and c not in found:
            found.append(c)
    out: List[str] = []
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


def _drain(ser, overall_timeout: float = 2.0, idle_settle: float = 0.25) -> bytes:
    deadline = time.time() + float(overall_timeout)
    chunks: List[bytes] = []
    last_rx = time.time()
    got = False
    while time.time() < deadline:
        n = getattr(ser, "in_waiting", 0) or 0
        if n > 0:
            chunks.append(ser.read(min(n, 65536)))
            last_rx = time.time()
            got = True
            continue
        if got and (time.time() - last_rx) >= idle_settle:
            break
        time.sleep(0.02)
    return b"".join(chunks)


def _prompt_seen(buf: bytes) -> bool:
    if not buf:
        return False
    text = buf.decode(errors="ignore")
    if re.search(r"(?:^|\n|\r)cmd>\s*$", text):
        return True
    tail = text[-80:]
    return "cmd>" in tail and not re.search(r"cmd>\s*\S", tail.split("cmd>")[-1])


def _read_until_idle_or_prompt(
    ser,
    overall_timeout: float,
    idle_settle: float = DEFAULT_IDLE_SETTLE,
    require_prompt: bool = False,
) -> bytes:
    deadline = time.time() + max(0.1, float(overall_timeout))
    chunks: List[bytes] = []
    last_rx = time.time()
    got_any = False
    while time.time() < deadline:
        n = getattr(ser, "in_waiting", 0) or 0
        if n > 0:
            chunks.append(ser.read(min(n, 65536)))
            last_rx = time.time()
            got_any = True
            continue
        idle_for = time.time() - last_rx
        buf = b"".join(chunks)
        if got_any and _prompt_seen(buf) and idle_for >= idle_settle:
            break
        if got_any and (not require_prompt) and idle_for >= max(idle_settle * 3, 1.0):
            break
        time.sleep(0.01)
    now = time.time()
    if now < deadline:
        end = min(now + idle_settle, deadline)
        while time.time() < end:
            n = getattr(ser, "in_waiting", 0) or 0
            if n > 0:
                chunks.append(ser.read(min(n, 65536)))
                end = min(time.time() + idle_settle, deadline)
            else:
                time.sleep(0.01)
    return b"".join(chunks)


def _open_serial_timed(factory, timeout_s=10.0):
    box = {}
    done = threading.Event()
    abandoned = threading.Event()

    def _open():
        try:
            port = factory()
        except Exception as exc:
            if not abandoned.is_set():
                box["err"] = exc
            done.set()
            return
        if abandoned.is_set():
            try:
                port.close()
            except Exception:
                pass
            return
        box["port"] = port
        done.set()

    worker = threading.Thread(target=_open, daemon=True)
    worker.start()
    if not done.wait(float(timeout_s)):
        abandoned.set()
        raise TimeoutError("serial open timed out after %ss" % timeout_s)
    if "err" in box:
        raise box["err"]
    return box.get("port")


def unlock_switch_cli(port: str, password: str = DEFAULT_PASSWORD, baud: int = BAUDRATE_DEFAULT, timeout: float = 5.0) -> str:
    pys = _ensure_pyserial()
    ser = _open_serial_timed(
        lambda: pys.Serial(port, int(baud), timeout=0.1, write_timeout=5),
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
        ser.write(b"\r")
        buf += _drain(ser, overall_timeout=1.5, idle_settle=0.2)
        return buf.decode(errors="ignore")
    finally:
        try:
            ser.close()
        except Exception:
            pass


def run_uart_devinfo(diag: Path, port: str, baud: int = BAUDRATE_DEFAULT, timeout: float = 30.0) -> Tuple[int, str]:
    cmd = [str(diag), "-uart", str(port), "-b", str(int(baud)), "devinfo"]
    p = subprocess.run(
        cmd,
        cwd=str(diag.parent),
        capture_output=True,
        text=True,
        timeout=float(timeout),
        check=False,
    )
    out = (p.stdout or "") + (("\n" + p.stderr) if p.stderr else "")
    return int(p.returncode), out


def _clean_tok(s: Optional[str]) -> Optional[str]:
    if s is None:
        return None
    return str(s).replace("\x00", "").strip() or None


def parse_devinfo(text: str) -> Tuple[Optional[int], Optional[str], Optional[str]]:
    text = (text or "").replace("\x00", "")
    sid = None
    m = SWITCH_ID_RE.search(text)
    if m:
        sid = int(m.group(1))
    sn = None
    m2 = SN_RE.search(text)
    if m2:
        sn = _clean_tok(m2.group(1))
    fw = None
    m3 = re.search(r"FW\s*Version\s*:\s*(\S+)", text, re.I)
    if m3:
        fw = _clean_tok(m3.group(1))
    return sid, sn, fw


def enrich_uart_payload(
    payload: Dict[str, Any], inventory: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Fill unique SN / MEP maps the same way as ``comm.resolve_uart_map``.

    Unique usable SN may map to MEP. All-zero or non-unique SN is skipped
    and must not be used to fill MEP.
    """
    out = dict(payload or {})
    probes = [p for p in (out.get("probes") or []) if isinstance(p, dict)]
    rows = list(inventory if inventory is not None else (out.get("inventory") or []))
    try:
        repo = Path(__file__).resolve().parents[3]
        if str(repo) not in sys.path:
            sys.path.insert(0, str(repo))
        from collections import Counter
        from comm.resolve_uart_map import (
            _norm_bdf, _norm_sn, _pci_bus_tag, _sn_usable,
        )
    except Exception:
        _norm_sn = lambda s: str(s or "").replace("\x00", "").strip()  # noqa: E731
        _norm_bdf = lambda s: str(s or "").replace("\x00", "").strip().lower()  # noqa: E731
        _sn_usable = lambda s: bool(  # noqa: E731
            _norm_sn(s).replace("0", "").replace("x", "").replace("X", "")
        )
        _pci_bus_tag = lambda s: (  # noqa: E731
            (_norm_bdf(s).split(":")[1] if _norm_bdf(s).count(":") >= 2 else "")
        )
        from collections import Counter

    probe_sn_counts = Counter(
        _norm_sn(p.get("sn"))
        for p in probes
        if p.get("ok") and _sn_usable(_norm_sn(p.get("sn")))
    )
    by_sn: Dict[str, str] = {}
    for info in probes:
        if not info.get("ok") or not info.get("port"):
            continue
        sn = _norm_sn(info.get("sn"))
        if _sn_usable(sn) and probe_sn_counts.get(sn) == 1 and sn not in by_sn:
            by_sn[sn] = str(info["port"])

    inv_sn_counts = Counter(
        _norm_sn(r.get("sn")) for r in rows
        if _sn_usable(_norm_sn(r.get("sn")))
    )
    sn_to_mep: Dict[str, str] = {}
    for row in rows:
        rsn = _norm_sn(row.get("sn"))
        rbdf = _norm_bdf(row.get("mep_bdf") or row.get("pci_addr") or "")
        if _sn_usable(rsn) and inv_sn_counts.get(rsn) == 1 and rbdf:
            sn_to_mep[rsn] = rbdf
    by_mep: Dict[str, str] = {}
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
    out["probes"] = probes
    out["by_sn"] = by_sn
    out["by_mep_bdf"] = by_mep
    if rows:
        out["inventory"] = rows
    return out


def _uart_pick_is_unique(how: str) -> bool:
    text = str(how or "")
    if not text or text in ("none", "probe-free") or "-ambiguous" in text:
        return False
    return text.startswith(("sid=", "sn=", "mep=", "fw="))


def _pick_uart_shared(sw: Dict[str, Any], payload: Dict[str, Any], used_ports: set):
    """Prefer shared helper from ``comm.resolve_uart_map``."""
    try:
        repo = Path(__file__).resolve().parents[3]
        if str(repo) not in sys.path:
            sys.path.insert(0, str(repo))
        from comm.resolve_uart_map import pick_uart_for_switch as _pick
        return _pick(sw, payload, used_ports)
    except Exception:
        # 与 resolve_uart_map 一致：SID→SN→MEP→FW；全 0 SN 跳过
        sid = str(sw.get("switch_id", "")).strip()
        if sid.isdigit():
            sid = str(int(sid))
        by_all = payload.get("by_switch_id_all") or {}
        by_id = payload.get("by_switch_id") or {}
        cands = list(by_all.get(sid) or [])
        if not cands and by_id.get(sid):
            cands = [by_id[sid]]
        unused = [p for p in cands if p and p not in used_ports]
        if len(unused) == 1:
            return unused[0], "sid=%s" % sid
        want_sn = str(sw.get("sn") or "").replace("\x00", "").strip()
        sn_ok = bool(want_sn.replace("0", "").replace("x", "").replace("X", ""))
        probes = [
            p for p in (payload.get("probes") or [])
            if p.get("ok") and p.get("port")
        ]
        pool = probes
        if len(unused) > 1:
            cand_set = set(unused)
            pool = [p for p in probes if p.get("port") in cand_set] or probes
        if sn_ok:
            hits = [
                p["port"] for p in pool
                if p["port"] not in used_ports
                and str(p.get("sn") or "").replace("\x00", "").strip() == want_sn
            ]
            if len(hits) == 1:
                return hits[0], "sn=%s" % want_sn
        want_mep = str(sw.get("mep_bdf") or sw.get("pci_addr") or "").strip().lower()
        if want_mep:
            by_mep = payload.get("by_mep_bdf") or {}
            if by_mep.get(want_mep) and by_mep[want_mep] not in used_ports:
                return by_mep[want_mep], "mep=%s" % want_mep
            hits = []
            for p in pool:
                if p["port"] in used_ports:
                    continue
                got = str(p.get("mep_bdf") or "").strip().lower()
                if got and got == want_mep:
                    hits.append(p["port"])
            if len(hits) == 1:
                return hits[0], "mep=%s" % want_mep
        want_fw = str(sw.get("fw") or sw.get("fw_version") or "").replace("\x00", "").strip()
        if want_fw:
            hits = [
                p["port"] for p in pool
                if p["port"] not in used_ports
                and str(p.get("fw") or "").replace("\x00", "").strip() == want_fw
            ]
            if len(hits) == 1:
                return hits[0], "fw=%s" % want_fw
        if unused:
            return unused[0], "sid=%s-ambiguous" % sid
        return "", "none"


class SwitchSerial:
    """UART 后端：自动识别 Switch ID↔tty，优先 ``lt_his``。"""

    def __init__(
        self,
        port: str = "",
        baud: int = BAUDRATE_DEFAULT,
        timeout_s: float = 5.0,
        by_switch: Optional[Dict[Union[int, str], str]] = None,
        password: str = DEFAULT_PASSWORD,
        logger: Optional[logging.Logger] = None,
        auto: bool = True,
    ):
        self.port = (port or "").strip()
        if self.port.lower() == "auto":
            self.port = ""
            auto = True
        self.baud = int(baud or BAUDRATE_DEFAULT)
        self.timeout_s = float(timeout_s if timeout_s is not None else 5.0)
        self.password = password or DEFAULT_PASSWORD
        self.auto = bool(auto)
        self.logger = logger
        # Switch ID -> tty（first-win）；同 sid 多口见 by_switch_id_all / uart_payload
        self.by_switch_id: Dict[int, str] = {}
        self.uart_payload: Dict[str, Any] = {}
        self._ok_ports: List[str] = []
        for k, v in (by_switch or {}).items():
            try:
                self.by_switch_id[int(k)] = str(v).strip()
            except (TypeError, ValueError):
                continue
        self._resolved = bool(self.by_switch_id)

    @property
    def enabled(self) -> bool:
        return bool(self.port or self.by_switch_id or self._ok_ports or self.auto)

    def _log(self, level: int, msg: str, *args) -> None:
        if self.logger:
            self.logger.log(level, msg, *args)

    def apply_uart_payload(self, payload: Dict[str, Any]) -> Dict[int, str]:
        """Load a reused uart_map.json payload without re-probing tty devices."""
        payload = dict(payload or {})
        if not payload.get("by_mep_bdf"):
            payload = enrich_uart_payload(payload, payload.get("inventory"))
        by_id: Dict[int, str] = {}
        for k, v in (payload.get("by_switch_id") or {}).items():
            try:
                port = str(v or "").strip()
                if port:
                    by_id[int(k)] = port
            except (TypeError, ValueError):
                continue
        self.by_switch_id = by_id
        self.uart_payload = payload
        self._ok_ports = []
        for p in payload.get("probes") or []:
            if isinstance(p, dict) and p.get("ok") and p.get("port"):
                port = str(p["port"]).strip()
                if port and port not in self._ok_ports:
                    self._ok_ports.append(port)
        if not self._ok_ports:
            for tty in by_id.values():
                if tty and tty not in self._ok_ports:
                    self._ok_ports.append(tty)
        self._resolved = bool(by_id or self._ok_ports)
        self._log(
            logging.INFO,
            "UART reuse by_switch_id=%s ports=%s",
            by_id, self._ok_ports,
        )
        return dict(by_id)

    def resolve_map(
        self,
        diag: Union[str, Path],
        *,
        candidates: Optional[List[str]] = None,
        timeout: float = 30.0,
        uart_map_json: Optional[str] = None,
        prefer_snapshot: bool = True,
    ) -> Dict[int, str]:
        """扫串口 + diagnostics -uart devinfo，填充 by_switch_id。

        参考 server_sanitytest/comm/resolve_uart_map.py。
        prefer_snapshot：同 boot 已有 uart_map.json 则复用（reboot 后快照会被清掉）。
        """
        if prefer_snapshot or uart_map_json:
            try:
                from comm.uart_map_snapshot import (
                    find_uart_map_for_reuse, load_uart_map, uart_map_usable,
                )
                snap = str(uart_map_json or "").strip() or find_uart_map_for_reuse()
                if snap:
                    data = load_uart_map(snap)
                    if uart_map_usable(data):
                        self._log(logging.INFO, "UART 复用快照: %s", snap)
                        return self.apply_uart_payload(data or {})
            except Exception as e:
                self._log(logging.WARNING, "UART 快照复用失败，改为现场探测: %s", e)

        diag_p = Path(diag)
        if not diag_p.is_file():
            raise FileNotFoundError("diagnostics 不存在: %s" % diag_p)

        extra: List[str] = []
        if self.port:
            extra.append(self.port)
        extra.extend(self.by_switch_id.values())
        if candidates:
            extra.extend(candidates)
        ports = list_uart_candidates(extra)
        if not ports:
            self._log(logging.WARNING, "UART: 未发现 ttyUSB*/ttyACM* 候选")
            return dict(self.by_switch_id)

        self._log(logging.INFO, "UART: 探测候选 %s", ports)
        probes: List[Dict[str, Any]] = []
        by_id: Dict[int, str] = dict(self.by_switch_id)
        by_id_all: Dict[str, List[str]] = {
            str(k): [v] for k, v in by_id.items() if v
        }
        by_sn: Dict[str, str] = {}
        for port in ports:
            info: Dict[str, Any] = {
                "port": port, "ok": False,
                "switch_id": None, "sn": None, "fw": None, "error": None,
            }
            try:
                unlock_switch_cli(port, password=self.password, baud=self.baud, timeout=min(8.0, timeout))
            except Exception as e:
                info["error"] = "unlock_failed: %s" % e
                probes.append(info)
                self._log(logging.WARNING, "UART unlock 失败: %s err=%s", port, e)
                continue
            try:
                rc, text = run_uart_devinfo(diag_p, port, baud=self.baud, timeout=timeout)
                sid, sn, fw = parse_devinfo(text)
                if sid is None and "password" in (text or "").lower():
                    unlock_switch_cli(port, password=self.password, baud=self.baud, timeout=min(8.0, timeout))
                    rc, text = run_uart_devinfo(diag_p, port, baud=self.baud, timeout=timeout)
                    sid, sn, fw = parse_devinfo(text)
                info["switch_id"] = sid
                info["sn"] = sn
                info["fw"] = fw
                info["rc"] = rc
                # 与 resolve_uart_map 一致：无 sid 但有 SN/FW 也算可用（选口可走 SN/FW）
                if sid is not None or sn or fw:
                    info["ok"] = True
                    if sid is None:
                        info["error"] = "switch_id_not_found"
                        info["snippet"] = (text or "")[-400:]
                        self._log(logging.WARNING, "UART %s 未解析到 Switch ID（保留 sn/fw）", port)
                    else:
                        sid_s = str(int(sid))
                        by_id_all.setdefault(sid_s, [])
                        if port not in by_id_all[sid_s]:
                            by_id_all[sid_s].append(port)
                        if int(sid) not in by_id:
                            by_id[int(sid)] = port
                            self._log(
                                logging.INFO,
                                "UART 映射: Switch ID %s -> %s (SN=%s fw=%s)",
                                sid, port, sn, fw or "-",
                            )
                        else:
                            self._log(
                                logging.INFO,
                                "UART 映射: Switch ID %s 已有 %s，保留并行口 %s (SN=%s fw=%s)",
                                sid, by_id[int(sid)], port, sn or "-", fw or "-",
                            )
                    # Unique usable SN is filled by enrich_uart_payload after probes.
                else:
                    info["error"] = "switch_id_not_found"
                    info["snippet"] = (text or "")[-400:]
                    self._log(logging.WARNING, "UART %s 未解析到 Switch ID", port)
            except subprocess.TimeoutExpired:
                info["error"] = "devinfo_timeout"
                self._log(logging.WARNING, "UART devinfo 超时: %s", port)
            except Exception as e:
                info["error"] = "devinfo_failed: %s" % e
                self._log(logging.WARNING, "UART devinfo 失败: %s err=%s", port, e)
            probes.append(info)

        self.by_switch_id = by_id
        inventory: List[Dict[str, Any]] = []
        try:
            repo = Path(__file__).resolve().parents[3]
            if str(repo) not in sys.path:
                sys.path.insert(0, str(repo))
            from comm.resolve_uart_map import collect_diag_inventory
            inventory = collect_diag_inventory(diag_p, timeout=max(30, int(timeout or 30)))
        except Exception as e:
            self._log(logging.WARNING, "UART inventory 读取失败: %s", e)
        self.uart_payload = enrich_uart_payload({
            "by_switch_id": {str(k): v for k, v in by_id.items()},
            "by_switch_id_all": by_id_all,
            "by_sn": by_sn,
            "probes": probes,
        }, inventory)
        self._ok_ports = []
        for p in probes:
            if p.get("ok") and p.get("port") and p["port"] not in self._ok_ports:
                self._ok_ports.append(p["port"])
        self._resolved = True
        if not by_id and not self._ok_ports and self.port:
            self._log(logging.WARNING, "UART: 未能按 Switch ID 映射，回退单口 %s", self.port)
        self._log(
            logging.INFO,
            "UART by_switch_id=%s by_sn=%s ports=%s",
            by_id, self.uart_payload.get("by_sn"), self._ok_ports,
        )
        return dict(by_id)

    def mapped_ports(self) -> List[str]:
        """All usable UART devices (同 sid 多口都返回，供 aer all 等扫全口)."""
        if self._ok_ports:
            return list(self._ok_ports)
        out: List[str] = []
        for tty in self.by_switch_id.values():
            t = str(tty or "").strip()
            if t and t not in out:
                out.append(t)
        port = str(self.port or "").strip()
        if port and port.lower() != "auto" and port not in out:
            out.append(port)
        return out

    def _sid_is_shared(self, switch_id: Optional[int]) -> bool:
        if switch_id is None:
            return False
        sid_s = str(int(switch_id))
        payload = self.uart_payload or {}
        cands = [p for p in (payload.get("by_switch_id_all") or {}).get(sid_s) or [] if p]
        if len(cands) > 1:
            return True
        seen = []
        for probe in payload.get("probes") or []:
            if not isinstance(probe, dict) or not probe.get("ok"):
                continue
            try:
                if int(probe.get("switch_id")) != int(switch_id):
                    continue
            except (TypeError, ValueError):
                continue
            port = str(probe.get("port") or "").strip()
            if port and port not in seen:
                seen.append(port)
        return len(seen) > 1

    def device_for_switch_id(
        self,
        switch_id: Optional[int],
        fw: Optional[str] = None,
        used_ports: Optional[set] = None,
        sn: Optional[str] = None,
        mep_bdf: Optional[str] = None,
        index: Optional[Any] = None,
    ) -> str:
        sw = {
            "switch_id": "" if switch_id is None else str(int(switch_id)),
            "fw": fw or "",
            "fw_version": fw or "",
            "sn": sn or "",
            "mep_bdf": mep_bdf or "",
            "pci_addr": mep_bdf or "",
            "index": index,
        }
        port, how = _pick_uart_shared(sw, self.uart_payload or {}, used_ports or set())
        shared = self._sid_is_shared(switch_id)
        if port and _uart_pick_is_unique(how):
            self._log(
                logging.DEBUG,
                "UART pick sid=%s sn=%s mep=%s fw=%s -> %s (%s)",
                switch_id, sn or "-", mep_bdf or "-", fw or "-", port, how,
            )
            return port
        if shared:
            # Shared SID: do not fall back to first-win by_switch_id.
            self._log(
                logging.WARNING,
                "UART sid=%s 无法唯一选口（how=%s），保持未绑定",
                switch_id, how or "none",
            )
            return ""
        if port:
            self._log(logging.DEBUG, "UART pick sid=%s fw=%s -> %s (%s)", switch_id, fw or "-", port, how)
            return port
        if switch_id is not None and int(switch_id) in self.by_switch_id:
            return self.by_switch_id[int(switch_id)]
        return self.port

    def send(
        self, cmd: str, *, switch_id: Optional[int] = None, device: str = "",
        fw: Optional[str] = None, sn: Optional[str] = None,
        mep_bdf: Optional[str] = None, index: Optional[Any] = None,
    ) -> str:
        """直连串口发命令（对齐 serial_check.sersend），不进 cli、不经 diagnostics -uart。"""
        return self.sersend(
            cmd, switch_id=switch_id, device=device, fw=fw,
            sn=sn, mep_bdf=mep_bdf, index=index,
        )

    def sersend(
        self, cmd: str, *, switch_id: Optional[int] = None, device: str = "",
        fw: Optional[str] = None, sn: Optional[str] = None,
        mep_bdf: Optional[str] = None, index: Optional[Any] = None,
    ) -> str:
        """对齐 ``LT_LOOP/Lib/serial_check.py::sersend``：

        ``\\r`` → ``{cmd}\\r`` → sleep(1) → 读到 ``cmd>``（不发 ``cli``）。
        """
        pys = _ensure_pyserial()
        dev = (device or "").strip() or self.device_for_switch_id(
            switch_id, fw=fw, sn=sn, mep_bdf=mep_bdf, index=index,
        )
        if not dev:
            raise RuntimeError("无可用 UART（未映射 Switch ID=%s 且未配置 serial_port）" % switch_id)
        if not os.path.exists(dev):
            raise RuntimeError("串口设备不存在: %s" % dev)

        # 并行测试：同 Switch 多 DSP 会抢同一 tty，必须串行；异 tty 互不阻塞
        lk = _lock_for_uart_device(dev)
        waited = False
        t0 = time.time()
        while not lk.acquire(timeout=0.5):
            if not waited:
                waited = True
                self._log(
                    logging.DEBUG,
                    "UART 等待同口串行锁: %s（并行口勿同时访问同一串口）",
                    dev,
                )
            if time.time() - t0 > 120.0:
                raise TimeoutError("UART 串行锁超时 (>120s): %s" % dev)
        try:
            if waited:
                self._log(logging.DEBUG, "UART 已获取串行锁: %s waited=%.1fs", dev, time.time() - t0)
            # serial_check: timeout=10
            ser = _open_serial_timed(
                lambda: pys.Serial(dev, self.baud, timeout=10, write_timeout=5),
                timeout_s=10.0,
            )
            try:
                try:
                    ser.reset_input_buffer()
                except Exception:
                    pass
                ser.write(b"\r")
                time.sleep(0.05)
                try:
                    ser.reset_input_buffer()
                except Exception:
                    pass
                self._log(logging.INFO, "UART [%s] %s", dev, cmd.strip())
                ser.write(("%s\r" % cmd.strip()).encode("utf-8", errors="replace"))
                # 与 serial_check 一致先等 1s，再读到 cmd>；lt_his 较长，idle 放宽
                time.sleep(1.0)
                raw = _read_until_idle_or_prompt(
                    ser,
                    overall_timeout=max(float(self.timeout_s), 10.0),
                    idle_settle=max(DEFAULT_IDLE_SETTLE, 0.5),
                    require_prompt=True,
                )
                if not raw:
                    raw = ser.read(65536) or b""
                text = normalize_uart_text((raw or b"").decode("utf-8", errors="replace"))
                self._log(logging.DEBUG, "UART RX [%s] %s bytes", dev, len(raw or b""))
                return text
            finally:
                try:
                    ser.close()
                except Exception:
                    pass
        finally:
            lk.release()

    def lt_his(
        self,
        port: int,
        *,
        switch_id: Optional[int] = None,
        device: str = "",
        station: Optional[Any] = None,
        port_id: Optional[int] = None,
        modulus: Optional[int] = None,
        fw: Optional[str] = None,
        sn: Optional[str] = None,
        mep_bdf: Optional[str] = None,
        index: Optional[Any] = None,
    ) -> str:
        # station/id 优先用 port all 查表结果；无 Stn 时回退 port//4
        stn, idx, mod = resolve_lt_his(
            port, stn=station, modulus=modulus, port_id=port_id,
        )
        cmd = lt_his_cmd(stn, idx)
        self._log(
            logging.DEBUG,
            "UART lt_his map: diag_port=%s station=%s id=%s modulus=%s sid=%s fw=%s cmd=%s",
            port, stn, idx, mod, switch_id, fw or "-", cmd,
        )
        return self.sersend(
            cmd, switch_id=switch_id, device=device, fw=fw,
            sn=sn, mep_bdf=mep_bdf, index=index,
        )
