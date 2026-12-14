#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Switch diagnostics helpers: Port <-> BDF map + LTSSM dump.

Uses:
  ./diagnostics -i <idx> port all / port <N>   -> Prim/Sec bus
  PCI bridge PRIMARY/SECONDARY_BUS             -> Port BDF
  ./diagnostics -i <idx> ltssm -p <port> -c 1  -> LTSSM history
  ./diagnostics -i <idx> fwlog cur             -> 固件 log（失败时保存）
  UART lt_his <station> <id>                   -> 优先串口读 LTSSM（与 MEP 共存）
      station=port all 的 Stn；id=port%modulus+1（modulus 按站间距自动 4/8）

IMPORTANT: the diagnostics CLI is NOT concurrency-safe. Concurrent `port <N>`
queries mix Prim/Sec output and map many ports to one BDF. Port/switch
diagnostics calls are serialized; setpci/lspci may still run in parallel.

Default diagnostics: comm/tools/<lab_config diagnostics_tools>.zip
(auto-extract to lt_loop_test/.cache/diagnostics_tool/<包名>/).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

_DIAG_LOCK = threading.Lock()


def _package_dir() -> Path:
    """lt_loop_test/ directory (parent of core/)."""
    return Path(__file__).resolve().parent.parent


def _shared_diag_zips() -> List[Path]:
    """Zip from comm/tools, same lookup as mixed_stress / multi_stress."""
    try:
        from lt_stress.diag_resolve import diagnostics_zip_candidates
        return list(diagnostics_zip_candidates())
    except Exception:
        pass
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        from diag_resolve import diagnostics_zip_candidates  # type: ignore
        return list(diagnostics_zip_candidates())
    except Exception:
        pass
    reboot = Path(__file__).resolve().parents[3]
    if str(reboot) not in sys.path:
        sys.path.insert(0, str(reboot))
    from lt_stress.diag_resolve import diagnostics_zip_candidates
    return list(diagnostics_zip_candidates())


def _default_diag_zip_candidates() -> List[Path]:
    try:
        return _shared_diag_zips()
    except Exception:
        return []


def _extract_diagnostics_zip(zip_path: Path, extract_base: Path) -> Path:
    """Extract zip once; return path to diagnostics executable."""
    zip_path = zip_path.expanduser().resolve()
    if not zip_path.is_file():
        raise FileNotFoundError("diagnostics zip not found: %s" % zip_path)
    extract_base.mkdir(parents=True, exist_ok=True)

    root_dir: Optional[Path] = None
    with zipfile.ZipFile(zip_path, "r") as zf:
        top_levels: List[str] = []
        for name in zf.namelist():
            if not name or name.endswith("/"):
                continue
            top = name.split("/", 1)[0]
            if top and top not in top_levels:
                top_levels.append(top)
        if len(top_levels) == 1:
            root_dir = extract_base / top_levels[0]
        if root_dir is None or not (root_dir / "diagnostics").is_file():
            zf.extractall(extract_base)

    if root_dir is None:
        entries = [d for d in extract_base.iterdir() if d.is_dir()]
        if len(entries) == 1:
            root_dir = entries[0]
        else:
            # prefer dir matching zip stem
            stem = zip_path.stem
            for d in entries:
                if d.name == stem:
                    root_dir = d
                    break
    if root_dir is None:
        raise RuntimeError("无法定位 diagnostics 解压目录: %s" % extract_base)

    diagnostics = root_dir / "diagnostics"
    if not diagnostics.is_file():
        hits = sorted(root_dir.rglob("diagnostics"))
        if not hits:
            raise RuntimeError("解压后未找到 diagnostics: %s" % root_dir)
        diagnostics = hits[0]
    try:
        mode = diagnostics.stat().st_mode
        if (mode & 0o111) == 0:
            os.chmod(diagnostics, mode | 0o111)
    except Exception:
        pass
    return diagnostics.resolve()


def ensure_default_diagnostics() -> Path:
    """Extract the shared comm/tools zip when DIAG_HOME is not set."""
    zips = [z for z in _default_diag_zip_candidates() if z.is_file()]
    if not zips:
        raise FileNotFoundError(
            "未找到 diagnostics zip。请把包放到 comm/tools/，"
            "包名写在 comm/config/lab_config.yaml 的 diagnostics_tools"
        )
    z = zips[0]
    cache = _package_dir() / ".cache" / "diagnostics_tool" / z.stem
    if cache.is_dir():
        for p in sorted(cache.glob("*/diagnostics")):
            if p.is_file() and os.access(p, os.X_OK):
                return p.resolve()
        for p in sorted(cache.rglob("diagnostics")):
            if p.is_file() and os.access(p, os.X_OK):
                return p.resolve()
    try:
        return _extract_diagnostics_zip(z, cache)
    except Exception as e:
        raise FileNotFoundError(
            "默认 diagnostics zip 解压失败: %s (%s)" % (z.name, e)
        )


def _import_diag_resolve():
    """lt_stress.diag_resolve — works on reboot tree or DUT upload layout."""
    try:
        from lt_stress.diag_resolve import as_diag_bin, from_env_or_home  # type: ignore
        return as_diag_bin, from_env_or_home
    except Exception:
        pass
    # DUT: /home/lt_stress/lt_loop_test/core → parents[2]=/home/lt_stress
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        from diag_resolve import as_diag_bin, from_env_or_home  # type: ignore
        return as_diag_bin, from_env_or_home
    except Exception:
        pass
    # reboot: …/lt_stress/lt_loop_test/core → parents[3]=reboot
    reboot = Path(__file__).resolve().parents[3]
    if str(reboot) not in sys.path:
        sys.path.insert(0, str(reboot))
    from lt_stress.diag_resolve import as_diag_bin, from_env_or_home
    return as_diag_bin, from_env_or_home


