#!/usr/bin/env python3
"""Collect DUT OS / hardware / add-in card / FRU inventory into the reboot log dir.

Best-effort: failures are logged as warnings and never abort the stress run.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import time
from datetime import datetime, timezone

from .remote_checks import get_log_dir_path
from .utils import remote_capture_output

_comm_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _comm_dir not in __import__("sys").path:
    __import__("sys").path.insert(0, _comm_dir)

from comm.ssh_ops import remotecmd, remotecp

# Section markers in the remote dump (ASCII, easy to split).
_SECTION_RE = re.compile(r"^===== ([A-Z0-9_]+) =====\s*$", re.M)

# Remote collector: print labeled sections. Missing tools → note, continue.
_REMOTE_INVENTORY_SCRIPT = r'''
set +e
section() { printf '\n===== %s =====\n' "$1"; }

section HOST
hostname 2>/dev/null
hostname -f 2>/dev/null
date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null

section OS
uname -a 2>/dev/null
[ -f /etc/os-release ] && cat /etc/os-release
command -v hostnamectl >/dev/null 2>&1 && hostnamectl 2>/dev/null
[ -f /proc/version ] && cat /proc/version

section KERNEL_CMDLINE
[ -f /proc/cmdline ] && cat /proc/cmdline

section CPU
command -v lscpu >/dev/null 2>&1 && lscpu 2>/dev/null
echo '--- /proc/cpuinfo (model name / processors) ---'
if [ -f /proc/cpuinfo ]; then
  grep -E '^(processor|model name|cpu cores|siblings|vendor_id|cpu MHz)' /proc/cpuinfo 2>/dev/null | head -n 80
fi

section MEMORY
command -v free >/dev/null 2>&1 && free -h 2>/dev/null
echo '--- /proc/meminfo (top) ---'
[ -f /proc/meminfo ] && head -n 20 /proc/meminfo
echo '--- dmidecode -t memory ---'
if command -v dmidecode >/dev/null 2>&1; then
  dmidecode -t memory 2>/dev/null || echo 'dmidecode -t memory failed'
else
  echo 'dmidecode unavailable'
fi

section DISK
command -v lsblk >/dev/null 2>&1 && lsblk -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,MODEL,SERIAL,TRAN,ROTA 2>/dev/null
command -v df >/dev/null 2>&1 && df -hT 2>/dev/null
command -v lsblk >/dev/null 2>&1 && lsblk -d -o NAME,SIZE,MODEL,SERIAL,TRAN 2>/dev/null

section PCI_DEVICES
command -v lspci >/dev/null 2>&1 && lspci -nn 2>/dev/null
echo '--- lspci -nnk (with kernel driver) ---'
command -v lspci >/dev/null 2>&1 && lspci -nnk 2>/dev/null

section DMI_SYSTEM
command -v dmidecode >/dev/null 2>&1 && dmidecode -t system 2>/dev/null || echo 'dmidecode unavailable'

section DMI_CHASSIS
command -v dmidecode >/dev/null 2>&1 && dmidecode -t chassis 2>/dev/null || echo 'dmidecode unavailable'

section DMI_BASEBOARD
command -v dmidecode >/dev/null 2>&1 && dmidecode -t baseboard 2>/dev/null || echo 'dmidecode unavailable'

section DMI_PROCESSOR
command -v dmidecode >/dev/null 2>&1 && dmidecode -t processor 2>/dev/null || echo 'dmidecode unavailable'

section FRU
if command -v ipmitool >/dev/null 2>&1; then
  ipmitool fru print 2>/dev/null || echo 'ipmitool fru print failed (no BMC / no permission?)'
  echo '--- ipmitool mc info ---'
  ipmitool mc info 2>/dev/null || true
  echo '--- ipmitool fru list ---'
  ipmitool fru list 2>/dev/null || true
else
  echo 'ipmitool unavailable'
fi

section GPU_ACCEL
command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L 2>/dev/null
command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi --query-gpu=name,pci.bus_id,driver_version,memory.total --format=csv 2>/dev/null
command -v rocm-smi >/dev/null 2>&1 && rocm-smi -i 2>/dev/null
true
'''


def _split_sections(text: str) -> dict[str, str]:
    text = text or ""
    matches = list(_SECTION_RE.finditer(text))
    if not matches:
        return {"RAW": text.strip()} if text.strip() else {}
    sections = {}
    for i, m in enumerate(matches):
        name = m.group(1)
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        sections[name] = body
    return sections


def _first_dmi_field(section_text: str, key: str) -> str:
    if not section_text:
        return ""
    pat = re.compile(rf"^\s*{re.escape(key)}:\s*(.+)\s*$", re.I | re.M)
    m = pat.search(section_text)
    return (m.group(1).strip() if m else "") or ""


def parse_memory_summary(memory_section: str) -> str:
    """Parse free -h / meminfo into one summary line.

    Handles English ``Mem:`` and Chinese locale ``内存：`` / ``内存:``.
    Falls back to MemTotal from /proc/meminfo.
    """
    text = memory_section or ""
    if not text.strip():
        return ""
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        sl = s.lower()
        if sl.startswith("mem:"):
            return s
        # zh_CN free -h: "内存：  503Gi  4.6Gi  ..."
        if s.startswith("内存") and ("：" in s or ":" in s):
            return re.sub(r"^内存\s*[：:]\s*", "Mem: ", s, count=1)
    m = re.search(r"^MemTotal:\s*(\d+)\s*kB", text, re.M | re.I)
    if m:
        kb = int(m.group(1))
        gib = kb / (1024.0 * 1024.0)
        if gib >= 1.0:
            return "MemTotal: %.0fGi (%d kB)" % (gib, kb)
        return "MemTotal: %.0fMi (%d kB)" % (kb / 1024.0, kb)
    return ""


def _size_to_mb(size_text: str) -> int | None:
    """Parse dmidecode Size field to MiB (None if empty / No Module Installed)."""
    text = (size_text or "").strip()
    if not text or text.lower().startswith("no module"):
        return None
    m = re.match(r"^(\d+)\s*(MB|GB|TB|MiB|GiB|TiB)?$", text, re.I)
    if not m:
        return None
    n = int(m.group(1))
    unit = (m.group(2) or "MB").upper()
    if unit in ("TB", "TIB"):
        return n * 1024 * 1024
    if unit in ("GB", "GIB"):
        return n * 1024
    return n


def _fmt_mb(mb: int) -> str:
    if mb >= 1024 * 1024 and mb % (1024 * 1024) == 0:
        return "%dTB" % (mb // (1024 * 1024))
    if mb >= 1024 and mb % 1024 == 0:
        return "%dGB" % (mb // 1024)
    if mb >= 1024:
        return "%.1fGB" % (mb / 1024.0)
    return "%dMB" % mb


def parse_dmidecode_memory(memory_section: str) -> dict:
    """Parse ``dmidecode -t memory`` into installed DIMMs + one-line summary.

    Returns::
      {
        "summary": "8x64GB DDR5 @5600MT/s Hynix; installed 512GB; slots 8/32",
        "max_capacity": "8 TB",
        "ecc": "Single-bit ECC",
        "slot_total": 32,
        "installed_count": 8,
        "installed_mb": 524288,
        "dimms": [ {locator, size, type, speed, manufacturer, part_number, serial, ...}, ... ],
      }
    """
    text = memory_section or ""
    out = {
        "summary": "",
        "max_capacity": "",
        "ecc": "",
        "slot_total": 0,
        "installed_count": 0,
        "installed_mb": 0,
        "dimms": [],
    }
    if not text.strip():
        return out

    # Physical Memory Array (type 16)
    arr_m = re.search(
        r"Physical Memory Array\n(?P<body>(?:^\t.*\n)+)",
        text,
        re.M,
    )
    if arr_m:
        body = arr_m.group("body")
        out["max_capacity"] = _first_dmi_field(body, "Maximum Capacity")
        out["ecc"] = _first_dmi_field(body, "Error Correction Type")
        nd = _first_dmi_field(body, "Number Of Devices")
        if nd.isdigit():
            out["slot_total"] = int(nd)

    # Memory Device blocks (type 17)
    for m in re.finditer(
        r"Memory Device\n(?P<body>(?:^\t.*\n?)+)",
        text,
        re.M,
    ):
        body = m.group("body")
        size = _first_dmi_field(body, "Size")
        mb = _size_to_mb(size)
        out["slot_total"] = out["slot_total"] or 0
        # Count every Memory Device as a slot if array Number Of Devices missing.
        if not arr_m:
            out["slot_total"] += 1
        if mb is None:
            continue
        dimm = {
            "locator": _first_dmi_field(body, "Locator"),
            "bank": _first_dmi_field(body, "Bank Locator"),
            "size": size,
            "size_mb": mb,
            "type": _first_dmi_field(body, "Type"),
            "speed": _first_dmi_field(body, "Speed"),
            "configured_speed": _first_dmi_field(body, "Configured Memory Speed"),
            "manufacturer": _first_dmi_field(body, "Manufacturer"),
            "part_number": _first_dmi_field(body, "Part Number").strip(),
            "serial": _first_dmi_field(body, "Serial Number"),
            "form_factor": _first_dmi_field(body, "Form Factor"),
            "rank": _first_dmi_field(body, "Rank"),
        }
        out["dimms"].append(dimm)
        out["installed_count"] += 1
        out["installed_mb"] += mb

    if not out["dimms"]:
        if "dmidecode" in text.lower() and "memory device" not in text.lower():
            out["summary"] = "dmidecode memory: no Memory Device records"
        return out

    # Group by size/type/speed/vendor for compact summary.
    groups: dict[tuple, int] = {}
    for d in out["dimms"]:
        key = (
            d.get("size") or "",
            d.get("type") or "",
            d.get("speed") or "",
            d.get("manufacturer") or "",
        )
        groups[key] = groups.get(key, 0) + 1
    parts = []
    for (size, typ, speed, mfr), n in sorted(groups.items(), key=lambda x: (-x[1], x[0])):
        bit = "%dx%s" % (n, size.replace(" ", ""))
        if typ and typ.lower() != "unknown":
            bit += " %s" % typ
        if speed and speed.lower() != "unknown":
            bit += " @%s" % speed.replace(" ", "")
        if mfr and mfr.lower() not in ("unknown", "none"):
            bit += " %s" % mfr
        parts.append(bit)
    summary = "; ".join(parts)
    summary += "; installed %s" % _fmt_mb(out["installed_mb"])
    if out["slot_total"]:
        summary += "; slots %s/%s" % (out["installed_count"], out["slot_total"])
    if out["max_capacity"]:
        summary += "; max %s" % out["max_capacity"]
    if out["ecc"]:
        summary += "; ECC %s" % out["ecc"]
    out["summary"] = summary
    return out


def _detect_server_like(sections: dict[str, str]) -> dict:
    chassis = sections.get("DMI_CHASSIS") or ""
    fru = sections.get("FRU") or ""
    chassis_type = _first_dmi_field(chassis, "Type")
    type_l = chassis_type.lower()
    server_type_hit = any(
        x in type_l
        for x in (
            "server",
            "rack mount",
            "blade",
            "multi-system",
            "main server",
            "expansion chassis",
        )
    )
    fru_ok = bool(fru.strip()) and "unavailable" not in fru.lower() and "failed" not in fru.lower()[:80]
    bmc_hint = "mc info" in fru.lower() or "device id" in fru.lower() or fru_ok
    return {
        "chassis_type": chassis_type,
        "is_server_like": bool(server_type_hit or bmc_hint),
        "fru_available": bool(fru_ok),
        "reasons": [
            x
            for x in (
                "chassis_type" if server_type_hit else "",
                "bmc_or_fru" if bmc_hint else "",
            )
            if x
        ],
    }


def _summarize(sections: dict[str, str], host: str) -> dict:
    os_sec = sections.get("OS") or ""
    pretty = ""
    for line in os_sec.splitlines():
        if line.startswith("PRETTY_NAME="):
            pretty = line.split("=", 1)[1].strip().strip('"')
            break
    uname = ""
    for line in os_sec.splitlines():
        if line.startswith("Linux ") or "GNU/Linux" in line or line.startswith("Darwin"):
            uname = line.strip()
            break
    if not uname:
        for line in os_sec.splitlines():
            if line.strip():
                uname = line.strip()
                break

    cpu_model = ""
    lscpu = sections.get("CPU") or ""
    m = re.search(r"^Model name:\s*(.+)$", lscpu, re.M)
    if m:
        cpu_model = m.group(1).strip()
    else:
        m = re.search(r"^model name\s*:\s*(.+)$", lscpu, re.M | re.I)
        if m:
            cpu_model = m.group(1).strip()

    mem_sec = sections.get("MEMORY") or ""
    mem_line = parse_memory_summary(mem_sec)
    mem_dmi = parse_dmidecode_memory(mem_sec)

    pci = sections.get("PCI_DEVICES") or ""
    pci_lines = [ln for ln in pci.splitlines() if ln.strip() and not ln.startswith("---")]
    # Prefer the first lspci -nn block only (before -nnk section)
    pci_nn = []
    for ln in pci_lines:
        if "lspci -nnk" in ln:
            break
        if re.match(r"^[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.", ln):
            pci_nn.append(ln.strip())

    server = _detect_server_like(sections)
    return {
        "host": host,
        "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "os_pretty_name": pretty,
        "uname": uname,
        "cpu_model": cpu_model,
        "memory_free_line": mem_line,
        "memory_dmi_line": mem_dmi.get("summary") or "",
        "memory_dmi": mem_dmi,
        "system_manufacturer": _first_dmi_field(sections.get("DMI_SYSTEM") or "", "Manufacturer"),
        "system_product_name": _first_dmi_field(sections.get("DMI_SYSTEM") or "", "Product Name"),
        "system_serial_number": _first_dmi_field(sections.get("DMI_SYSTEM") or "", "Serial Number"),
        "baseboard_product": _first_dmi_field(sections.get("DMI_BASEBOARD") or "", "Product Name"),
        "pci_device_count": len(pci_nn),
        "pci_devices_nn": pci_nn[:200],
        "server": server,
        "sections_present": sorted(sections.keys()),
    }


def _write_remote_script(logger, host, username, password, ssh_timeout, remote_path="/tmp/reboottest_host_inventory.sh"):
    # Upload via a short python heredoc over SSH to avoid local quoting hell.
    # Prefer printf-based write of base64.
    import base64

    payload = base64.b64encode(_REMOTE_INVENTORY_SCRIPT.encode("utf-8")).decode("ascii")
    # chunk to keep command line reasonable
    chunk = 600
    parts = [payload[i : i + chunk] for i in range(0, len(payload), chunk)]
    cmds = [
        f"rm -f {shlex.quote(remote_path)} {shlex.quote(remote_path)}.b64",
    ]
    for p in parts:
        cmds.append(f"printf '%s' {shlex.quote(p)} >> {shlex.quote(remote_path)}.b64")
    cmds.append(
        f"base64 -d {shlex.quote(remote_path)}.b64 > {shlex.quote(remote_path)} "
        f"&& chmod +x {shlex.quote(remote_path)} "
        f"&& rm -f {shlex.quote(remote_path)}.b64"
    )
    for c in cmds:
        rc = remotecmd(c, logger, host, username, password, timeout=ssh_timeout, quiet=True)
        if rc != 0:
            return False, remote_path
    return True, remote_path


def _sync_inventory_excel(logger, log_dir, host=None):
    try:
        from .iteration_report import load_state, save_state, write_excel
        state = load_state(log_dir)
        if host:
            state["host"] = host
        save_state(log_dir, state)
        xlsx = write_excel(log_dir, state)
        if logger and xlsx:
            logger.info(f"[host-inv] synced into excel: {xlsx}")
    except Exception as e:
        if logger:
            logger.warning(f"[host-inv] sync excel skipped: {e}")


def ensure_host_inventory(
    logger,
    host,
    username,
    password,
    ssh_timeout=30,
    cmd_timeout=180,
):
    """Ensure host_inventory.* under this logger's dir.

    Same-run only: reuse immediate parent (workflow step dir),
    never ``artifacts/logs/<category>``. Else remote collect once.
    """
    import shutil
    from comm.paths import is_logs_category_root

    log_dir = get_log_dir_path(logger)
    if not log_dir:
        if logger:
            logger.warning("[host-inv] skipped: no log dir")
        return False, None
    try:
        os.makedirs(log_dir, exist_ok=True)
    except Exception as e:
        if logger:
            logger.warning(f"[host-inv] mkdir failed: {e}")
        return False, None

    local_txt = os.path.join(log_dir, "host_inventory.txt")
    local_json = os.path.join(log_dir, "host_inventory.json")
    if os.path.isfile(local_txt):
        return True, None

    parent = os.path.dirname(os.path.abspath(log_dir))
    if not is_logs_category_root(parent):
        parent_txt = os.path.join(parent, "host_inventory.txt")
        parent_json = os.path.join(parent, "host_inventory.json")
        if os.path.isfile(parent_txt):
            try:
                shutil.copy2(parent_txt, local_txt)
                if os.path.isfile(parent_json):
                    shutil.copy2(parent_json, local_json)
                if logger:
                    logger.info(
                        "[host-inv] reused same-run parent inventory → %s",
                        local_txt,
                    )
                _sync_inventory_excel(logger, log_dir, host=host)
                return True, None
            except Exception as e:
                if logger:
                    logger.warning(
                        "[host-inv] copy from parent failed: %s; will re-collect", e,
                    )

    return collect_host_inventory(
        logger, host, username, password,
        ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout,
    )


def collect_host_inventory(
    logger,
    host,
    username,
    password,
    ssh_timeout=30,
    cmd_timeout=180,
):
    """Capture inventory; write host_inventory.txt / .json under log dir.

    Returns (ok: bool, summary: dict|None).
    """
    log_dir = get_log_dir_path(logger)
    if not log_dir:
        if logger:
            logger.warning("[host-inv] skipped: no log dir")
        return False, None
    try:
        os.makedirs(log_dir, exist_ok=True)
    except Exception as e:
        if logger:
            logger.warning(f"[host-inv] mkdir failed: {e}")
        return False, None

    if logger:
        logger.info("========== collect host inventory (OS / CPU / mem / disk / PCI / FRU) ==========")

    timeout = max(float(cmd_timeout or 120), float(ssh_timeout or 30) + 60.0)
    remote_out = "/tmp/reboottest_host_inventory.txt"
    ok_script, remote_script = _write_remote_script(
        logger, host, username, password, ssh_timeout
    )
    text = ""
    if ok_script:
        run_cmd = (
            f"bash {shlex.quote(remote_script)} > {shlex.quote(remote_out)} 2>&1; "
            f"ec=$?; "
            f"wc -c {shlex.quote(remote_out)} 2>/dev/null; "
            f"exit $ec"
        )
        rc = remotecmd(
            run_cmd, logger, host, username, password,
            timeout=int(timeout), quiet=False,
        )
        local_txt = os.path.join(log_dir, "host_inventory.txt")
        cp = remotecp(
            local_txt, remote_out, logger, action="get",
            ip=host, username=username, password=password, timeout=ssh_timeout,
        )
        if cp == 0 and os.path.isfile(local_txt):
            try:
                with open(local_txt, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except Exception as e:
                if logger:
                    logger.warning(f"[host-inv] read local dump failed: {e}")
        else:
            if logger:
                logger.warning(f"[host-inv] pull dump failed rc_run={rc} cp={cp}; fallback capture")
            # Fallback: stream script stdout directly
            rc2, out, err = remote_capture_output(
                logger, host, username, password,
                f"bash {shlex.quote(remote_script)}",
                timeout=timeout,
            )
            text = (out or "") + (("\n" + err) if err else "")
            if text.strip():
                try:
                    with open(local_txt, "w", encoding="utf-8") as f:
                        f.write(text)
                except Exception:
                    pass
        # cleanup remote temp
        remotecmd(
            f"rm -f {shlex.quote(remote_script)} {shlex.quote(remote_out)}",
            logger, host, username, password, timeout=ssh_timeout, quiet=True,
        )
    else:
        if logger:
            logger.warning("[host-inv] script upload failed; fallback inline capture")
        # Minimal fallback without uploaded script
        fallback = (
            "echo '===== OS ====='; uname -a; cat /etc/os-release 2>/dev/null; "
            "echo '===== CPU ====='; lscpu 2>/dev/null; "
            "echo '===== MEMORY ====='; free -h 2>/dev/null; "
            "echo '===== DISK ====='; lsblk 2>/dev/null; df -hT 2>/dev/null; "
            "echo '===== PCI_DEVICES ====='; lspci -nn 2>/dev/null; "
            "echo '===== DMI_SYSTEM ====='; dmidecode -t system 2>/dev/null; "
            "echo '===== DMI_CHASSIS ====='; dmidecode -t chassis 2>/dev/null; "
            "echo '===== FRU ====='; ipmitool fru print 2>/dev/null || echo unavailable"
        )
        rc2, out, err = remote_capture_output(
            logger, host, username, password, fallback, timeout=timeout,
        )
        text = (out or "") + (("\n" + err) if err else "")
        local_txt = os.path.join(log_dir, "host_inventory.txt")
        try:
            with open(local_txt, "w", encoding="utf-8") as f:
                f.write(text)
        except Exception as e:
            if logger:
                logger.warning(f"[host-inv] write txt failed: {e}")
            return False, None

    sections = _split_sections(text)
    summary = _summarize(sections, host)
    summary["log_dir"] = log_dir
    local_json = os.path.join(log_dir, "host_inventory.json")
    try:
        with open(local_json, "w", encoding="utf-8") as f:
            json.dump({"summary": summary, "sections": sections}, f, ensure_ascii=False, indent=2)
    except Exception as e:
        if logger:
            logger.warning(f"[host-inv] write json failed: {e}")

    if logger:
        logger.info(
            f"[host-inv] os={summary.get('os_pretty_name') or summary.get('uname') or '?'} "
            f"cpu={summary.get('cpu_model') or '?'} "
            f"mem={summary.get('memory_free_line') or '?'} "
            f"mem_dmi={summary.get('memory_dmi_line') or '?'} "
            f"product={summary.get('system_product_name') or '?'} "
            f"pci={summary.get('pci_device_count')} "
            f"server_like={summary.get('server', {}).get('is_server_like')} "
            f"fru={summary.get('server', {}).get('fru_available')}"
        )
        logger.info(f"[host-inv] saved {os.path.join(log_dir, 'host_inventory.txt')}")
        logger.info(f"[host-inv] saved {local_json}")

    # Fold into iteration_report.xlsx early (and again each iteration refresh).
    _sync_inventory_excel(logger, log_dir, host=host)

    if logger:
        logger.info("========== collect host inventory done ==========")
    return True, summary
