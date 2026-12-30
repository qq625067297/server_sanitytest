# -*- coding: utf-8 -*-
"""In-band anomaly diagnostics capture + Port↔BDF map collection.

Extracted from ``runner.py`` so the controller-side orchestrator stays smaller.
``runner`` re-exports these names, so existing ``from .runner import ...`` call
sites (and the tests that patch ``stress.reboottest.runner``) keep working.
"""
import json
import os
import re
import shutil
import time

_comm_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _comm_dir not in __import__("sys").path:
    __import__("sys").path.insert(0, _comm_dir)

from comm.ssh_ops import remotecp, remotecmd

from .remote_checks import get_log_dir_path, is_dut_diag_bin, resolve_diag_bin
from .switch_inventory import log_port_bdf_map
from .utils import remote_capture_output


def _diag_cwd_and_bin(tool):
    """Return ``(cwd, diagnostics_cmd)`` for package name or DUT absolute path."""
    import shlex

    text = str(tool or "").strip()
    if is_dut_diag_bin(text):
        diag_bin = resolve_diag_bin(text)
        diag_dir = os.path.dirname(diag_bin) or "."
        return shlex.quote(diag_dir), shlex.quote(diag_bin)
    return "/home/%s" % text, "./diagnostics"

# Link / CE / card-loss anomalies that warrant in-band diagnostics capture.
_DIAG_CAPTURE_ERROR_KEYS = (
    "current_speed_not_match_cap_speed",
    "current_width_not_match_cap_width",
    "ce_error",
    "devsta_error",
    "switch_or_ep_lost",
    "driver_lost_or_mismatch",
)
_ANOMALY_MSG_RE = re.compile(
    r"sw-(\d+):([^:]+):([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])",
    re.I,
)


def _switchinfo_has_link_fault(error_info):
    """True when this round's error_info already names a link/driver/CE fault.

    Those stay switchinfo_failed. No snapshot plus only DevSta, or no error_info
    at all, means the switch was not collected.
    """
    if not isinstance(error_info, dict):
        return False
    keys = (
        "current_speed_not_match_cap_speed",
        "current_width_not_match_cap_width",
        "driver_lost_or_mismatch",
        "ce_error",
        "other_error",
        "aer_cmpltto",
    )
    return any(error_info.get(k) for k in keys)


def _error_info_needs_diag_capture(error_info):
    if not isinstance(error_info, dict):
        return False
    return any(error_info.get(k) for k in _DIAG_CAPTURE_ERROR_KEYS)


def _parse_anomaly_switch_bdfs(error_info):
    """Extract switch indices, BDFs, and raw messages from switchinfo error_info."""
    switches = set()
    bdfs = set()
    messages = []
    if not isinstance(error_info, dict):
        return switches, bdfs, messages
    for key in _DIAG_CAPTURE_ERROR_KEYS:
        for msg in error_info.get(key) or []:
            text = str(msg)
            messages.append({"key": key, "message": text})
            m = _ANOMALY_MSG_RE.search(text)
            if not m:
                continue
            try:
                switches.add(int(m.group(1)))
            except ValueError:
                pass
            bdfs.add(m.group(3).lower())
    return switches, bdfs, messages


def _load_local_port_bdf_payload(logger):
    from comm.port_bdf_snapshot import (
        PORT_BDF_NAME, install_port_bdf, load_port_bdf, workflow_port_bdf_from_env,
    )

    log_dir = get_log_dir_path(logger)
    path = os.path.join(log_dir, PORT_BDF_NAME) if log_dir else ""
    if not path or not os.path.isfile(path):
        snap = workflow_port_bdf_from_env()
        if snap:
            path = install_port_bdf(snap, log_dir, logger=logger) or snap
    if not path or not os.path.isfile(path):
        return None
    try:
        return load_port_bdf(path)
    except Exception as e:
        logger.warning(f"[diag-capture] load port_bdf.json failed: {e}")
        return None


def _sanitize_bdf_name(bdf):
    return str(bdf or "unknown").replace(":", "_").replace(".", "_")