def find_diagnostics(explicit: str = "") -> Path:
    """Locate diagnostics binary.

    Accepts absolute path to the binary, package dir, short name
    (``diagnostics`` / ``diagnostics_release_…``), or empty (auto search).
    Bare ``diagnostics`` is treated as auto (never cwd-relative).
    Order: explicit path → DIAGNOSTICS_BIN/DIAG_HOME → /home/<pkg> →
    bundled .cache/zip → tool_resolve → /home/diagnostics* glob.
    """
    as_diag_bin, from_env_or_home = _import_diag_resolve()
    text = (explicit or "").strip()
    if text in (".", "diagnostics"):
        text = ""

    if text and (os.sep in text or text.startswith("~") or text.startswith(".")):
        hit = as_diag_bin(Path(text))
        if hit:
            return hit
        raise FileNotFoundError("diagnostics not found: %s" % text)

    hit = from_env_or_home()
    if hit:
        return hit

    if text:
        for cand in (
            Path("/home") / text / "diagnostics",
            Path("/home") / text,
            Path("/opt") / text / "diagnostics",
            Path("/opt") / text,
        ):
            hit = as_diag_bin(cand)
            if hit:
                return hit

    try:
        return ensure_default_diagnostics()
    except FileNotFoundError:
        pass

    try:
        root = Path(__file__).resolve().parents[3]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from comm.tool_resolve import resolve_diagnostics
        rr = resolve_diagnostics(text or "diagnostics")
        hit = as_diag_bin(Path(rr.binary))
        if hit:
            return hit
    except Exception:
        pass

    # from_env_or_home already scanned installs; re-raise clearly
    raise FileNotFoundError(
        "未找到 diagnostics；请设 DIAG_HOME=/home/<pkg> 或 --diagnostics /path/to/diagnostics，"
        "或把 zip 放到 comm/tools/ 并在 lab_config.yaml 的 diagnostics_tools 写包名"
    )


def _run(cmd: List[str], cwd: Optional[Path] = None, timeout: float = 120.0, serialize: Optional[bool] = None) -> str:
    """Run a subprocess. diagnostics argv[0] is serialized by default."""
    def _do() -> str:
        p = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        out = (p.stdout or "") + (("\n" + p.stderr) if p.stderr else "")
        if p.returncode != 0 and not out.strip():
            raise RuntimeError("cmd failed rc=%s: %s" % (p.returncode, " ".join(cmd)))
        return out

    is_diag = bool(cmd) and "diagnostics" in os.path.basename(str(cmd[0]))
    use_lock = is_diag if serialize is None else bool(serialize)
    if use_lock:
        with _DIAG_LOCK:
            return _do()
    return _do()


def _norm_bus_hex(v: str) -> str:
    v = (v or "").strip().lower().replace("0x", "")
    if not v or v == "-":
        return ""
    return "%02x" % int(v, 16)


def normalize_bdf(bdf: str) -> str:
    s = (bdf or "").strip().lower()
    if not s:
        return ""
    if s.count(":") == 1:
        s = "0000:" + s
    return s


def list_switches(diag: Path) -> List[Dict[str, str]]:
    """Parse diagnostics --list (whitespace-split; more robust than a single regex)."""
    out = _run([str(diag), "--list"], cwd=diag.parent)
    rows: List[Dict[str, str]] = []
    for raw in out.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("Index/") or ("FwVersion" in line and "SwitchID" in line):
            continue
        parts = line.split()
        if len(parts) < 8 or not parts[0].endswith(")"):
            continue
        idx = parts[0].rstrip(")")
        if not idx.isdigit():
            continue
        rows.append(
            {
                "index": idx,
                "name": parts[1],
                "switch_id": parts[2],
                "sn": parts[3],
                "fw": parts[4],
                "nvme": parts[5],
                "mep_bdf": parts[6].lower(),
                "type": parts[7],
            }
        )
    return rows


