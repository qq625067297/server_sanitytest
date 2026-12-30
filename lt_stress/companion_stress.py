# -*- coding: utf-8 -*-
"""Run switch NVMe and NIC stress beside a GPU stress suite.

Disk stress starts when switchinfo (or a live scan) finds NVMe under the
switch. Network stress starts when at least two of those NICs have carrier.
The companion pairs only the selected switch NICs.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import tempfile
import threading
from contextlib import ExitStack
from pathlib import Path

GPU_SUITES = frozenset({
    "mixed_stress",
    "mixed_stress_kill",
    "multi_stress",
    "gpu_stab",
})


def _sysfs_text_timed(path, timeout_s=5.0, max_bytes=256):
    """Read a small sysfs node in a child process. Timeout raises."""
    script = (
        "import sys\n"
        "with open(sys.argv[1], 'r', encoding='utf-8', errors='ignore') as fh:\n"
        "    sys.stdout.write(fh.read(int(sys.argv[2])))\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(path), str(int(max_bytes))],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        out, _err = proc.communicate(timeout=float(timeout_s))
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.communicate(timeout=0.5)
        except Exception:
            pass
        raise TimeoutError("sysfs read timeout: %s" % path)
    if proc.returncode != 0:
        raise OSError("sysfs read failed: %s" % path)
    return (out or b"").decode("utf-8", "replace")


def _sysfs_names_timed(path, timeout_s=5.0):
    """List a sysfs directory in a child process. Timeout raises."""
    script = (
        "import os, sys\n"
        "for name in os.listdir(sys.argv[1]):\n"
        "    sys.stdout.write(name + '\\n')\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        out, _err = proc.communicate(timeout=float(timeout_s))
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.communicate(timeout=0.5)
        except Exception:
            pass
        raise TimeoutError("sysfs list timeout: %s" % path)
    if proc.returncode != 0:
        return []
    return [line for line in (out or b"").decode("utf-8", "replace").splitlines() if line]


def companion_dir_for(log_dir: str, suite: str) -> str:
    """One companion evidence directory per suite and run."""
    return os.path.join(log_dir or ".", "companion", suite)

_DEFAULT_DURATION = {
    "multi_stress": 72 * 3600,
    "gpu_stab": 24 * 3600,
}


def parse_seconds(text) -> int:
    raw = str(text or "").strip().lower()
    if not raw:
        return 0
    mult = 1
    if raw.endswith("h"):
        mult, raw = 3600, raw[:-1]
    elif raw.endswith("m"):
        mult, raw = 60, raw[:-1]
    elif raw.endswith("s"):
        raw = raw[:-1]
    try:
        return max(0, int(float(raw) * mult))
    except ValueError:
        return 0


# Ready wait, cleanup, and controller margin on top of the suite duration.
COMPANION_OVERHEAD_S = 300 + 150 + 1800


def _argv_value(argv, name):
    args = list(argv or [])
    prefix = name + "="
    for i, item in enumerate(args):
        if item == name and i + 1 < len(args):
            return args[i + 1]
        if str(item).startswith(prefix):
            return str(item).split("=", 1)[1]
    return None


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _suite_config_duration(suite, argv) -> int:
    """Duration the suite will actually run when CLI does not pass --duration."""
    here = os.path.dirname(os.path.abspath(__file__))
    if suite == "multi_stress":
        config = _argv_value(argv, "--config") or os.path.join(here, "multi_stress", "multi_stress_config.json")
        if not os.path.isabs(config):
            config = os.path.join(here, "multi_stress", config)
        data = _read_json(config)
        return parse_seconds(data.get("duration") or data.get("duration_s") or "72h")
    if suite == "gpu_stab":
        scenario = str(_argv_value(argv, "--scenario") or "").strip()
        data = _read_json(os.path.join(here, "gpu_stab", "cases.json"))
        case = (data.get("scenarios") or {}).get(scenario) or {}
        return parse_seconds(case.get("duration") or "24h")
    return int(_DEFAULT_DURATION.get(suite, 0))


def effective_duration(suite, argv) -> int:
    if _argv_value(argv, "--duration") is not None:
        return parse_seconds(_argv_value(argv, "--duration"))
    configured = _suite_config_duration(suite, argv)
    if configured:
        return configured
    return int(_DEFAULT_DURATION.get(suite, 0))


def companion_ssh_budget(suite, argv) -> int:
    """SSH wait covering suite duration plus prepare, cleanup, and margin."""
    duration = effective_duration(suite, argv)
    if duration <= 0:
        duration = 7 * 86400
    overhead = COMPANION_OVERHEAD_S
    # mixed scenario finishes phases and can run past --duration by the switch overhead.
    if suite in ("mixed_stress", "mixed_stress_kill"):
        overhead += max(1800, int(duration * 0.1))
    return int(duration) + overhead


def suite_duration(suite, argv) -> int:
    found = None
    args = list(argv or [])
    for i, item in enumerate(args):
        if item == "--duration" and i + 1 < len(args):
            found = args[i + 1]
        elif str(item).startswith("--duration="):
            found = str(item).split("=", 1)[1]
    if found is not None:
        return parse_seconds(found)
    return int(_DEFAULT_DURATION.get(suite, 0))


def _sysfs_exists_timed(path, timeout_s=5.0):
    proc = subprocess.Popen(
        [sys.executable, "-c", "import os,sys; sys.exit(0 if os.path.exists(sys.argv[1]) else 1)", str(path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        proc.communicate(timeout=float(timeout_s))
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.communicate(timeout=0.5)
        except Exception:
            pass
        raise TimeoutError("sysfs exists probe timeout: %s" % path)
    return proc.returncode == 0


def _sysfs_isdir_timed(path, timeout_s=5.0):
    proc = subprocess.Popen(
        [sys.executable, "-c", "import os,sys; sys.exit(0 if os.path.isdir(sys.argv[1]) else 1)", str(path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        proc.communicate(timeout=float(timeout_s))
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.communicate(timeout=0.5)
        except Exception:
            pass
        raise TimeoutError("sysfs dir probe timeout: %s" % path)
    return proc.returncode == 0


def _carrier_up(bdf: str) -> bool:
    base = "/sys/bus/pci/devices/%s/net" % bdf
    try:
        if not _sysfs_isdir_timed(base):
            return False
        names = _sysfs_names_timed(base)
    except TimeoutError:
        raise
    for name in names:
        path = os.path.join(base, name, "carrier")
        try:
            if _sysfs_text_timed(path, max_bytes=8).strip() == "1":
                return True
        except TimeoutError:
            raise
        except OSError:
            continue
    return False


def _eligible_nics(live):
    if len(live) < 2:
        return list(live)
    # 排除默认出口、当前 SSH 回程，以及被 bond/bridge 接管的物理口。
    routes = [["ip", "-j", family, "route", "show", "default"] for family in ("-4", "-6")]
    peer = os.environ.get("SSH_CONNECTION", "").split()
    if peer:
        routes.append(["ip", "-j", "route", "get", peer[0]])
    protected = set()
    for cmd in routes:
        rows = json.loads(subprocess.check_output(cmd, timeout=5, text=True))
        protected.update(row.get("dev") for row in rows)
    addresses = json.loads(subprocess.check_output(["ip", "-j", "addr", "show"], timeout=5, text=True))
    protected.update(row["ifname"] for row in addresses
                     if any(a.get("scope") == "global" for a in row.get("addr_info", [])))

    def eligible(bdf):
        net_dir = Path("/sys/bus/pci/devices") / bdf / "net"
        interfaces = [net_dir / name for name in _sysfs_names_timed(str(net_dir))]
        for iface in interfaces:
            if iface.name in protected:
                return False
            if _sysfs_exists_timed(str(iface / "master")):
                return False
            if any(name.startswith("upper_") for name in _sysfs_names_timed(str(iface))):
                return False
        return True

    return [bdf for bdf in live if eligible(bdf)]


def _path_record(switchinfo: str, disks, nics) -> dict:
    from comm.switch_endpoints import (
        device_switch_key, discover_gpus, load_switchinfo_rows, scan_live_gpus,
        workflow_switchinfo_path,
    )

    path = switchinfo or workflow_switchinfo_path()
    rows = load_switchinfo_rows(path) if path else []
    gpus = discover_gpus(switchinfo)
    record = {
        "gpus": [{"bdf": bdf, "switch": device_switch_key(bdf, rows)} for bdf in gpus],
        "disks": [{
            "bdf": disk.get("bdf"), "name": disk.get("name"),
            "serial": disk.get("serial") or "",
            "switch": device_switch_key(disk.get("bdf") or "", rows),
        } for disk in disks or []],
        "nics": [{"bdf": bdf, "switch": device_switch_key(bdf, rows)} for bdf in nics or []],
        "off_switch_gpus": [],
    }
    if not rows:
        under = set(gpus)
        record["off_switch_gpus"] = [bdf for bdf in scan_live_gpus() if bdf not in under]
    return record


def _disk_token_match(disk: dict, spec) -> bool:
    if isinstance(spec, str):
        token = spec.strip()
        return token in (
            disk.get("serial"), disk.get("name"), disk.get("bdf"),
            "/dev/" + str(disk.get("name") or ""),
        )
    if not isinstance(spec, dict):
        return False
    serial = str(spec.get("serial") or "").strip()
    namespace = str(spec.get("namespace") or spec.get("name") or "").strip()
    bdf = str(spec.get("bdf") or "").strip().lower()
    if serial and serial != str(disk.get("serial") or "").strip():
        return False
    if namespace and namespace not in (disk.get("name"), "/dev/" + str(disk.get("name") or "")):
        return False
    if bdf:
        from comm.switch_endpoints import norm_bdf
        if norm_bdf(bdf) != norm_bdf(disk.get("bdf") or ""):
            return False
    return bool(serial or namespace or bdf)


def resolve_inventory_host(host: str, inventory: str = "") -> str:
    """Use the given host, or the only host in the inventory for a local run."""
    key = str(host or "").strip()
    if key:
        return key
    from comm.dut_resources import load_inventory
    data = load_inventory(inventory)
    hosts = data.get("hosts") if isinstance(data.get("hosts"), dict) else {}
    names = [str(name) for name in hosts if str(name).strip()]
    if len(names) == 1:
        return names[0]
    return key


def _require_plan(base: dict, switchinfo: str, host: str, inventory: str) -> dict:
    from comm.dut_resources import host_resources
    from comm.switch_endpoints import (
        load_switchinfo_rows, norm_bdf, workflow_switchinfo_path,
    )

    plan = dict(base)
    plan["mode"] = "require"
    plan["precondition_error"] = ""
    try:
        host = resolve_inventory_host(host, inventory)
        entry = host_resources(host, inventory)
    except Exception as exc:
        plan["precondition_error"] = "前置条件不满足: 资源清单无法读取 (%s)" % exc
        return plan
    if not entry:
        plan["precondition_error"] = "前置条件不满足: 缺少 DUT %s 的资源清单" % (host or "(unknown)")
        return plan
    plan["inventory"] = entry.get("_path") or ""
    plan["inventory_usp"] = str(entry.get("usp") or "")
    path = switchinfo or workflow_switchinfo_path()
    rows = load_switchinfo_rows(path) if path else []
    target = str(entry.get("switch_id") or "").strip()
    usp = norm_bdf(entry.get("usp") or "")
    if not target and usp and rows:
        for row in rows:
            if str(row.get("type") or "").strip() == "USP" and norm_bdf(row.get("device_bdf") or "") == usp:
                target = str(row.get("switchid")).strip()
                break
    if not target:
        target = usp
    if not target:
        plan["precondition_error"] = "前置条件不满足: 资源清单未指定 switch_id 或 usp"
        return plan
    plan["target_switch"] = target

    wanted_disks = list(entry.get("raw_disks") or [])
    wanted_nics = [norm_bdf(x) for x in (entry.get("traffic_nics") or []) if str(x).strip()]
    if not wanted_disks:
        plan["precondition_error"] = "前置条件不满足: 资源清单未授权可裸写盘"
        return plan
    if len(wanted_nics) < 2:
        plan["precondition_error"] = "前置条件不满足: 资源清单专用打流口少于 2 个"
        return plan

    chosen = []
    for spec in wanted_disks:
        match = [disk for disk in base.get("disks") or [] if _disk_token_match(disk, spec)]
        if len(match) != 1:
            plan["precondition_error"] = "前置条件不满足: 授权盘未唯一匹配现场设备 %s" % spec
            return plan
        chosen.append(match[0])
    missing_nic = [bdf for bdf in wanted_nics if bdf not in (base.get("nics_up") or [])]
    if missing_nic:
        plan["precondition_error"] = "前置条件不满足: 专用打流口不可用 %s" % ",".join(missing_nic)
        return plan

    path_info = _path_record(switchinfo, chosen, wanted_nics)
    plan["path"] = path_info
    if path_info.get("off_switch_gpus"):
        plan["precondition_error"] = "前置条件不满足: GPU 不在 Switch 下 %s" % ",".join(path_info["off_switch_gpus"])
        return plan
    keys = set()
    for group in ("gpus", "disks", "nics"):
        for item in path_info.get(group) or []:
            keys.add(str(item.get("switch") or ""))
    if "" in keys or keys != {target}:
        plan["precondition_error"] = (
            "前置条件不满足: GPU、NVMe、网卡未全部落在目标 Switch %s（实际 %s）"
            % (target, ",".join(sorted(keys)) or "unknown")
        )
        return plan
    if not path_info.get("gpus"):
        plan["precondition_error"] = "前置条件不满足: 目标 Switch 下没有 GPU"
        return plan

    plan["disks"] = chosen
    plan["nics_up"] = wanted_nics
    plan["run_disk"] = True
    plan["run_net"] = True
    plan["disk_authorization"] = "inventory"
    return plan


def plan_companions(switchinfo: str = "", mode: str = "auto", host: str = "", inventory: str = "") -> dict:
    from comm.switch_endpoints import discover, select_nvme_disks

    mode = str(mode or "auto").strip().lower() or "auto"
    disks = []
    disk_error = ""
    try:
        disks = select_nvme_disks([], switchinfo)
    except Exception as exc:
        disk_error = str(exc)
    nics = discover("net", switchinfo)
    live = [bdf for bdf in nics if _carrier_up(bdf)]
    candidates = list(live)
    live = _eligible_nics(live)
    plan = {
        "mode": mode,
        "disks": disks,
        "disk_error": disk_error,
        "nics": nics,
        "nics_up": live,
        "excluded_nics": [bdf for bdf in candidates if bdf not in live],
        "run_disk": bool(disks) and not disk_error,
        "run_net": len(live) >= 2,
        "path": _path_record(switchinfo, disks, live),
        "disk_authorization": "discovered",
    }
    if mode == "require":
        return _require_plan(plan, switchinfo, host, inventory)
    return plan


GPU_STARTUP_S = 300
OVERLAP_SLACK_S = 6


def suite_tail_s(suite: str) -> float:
    """Seconds a suite may finish before --duration and still count as complete."""
    return 45.0 if suite == "gpu_stab" else 5.0


def watch_gpu_activity(mode: str, suite: str) -> bool:
    """Kill scenarios make nvidia-smi unreliable; PCI presence is checked separately."""
    return mode == "require" and suite != "mixed_stress_kill"


def overlap_requirement(mode: str, duration: int, suite_argv) -> float:
    """Auto mode keeps the 90% floor. Require mode checks the active GPU window."""
    explicit = any(arg == "--duration" or str(arg).startswith("--duration=") for arg in suite_argv or [])
    if mode == "require":
        return 0.0
    if explicit and duration > 0:
        return float(duration) * 0.90
    return 0.0


def _popen(cmd, log_path, cwd=None, env=None):
    os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
    fp = open(log_path, "a", encoding="utf-8", errors="replace")
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=fp, stderr=subprocess.STDOUT,
                                start_new_session=True)
    except BaseException:
        fp.close()
        raise
    return proc, fp


def _stop(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        proc.wait(timeout=2)
        return
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        proc.poll()
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return
        time.sleep(.1)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait(timeout=10)


def _device_loss(plan: dict) -> str:
    """Only watch devices that this run actually started stressing."""
    if plan.get("run_disk"):
        for disk in plan.get("disks") or []:
            path = disk.get("path") or ""
            name = disk.get("name") or path
            if path and not os.path.exists(path):
                return "掉盘: %s" % name
            bdf = disk.get("bdf") or ""
            if bdf and not _sysfs_isdir_timed("/sys/bus/pci/devices/%s" % bdf):
                return "掉盘: %s" % (bdf or name)
    if plan.get("run_net"):
        for bdf in plan.get("nics_up") or []:
            if not _sysfs_isdir_timed("/sys/bus/pci/devices/%s" % bdf):
                return "网卡掉线: %s" % bdf
    for gpu in (plan.get("path") or {}).get("gpus") or []:
        bdf = gpu.get("bdf") or ""
        if bdf and not _sysfs_isdir_timed("/sys/bus/pci/devices/%s" % bdf):
            return "GPU 掉卡: %s" % bdf
    return ""


def _norm_gpu_bdf(text: str) -> str:
    raw = str(text or "").strip().lower()
    if raw.count(":") == 2 and len(raw.split(":")[0]) > 4:
        raw = raw.split(":", 1)[1]
    if raw.count(":") == 1:
        raw = "0000:" + raw
    return raw


def live_path_error(plan: dict, switchinfo: str = "") -> str:
    """Require mode: snapshot devices must still be present on the live upstream path."""
    from comm.switch_endpoints import (
        load_switchinfo_rows, norm_bdf, scan_live_gpus, switch_usp_bdf, workflow_switchinfo_path,
    )

    path = switchinfo or workflow_switchinfo_path()
    rows = load_switchinfo_rows(path) if path else []
    target = str(plan.get("target_switch") or "")
    expected_usp = ""
    inventory_usp = norm_bdf((plan.get("inventory_usp") or ""))
    if inventory_usp:
        expected_usp = inventory_usp
    elif rows:
        for row in rows:
            if str(row.get("type") or "").strip() == "USP" and str(row.get("switchid")).strip() == target:
                expected_usp = norm_bdf(row.get("device_bdf") or "")
                break
    elif target.count(":") >= 1:
        expected_usp = norm_bdf(target)

    planned = []
    for gpu in (plan.get("path") or {}).get("gpus") or []:
        planned.append(norm_bdf(gpu.get("bdf") or ""))
    for disk in plan.get("disks") or []:
        planned.append(norm_bdf(disk.get("bdf") or ""))
    for bdf in plan.get("nics_up") or []:
        planned.append(norm_bdf(bdf))
    planned = [bdf for bdf in planned if bdf]
    if not planned:
        return "前置条件不满足: 没有可核对的现场设备"
    for bdf in planned:
        if not _sysfs_isdir_timed("/sys/bus/pci/devices/%s" % bdf):
            return "前置条件不满足: 现场缺少设备 %s" % bdf
        usp = switch_usp_bdf(bdf)
        if not usp:
            return "前置条件不满足: %s 现场看不到上游 Switch" % bdf
        if expected_usp and usp != expected_usp:
            return "前置条件不满足: %s 现场上游是 %s，不是目标 %s" % (bdf, usp, expected_usp)

    live_on_target = []
    for bdf in scan_live_gpus():
        if not _sysfs_isdir_timed("/sys/bus/pci/devices/%s" % bdf):
            continue
        usp = switch_usp_bdf(bdf)
        if expected_usp and usp == expected_usp:
            live_on_target.append(bdf)
        elif not expected_usp and usp:
            live_on_target.append(bdf)
    planned_gpus = sorted(norm_bdf(g.get("bdf") or "") for g in (plan.get("path") or {}).get("gpus") or [])
    if sorted(live_on_target) != planned_gpus:
        return "前置条件不满足: 现场 GPU 与计划不一致（计划 %s，现场 %s）" % (
            ",".join(planned_gpus) or "-", ",".join(sorted(live_on_target)) or "-",
        )
    off_target = []
    for bdf in scan_live_gpus():
        usp = switch_usp_bdf(bdf)
        if expected_usp:
            if usp != expected_usp:
                off_target.append(bdf)
        elif not usp:
            off_target.append(bdf)
    if off_target:
        return "前置条件不满足: GPU 不在目标 Switch 下 %s" % ",".join(off_target)
    return ""


def _gpu_activity(bdfs):
    """Per-GPU PCIe rate and utilization. None when the sample cannot be trusted."""
    want = {_norm_gpu_bdf(bdf) for bdf in bdfs or [] if bdf}
    if not want:
        return None
    try:
        listed = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=index,pci.bus_id,utilization.gpu", "--format=csv,noheader,nounits"],
            timeout=10, text=True, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    activity = {}
    index_bdf = {}
    for line in listed.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        bdf = _norm_gpu_bdf(parts[1])
        index_bdf[int(parts[0])] = bdf
        if bdf not in want:
            continue
        try:
            util = int(float(parts[2]))
        except ValueError:
            util = 0
        activity[bdf] = {"pcie": 0, "util": util}
    try:
        dmon = subprocess.check_output(
            ["nvidia-smi", "dmon", "-c", "1", "-s", "t"],
            timeout=10, text=True, stderr=subprocess.DEVNULL,
        )
        for line in dmon.splitlines():
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            cols = text.split()
            if len(cols) < 3 or not cols[0].isdigit():
                continue
            bdf = index_bdf.get(int(cols[0]))
            if bdf not in activity:
                continue
            activity[bdf]["pcie"] = int(cols[1]) + int(cols[2])
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    if set(activity) != want:
        return None
    return activity


def _sample(plan, net_marker, include_gpu=True):
    values = []
    for disk in plan["disks"]:
        stats = _sysfs_text_timed(
            str(Path("/sys/class/block") / disk["name"] / "stat"),
            max_bytes=256,
        ).split()
        values.append(int(stats[2]) + int(stats[6]))
    if plan["run_net"]:
        values.append(net_marker.stat().st_mtime_ns if net_marker.exists() else 0)
    if include_gpu and plan.get("mode") == "require":
        bdfs = [gpu.get("bdf") for gpu in (plan.get("path") or {}).get("gpus") or []]
        activity = _gpu_activity(bdfs)
        acc = plan.setdefault("_gpu_pcie_acc", {})
        if activity:
            for bdf, sample in activity.items():
                # PCIe proves transfer. Utilization keeps a compute phase such as gpu_burn
                # from looking idle when the buffers are already on the device.
                if int(sample.get("pcie") or 0) > 0 or int(sample.get("util") or 0) >= 1:
                    acc[bdf] = int(acc.get(bdf) or 0) + 1
        # One slot per GPU so a silent GPU cannot hide behind another GPU's traffic.
        for bdf in bdfs:
            values.append(int(acc.get(_norm_gpu_bdf(bdf)) or 0))
        if not bdfs:
            values.append(0)
    return values


def _finish(root: Path, result: dict, rc: int) -> int:
    status = "PASS" if rc == 0 else ("ERROR" if result.get("precondition") else "FAIL")
    result["status"] = status
    result["exit_code"] = rc
    plan = result.get("plan")
    if isinstance(plan, dict):
        plan.pop("_gpu_pcie_acc", None)
    (root / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
    return rc


def run_gpu_with_companions(
    gpu_cmd,
    *,
    suite,
    suite_argv,
    log_dir,
    repo_root,
    switchinfo="",
    cwd=None,
    env=None,
    logger=None,
    mode="auto",
    host="",
    inventory="",
) -> int:
    """Run the GPU suite and, when devices allow, disk and NIC stress with it."""
    if suite not in GPU_SUITES:
        from comm.proc_timeout import run_bounded
        return run_bounded(
            gpu_cmd, max(86400, companion_ssh_budget(suite, suite_argv)),
            cwd=cwd, env=env, check=False,
        )

    mode = str(mode or "auto").strip().lower() or "auto"
    duration = effective_duration(suite, suite_argv)
    try:
        plan = plan_companions(switchinfo, mode=mode, host=host, inventory=inventory)
    except Exception as exc:
        plan = {
            "mode": mode, "disks": [], "disk_error": str(exc), "nics": [], "nics_up": [],
            "run_disk": False, "run_net": False,
        }
        if logger:
            logger.error("companion discover failed: %s", exc)
        os.makedirs(log_dir, exist_ok=True)
        with open(os.path.join(log_dir, "plan.json"), "w", encoding="utf-8") as fh:
            json.dump(plan, fh, indent=2, ensure_ascii=False)
        root = Path(log_dir).resolve()
        result = {"gpu_rc": None, "companion_rc": 1, "stop_reason": str(exc), "notes": [],
                  "plan": plan, "overlap_s": 0.0, "gpu_window_s": 0.0,
                  "precondition": mode == "require"}
        return _finish(root, result, 2 if mode == "require" else 1)
    os.makedirs(log_dir, exist_ok=True)
    with open(os.path.join(log_dir, "plan.json"), "w", encoding="utf-8") as fh:
        json.dump({"duration": duration, **plan}, fh, indent=2, ensure_ascii=False)
    if logger:
        logger.info(
            "companion plan suite=%s mode=%s duration=%ss disk=%s net=%s",
            suite, mode, duration or "follow-gpu",
            "yes" if plan["run_disk"] else "no",
            "yes" if plan["run_net"] else "no",
        )
    root = Path(log_dir).resolve()
    result = {"gpu_rc": None, "companion_rc": 1, "stop_reason": "", "notes": [],
              "plan": plan, "overlap_s": 0.0, "gpu_window_s": 0.0,
              "mode": mode, "duration_budget_s": duration,
              "min_overlap_s": overlap_requirement(mode, duration, suite_argv)}
    if mode == "require" and not plan.get("precondition_error"):
        live_error = live_path_error(plan, switchinfo)
        if live_error:
            plan["precondition_error"] = live_error
    if plan.get("precondition_error"):
        result["precondition"] = True
        result["stop_reason"] = plan["precondition_error"]
        result["companion_rc"] = 2
        result["plan"] = plan
        if logger:
            logger.error("companion: %s", plan["precondition_error"])
        with open(os.path.join(log_dir, "plan.json"), "w", encoding="utf-8") as fh:
            json.dump({"duration": duration, **plan}, fh, indent=2, ensure_ascii=False)
        return _finish(root, result, 2)
    watch_gpu = watch_gpu_activity(mode, suite)
    if watch_gpu:
        result["overlap_basis"] = "gpu_pcie+disk+net"
    elif mode == "require":
        result["overlap_basis"] = "gpu_pci+disk+net"
    else:
        result["overlap_basis"] = "disk+net"
    try:
        if plan.get("disk_error"):
            raise RuntimeError(plan["disk_error"])
        if mode == "require" and not (plan.get("run_disk") and plan.get("run_net")):
            result["precondition"] = True
            raise RuntimeError("前置条件不满足: 验收要求 GPU、NVMe、网卡同时在场")
        if not (plan["run_disk"] or plan["run_net"]):
            from comm.proc_timeout import run_bounded
            result["gpu_rc"] = run_bounded(
                gpu_cmd, max(86400, companion_ssh_budget(suite, suite_argv)),
                cwd=cwd, env=env, check=False,
            )
            result["companion_rc"] = 0
            return _finish(root, result, result["gpu_rc"])
        with ExitStack() as stack:
            def interrupted(signum, _frame):
                raise InterruptedError("收到信号 %s" % signum)
            if threading.current_thread() is threading.main_thread():
                for sig in (signal.SIGTERM, signal.SIGHUP):
                    stack.callback(signal.signal, sig, signal.signal(sig, interrupted))
            control = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=root)))
            stop = control / "stop"
            net_marker = control / "stop.net"
            child_env = dict(os.environ if env is None else env, COMPANION_STOP_FILE=str(stop))
            children = {}

            def launch(name, cmd, workdir=None):
                proc, fp = _popen(cmd, str(root / (name + ".log")), cwd=workdir, env=child_env)
                stack.callback(fp.close)
                stack.callback(_stop, proc)
                children[name] = proc

            if plan["run_disk"]:
                disk_log = Path(tempfile.mkdtemp(prefix="nvme_", dir=root))
                result["nvme_summary"] = str(disk_log / "summary.json")
                cmd = [sys.executable, os.path.join(repo_root, "nvme_perf", "run_nvme_perf.py"),
                       "--mode", "stress", "--together", "--stress-runtime", "30",
                       "--log-dir", str(disk_log)]
                for disk in plan["disks"]:
                    cmd.extend(["--disk", disk["name"]])
                if switchinfo:
                    cmd.extend(["--switchinfo", switchinfo])
                launch("nvme", cmd)
            if plan["run_net"]:
                net_dir = os.path.join(repo_root, "net_perf")
                cmd = ["/bin/bash", os.path.join(net_dir, "perf_test.sh"), "net", "--stress", "30"]
                for bdf in plan["nics_up"]:
                    cmd.extend(["--bdf", bdf])
                launch("net", cmd, net_dir)

            def check_children():
                for name, proc in children.items():
                    if proc.poll() is not None:
                        raise RuntimeError("%s 提前结束 rc=%s" % (name, proc.returncode))
                lost = _device_loss(plan)
                if lost:
                    raise RuntimeError(lost)

            # GPU 套件尚未启动，就绪阶段只等盘和网。GPU 活动从套件启动后开始计。
            prev = _sample(plan, net_marker, include_gpu=False)
            ready_by = time.monotonic() + 300
            while True:
                time.sleep(2)
                check_children()
                now = _sample(plan, net_marker, include_gpu=False)
                if now and all(b > a for a, b in zip(prev, now)):
                    break
                prev = now
                if time.monotonic() >= ready_by:
                    raise RuntimeError("300s 内未观测到所有计划负载的 I/O")

            gpu = subprocess.Popen(gpu_cmd, cwd=cwd, env=env, start_new_session=True)
            stack.callback(_stop, gpu)
            start = tick = last_flow = time.monotonic()
            prev = _sample(plan, net_marker, include_gpu=watch_gpu)
            gpu_active = not watch_gpu
            startup_s = 0.0
            companion_n = len(plan.get("disks") or []) + (1 if plan.get("run_net") else 0)
            # 套件配置文件也能覆盖时长，不能把 CLI 默认时长当成真实运行时长。
            max_window = float(child_env.get("COMPANION_MAX_SECONDS", max(7 * 86400, duration + 1800)))
            if not 0 < max_window < float("inf"):
                raise ValueError("COMPANION_MAX_SECONDS 必须为有限正数")
            while gpu.poll() is None:
                time.sleep(2)
                check_children()
                if gpu.poll() is not None:
                    break
                now = _sample(plan, net_marker, include_gpu=watch_gpu)
                t = time.monotonic()
                result["gpu_window_s"] = t - start
                if t - start >= max_window:
                    raise RuntimeError("达到混载运行总时限 %ss" % max_window)
                companions_moving = (
                    companion_n == 0
                    or all(b > a for a, b in zip(prev[:companion_n], now[:companion_n]))
                )
                if watch_gpu and not gpu_active:
                    # GPU 套件启动期间只要求盘和网继续打流，GPU 活动另给启动窗口。
                    if companions_moving:
                        last_flow = t
                    elif t - last_flow >= 60:
                        raise RuntimeError("连续 60s 未观测到所有计划负载同时产生 I/O")
                    gpu_moving = bool(now[companion_n:]) and all(
                        b > a for a, b in zip(prev[companion_n:], now[companion_n:])
                    )
                    if companions_moving and gpu_moving:
                        gpu_active = True
                        startup_s = t - start
                        last_flow = t
                    elif t - start >= GPU_STARTUP_S:
                        raise RuntimeError("%ss 内未观测到目标 GPU 开始工作" % GPU_STARTUP_S)
                    prev, tick = now, t
                    continue
                if all(b > a for a, b in zip(prev, now)):
                    result["overlap_s"] += t - tick
                    last_flow = t
                elif t - last_flow >= 60:
                    raise RuntimeError("连续 60s 未观测到所有计划负载同时产生 I/O")
                prev, tick = now, t
            result["gpu_rc"] = gpu.returncode
            result["gpu_window_s"] = time.monotonic() - start
            result["gpu_startup_s"] = round(startup_s, 3)
            if gpu.returncode:
                raise RuntimeError("GPU 套件退出 rc=%s" % gpu.returncode)
            if watch_gpu and not gpu_active:
                raise RuntimeError("目标 GPU 在套件结束前没有开始工作")
            check_children()
            stop.touch()
            end = time.monotonic() + 150
            for name, proc in children.items():
                rc = proc.wait(timeout=max(.1, end - time.monotonic()))
                if rc:
                    raise RuntimeError("%s 收尾失败 rc=%s" % (name, rc))
            if plan["run_disk"] and _summary_failed(result["nvme_summary"]):
                raise RuntimeError("NVMe 缺少当次成功校验结果")
            if not result["overlap_s"]:
                raise RuntimeError("没有可验证的混载重叠区间")
            active_window = max(0.0, result["gpu_window_s"] - startup_s)
            fraction = result["overlap_s"] / (active_window or result["gpu_window_s"])
            result["overlap_fraction"] = round(fraction, 4)
            if mode == "require":
                tail = suite_tail_s(suite)
                if duration and result["gpu_window_s"] + tail < duration:
                    raise RuntimeError("GPU 套件运行 %.1fs，短于验收时长 %ss" %
                                       (result["gpu_window_s"], duration))
                if result["overlap_s"] + OVERLAP_SLACK_S < active_window:
                    raise RuntimeError("有效混载 %.1fs 未覆盖 GPU 工作窗口 %.1fs" %
                                       (result["overlap_s"], active_window))
                if duration and result["overlap_s"] + startup_s + tail < duration:
                    raise RuntimeError("有效混载 %.1fs 加启动 %.1fs 不足验收时长 %ss" %
                                       (result["overlap_s"], startup_s, duration))
            else:
                if fraction < .90:
                    raise RuntimeError("有效混载仅占 GPU 套件运行窗口 %.1f%%，要求至少 90%%" % (100 * fraction))
                need = result["min_overlap_s"]
                if need and result["overlap_s"] < need:
                    raise RuntimeError("有效混载时间 %.1fs 不足指定时长 %ss 的 90%%" %
                                       (result["overlap_s"], duration))
            result["companion_rc"] = 0
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        result["stop_reason"] = str(exc)
        if logger:
            logger.error("companion: %s", exc)
        if result.get("precondition"):
            result["companion_rc"] = 2
    rc = 2 if result.get("precondition") else (result["gpu_rc"] or result["companion_rc"])
    return _finish(root, result, int(rc or 0))


def _summary_failed(path: str) -> bool:
    if not path or not os.path.isfile(path):
        return True
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return True
    return not isinstance(data, dict) or data.get("skipped") or data.get("pass") is not True or not data.get("cases")


def main(argv=None):
    import argparse
    import json as _json

    parser = argparse.ArgumentParser(description="GPU 压测期间并行盘和网络压测")
    parser.add_argument("--suite", required=True)
    parser.add_argument("--suite-argv", default="[]")
    parser.add_argument("--log-dir", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--switchinfo", default="")
    parser.add_argument("--companion", default="auto", choices=("auto", "require"))
    parser.add_argument("--host", default="")
    parser.add_argument("--inventory", default="")
    parser.add_argument("--cwd", default="")
    parser.add_argument("gpu_cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    gpu_cmd = list(args.gpu_cmd or [])
    if gpu_cmd and gpu_cmd[0] == "--":
        gpu_cmd = gpu_cmd[1:]
    if not gpu_cmd:
        parser.error("missing GPU command")
    switchinfo = args.switchinfo if args.switchinfo and os.path.isfile(args.switchinfo) else ""
    rc = run_gpu_with_companions(
        gpu_cmd,
        suite=args.suite,
        suite_argv=_json.loads(args.suite_argv),
        log_dir=args.log_dir,
        repo_root=args.repo,
        switchinfo=switchinfo,
        cwd=args.cwd or None,
        env=os.environ.copy(),
        mode=args.companion,
        host=args.host,
        inventory=args.inventory,
    )
    return rc


if __name__ == "__main__":
    sys.exit(main())