def _usp_ports_for_switches(payload, switches):
    """Fallback LTSSM targets: USP ports of involved switches (e.g. CE on host Root Port)."""
    want = {int(s) for s in (switches or [])}
    out = []
    seen = set()
    for m in (payload or {}).get("maps") or []:
        try:
            idx = int(m.get("switch_index"))
        except (TypeError, ValueError):
            continue
        if idx not in want:
            continue
        for p in m.get("ports") or []:
            if str(p.get("type") or "").upper() != "USP":
                continue
            try:
                port = int(p.get("port"))
            except (TypeError, ValueError):
                continue
            key = (idx, port)
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "switch_index": idx,
                "port": port,
                "bdf": (p.get("bdf") or ""),
                "reason": "usp_fallback",
            })
    return out


def _dedupe_port_targets(targets):
    """Unique by (switch_index, port); keep first bdf label."""
    out = []
    seen = set()
    for t in targets or []:
        try:
            key = (int(t["switch_index"]), int(t["port"]))
        except (KeyError, TypeError, ValueError):
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


def _anomaly_dir_path(log_dir, tag, iteration):
    tag_part = str(tag or "run").replace("/", "_").replace(" ", "_")
    iter_part = str(int(iteration)) if iteration is not None else "x"
    return os.path.join(log_dir, "anomaly_%s_%s" % (tag_part, iter_part))


def _promote_serial_aer_artifacts(logger, staging_dir, out_dir):
    """Move staged aer_all_*.txt into the anomaly folder (best-effort)."""
    if not staging_dir or not os.path.isdir(staging_dir):
        return []
    try:
        os.makedirs(out_dir, exist_ok=True)
    except Exception as e:
        logger.warning(f"[serial] anomaly mkdir failed: {e}")
        return []
    moved = []
    try:
        for name in sorted(os.listdir(staging_dir)):
            if not name.startswith("aer_all_") or not name.endswith(".txt"):
                continue
            src = os.path.join(staging_dir, name)
            dst = os.path.join(out_dir, name)
            try:
                shutil.move(src, dst)
                moved.append(dst)
                logger.info(f"[serial] aer all archived -> {dst}")
            except Exception as e:
                logger.warning(f"[serial] move {src} failed: {e}")
        # Drop empty staging dir
        try:
            if not os.listdir(staging_dir):
                os.rmdir(staging_dir)
        except Exception:
            pass
    except Exception as e:
        logger.warning(f"[serial] promote aer artifacts failed: {e}")
    return moved


