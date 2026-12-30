# -*- coding: utf-8 -*-
"""Switch inventory collection (``diagnostics --list``) and its logging.

Extracted from ``runner.py`` so the controller-side orchestrator stays smaller.
``runner`` re-exports these names, so existing ``from .runner import
collect_switch_inventory`` call sites keep working.
"""
import os
import shlex
import time

from .remote_checks import get_log_dir_path, resolve_diag_bin
from .utils import remote_capture_output

_comm_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _comm_dir not in __import__("sys").path:
    __import__("sys").path.insert(0, _comm_dir)


def parse_diagnostics_list(text):
    """Parse `./diagnostics --list` table into dict rows (SN / FwVersion / ...)."""
    rows = []
    for raw in (text or "").splitlines():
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
        rows.append({
            "index": int(idx),
            "name": parts[1],
            "switch_id": parts[2],
            "sn": parts[3],
            "fw_version": parts[4],
            "nvme_name": parts[5],
            "pci_addr": parts[6],
            "type": parts[7],
        })
    return rows


def log_switch_inventory(logger, rows):
    if not rows:
        logger.warning("[switch] inventory empty (diagnostics --list returned no switch rows)")
        return
    logger.info("[switch] inventory (diagnostics --list):")
    header = f"  {'idx':<4} {'name':<12} {'sw_id':<6} {'sn':<32} {'fw_version':<40} {'pci_addr':<14} {'type'}"
    logger.info(header)
    logger.info("  " + "-" * (len(header) - 2))
    for r in rows:
        logger.info(
            f"  {r.get('index', ''):<4} {str(r.get('name', '')):<12} {str(r.get('switch_id', '')):<6} "
            f"{str(r.get('sn', '')):<32} {str(r.get('fw_version', '')):<40} "
            f"{str(r.get('pci_addr', '')):<14} {r.get('type', '')}"
        )


def _persist_inventory(logger, host, diag_tool_name, rows):
    """Save + publish switch_inventory.json for same-boot reuse."""
    if not rows:
        return None
    try:
        from comm.switch_inventory_snapshot import (
            build_inventory_payload, publish_inventory, save_inventory,
        )
    except Exception as e:
        logger.warning("[switch] inventory snapshot helper missing: %s", e)
        return None
    log_dir = get_log_dir_path(logger)
    payload = build_inventory_payload(rows, host=host, diag_tools=diag_tool_name)
    saved = save_inventory(payload, log_dir, logger=logger)
    wf = (os.environ.get("WORKFLOW_RUN_DIR") or "").strip()
    if saved and wf:
        publish_inventory(saved, wf, logger=logger)
    return saved


def live_switch_meps_on_host(logger, host, username, password, timeout=30):
    """Live switch MEP BDFs on the DUT. Empty when the scan cannot run."""
    try:
        from comm.switch_list_guard import parse_live_mep_text
    except Exception as e:
        if logger:
            logger.warning("[switch] live MEP scan helper missing: %s", e)
        return []
    cmd = "python3 /home/switch_list_guard.py --live-meps"
    try:
        rc, out, err = remote_capture_output(
            logger, host, username, password, cmd, timeout=max(15, int(timeout or 30)),
        )
    except Exception as e:
        if logger:
            logger.warning("[switch] live MEP scan failed: %s", e)
        return []
    if int(rc or 0) != 0:
        if logger:
            logger.warning(
                "[switch] live MEP scan rc=%s; keep diagnostics --list as parsed",
                rc,
            )
        return []
    return parse_live_mep_text((out or "") + "\n" + (err or ""))


def _inventory_gap(rows, live_meps):
    if not live_meps:
        return ""
    from comm.switch_list_guard import switch_list_gap
    return switch_list_gap(rows, live_meps)