def discover_switch_indices(
    diag: Path,
    listed: Optional[List[Dict[str, str]]] = None,
    probe_max: int = 8,
) -> List[int]:
    """Union of --list indices and indices whose `port all` returns rows.

    --list can omit a switch while `-i N port all` still works.
    """
    indices: List[int] = []
    seen = set()
    for s in listed or []:
        try:
            i = int(s.get("index"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if i not in seen:
            seen.add(i)
            indices.append(i)
    for i in range(int(probe_max)):
        if i in seen:
            continue
        try:
            txt = _run([str(diag), "-i", str(i), "port", "all"], cwd=diag.parent, timeout=90.0)
            if parse_port_all(txt):
                seen.add(i)
                indices.append(i)
        except Exception:
            continue
    return indices or [0]


def log_switch_info(
    logger: logging.Logger,
    *,
    diagnostics: str = "",
    out_json: Optional[Path] = None,
) -> List[Dict[str, str]]:
    """测试前收集 diagnostics --list 并打印；失败只告警不抛出。"""
    try:
        diag = find_diagnostics(diagnostics)
    except Exception as e:
        logger.warning("收集 Switch 信息失败(找不到 diagnostics): %s", e)
        return []
    try:
        switches = list_switches(diag)
    except Exception as e:
        logger.warning("收集 Switch 信息失败(diagnostics --list): %s", e)
        return []

    logger.info("========== Switch Info (diagnostics --list) ==========")
    logger.info("diagnostics=%s", diag)
    if not switches:
        logger.warning("未发现 Switch（--list 为空）")
    else:
        logger.info("共 %s 个 Switch:", len(switches))
        for sw in switches:
            logger.info(
                "  [%s] name=%s switch_id=%s sn=%s fw=%s nvme=%s pci=%s type=%s",
                sw.get("index", ""),
                sw.get("name", ""),
                sw.get("switch_id", ""),
                sw.get("sn", ""),
                sw.get("fw", ""),
                sw.get("nvme", ""),
                sw.get("mep_bdf", ""),
                sw.get("type", ""),
            )
    logger.info("======================================================")

    if out_json is not None:
        try:
            out_json.parent.mkdir(parents=True, exist_ok=True)
            out_json.write_text(
                json.dumps({"diagnostics": str(diag), "switches": switches}, ensure_ascii=False, indent=2)
                + "\n",
                encoding="utf-8",
            )
            logger.info("Switch 信息已写入: %s", out_json)
        except Exception as e:
            logger.warning("写入 Switch 信息失败: %s", e)
    return switches


def parse_port_all(text: str) -> List[Dict[str, str]]:
    """Parse ``diagnostics -i N port all`` table rows.

    Stop at the trailing ``Host Ports`` / ``Ports`` section. Separator lines
    like ``-----`` must be *skipped*, not treated as end-of-table — otherwise
    a dashed underline under the header yields zero ports and LTSSM 未映射.
    """
    ports: List[Dict[str, str]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("Stn") or s.startswith("Type:"):
            continue
        # footer sections (not dashed underlines)
        if s.startswith("Host Ports") or s == "Ports" or s.startswith("Ports "):
            break
        # table rules / pure dash lines
        if set(s) <= {"-", "=", " "} or s.startswith("---"):
            continue
        parts = s.split()
        if len(parts) < 8 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        ports.append(
            {
                "stn": parts[0],
                "port": parts[1],
                "type": parts[2],
                "pbus": parts[-2].lower(),
                "state": parts[-1],
            }
        )
    return ports


def parse_port_detail(text: str) -> Dict[str, str]:
    info: Dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key, val = key.strip(), val.strip()
        if key == "Port Number":
            info["port"] = val
        elif key == "Station Number":
            info["stn"] = val
        elif key == "Port Type":
            info["type"] = val
        elif key == "Link Status":
            info["state"] = val
        elif key == "Link Speed":
            info["speed"] = val
        elif key == "Link Width":
            info["width"] = val
        elif key == "Primary Bus Number":
            info["primary_bus"] = val.lower().replace("0x", "")
        elif key == "Bus Configuration":
            m = re.search(
                r"Secondary Bus\s+(0x)?([0-9a-fA-F]+)\s+to\s+Subordinate Bus\s+(0x)?([0-9a-fA-F]+)",
                val,
                re.I,
            )
            if m:
                info["secondary_bus"] = m.group(2).lower()
                info["subordinate_bus"] = m.group(4).lower()
        elif key == "Phys Slot Number":
            info["phys_slot"] = val.split()[0]
        elif key == "USP Port Number":
            info["usp_port"] = val.split()[0]
    return info


def list_pci_bridges(workers: int = 16) -> List[Dict[str, str]]:
    out = _run(["bash", "-lc", "lspci -D -nn | awk '/PCI bridge|Bridge:/{print $1}'"])
    bdfs = [normalize_bdf(line.strip()) for line in out.splitlines() if line.strip()]
    bdfs = [b for b in bdfs if b]
    if not bdfs:
        return []

    def _one(bdf: str) -> Optional[Dict[str, str]]:
        try:
            prim = _run(["setpci", "-s", bdf, "PRIMARY_BUS.b"]).strip()
            sec = _run(["setpci", "-s", bdf, "SECONDARY_BUS.b"]).strip()
            sub = _run(["setpci", "-s", bdf, "SUBORDINATE_BUS.b"]).strip()
        except Exception:
            try:
                prim = _run(["setpci", "-s", bdf, "18.b"]).strip()
                sec = _run(["setpci", "-s", bdf, "19.b"]).strip()
                sub = _run(["setpci", "-s", bdf, "1a.b"]).strip()
            except Exception:
                return None
        return {
            "bdf": bdf,
            "primary_bus": _norm_bus_hex(prim),
            "secondary_bus": _norm_bus_hex(sec),
            "subordinate_bus": _norm_bus_hex(sub),
        }

    bridges: List[Dict[str, str]] = []
    workers = max(1, min(int(workers), len(bdfs)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for fut in as_completed([ex.submit(_one, b) for b in bdfs]):
            row = fut.result()
            if row:
                bridges.append(row)
    bridges.sort(key=lambda x: x["bdf"])
    return bridges


class PciSnapshot:
    """One lspci -D snapshot: bus→devices + BDF descriptions (avoid N×lspci)."""

    def __init__(self) -> None:
        self._by_bdf: Dict[str, str] = {}
        self._by_bus: Dict[str, List[str]] = {}
        self._load()

    def _load(self) -> None:
        try:
            out = _run(["lspci", "-D"])
        except Exception:
            out = ""
        for line in out.splitlines():
            m = re.match(
                r"^(0000:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])\s+(.*)$",
                line,
            )
            if not m:
                continue
            bdf = m.group(1).lower()
            desc = m.group(2).strip()
            self._by_bdf[bdf] = desc
            bus = bdf.split(":")[1]
            self._by_bus.setdefault(bus, []).append(bdf)
        for bus in self._by_bus:
            self._by_bus[bus] = sorted(self._by_bus[bus])

    def devices_on_bus(self, bus_hex: str) -> List[str]:
        bus = _norm_bus_hex(bus_hex)
        if not bus:
            return []
        return list(self._by_bus.get(bus) or [])

    def describe(self, bdf: str) -> str:
        return self._by_bdf.get(normalize_bdf(bdf), "")


def list_devices_on_bus(bus_hex: str, pci: Optional[PciSnapshot] = None) -> List[str]:
    if pci is not None:
        return pci.devices_on_bus(bus_hex)
    return PciSnapshot().devices_on_bus(bus_hex)


def describe_bdf(bdf: str, pci: Optional[PciSnapshot] = None) -> str:
    if pci is not None:
        return pci.describe(bdf)
    try:
        out = _run(["lspci", "-D", "-s", bdf])
        line = out.strip().splitlines()[0] if out.strip() else bdf
        return re.sub(r"^0000:[0-9a-fA-F:.]+\s+", "", line).strip() or line
    except Exception:
        return ""


def match_bridge(
    bridges: List[Dict[str, str]], primary: str, secondary: str
) -> Optional[Dict[str, str]]:
    prim = _norm_bus_hex(primary)
    sec = _norm_bus_hex(secondary)
    if not prim or not sec:
        return None
    hits = [b for b in bridges if b["primary_bus"] == prim and b["secondary_bus"] == sec]
    if not hits:
        return None
    for b in hits:
        if b["bdf"].split(":")[1] == prim:
            return b
    return hits[0]


def ltssm_cmd(diag: Path, switch_index: int, port: int,
              interval_ms: Optional[int] = None, count: Optional[int] = 1) -> str:
    """Build ltssm cmdline. Always pass -c (tool default is 16; -c 1 is enough for history).

    Prefixed with `cd <diag_dir> &&` so copying the command avoids picking up
    unrelated CWD config.json (e.g. under lt_loop_test/).
    """
    c = 1 if count is None else int(count)
    parts = ["./diagnostics", "-i", str(switch_index), "ltssm", "-p", str(port), "-c", str(c)]
    if interval_ms is not None:
        parts += ["-t", str(int(interval_ms))]
    return "cd %s && %s" % (diag.parent, " ".join(parts))


def run_ltssm(
    diag: Path,
    switch_index: int,
    port: int,
    interval_ms: Optional[int] = None,
    count: Optional[int] = 1,
    timeout: float = 120.0,
) -> str:
    """Dump LTSSM once by default (-c 1). Always runs with cwd=diagnostics 目录."""
    c = 1 if count is None else int(count)
    cmd = [str(diag), "-i", str(switch_index), "ltssm", "-p", str(port), "-c", str(c)]
    if interval_ms is not None:
        cmd += ["-t", str(int(interval_ms))]
    return _run(cmd, cwd=diag.parent, timeout=timeout)


def fwlog_cmd(diag: Path, switch_index: int, which: str = "cur") -> str:
    w = (which or "cur").strip().lower() or "cur"
    return "cd %s && ./diagnostics -i %s fwlog %s" % (diag.parent, switch_index, w)


def run_fwlog(
    diag: Path,
    switch_index: int,
    which: str = "cur",
    timeout: float = 120.0,
) -> Tuple[str, Optional[Path]]:
    """跑 ``diagnostics -i N fwlog cur|last``。

    工具在 cwd（diagnostics 目录）写出 ``fwlog_serial_current.bin`` /
    ``fwlog_serial_last.bin``，并在 stdout 打印文本。返回 (stdout, bin_path)。
    """
    w = (which or "cur").strip().lower() or "cur"
    if w not in ("cur", "last"):
        w = "cur"
    cwd = diag.parent
    bin_name = "fwlog_serial_current.bin" if w == "cur" else "fwlog_serial_last.bin"
    bin_path = cwd / bin_name
    try:
        if bin_path.exists():
            bin_path.unlink()
    except Exception:
        pass
    text = _run(
        [str(diag), "-i", str(switch_index), "fwlog", w],
        cwd=cwd,
        timeout=timeout,
    )
    saved = bin_path if bin_path.is_file() else None
    return text, saved


# 带内 ``diagnostics … ltssm``：STATE0: L0 SPEED: Gen5（旧格式）
_LTSSM_STATE_RE = re.compile(
    r"STATE\s*(\d+)\s*:\s*(\S+)\s+SPEED:\s*Gen\s*(\d+)",
    re.IGNORECASE,
)
# 串口 ``lt_his``（serial_check 直连，不进 cli）：[11] - L0, GEN5
_LTSSM_UART_RE = re.compile(
    r"\[\s*[0-9a-fA-F]+\]\s*-\s*([^,\r\n]+),\s*GEN\s*(\d+)",
    re.IGNORECASE,
)


def parse_ltssm_states(text: str) -> List[Tuple[int, str, int]]:
    """Return [(state_idx, state_name, gen), ...]。

    - **带内 ltssm**：``STATE0: L0 SPEED: Gen5``，STATE 号越小越新。
    - **串口 lt_his**（serial_check）：``[11] - L0, GEN5``，按出现顺序编号
      （先出现=更新=idx0）；方括号内是状态码不是序号。
    """
    from .switch_serial import normalize_uart_text

    raw = normalize_uart_text(text or "")
    rows: List[Tuple[int, str, int]] = []
    for m in _LTSSM_STATE_RE.finditer(raw):
        rows.append((int(m.group(1)), m.group(2).strip(), int(m.group(3))))
    if rows:
        rows.sort(key=lambda x: x[0])
        return rows
    for i, m in enumerate(_LTSSM_UART_RE.finditer(raw)):
        rows.append((i, m.group(1).strip(), int(m.group(2))))
    return rows


def ltssm_text_has_states(text: str) -> bool:
    """回包是否含可解析状态（带内 STATEx 或串口 [nn]-Name,GENx）。"""
    return bool(parse_ltssm_states(text or ""))


def group_ltssm_states(
    states: List[Tuple[int, str, int]],
) -> List[List[Tuple[int, str, int]]]:
    """把 LTSSM 历史切成「组」（新→旧）。

    分组边界（遇到则开启新组）：
      - Gen 相对前一条变化（如 Gen3 组 → Gen1 组）
      - 进入 Recovery.Speed（新一轮切速/协商常见起点）

    返回 groups[0]=当前组（含 STATE0），groups[1]=上一组。
    """
    ordered = sorted(states, key=lambda x: x[0])
    if not ordered:
        return []
    groups: List[List[Tuple[int, str, int]]] = []
    cur: List[Tuple[int, str, int]] = [ordered[0]]
    for row in ordered[1:]:
        _i, name, gen = row
        _pi, _pn, prev_gen = cur[-1]
        start_new = (int(gen) != int(prev_gen)) or name.lower().startswith("recovery.speed")
        if start_new:
            groups.append(cur)
            cur = [row]
        else:
            cur.append(row)
    groups.append(cur)
    return groups


def ltssm_current_and_previous(
    states: List[Tuple[int, str, int]],
) -> Tuple[Optional[Tuple[int, str, int]], Optional[Tuple[int, str, int]]]:
    """兼容旧接口：当前条=STATE0，上一拍=STATE1。"""
    if not states:
        return None, None
    ordered = sorted(states, key=lambda x: x[0])
    current = ordered[0]
    previous = ordered[1] if len(ordered) > 1 else None
    return current, previous


def _fmt_ltssm_row(row: Optional[Tuple[int, str, int]]) -> str:
    if row is None:
        return "n/a"
    idx, name, gen = row
    return "STATE%s %s@Gen%s" % (idx, name, gen)


def _fmt_ltssm_group(group: Optional[List[Tuple[int, str, int]]]) -> str:
    if not group:
        return "n/a"
    gens = sorted({g for _i, _n, g in group})
    return "STATE%s..%s Gen%s" % (group[0][0], group[-1][0], gens)


def _ltssm_match_newest_groups(
    states: List[Tuple[int, str, int]],
    pred,
) -> Tuple[
    bool,
    str,
    Optional[List[Tuple[int, str, int]]],
    Optional[List[Tuple[int, str, int]]],
]:
    """只在「当前组 + 上一组」里匹配；不扫更早组。

    优先上一组：EP 节能后当前组常已是 Gen1，上一组更可能仍是目标 Gen 的
    L0 / Recovery.Speed。当前组自己命中也通过。
    """
    groups = group_ltssm_states(states)
    if not groups:
        return False, "no groups", None, None
    cur_g = groups[0]
    prev_g = groups[1] if len(groups) > 1 else None
    for label, g in (("previous_group", prev_g), ("current_group", cur_g)):
        if not g:
            continue
        for row in g:
            if pred(row):
                return True, "%s %s (%s)" % (
                    label, _fmt_ltssm_row(row), _fmt_ltssm_group(g),
                ), cur_g, prev_g
    return False, "current_group=%s previous_group=%s" % (
        _fmt_ltssm_group(cur_g), _fmt_ltssm_group(prev_g),
    ), cur_g, prev_g


def _is_l0_name(name: str) -> bool:
    return name == "L0" or name.startswith("L0.")


def _is_target_speed_evidence(name: str, gen: int, target_gen: int) -> bool:
    if int(gen) != int(target_gen):
        return False
    return _is_l0_name(name) or name.lower().startswith("recovery.speed")


def ltssm_confirms_target_speed(text: str, target_gen: int) -> Tuple[bool, str]:
    """切速兜底：只看当前组与上一组（按 Gen/Recovery.Speed 分段），不扫更早历史。"""
    target_gen = int(target_gen)
    states = parse_ltssm_states(text)
    if not states:
        return False, "no STATEx parsed"
    ok, reason, _cur, _prev = _ltssm_match_newest_groups(
        states,
        lambda row: _is_target_speed_evidence(row[1], row[2], target_gen),
    )
    if ok:
        return True, "target Gen%s via %s" % (target_gen, reason)
    return False, "no Gen%s in current/previous group (%s)" % (target_gen, reason)


def ltssm_confirms_l1(text: str) -> Tuple[bool, str]:
    """PCI-PM / ASPM L1：只看当前组与上一组。"""
    states = parse_ltssm_states(text)
    if not states:
        return False, "no STATEx parsed"

    def _pred(row: Tuple[int, str, int]) -> bool:
        name = row[1]
        return ("L1" in name.upper()) or name.upper().startswith("L123")

    ok, reason, _c, _p = _ltssm_match_newest_groups(states, _pred)
    if ok:
        return True, reason
    return False, "no L1 in current/previous group (%s)" % reason


def ltssm_confirms_equalization(text: str) -> Tuple[bool, str]:
    """Type4 TxEq：只看当前组与上一组是否 Recovery.Equalization*。"""
    states = parse_ltssm_states(text)
    if not states:
        return False, "no STATEx parsed"

    def _pred(row: Tuple[int, str, int]) -> bool:
        return "equalization" in row[1].lower()

    ok, reason, _c, _p = _ltssm_match_newest_groups(states, _pred)
    if ok:
        return True, reason
    return False, "no Equalization in current/previous group (%s)" % reason


def ltssm_confirms_link_down(text: str) -> Tuple[bool, str]:
    """Type2 disabled：只看当前组与上一组。"""
    states = parse_ltssm_states(text)
    if not states:
        return False, "no STATEx parsed"
    down_keys = ("disabled", "detect", "polling", "hotreset", "loopback")

    def _pred(row: Tuple[int, str, int]) -> bool:
        name = row[1].lower()
        return any(k in name for k in down_keys)

    ok, reason, _c, _p = _ltssm_match_newest_groups(states, _pred)
    if ok:
        return True, reason
    return False, "no Disabled/Detect/Polling in current/previous group (%s)" % reason


def ltssm_confirms_l0(text: str) -> Tuple[bool, str]:
    states = parse_ltssm_states(text)
    if not states:
        return False, "no STATEx parsed"

    def _pred(row: Tuple[int, str, int]) -> bool:
        return _is_l0_name(row[1])

    ok, reason, _c, _p = _ltssm_match_newest_groups(states, _pred)
    if ok:
        return True, reason
    return False, "no L0 in current/previous group (%s)" % reason


def _map_workers(default: int = 1) -> int:
    """Worker count for setpci bridge scan / legacy API.

    Port detail diagnostics queries are always serial (see map_switch); this
    knob only affects non-diagnostics parallelism (e.g. list_pci_bridges).
    """
    env = os.environ.get("LT_LOOP_MAP_WORKERS", "").strip()
    if env.isdigit() and int(env) > 0:
        return int(env)
    return max(1, int(default))


def map_switch(
    diag: Path,
    index: int,
    bridges: Optional[List[Dict[str, str]]] = None,
    workers: Optional[int] = None,
    pci: Optional[PciSnapshot] = None,
) -> Dict:
    """Map one switch's ports to BDFs.

    diagnostics `port <N>` queries always run sequentially (tool is not
    concurrency-safe). ``workers`` is retained for API compatibility and only
    influences bridge enumeration when bridges is None.
    """
    cwd = diag.parent
    port_all_txt = _run([str(diag), "-i", str(index), "port", "all"], cwd=cwd, timeout=120.0)
    low = (port_all_txt or "").lower()
    if "unsupportted project" in low or "unsupported project" in low:
        raise RuntimeError(
            "diagnostics port all unsupported for this switch (index=%s): %s"
            % (index, (port_all_txt or "").strip().splitlines()[0][:200])
        )
    port_rows = parse_port_all(port_all_txt)
    if not port_rows and "[error]" in low:
        raise RuntimeError(
            "diagnostics port all failed (index=%s, empty ports): %s"
            % (index, (port_all_txt or "").strip().splitlines()[0][:200])
        )
    if bridges is None:
        bridges = list_pci_bridges(workers=_map_workers(workers if workers is not None else 8))
    if pci is None:
        pci = PciSnapshot()

    mapped_list: List[Dict] = []
    for row in port_rows:
        port_n = int(row["port"])
        detail_txt = _run(
            [str(diag), "-i", str(index), "port", str(port_n)],
            cwd=cwd,
            timeout=120.0,
        )
        detail = parse_port_detail(detail_txt)
        prim = detail.get("primary_bus") or row.get("pbus", "")
        sec = detail.get("secondary_bus", "")
        br = match_bridge(bridges, prim, sec)
        children: List[Dict[str, str]] = []
        if sec:
            for cbdf in pci.devices_on_bus(sec):
                if br and cbdf == br["bdf"]:
                    continue
                children.append({"bdf": cbdf, "desc": pci.describe(cbdf)})
        mapped_list.append({
            "switch_index": index,
            "port": port_n,
            "stn": detail.get("stn") or row.get("stn"),
            "type": detail.get("type") or row.get("type"),
            "state": detail.get("state") or row.get("state"),
            "speed": detail.get("speed", ""),
            "width": detail.get("width", ""),
            "primary_bus": _norm_bus_hex(prim),
            "secondary_bus": _norm_bus_hex(sec),
            "subordinate_bus": _norm_bus_hex(detail.get("subordinate_bus", "")),
            "phys_slot": detail.get("phys_slot", ""),
            "usp_port": detail.get("usp_port", ""),
            "bdf": br["bdf"] if br else "",
            "bdf_desc": pci.describe(br["bdf"]) if br else "",
            "downstream": children,
            "match_ok": bool(br),
            "ltssm_cmd": ltssm_cmd(diag, index, port_n),
        })

    from .switch_serial import annotate_lt_his_fields

    lt_his_mod = annotate_lt_his_fields(mapped_list)

    bdf_hits: Dict[str, List[int]] = {}
    for p in mapped_list:
        b = p.get("bdf") or ""
        if not b:
            continue
        bdf_hits.setdefault(b, []).append(int(p.get("port") or -1))
    dupes = {b: ports for b, ports in bdf_hits.items() if len(ports) > 1}

    return {
        "switch_index": index,
        "diagnostics": str(diag),
        "ports": mapped_list,
        "lt_his_modulus": lt_his_mod,
        "duplicate_bdf": dupes,
    }


def _nvme_ctrl_live(bdf: str) -> bool:
    """管理 NVMe 是否 live（无驱动 / state≠live 则 False）。"""
    nb = normalize_bdf(bdf)
    if not nb:
        return False
    base = Path("/sys/bus/pci/devices") / nb
    if not base.is_dir():
        return False
    if not (base / "driver").exists():
        return False
    nvme_dir = base / "nvme"
    if not nvme_dir.is_dir():
        return False
    try:
        for child in nvme_dir.iterdir():
            st = child / "state"
            if st.is_file() and (st.read_text(encoding="utf-8", errors="ignore").strip() == "live"):
                return True
    except Exception:
        return False
    return False


class SwitchPortMap:
    """In-memory Port<->BDF index for lt_loop / CLI."""

    def __init__(self, diag: Path, maps: List[Dict], switches: Optional[List[Dict]] = None):
        self.diag = diag
        self.maps = maps
        self.switches = switches or []
        self._by_bdf: Dict[str, Dict] = {}
        self._serial = None  # optional SwitchSerial
        self._build_index()

    def set_serial(self, serial_backend) -> None:
        """注入 UART 回退（core.switch_serial.SwitchSerial）。"""
        self._serial = serial_backend

    @classmethod
    def build(
        cls,
        diagnostics: str = "",
        indices: Optional[List[int]] = None,
        workers: Optional[int] = None,
        probe_max: int = 8,
    ) -> "SwitchPortMap":
        diag = find_diagnostics(diagnostics)
        switches = list_switches(diag)
        if indices is None:
            indices = discover_switch_indices(diag, listed=switches, probe_max=probe_max)
        else:
            indices = [int(i) for i in indices]
        # Bridge setpci scan may be parallel; diagnostics mapping is serial.
        n_workers = _map_workers(workers if workers is not None else 8)
        bridges = list_pci_bridges(workers=n_workers)
        pci = PciSnapshot()
        maps_list: List[Dict] = []
        for idx in indices:
            maps_list.append(
                map_switch(diag, idx, bridges=bridges, workers=1, pci=pci)
            )
        return cls(diag, maps_list, switches)

    @classmethod
    def load(cls, path: str, diagnostics: str = "") -> "SwitchPortMap":
        """Load a workflow port_bdf.json. Does not re-query diagnostics or lspci.

        ``diagnostics`` is the binary used later for LTSSM commands. Station/id
        fields are filled in _build_index when the snapshot does not have them.
        """
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("maps"), list):
            raise ValueError("port_bdf.json has no maps: %s" % path)
        if not raw.get("maps"):
            raise ValueError("port_bdf.json maps empty: %s" % path)
        if diagnostics:
            diag = find_diagnostics(diagnostics)
        else:
            recorded = str(raw.get("diagnostics") or "")
            diag = find_diagnostics(recorded) if recorded else Path(".")
        return cls(diag, raw.get("maps") or [], raw.get("switches") or [])

    def _build_index(self) -> None:
        from .switch_serial import annotate_lt_his_fields

        self._by_bdf.clear()
        for m in self.maps:
            ports = m.get("ports") or []
            # 旧 port_bdf.json 可能缺 lt_his_*；加载时补齐
            if ports and any(p.get("lt_his_station") is None for p in ports):
                m["lt_his_modulus"] = annotate_lt_his_fields(ports)
            for p in ports:
                if p.get("bdf"):
                    self._by_bdf[normalize_bdf(p["bdf"])] = p
                for d in p.get("downstream") or []:
                    # EP maps back to parent DSP/USP port for LTSSM
                    cb = normalize_bdf(d.get("bdf", ""))
                    if cb and cb not in self._by_bdf:
                        self._by_bdf[cb] = dict(p)
                        self._by_bdf[cb]["lookup_via"] = "downstream_of_port"

    def lookup(self, bdf: str) -> Optional[Dict]:
        return self._by_bdf.get(normalize_bdf(bdf))

    def lt_his_args(
        self, bdf: str
    ) -> Optional[Tuple[int, int, int, int]]:
        """返回 (diag_port, station, id, modulus)；无映射则 None。"""
        info = self.lookup(bdf)
        if not info:
            return None
        port = int(info["port"])
        stn = info.get("lt_his_station", info.get("stn"))
        pid = info.get("lt_his_id")
        mod = info.get("lt_his_modulus")
        if stn is not None and pid is not None:
            try:
                return (
                    port,
                    int(stn),
                    int(pid),
                    int(mod) if mod in (4, 8) else 4,
                )
            except (TypeError, ValueError):
                pass
        from .switch_serial import resolve_lt_his

        station, idx, modulus = resolve_lt_his(port, stn=info.get("stn"), modulus=mod)
        return port, station, idx, modulus

    def ltssm_cmd_for_bdf(self, bdf: str) -> Optional[str]:
        info = self.lookup(bdf)
        if not info:
            return None
        return info.get("ltssm_cmd") or ltssm_cmd(
            self.diag, int(info["switch_index"]), int(info["port"])
        )

    def switch_id_for_index(self, switch_index: int) -> Optional[int]:
        """diagnostics --list 的 Index → SwitchID（UART 映射键）。"""
        idx = int(switch_index)
        for s in self.switches:
            try:
                if int(s.get("index")) != idx:  # type: ignore[arg-type]
                    continue
            except (TypeError, ValueError):
                continue
            try:
                return int(s.get("switch_id"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return idx
        return idx

    def fw_for_index(self, switch_index: int) -> str:
        """diagnostics --list Index → FwVersion（同 sid 多片时用于 UART 对齐）。"""
        idx = int(switch_index)
        for s in self.switches:
            try:
                if int(s.get("index")) != idx:  # type: ignore[arg-type]
                    continue
            except (TypeError, ValueError):
                continue
            return str(s.get("fw") or "").replace("\x00", "").strip()
        return ""

    def mep_live_for_switch(self, switch_index: int) -> bool:
        """该 Switch 管理 NVMe 是否可用（带内 diagnostics 前提）。"""
        idx = int(switch_index)
        for s in self.switches:
            try:
                if int(s.get("index")) != idx:  # type: ignore[arg-type]
                    continue
            except (TypeError, ValueError):
                continue
            return _nvme_ctrl_live(s.get("mep_bdf") or "")
        for m in self.maps:
            try:
                if int(m.get("switch_index")) != idx:  # type: ignore[arg-type]
                    continue
            except (TypeError, ValueError):
                continue
            for p in m.get("ports") or []:
                for d in p.get("downstream") or []:
                    bdf = normalize_bdf(d.get("bdf") or "")
                    if bdf and _nvme_ctrl_live(bdf):
                        return True
        return False

    def dump_ltssm_for_bdf(
        self,
        bdf: str,
        logger: Optional[logging.Logger] = None,
        out_path: Optional[Path] = None,
        interval_ms: Optional[int] = None,
        count: Optional[int] = 1,
        switch_index: Optional[int] = None,
        prefer_uart: Optional[bool] = None,
    ) -> Optional[str]:
        """Dump LTSSM for BDF. Default -c 1。

        已配置 UART 时**优先**串口 ``lt_his``（按 Switch ID 选 tty）；
        失败再回退带内 diagnostics。
        """
        info = self.lookup(bdf)
        if not info:
            if logger:
                logger.warning("LTSSM: 未找到 BDF=%s 对应 Switch Port", bdf)
            return None
        idx = int(info["switch_index"]) if switch_index is None else int(switch_index)
        port = int(info["port"])
        c = 1 if count is None else int(count)
        ser = self._serial
        sid = self.switch_id_for_index(idx)
        fw = self.fw_for_index(idx)
        uart_on = bool(ser is not None and getattr(ser, "enabled", False))
        # 配置了串口 → 默认优先 UART；显式 prefer_uart=False 可强制带内
        use_uart_first = uart_on if prefer_uart is None else bool(prefer_uart)

        text: Optional[str] = None
        source = "diagnostics"

        lt_args = self.lt_his_args(bdf)
        lt_station = lt_args[1] if lt_args else None
        lt_id = lt_args[2] if lt_args else None
        lt_mod = lt_args[3] if lt_args else None

        if use_uart_first and uart_on:
            if logger:
                logger.debug(
                    "LTSSM via UART(serial_check): bdf=%s switch_index=%s switch_id=%s "
                    "fw=%s diag_port=%s station=%s id=%s",
                    bdf, idx, sid, fw or "-", port, lt_station, lt_id,
                )
            try:
                text = ser.lt_his(
                    port,
                    switch_id=sid,
                    station=lt_station,
                    port_id=lt_id,
                    modulus=lt_mod,
                    fw=fw or None,
                )
                source = "uart"
                # 串口格式应是 [nn] - Name, GENx；解析不到则回退带内 ltssm（STATEx 格式）
                if text is not None and not ltssm_text_has_states(text):
                    if logger:
                        logger.warning(
                            "UART lt_his 无 [nn]-Name,GENx 行，回退带内 ltssm: bdf=%s snippet=%r",
                            bdf, (text or "")[:160].replace("\n", " "),
                        )
                    text = None

            except Exception as e:
                if logger:
                    logger.warning("UART lt_his 失败: bdf=%s err=%s", bdf, e)
                text = None

        # UART 与 MEP 共存：串口优先；失败再回退带内 diagnostics
        if text is None:
            cmd = ltssm_cmd(self.diag, idx, port, interval_ms, c)
            if logger:
                logger.info(
                    "LTSSM dump(带内): bdf=%s -> switch=%s port=%s cmd=%s",
                    bdf, idx, port, cmd,
                )
            try:
                text = run_ltssm(self.diag, idx, port, interval_ms=interval_ms, count=c)
                source = "diagnostics"
            except Exception as e:
                if logger:
                    logger.warning("LTSSM 带内 dump 失败: bdf=%s err=%s", bdf, e)
                text = None
            if text is not None and "STATE" not in (text or "").upper():
                if logger:
                    logger.warning(
                        "LTSSM 带内无 STATE 行: bdf=%s switch=%s", bdf, idx,
                    )
                text = None

        # 未优先 UART（或未开串口）时带内已试过；若仍失败且串口可用再补一次
        if text is None and uart_on and source != "uart" and not use_uart_first:
            if logger:
                logger.info(
                    "LTSSM: 带内失败，UART 再试 lt_his: bdf=%s port=%s sid=%s",
                    bdf, port, sid,
                )
            try:
                text = ser.lt_his(
                    port,
                    switch_id=sid,
                    station=lt_station,
                    port_id=lt_id,
                    modulus=lt_mod,
                    fw=fw or None,
                )
                source = "uart"
            except Exception as e:
                if logger:
                    logger.warning("UART lt_his 仍失败: bdf=%s err=%s", bdf, e)
                return None

        if text is None:
            return None

        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            if source == "uart":
                from .switch_serial import lt_his_cmd, resolve_lt_his
                if lt_station is not None and lt_id is not None:
                    stn, pid = int(lt_station), int(lt_id)
                else:
                    stn, pid, _ = resolve_lt_his(
                        port, stn=info.get("stn"), modulus=lt_mod,
                    )
                uart_dev = ""
                try:
                    uart_dev = (
                        ser.device_for_switch_id(sid, fw=fw or None) if ser else ""
                    )
                except Exception:
                    uart_dev = ""
                header = (
                    "# source=uart\n"
                    "# bdf=%s switch_index=%s switch_id=%s uart=%s port=%s type=%s "
                    "station=%s id=%s\n"
                    "# cmd=%s\n\n"
                    % (
                        normalize_bdf(bdf), idx, sid, uart_dev, port, info.get("type"),
                        stn, pid, lt_his_cmd(stn, pid),
                    )
                )
            else:
                cmd = ltssm_cmd(self.diag, idx, port, interval_ms, c)
                header = (
                    "# source=diagnostics\n"
                    "# bdf=%s switch_index=%s port=%s type=%s\n# cmd=%s\n\n"
                    % (normalize_bdf(bdf), idx, port, info.get("type"), cmd)
                )
            out_path.write_text(header + text, encoding="utf-8", errors="replace")
            if logger:
                logger.info("LTSSM 已写入(%s): %s", source, out_path)
        return text

    def switch_indices(self, prefer_bdfs: Optional[List[str]] = None) -> List[int]:
        """失败 dump 用的 switch -i 列表：优先失败 BDF 映射到的口，再补全已知 Switch。"""
        seen: Set[int] = set()
        out: List[int] = []

        def _add(i: int) -> None:
            if i not in seen:
                seen.add(i)
                out.append(i)

        for bdf in prefer_bdfs or []:
            info = self.lookup(bdf)
            if not info:
                continue
            try:
                _add(int(info["switch_index"]))
            except (KeyError, TypeError, ValueError):
                continue
        for m in self.maps:
            try:
                _add(int(m.get("switch_index")))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
        for s in self.switches:
            try:
                _add(int(s.get("index")))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
        return out or [0]

    def dump_fwlog(
        self,
        switch_index: int,
        logger: Optional[logging.Logger] = None,
        out_dir: Optional[Path] = None,
        which: str = "cur",
    ) -> Optional[Path]:
        """``diagnostics -i N fwlog cur``，把文本与 bin 拷到 out_dir。

        返回写入的 ``.txt`` 路径（失败返回 None）。
        """
        idx = int(switch_index)
        w = (which or "cur").strip().lower() or "cur"
        cmd = fwlog_cmd(self.diag, idx, w)
        if logger:
            logger.info("fwlog dump: switch=%s cmd=%s", idx, cmd)
        try:
            text, bin_src = run_fwlog(self.diag, idx, which=w)
        except Exception as e:
            if logger:
                logger.warning("fwlog dump 失败: switch=%s err=%s", idx, e)
            return None
        if out_dir is None:
            if logger:
                logger.info("fwlog dump 完成(未指定 out_dir): switch=%s bin=%s", idx, bin_src)
            return None
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = "fwlog_%s_i%s" % (w, idx)
        txt_path = out_dir / ("%s.txt" % stem)
        header = "# switch_index=%s\n# cmd=%s\n\n" % (idx, cmd)
        txt_path.write_text(header + (text or ""), encoding="utf-8", errors="replace")
        if logger:
            logger.info("fwlog 文本已写入: %s", txt_path)
        if bin_src is not None and bin_src.is_file():
            bin_dst = out_dir / ("%s.bin" % stem)
            try:
                shutil.copy2(bin_src, bin_dst)
                if logger:
                    logger.info("fwlog bin 已写入: %s (from %s)", bin_dst, bin_src)
            except Exception as e:
                if logger:
                    logger.warning("fwlog bin 拷贝失败: %s err=%s", bin_src, e)
        else:
            if logger:
                logger.warning(
                    "fwlog 未生成 bin（仅有文本）: switch=%s expected=%s",
                    idx, self.diag.parent / (
                        "fwlog_serial_current.bin" if w == "cur" else "fwlog_serial_last.bin"
                    ),
                )
        return txt_path

    def dump_fwlog_for_failure(
        self,
        failed_bdfs: Optional[List[str]] = None,
        logger: Optional[logging.Logger] = None,
        out_dir: Optional[Path] = None,
        which: str = "cur",
    ) -> List[Path]:
        """测试异常时对相关 Switch 执行 fwlog cur，保存串口/固件日志。"""
        paths: List[Path] = []
        for idx in self.switch_indices(prefer_bdfs=failed_bdfs):
            p = self.dump_fwlog(idx, logger=logger, out_dir=out_dir, which=which)
            if p is not None:
                paths.append(p)
        return paths

    def confirm_speed_via_ltssm(
        self,
        bdf: str,
        target_gen: int,
        logger: Optional[logging.Logger] = None,
        alt_bdfs: Optional[List[str]] = None,
    ) -> Optional[bool]:
        """True/False if LTSSM reachable; None if no Port mapping / dump failed."""
        return self._confirm_via_ltssm(
            bdf,
            logger=logger,
            alt_bdfs=alt_bdfs,
            label="切速",
            checker=lambda text: ltssm_confirms_target_speed(text, target_gen),
        )

    def confirm_l1_via_ltssm(
        self,
        bdf: str,
        logger: Optional[logging.Logger] = None,
        alt_bdfs: Optional[List[str]] = None,
        switch_index: Optional[int] = None,
    ) -> Optional[bool]:
        return self._confirm_via_ltssm(
            bdf, logger=logger, alt_bdfs=alt_bdfs, label="L1",
            checker=ltssm_confirms_l1,
            switch_index=switch_index,
        )

    def live_index_for_mep(self, mep_bdfs: List[str]) -> Optional[int]:
        """按当前 diagnostics --list 的管理口 BDF 找 Switch 索引。

        另一颗 Switch 的 NVMe 还是 dead 时，存活的那颗会被编成 index 0，
        和开跑时的 port 映射不一定相同。
        """
        want = {normalize_bdf(b) for b in mep_bdfs if b}
        if not want:
            return None
        try:
            rows = list_switches(self.diag)
        except Exception:
            return None
        for row in rows:
            if normalize_bdf(row.get("mep_bdf") or "") in want:
                try:
                    return int(row["index"])
                except (TypeError, ValueError):
                    return None
        return None

    def confirm_eq_via_ltssm(
        self,
        bdf: str,
        logger: Optional[logging.Logger] = None,
        alt_bdfs: Optional[List[str]] = None,
    ) -> Optional[bool]:
        return self._confirm_via_ltssm(
            bdf, logger=logger, alt_bdfs=alt_bdfs, label="TxEq",
            checker=ltssm_confirms_equalization,
        )

    def confirm_link_down_via_ltssm(
        self,
        bdf: str,
        logger: Optional[logging.Logger] = None,
        alt_bdfs: Optional[List[str]] = None,
        switch_index: Optional[int] = None,
    ) -> Optional[bool]:
        return self._confirm_via_ltssm(
            bdf, logger=logger, alt_bdfs=alt_bdfs, label="LinkDown",
            checker=ltssm_confirms_link_down, switch_index=switch_index,
        )

    def confirm_l0_via_ltssm(
        self,
        bdf: str,
        logger: Optional[logging.Logger] = None,
        alt_bdfs: Optional[List[str]] = None,
        switch_index: Optional[int] = None,
    ) -> Optional[bool]:
        return self._confirm_via_ltssm(
            bdf, logger=logger, alt_bdfs=alt_bdfs, label="L0",
            checker=ltssm_confirms_l0, switch_index=switch_index,
        )

    def _confirm_via_ltssm(
        self,
        bdf: str,
        *,
        logger: Optional[logging.Logger],
        alt_bdfs: Optional[List[str]],
        label: str,
        checker,
        switch_index: Optional[int] = None,
    ) -> Optional[bool]:
        candidates: List[str] = []
        for x in [bdf] + list(alt_bdfs or []):
            nx = normalize_bdf(x or "")
            if nx and nx not in candidates:
                candidates.append(nx)
        info = None
        used = ""
        for cand in candidates:
            info = self.lookup(cand)
            if info:
                used = cand
                break
        if not info:
            if logger:
                logger.warning(
                    "LTSSM %s 跳过: 无 Port 映射 candidates=%s", label, candidates
                )
            return None
        text = self.dump_ltssm_for_bdf(used, logger=logger, switch_index=switch_index)
        if not text:
            return None
        ok, reason = checker(text)
        if logger:
            logger.info(
                "LTSSM %s 判定: bdf=%s(via %s) -> %s (%s)",
                label, bdf, used, "PASS" if ok else "FAIL", reason,
            )
        return ok

    def to_dict(self) -> Dict:
        return {
            "diagnostics": str(self.diag),
            "switches": self.switches,
            "maps": self.maps,
        }

    def write_json(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