def capture_diag_on_link_anomaly(
    logger, host, username, password, ssh_timeout, cmd_timeout, error_info,
    tag=None, iteration=None, diag_tool_name=None, serial_staging_dir=None,
):
    """On 降gen/掉lane/CE/掉卡: dump port LTSSM + switch fwlog cur (.bin) in-band.

    Layout (per failing iteration, directly under log_dir — no diag_capture wrapper):
      <log_dir>/anomaly_<tag>_<i>/
        anomaly.json
        switchinfo.json
        dmesg.txt
        aer_all_sw-0.txt .. aer_all_sw-3.txt   # if aer all was run this cycle
        ltssm_sw<i>_p<port>_<bdf>.txt
        fwlog_sw<i>_cur.bin

    Best-effort: capture failures are logged as warnings and never raise.
    """
    if not _error_info_needs_diag_capture(error_info):
        return None
    tool = diag_tool_name
    if not tool:
        # Fall back to runner-level runtime state (set by apply_runtime_settings).
        try:
            from . import runner as _runner
            tool = getattr(_runner, "diag_tools", None)
        except Exception:
            tool = None
    if not tool:
        logger.warning("[diag-capture] skipped: diag_tools empty")
        return None
    switches, bdfs, messages = _parse_anomaly_switch_bdfs(error_info)
    if not switches and not bdfs:
        logger.warning("[diag-capture] skipped: no switch/bdf parsed from error_info")
        return None

    log_dir = get_log_dir_path(logger)
    if not log_dir:
        logger.warning("[diag-capture] skipped: no log dir")
        return None

    out_dir = _anomaly_dir_path(log_dir, tag, iteration)
    try:
        os.makedirs(out_dir, exist_ok=True)
    except Exception as e:
        logger.warning(f"[diag-capture] mkdir failed: {e}")
        return None

    # Fold staged aer all captures into the same folder.
    _promote_serial_aer_artifacts(logger, serial_staging_dir, out_dir)

    logger.warning(
        f"[diag-capture] anomaly capture start: switches={sorted(switches)} "
        f"bdfs={sorted(bdfs)} out={out_dir} tool={resolve_diag_bin(tool) or tool}"
    )

    try:
        anomaly_meta = {
            "tag": tag,
            "iteration": iteration,
            "switches": sorted(switches),
            "bdfs": sorted(bdfs),
            "messages": messages,
        }
        with open(os.path.join(out_dir, "anomaly.json"), "w", encoding="utf-8") as f:
            json.dump(anomaly_meta, f, indent=2, ensure_ascii=False)
            f.write("\n")
    except Exception as e:
        logger.warning(f"[diag-capture] write anomaly.json failed: {e}")

    # Fold this iteration's switchinfo snapshot into the same folder.
    if tag is not None and iteration is not None:
        src_sw = os.path.join(log_dir, f"switchinfo_{tag}_{iteration}.json")
        if os.path.exists(src_sw):
            dst_sw = os.path.join(out_dir, "switchinfo.json")
            try:
                shutil.move(src_sw, dst_sw)
                logger.info(f"[diag-capture] moved switchinfo -> {dst_sw}")
            except Exception as e:
                logger.warning(f"[diag-capture] move switchinfo failed: {e}")
        else:
            logger.warning(f"[diag-capture] switchinfo not found at {src_sw}")

    capture_timeout = max(60, int(cmd_timeout or 120))

    # 0) dmesg snapshot first (closest to anomaly detection)
    try:
        dmesg_cmd = "dmesg --ctime 2>/dev/null || dmesg 2>/dev/null"
        logger.info("[diag-capture] collecting dmesg")
        rc, out, err = remote_capture_output(
            logger, host, username, password, dmesg_cmd, timeout=capture_timeout,
        )
        local_dmesg = os.path.join(out_dir, "dmesg.txt")
        with open(local_dmesg, "w", encoding="utf-8", errors="replace") as f:
            if out:
                f.write(out)
                if not out.endswith("\n"):
                    f.write("\n")
            if rc != 0 and err:
                f.write("\n# dmesg rc=%s stderr:\n%s\n" % (rc, err))
        if rc == 0 and (out or "").strip():
            logger.info(f"[diag-capture] dmesg saved {local_dmesg} ({len(out)} bytes)")
        else:
            logger.warning(f"[diag-capture] dmesg weak/empty rc={rc} path={local_dmesg}")
    except Exception as e:
        logger.warning(f"[diag-capture] dmesg failed: {e}")

    payload = _load_local_port_bdf_payload(logger)
    port_targets = []
    lookup_mode = "none"
    try:
        from comm.map_port_bdf import find_ports_for_bdfs
        if payload and bdfs:
            port_targets = find_ports_for_bdfs(payload, bdfs)
            if port_targets:
                lookup_mode = "exact"
                for t in port_targets:
                    t["reason"] = "bdf_match"
        if not port_targets and payload and switches:
            # Host Root Port / unmatched BDF: dump that switch's USP LTSSM instead.
            # Intersect with real diagnostics indices (drop dual-uplink USP ordinals).
            known = set()
            for m in payload.get("maps") or []:
                try:
                    known.add(int(m.get("switch_index")))
                except (TypeError, ValueError):
                    continue
            fallback_sw = sorted(set(int(s) for s in switches) & known) if known else sorted(switches)
            port_targets = _usp_ports_for_switches(payload, fallback_sw)
            if port_targets:
                lookup_mode = "usp_fallback"
                logger.warning(
                    "[diag-capture] anomaly BDF not in port↔bdf map "
                    "(often host Root Port); fallback LTSSM on USP ports: %s",
                    [(t["switch_index"], t["port"], t.get("bdf")) for t in port_targets],
                )
    except Exception as e:
        logger.warning(f"[diag-capture] port lookup failed: {e}")

    port_targets = _dedupe_port_targets(port_targets)

    # fwlog / diagnostics -i 必须用真实 Index。双上行时 error_info 的 sw-N 可能是 USP 序号
    # （0..7），不能直接当 -i；优先 port_bdf 解析出的 Index。
    try:
        from comm.switchinfo_usp_map import diag_indices_for_fwlog
        fwlog_indices = diag_indices_for_fwlog(
            message_switches=switches,
            port_targets=port_targets,
            payload=payload,
        )
    except Exception as e:
        logger.warning(f"[diag-capture] resolve fwlog indices failed: {e}")
        fwlog_indices = sorted({int(t["switch_index"]) for t in port_targets}) or sorted(switches)
    if sorted(switches) != list(fwlog_indices):
        logger.info(
            "[diag-capture] fwlog indices %s (message switches were %s; dual-uplink USP ordinals dropped)",
            fwlog_indices,
            sorted(switches),
        )

    # 1) LTSSM per resolved switch port
    for t in port_targets:
        idx, port = int(t["switch_index"]), int(t["port"])
        bdf = t.get("bdf") or "unknown"
        remote_out = f"/tmp/ltssm_sw{idx}_p{port}_{_sanitize_bdf_name(bdf)}.txt"
        diag_cwd, diag_bin = _diag_cwd_and_bin(tool)
        cmd = (
            f"cd {diag_cwd} && {diag_bin} -i {idx} ltssm -p {port} -c 1 "
            f"> {remote_out} 2>&1; echo __RC=$?__"
        )
        logger.info(
            f"[diag-capture] ltssm switch={idx} port={port} bdf={bdf} "
            f"reason={t.get('reason') or lookup_mode}"
        )
        try:
            rc, out, err = remote_capture_output(
                logger, host, username, password, cmd, timeout=capture_timeout,
            )
            local_path = os.path.join(
                out_dir, f"ltssm_sw{idx}_p{port}_{_sanitize_bdf_name(bdf)}.txt"
            )
            cp = remotecp(
                local_path, remote_out, logger, action="get",
                ip=host, username=username, password=password, timeout=ssh_timeout,
            )
            if cp != 0:
                with open(local_path, "w", encoding="utf-8", errors="replace") as f:
                    f.write(out or "")
                    if err:
                        f.write("\n" + err)
                logger.warning(
                    f"[diag-capture] ltssm pull failed rc={cp}; wrote stdout to {local_path}"
                )
            else:
                logger.info(f"[diag-capture] ltssm saved {local_path} (remote_rc~{rc})")
            remotecmd(f"rm -f {remote_out}", logger, host, username, password, quiet=True)
        except Exception as e:
            logger.warning(f"[diag-capture] ltssm failed sw={idx} port={port}: {e}")

    if not port_targets:
        logger.warning(
            "[diag-capture] no LTSSM target (no port↔bdf hit and no USP fallback); "
            "still collecting fwlog.bin"
        )

    # 2) fwlog cur — keep .bin only (txt is the same content shown by the tool)
    for idx in fwlog_indices:
        remote_bin = f"/tmp/fwlog_sw{idx}_cur.bin"
        diag_cwd, diag_bin = _diag_cwd_and_bin(tool)
        cmd = (
            f"cd {diag_cwd} && "
            f"rm -f fwlog_serial_current.bin {remote_bin}; "
            f"{diag_bin} -i {idx} fwlog cur >/dev/null 2>&1; ec=$?; "
            f"if [ -f fwlog_serial_current.bin ]; then mv -f fwlog_serial_current.bin {remote_bin}; fi; "
            f"echo __RC=$ec__; ls -l {remote_bin} 2>/dev/null || true"
        )
        logger.info(f"[diag-capture] fwlog cur switch={idx} (bin only)")
        try:
            rc, out, err = remote_capture_output(
                logger, host, username, password, cmd, timeout=capture_timeout,
            )
            local_bin = os.path.join(out_dir, f"fwlog_sw{idx}_cur.bin")
            cp_bin = remotecp(
                local_bin, remote_bin, logger, action="get",
                ip=host, username=username, password=password, timeout=ssh_timeout,
            )
            if cp_bin == 0 and os.path.exists(local_bin):
                logger.info(f"[diag-capture] fwlog bin saved {local_bin}")
            else:
                logger.warning(
                    f"[diag-capture] fwlog bin pull failed sw={idx} cp={cp_bin} "
                    f"out={(out or '')[:120]} err={(err or '')[:120]}"
                )
            remotecmd(f"rm -f {remote_bin}", logger, host, username, password, quiet=True)
        except Exception as e:
            logger.warning(f"[diag-capture] fwlog cur failed sw={idx}: {e}")

    logger.warning(f"[diag-capture] done -> {out_dir}")
    return out_dir


