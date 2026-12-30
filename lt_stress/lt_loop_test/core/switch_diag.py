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
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

# LTSSM 文本解析与判定（已抽出；此处再导出，调用点不变）。
from .ltssm_parse import *  # noqa: F401,F403
# diagnostics 定位/解压（已抽出；此处再导出，调用点不变）。
from .diag_locate import *  # noqa: F401,F403
# 端口/总线文本解析（已抽出；此处再导出，调用点不变）。
from .port_parse import *  # noqa: F401,F403
try:
    from .pcie_types import sysfs_exists_timed, sysfs_nvme_state_timed
except ImportError:
    from pcie_types import sysfs_exists_timed, sysfs_nvme_state_timed

_DIAG_LOCK = threading.Lock()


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


def _parse_switch_list_text(out: str) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    for raw in (out or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("Index/") or ("FwVersion" in line and "SwitchID" in line):
            continue
        if line.startswith("[ERROR]") or line.startswith("[WARN]"):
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


def _switch_list_guard():
    try:
        from comm import switch_list_guard as guard
        return guard
    except ImportError:
        import sys
        here = Path(__file__).resolve()
        # DUT upload: remote_dir/lt_loop_test/core → parents[2]=remote_dir (comm/).
        # Repo tree: …/lt_stress/lt_loop_test/core → parents[3]=repo root.
        last_error = None
        for root in (here.parents[2], here.parents[3]):
            if str(root) not in sys.path:
                sys.path.insert(0, str(root))
            try:
                from comm import switch_list_guard as guard
                return guard
            except ImportError as exc:
                last_error = exc
        raise last_error


def list_switches(diag: Path) -> List[Dict[str, str]]:
    """Parse diagnostics --list. Retry while live switch MEPs are missing."""
    guard = _switch_list_guard()

    def _run_list():
        return _run([str(diag), "--list"], cwd=diag.parent)

    def _log(msg):
        logging.getLogger("pcie_lt_test").warning("%s", msg)

    rows = guard.collect_complete_switch_list(
        _run_list, _parse_switch_list_text, log=_log,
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
    """测试前收集 diagnostics --list 并打印。

    找不到 diagnostics、或普通 --list 失败时告警并返回空列表。
    现场仍有 Switch MEP、但 --list 对不上时抛出 IncompleteSwitchList。

    同 boot 已有 switch_inventory.json 时直接复用（workflow / /home）。
    """
    try:
        diag = find_diagnostics(diagnostics)
    except Exception as e:
        logger.warning("收集 Switch 信息失败(找不到 diagnostics): %s", e)
        return []

    switches: List[Dict[str, str]] = []
    reused = False
    try:
        from comm.switch_inventory_snapshot import (
            find_inventory_for_reuse, load_inventory,
            rows_as_lt_list, rows_from_inventory,
        )
        cand = ""
        if out_json is not None:
            cand = str(Path(out_json).parent / "switch_inventory.json")
        env_snap = str(os.environ.get("SWITCH_INVENTORY_JSON") or "").strip()
        snap = find_inventory_for_reuse(cand, env_snap)
        if snap:
            payload = load_inventory(snap)
            switches = rows_as_lt_list(rows_from_inventory(payload))
            if switches:
                guard = _switch_list_guard()
                gap = guard.switch_list_gap(switches, guard.live_switch_mep_bdfs())
                if gap:
                    logger.warning(
                        "复用 Switch inventory 与现场 MEP 不一致，改为现场 --list: %s (%s)",
                        snap, gap,
                    )
                    switches = []
                else:
                    reused = True
                    logger.info("复用当次 Switch inventory: %s", snap)
    except Exception as e:
        logger.warning("inventory 快照复用失败，改为现场 --list: %s", e)
        switches = []

    if not switches:
        try:
            switches = list_switches(diag)
        except Exception as e:
            guard = None
            try:
                guard = _switch_list_guard()
            except Exception:
                guard = None
            if guard is not None and isinstance(e, guard.IncompleteSwitchList):
                logger.error("收集 Switch 信息失败(diagnostics --list): %s", e)
                raise
            logger.warning("收集 Switch 信息失败(diagnostics --list): %s", e)
            return []

    logger.info("========== Switch Info (diagnostics --list) ==========")
    logger.info("diagnostics=%s%s", diag, " (reused)" if reused else "")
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

    # Live --list → also drop switch_inventory.json for same-boot reuse.
    if switches and not reused:
        try:
            from comm.switch_inventory_snapshot import (
                build_inventory_payload, publish_inventory, save_inventory,
            )
            rows = []
            for sw in switches:
                try:
                    idx = int(sw.get("index"))
                except (TypeError, ValueError):
                    continue
                rows.append({
                    "index": idx,
                    "name": sw.get("name") or "",
                    "switch_id": sw.get("switch_id") or "",
                    "sn": sw.get("sn") or "",
                    "fw_version": sw.get("fw") or "",
                    "nvme_name": sw.get("nvme") or "",
                    "pci_addr": sw.get("mep_bdf") or "",
                    "type": sw.get("type") or "",
                })
            dest_dir = str(out_json.parent) if out_json is not None else None
            payload = build_inventory_payload(rows, diag_tools=str(diag))
            saved = save_inventory(payload, dest_dir, logger=logger)
            wf = (os.environ.get("WORKFLOW_RUN_DIR") or "").strip()
            if saved and wf:
                publish_inventory(saved, wf, logger=logger)
        except Exception as e:
            logger.warning("switch_inventory snapshot save skipped: %s", e)
    return switches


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
    try:
        if not sysfs_exists_timed(str(base), timeout_s=5.0):
            return False
        if not sysfs_exists_timed(str(base / "driver"), timeout_s=5.0):
            return False
        nvme_dir = base / "nvme"
        if not sysfs_exists_timed(str(nvme_dir), timeout_s=5.0):
            return False
        return sysfs_nvme_state_timed(str(nvme_dir), timeout_s=5.0) == "live"
    except TimeoutError:
        raise
    except Exception:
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
        guard = _switch_list_guard()

        def _build_once():
            switches = list_switches(diag)
            if indices is None:
                use_indices = discover_switch_indices(
                    diag, listed=switches, probe_max=probe_max,
                )
            else:
                use_indices = [int(i) for i in indices]
            # Bridge setpci scan may be parallel; diagnostics mapping is serial.
            n_workers = _map_workers(workers if workers is not None else 8)
            bridges = list_pci_bridges(workers=n_workers)
            pci = PciSnapshot()
            maps_list: List[Dict] = []
            for idx in use_indices:
                maps_list.append(
                    map_switch(diag, idx, bridges=bridges, workers=1, pci=pci)
                )
            return switches, maps_list

        switches, maps_list = _build_once()
        reason = guard.maps_mismatch_reason(switches, maps_list)
        if reason:
            logging.getLogger("pcie_lt_test").warning(
                "Port 映射与 --list 不一致，重读后再建一次: %s", reason,
            )
            switches, maps_list = _build_once()
            reason = guard.maps_mismatch_reason(switches, maps_list)
            if reason:
                raise RuntimeError(
                    "Port 映射与 diagnostics --list 不是同一片 Switch: %s" % reason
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
        row = self.switch_row_for_index(idx)
        ports = []
        for mapped in self.maps or []:
            try:
                if int(mapped.get("switch_index")) == idx:
                    ports = mapped.get("ports") or []
                    break
            except (TypeError, ValueError):
                continue
        if row and ports:
            try:
                guard = _switch_list_guard()
            except Exception:
                guard = None
            mep = (row.get("mep_bdf") or "") if isinstance(row, dict) else ""
            if guard is not None and mep and guard.map_covers_mep(ports, mep) is False:
                for other in self.switches or []:
                    other_mep = (other or {}).get("mep_bdf") or ""
                    if guard.map_covers_mep(ports, other_mep) is True:
                        try:
                            return int(other.get("switch_id"))
                        except (TypeError, ValueError):
                            break
        if row:
            try:
                return int(row.get("switch_id"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return idx
        return idx

    def switch_row_for_index(self, switch_index: int) -> Optional[Dict]:
        """diagnostics --list / port_bdf switches 行。"""
        idx = int(switch_index)
        for s in self.switches:
            try:
                if int(s.get("index")) != idx:  # type: ignore[arg-type]
                    continue
            except (TypeError, ValueError):
                continue
            return s
        return None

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
        row = self.switch_row_for_index(idx) or {}
        sn = str(row.get("sn") or "").replace("\x00", "").strip()
        mep_bdf = str(row.get("mep_bdf") or row.get("pci_addr") or "").strip()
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
                    sn=sn or None,
                    mep_bdf=mep_bdf or None,
                    index=idx,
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
                    sn=sn or None,
                    mep_bdf=mep_bdf or None,
                    index=idx,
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
                        ser.device_for_switch_id(
                            sid, fw=fw or None, sn=sn or None,
                            mep_bdf=mep_bdf or None, index=idx,
                        ) if ser else ""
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