def collect_switch_inventory(
    logger, host, username, password, diag_tool_name, cmd_timeout=120,
    retries=3, retry_delay=10, require_rows=False, prefer_snapshot=True,
):
    """Collect switch SN / FW version via diagnostics --list; save + log for later review.

    Call only AFTER switchinfo baseline collection: diagnostics may bind/load EP
    drivers (e.g. nvme) and would poison the switchinfo snapshot used for stress.

    prefer_snapshot: reuse workflow switch_inventory.json when present
    (gate → flash / reboot init → later steps). Survives host reboot
    (unlike uart_map); only tty remap is forced after reboot.

    Reboot path (default): informational only — failure after retries is warning,
    does not abort init; success keyed on rc==0 (unchanged).

    Flash path (require_rows=True): retry until switch rows appear; raise on failure.
    Also accepts absolute diagnostics binary path.

    retries: total attempts (default 3 = first try + 2 retries) for transient
    driver/tool startup races (e.g. FileNotFoundError: nvme).
    """
    if not diag_tool_name:
        msg = "[switch] inventory skipped: diag_tool_name empty"
        if require_rows:
            raise RuntimeError(msg)
        logger.warning(msg)
        return None

    if prefer_snapshot:
        try:
            from comm.switch_inventory_snapshot import (
                find_inventory_for_reuse, install_inventory,
                load_inventory, rows_from_inventory,
            )
            log_dir = get_log_dir_path(logger)
            snap = find_inventory_for_reuse(
                os.path.join(log_dir, "switch_inventory.json") if log_dir else "",
            )
            if snap:
                payload = load_inventory(snap)
                rows = rows_from_inventory(payload)
                if rows:
                    live = live_switch_meps_on_host(
                        logger, host, username, password, timeout=min(30, int(cmd_timeout or 30)),
                    )
                    gap = _inventory_gap(rows, live)
                    if gap:
                        logger.warning(
                            "[switch] inventory snapshot misses live MEP, --list live: %s (%s)",
                            snap, gap,
                        )
                    else:
                        install_inventory(snap, log_dir, logger=logger)
                        logger.info(
                            "[switch] reuse inventory snapshot %s (switches=%s)",
                            snap, len(rows),
                        )
                        log_switch_inventory(logger, rows)
                        return rows
        except Exception as e:
            logger.warning("[switch] inventory snapshot reuse failed (%s); --list live", e)

    attempts = max(1, int(retries or 1))
    delay = max(0, float(retry_delay or 0))
    diag_bin = resolve_diag_bin(diag_tool_name)
    # Reboot keeps package-relative cmd; abs path used by flashfw / explicit tool=/.
    if str(diag_tool_name).strip().startswith("/"):
        cmd = "%s --list" % shlex.quote(diag_bin)
    else:
        cmd = "cd /home/%s && ./diagnostics --list" % diag_tool_name
    text = ""
    rc = 1
    err = ""
    for attempt in range(1, attempts + 1):
        rc, out, err = remote_capture_output(logger, host, username, password, cmd, timeout=cmd_timeout)
        text = (out or "") + (("\n" + err) if err else "")
        rows = parse_diagnostics_list(text)
        live = live_switch_meps_on_host(
            logger, host, username, password, timeout=min(30, int(cmd_timeout or 30)),
        )
        gap = _inventory_gap(rows, live)
        if require_rows:
            # flashfw: need actual switch rows (rc alone is not enough when not-in-link)
            if rows and not gap:
                break
            logger.warning(
                f"[switch] diagnostics --list attempt {attempt}/{attempts} "
                f"rc={rc}, rows={len(rows)}, gap={gap or '-'}, "
                f"err={(err or text or '').strip().splitlines()[:1]}"
            )
        else:
            # reboot: original logic — success on rc==0, unless live MEPs are missing
            if rc == 0 and not gap:
                break
            logger.warning(
                f"[switch] diagnostics --list failed attempt {attempt}/{attempts} "
                f"rc={rc}, gap={gap or '-'}, err={err}"
            )
        if attempt < attempts and delay > 0:
            logger.info(f"[switch] wait {delay:.0f}s then retry diagnostics --list "
                        f"(driver/tool may still be settling)")
            time.sleep(delay)

    rows = parse_diagnostics_list(text)
    live = live_switch_meps_on_host(
        logger, host, username, password, timeout=min(30, int(cmd_timeout or 30)),
    )
    gap = _inventory_gap(rows, live)
    if require_rows:
        if not rows or gap:
            raise RuntimeError(
                "diagnostics --list failed after %s attempts (need switch inventory). gap=%s last=%s"
                % (attempts, gap or "-", (text.strip()[:200] or "<empty>"))
            )
    elif rc != 0:
        logger.warning(f"[switch] diagnostics --list failed after {attempts} attempts, skip inventory")
        return None
    elif gap:
        logger.warning(
            "[switch] diagnostics --list does not cover live MEP after %s attempts, skip inventory: %s",
            attempts, gap,
        )
        return None
    log_switch_inventory(logger, rows)
    _persist_inventory(logger, host, diag_tool_name, rows)
    return rows


def log_port_bdf_map(logger, payload):
    maps = (payload or {}).get("maps") or []
    if not maps:
        logger.warning("[switch] port↔bdf map empty")
        return
    logger.info("[switch] port↔bdf map (diagnostics Prim/Sec == bridge bus):")
    for m in maps:
        logger.info(f"  switch_index={m.get('switch_index')} diagnostics={m.get('diagnostics')}")
        hdr = f"  {'Port':>4} {'Type':<4} {'State':<5} {'Prim':>4} {'Sec':>4} {'BDF':<14} Downstream"
        logger.info(hdr)
        logger.info("  " + "-" * (len(hdr) - 2))
        for p in m.get("ports") or []:
            ds = ",".join(d.get("bdf", "") for d in (p.get("downstream") or [])[:3])
            if len(p.get("downstream") or []) > 3:
                ds += ",..."
            logger.info(
                f"  {p.get('port', ''):>4} {str(p.get('type') or ''):<4} {str(p.get('state') or ''):<5} "
                f"{p.get('primary_bus') or '-':>4} {p.get('secondary_bus') or '-':>4} "
                f"{(p.get('bdf') or 'UNMATCHED'):<14} {ds}"
            )
        unmatched = [p.get("port") for p in (m.get("ports") or []) if not p.get("match_ok")]
        if unmatched:
            logger.warning(f"  unmatched ports: {unmatched}")