def collect_port_bdf_map(logger, host, username, password, diag_tool_name, cmd_timeout=600, retries=3, retry_delay=10, switch_indices=None):
    """Build Port↔BDF map on DUT (same match rule as lt_loop stress SwitchPortMap).

    Runs AFTER switchinfo baseline + inventory: uses diagnostics port queries.
    diagnostics CLI is not concurrency-safe — remote mapper always runs serial.
    Informational: failure after retries is warning-only.
    """
    if not diag_tool_name:
        logger.warning("[switch] port↔bdf map skipped: diag_tool_name empty")
        return None
    remote_json = "/home/port_bdf.json"
    attempts = max(1, int(retries or 1))
    delay = max(0, float(retry_delay or 0))
    idx_arg = ""
    if switch_indices:
        idx_csv = ",".join(str(int(i)) for i in switch_indices)
        idx_arg = f" --indices {idx_csv}"
        logger.info(f"[switch] port↔bdf map using switch indices from inventory: {idx_csv}")
    diag_cwd, diag_bin = _diag_cwd_and_bin(diag_tool_name)
    cmd = (
        f"cd {diag_cwd} && "
        f"python3 /home/map_port_bdf.py --diagnostics {diag_bin} "
        f"-o {remote_json} --quiet -j 1 --probe-max 8{idx_arg}"
    )
    rc = 1
    err = ""
    for attempt in range(1, attempts + 1):
        rc, out, err = remote_capture_output(logger, host, username, password, cmd, timeout=cmd_timeout)
        # rc 0 ok; rc 3 = duplicate BDF (bad map) -> retry; rc 2 = partial switch errors
        if rc == 0:
            break
        logger.warning(
            f"[switch] port↔bdf map failed attempt {attempt}/{attempts} rc={rc}, err={err}"
        )
        if attempt < attempts and delay > 0:
            logger.info(f"[switch] wait {delay:.0f}s then retry port↔bdf map")
            time.sleep(delay)
    if rc not in (0, 2):
        logger.warning(f"[switch] port↔bdf map failed after {attempts} attempts, skip")
        return None

    log_dir = get_log_dir_path(logger)
    local_json = os.path.join(log_dir, "port_bdf.json") if log_dir else None
    payload = None
    if local_json:
        try:
            cp_ret = remotecp(
                local_json, remote_json, logger, action="get",
                ip=host, username=username, password=password,
            )
            if cp_ret != 0 or not os.path.exists(local_json):
                logger.warning(f"[switch] download port_bdf.json failed rc={cp_ret}")
            else:
                with open(local_json, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                logger.info(f"[switch] port↔bdf map saved to {local_json}")
        except Exception as e:
            logger.warning(f"[switch] port↔bdf map download/parse failed: {e}")
    if payload is None:
        try:
            rc2, out2, err2 = remote_capture_output(
                logger, host, username, password,
                f"cd {diag_cwd} && python3 /home/map_port_bdf.py "
                f"--diagnostics {diag_bin} --json -j 1 --probe-max 8{idx_arg}",
                timeout=cmd_timeout,
            )
            if rc2 in (0, 2) and out2:
                payload = json.loads(out2)
        except Exception as e:
            logger.warning(f"[switch] port↔bdf map stdout parse failed: {e}")
    if payload:
        if payload.get("indices") is not None:
            logger.info(f"[switch] port↔bdf mapped switch indices: {payload.get('indices')}")
        log_port_bdf_map(logger, payload)
        for m in payload.get("maps") or []:
            if m.get("duplicate_bdf"):
                logger.warning(
                    f"[switch] switch {m.get('switch_index')} has duplicate BDF mapping: "
                    f"{m.get('duplicate_bdf')}"
                )
        try:
            from comm.port_bdf_snapshot import annotate_port_bdf
            annotate_port_bdf(payload)
            mods = [
                m.get("lt_his_modulus")
                for m in (payload.get("maps") or [])
                if isinstance(m, dict) and m.get("lt_his_modulus") in (4, 8)
            ]
            if mods:
                logger.info("[switch] port↔bdf station modulus per switch: %s", mods)
        except Exception as e:
            logger.warning("[switch] annotate lt_his modulus failed: %s", e)
        if local_json:
            try:
                os.makedirs(os.path.dirname(local_json), exist_ok=True)
                with open(local_json, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, indent=2, ensure_ascii=False)
                    fh.write("\n")
            except OSError as e:
                logger.warning("[switch] write port_bdf.json failed: %s", e)
        if local_json and os.path.isfile(local_json):
            from comm.port_bdf_snapshot import publish_port_bdf_once
            publish_port_bdf_once(
                local_json,
                (os.environ.get("WORKFLOW_RUN_DIR") or "").strip() or None,
                logger=logger,
            )
    return payload


def _port_bdf_live_gap(logger, host, username, password, payload):
    """Why a reused port map does not cover the DUT's live switch MEPs."""
    rows = (payload or {}).get("switches") or []
    if not rows:
        return ""
    try:
        from comm.switch_list_guard import maps_mismatch_reason, switch_list_gap
        from .switch_inventory import live_switch_meps_on_host
    except Exception as e:
        logger.warning("[switch] port↔bdf live check skipped: %s", e)
        return ""
    live = live_switch_meps_on_host(logger, host, username, password, timeout=30)
    gap = switch_list_gap(rows, live) if live else ""
    mismatch = maps_mismatch_reason(rows, (payload or {}).get("maps") or [])
    return "; ".join(part for part in (gap, mismatch) if part)


def ensure_port_bdf_map(logger, host, username, password, diag_tool_name, cmd_timeout=600, switch_indices=None):
    """Use the workflow snapshot when it exists. Collect and publish only the first copy."""
    from comm.port_bdf_snapshot import (
        find_port_bdf_for_reuse, install_port_bdf, load_port_bdf,
    )

    log_dir = get_log_dir_path(logger)
    snap = find_port_bdf_for_reuse(
        os.path.join(log_dir, "port_bdf.json") if log_dir else "",
    )
    if snap:
        install_port_bdf(snap, log_dir, logger=logger)
        logger.info("[switch] reuse port↔bdf %s", snap)
        try:
            payload = load_port_bdf(snap)
        except Exception as e:
            logger.warning("[switch] port↔bdf unreadable (%s); collect again", e)
            payload = None
        if payload is not None:
            reason = _port_bdf_live_gap(logger, host, username, password, payload)
            if reason:
                logger.warning(
                    "[switch] port↔bdf snapshot misses live Switch, collect again: %s",
                    reason,
                )
            else:
                return payload
    return collect_port_bdf_map(
        logger, host, username, password, diag_tool_name,
        cmd_timeout=cmd_timeout, switch_indices=switch_indices,
    )


def switchinfo_snapshot_ok(path):
    """True when path is a switchinfo list that actually contains devices.

    A 0-byte file left by a failed SFTP get is not a snapshot. Callers also
    require this attempt's download to have returned success.
    """
    if not path or not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return False
    if not isinstance(data, list) or not data:
        return False
    return any(
        isinstance(row, dict) and (row.get("device_bdf") or row.get("type"))
        for row in data
    )
