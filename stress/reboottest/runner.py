#!/usr/bin/env python3
import os
import time

from .result_model import (
    IterationFailure,
    result_success, result_failure, normalize_iteration_result, result_from_exception,
    build_iteration_event, build_run_summary, write_run_report,
    get_iteration_tag, should_stop_after_failure, devsta_only_may_pass,
    ERROR_INFO_KEYS, SWITCHINFO_VENDOR, SWITCHINFO_RETRY_TIMES,
    SWITCHINFO_DEVSTA_INDEX, SWITCHINFO_CE_INDEX, SWITCHINFO_UE_INDEX,
    IGNORE_GPU_LINK_SPEED_DEFAULT, IGNORE_MEP_DRIVER_DEFAULT, IGNORE_LINK_SPEED_DEFAULT,
)
from .power import perform_power_action
from .remote_checks import (
    waitforos, get_remote_boot_id, reboot_and_wait_os,
    parse_serial_commands, serial_check,
    check_remote_dmesg_aer, fetch_remote_error_info, run_remote_check_step, get_log_dir_path,
)
from .iteration_report import record_iteration
from .host_inventory import collect_host_inventory
from .logs import (
    log_iteration_start, log_iteration_end, log_failure_event_summary,
)
from .utils import remote_capture_output

_comm_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _comm_dir not in __import__('sys').path:
    __import__('sys').path.insert(0, _comm_dir)

from comm.ssh_ops import remotecmd, remotecp
from comm.switchinfo import remote_get_check_switchinfo

diag_tools = None
diag_tools_zip = None
crosslink = None
switchinfo_vendor = None
switchinfo_ignore_mep_driver = IGNORE_MEP_DRIVER_DEFAULT
switchinfo_ignore_link_speed = IGNORE_LINK_SPEED_DEFAULT
switchinfo_ignore_gpu_link_speed = IGNORE_GPU_LINK_SPEED_DEFAULT
_runtime_timings = {}


def apply_runtime_settings(diagtools, crosslink_cfg, swvendor=None, timings=None, ignore_mep_driver=None, ignore_link_speed=None, ignore_gpu_link_speed=None, diag_zip=None):
    global diag_tools, diag_tools_zip, crosslink, switchinfo_vendor, _runtime_timings
    global switchinfo_ignore_mep_driver, switchinfo_ignore_link_speed, switchinfo_ignore_gpu_link_speed
    diag_tools = diagtools
    if diag_zip is not None:
        diag_tools_zip = diag_zip
    crosslink = crosslink_cfg
    if swvendor is not None:
        switchinfo_vendor = swvendor
    if isinstance(timings, dict):
        _runtime_timings = dict(timings)
    if ignore_mep_driver is not None:
        switchinfo_ignore_mep_driver = bool(ignore_mep_driver)
    if ignore_link_speed is not None:
        switchinfo_ignore_link_speed = bool(ignore_link_speed)
    if ignore_gpu_link_speed is not None:
        switchinfo_ignore_gpu_link_speed = bool(ignore_gpu_link_speed)


def _resolve_ignore_mep_driver(explicit=None):
    if explicit is not None:
        return bool(explicit)
    return bool(switchinfo_ignore_mep_driver)


def _resolve_ignore_link_speed(explicit=None):
    if explicit is not None:
        return bool(explicit)
    return bool(switchinfo_ignore_link_speed)


def _resolve_ignore_gpu_link_speed(explicit=None):
    if explicit is not None:
        return bool(explicit)
    return bool(switchinfo_ignore_gpu_link_speed)


def _resolve_timing(name, default):
    if _runtime_timings and name in _runtime_timings and _runtime_timings[name] is not None:
        return _runtime_timings[name]
    return default


_TIMING_KEYS = (
    "shutdown_grace",
    "shutdown_hardoff_at",
    "ipmi_status_timeout",
    "wait_os_timeout",
    "ac_settle_timeout",
    "bmc_recover_timeout",
    "pdu_off_wait",
    "pdu_on_min_stable",
    "min_wait_off",
    "consecutive_dead",
    "boot_id_settle",
    "switchinfo_speed_retries",
    "switchinfo_speed_retry_delay",
)


def _resolve_switchinfo_vendor(explicit=None, default=SWITCHINFO_VENDOR):
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    if switchinfo_vendor is not None and str(switchinfo_vendor).strip():
        return str(switchinfo_vendor).strip()
    return default


def finalize_iteration(logger, tag, host, username, password, i, successes, failures, result, events, dmesg_summary=None, duration_secs=None, error_info_dict=None, error_info_fetched=False):
    log_iteration_end(logger, tag, host, username, password, i, successes, failures, result, dmesg_summary=dmesg_summary, duration_secs=duration_secs, error_info_dict=error_info_dict, error_info_fetched=error_info_fetched)
    events.append(build_iteration_event(i, host, tag, successes, failures, result, duration_secs=duration_secs))
    # Ensure rounds that failed before post-checks still appear in iteration_report.xlsx
    try:
        log_dir = get_log_dir_path(logger)
        if log_dir and i is not None:
            record_iteration(
                logger, log_dir, int(i),
                host=host, tag=tag,
                result=normalize_iteration_result(result),
                error_info=error_info_dict if isinstance(error_info_dict, dict) else None,
                aer_paths=None,
            )
    except Exception as e:
        logger.warning(f"[iter-report] finalize record failed: {e}")


def run_iterations(logger, host, username, password, count, fail_policy, tag, iteration_fn, report_file=None):
    failures = 0
    successes = 0
    events = []
    forced_stop = False
    for i in range(1, count + 1):
        result = result_success()
        dmesg_summary = None
        error_info_dict = None
        iter_start = time.time()
        duration_secs = None
        try:
            log_iteration_start(logger, tag, host, i)
            iteration_result = iteration_fn(i)
            if isinstance(iteration_result, tuple) and len(iteration_result) >= 2:
                result_raw = iteration_result[0]
                if len(iteration_result) >= 3:
                    dmesg_summary = iteration_result[1]
                    error_info_dict = iteration_result[2]
                else:
                    dmesg_summary = iteration_result[1]
            else:
                result_raw = iteration_result
            result = normalize_iteration_result(result_raw)
            duration_secs = time.time() - iter_start
            if result["rc"] == 0:
                successes += 1
            else:
                failures += 1
            finalize_iteration(logger, tag, host, username, password, i, successes, failures, result, events, dmesg_summary=dmesg_summary, duration_secs=duration_secs, error_info_dict=error_info_dict, error_info_fetched=(error_info_dict is not None or (isinstance(iteration_result, tuple) and len(iteration_result) >= 3)))
            if result["rc"] != 0 and (fail_policy == "stop" or should_stop_after_failure(result)):
                if should_stop_after_failure(result):
                    forced_stop = True
                    logger.error(
                        "[%s][%s] forced stop at iteration %s: stage=%s code=%s",
                        tag, host, i, result.get("error_stage"), result.get("error_code"),
                    )
                break
        except Exception as e:
            duration_secs = time.time() - iter_start
            result = result_from_exception(e)
            logger.error(f"[{tag}][{host}] Iteration {i}: stage={result.get('error_stage')}, code={result.get('error_code')}, message={result.get('error_message')}")
            failures += 1
            finalize_iteration(logger, tag, host, username, password, i, successes, failures, result, events, dmesg_summary=dmesg_summary, duration_secs=duration_secs, error_info_dict=error_info_dict, error_info_fetched=False)
            if should_stop_after_failure(result):
                forced_stop = True
                logger.error(
                    "[%s][%s] forced stop at iteration %s: stage=%s code=%s",
                    tag, host, i, result.get("error_stage"), result.get("error_code"),
                )
                break
            if fail_policy == "stop":
                raise
            continue
    error_code_summary, error_stage_summary = log_failure_event_summary(logger, events)
    run_summary = build_run_summary(host, tag, count, successes, failures, events, error_code_summary, error_stage_summary)
    run_summary["forced_stop"] = forced_stop
    write_run_report(report_file, run_summary)
    return run_summary


def _download_remote_switchinfo(logger, host, username, password, remote_path, local_path):
    try:
        from comm.ssh import ssh_client as _SSHClient
        cl = _SSHClient(logger, host, username, password)
        if not cl.connect(retry_times=1, retry_delay=1):
            return False
        try:
            return bool(cl.download_file(remote_path, local_path))
        finally:
            try:
                cl.close()
            except Exception:
                pass
    except Exception as e:
        logger.warning(f"[switchinfo] download {remote_path} -> {local_path} failed: {e}")
        return False


def _push_local_switchinfo_baseline(logger, host, username, password, local_std, timeout=60):
    if not (local_std and os.path.exists(local_std)):
        return False
    try:
        cp_ret = remotecp(
            local_std, "/home/switchinfo_std.json", logger, action="put",
            ip=host, username=username, password=password, timeout=timeout,
        )
        if cp_ret == 0:
            return True
        logger.warning(f"[switchinfo] baseline re-push rc={cp_ret}")
    except Exception as e:
        logger.warning(f"[switchinfo] baseline re-push skipped: {e}")
    return False


def ensure_local_switchinfo_baseline(logger, log_dir=None):
    """Ensure ``switchinfo_std.json`` under this logger's dir.

    Same-run only: baseline lives in the current workflow dir; later reboot steps
    subdirs may copy from that *immediate* parent. Never from ``artifacts/logs``
    or ``artifacts/logs/<category>`` (other days / other entries).
    Returns absolute path if present/copied, else None.
    """
    import shutil
    from comm.paths import is_logs_category_root

    if log_dir is None:
        log_dir = get_log_dir_path(logger)
    if not log_dir:
        return None
    try:
        os.makedirs(log_dir, exist_ok=True)
    except Exception:
        pass
    local_std = os.path.join(log_dir, "switchinfo_std.json")
    if os.path.isfile(local_std):
        return local_std
    parent = os.path.dirname(os.path.abspath(log_dir))
    if is_logs_category_root(parent):
        return None if not os.path.isfile(local_std) else local_std
    parent_std = os.path.join(parent, "switchinfo_std.json")
    if os.path.isfile(parent_std):
        try:
            shutil.copy2(parent_std, local_std)
            if logger:
                logger.info(
                    "[switchinfo] reused same-run parent baseline → %s", local_std,
                )
            return local_std
        except Exception as e:
            if logger:
                logger.warning("[switchinfo] copy parent baseline failed: %s", e)
    return None if not os.path.isfile(local_std) else local_std


def _is_speed_only_issue(ret, diff_keys, error_info=None):
    """True when the only problem is link speed (width mismatches are hard fails, not soft-retried)."""
    speed_fields = {"current_speed", "cap_speed"}
    width_fields = {"current_width", "cap_width"}
    if diff_keys:
        non_bdf = {k for k in diff_keys if not str(k).startswith("bdf:")}
        if non_bdf & width_fields:
            return False
        if non_bdf and non_bdf <= speed_fields:
            return True
    if isinstance(error_info, dict):
        if error_info.get("current_width_not_match_cap_width"):
            return False
        speed_hits = bool(error_info.get("current_speed_not_match_cap_speed"))
        other_hits = any(
            error_info.get(k)
            for k in ("switch_or_ep_lost", "driver_lost_or_mismatch", "ce_error", "devsta_error", "other_error", "aer_cmpltto")
        )
        if speed_hits and not other_hits:
            return True
    # Bit 2 only in switchinfo fail_status (2=speed). Bit 4=width is not soft-retried.
    if isinstance(ret, int) and ret > 0 and (ret & ~0x2) == 0 and (ret & 0x2):
        return True
    return False


def run_switchinfo_check(logger, host, username, password, save_file, check_info, vendor=None, download_local_path=None, display_name=None, baseline_compare=True, ignore_mep_driver=None, ignore_link_speed=None, ignore_gpu_link_speed=None):
    """Collect/check switchinfo on DUT; optional pruned baseline compare.

    Pass/fail rules:
    - remote check_info rc != 0 => fail
    - local pruned baseline DIFF (authoritative) => fail, even if remote said pass
    - local IDENTICAL => success and drop the per-iter json artifact
    - missing local baseline / unable to compare when required => fail (fail-closed)
    - speed-only fails may be retried (GPU/ASPM often retrain after idle downclock)
    """
    effective_vendor = _resolve_switchinfo_vendor(vendor)
    effective_ignore_mep = 1 if _resolve_ignore_mep_driver(ignore_mep_driver) else 0
    effective_ignore_link = 1 if _resolve_ignore_link_speed(ignore_link_speed) else 0
    effective_ignore_gpu_link = 1 if _resolve_ignore_gpu_link_speed(ignore_gpu_link_speed) else 0
    if display_name is None:
        display_name = f"run switchinfo check (vendor={effective_vendor})"

    remote_current = f"/home/{save_file}"
    log_dir = get_log_dir_path(logger)
    local_std = ensure_local_switchinfo_baseline(logger, log_dir) if log_dir else None
    if log_dir and not local_std:
        local_std = os.path.join(log_dir, "switchinfo_std.json")

    speed_retries = int(_resolve_timing("switchinfo_speed_retries", 3))
    speed_delay = float(_resolve_timing("switchinfo_speed_retry_delay", 30))
    attempts = max(1, speed_retries if check_info else 1)

    # Keep DUT baseline aligned with the controller's authoritative copy so a
    # wiped/poisoned /home/switchinfo_std.json cannot produce false IDENTICAL.
    if baseline_compare and check_info:
        if not (local_std and os.path.exists(local_std)):
            logger.error("[switchinfo] local baseline missing; cannot validate this iteration")
            logger.error(f"{display_name}  -------------------------------------------------- [failed]  --  local baseline missing")
            return 1, False, []
        if not _push_local_switchinfo_baseline(logger, host, username, password, local_std):
            logger.error("[switchinfo] baseline re-push failed; DUT check would lack std")
            logger.error(f"{display_name}  -------------------------------------------------- [failed]  --  baseline re-push failed")
            return 1, False, []
        logger.info(f"[switchinfo] baseline re-pushed to /home/switchinfo_std.json on {host}")

    # Best-effort wake GPU PCIe links before first check (idle ASPM often sits at Gen1).
    if check_info and not effective_ignore_link:
        try:
            remotecmd(
                "command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1; "
                "command -v rocm-smi >/dev/null 2>&1 && rocm-smi -i >/dev/null 2>&1; true",
                logger, host, username, password, timeout=30, quiet=True,
            )
        except Exception:
            pass

    ret = 1
    saved = False
    diff_keys = []
    note = None

    for attempt in range(1, attempts + 1):
        ret = remote_get_check_switchinfo(
            logger,
            host=host,
            username=username,
            password=password,
            vendor=effective_vendor,
            save_file=save_file,
            retry_times=SWITCHINFO_RETRY_TIMES,
            devsta_index=SWITCHINFO_DEVSTA_INDEX,
            ce_index=SWITCHINFO_CE_INDEX,
            ue_index=SWITCHINFO_UE_INDEX,
            check_info=check_info,
            ignore_mep_driver=effective_ignore_mep,
            ignore_link_speed=effective_ignore_link,
            ignore_gpu_link_speed=effective_ignore_gpu_link,
            download_local_path=None,
        )
        if ret is False or ret is None or ret is True or not isinstance(ret, int):
            try:
                from comm.switchinfo import normalize_remote_rc
                ret = normalize_remote_rc(ret)
            except Exception:
                ret = 1 if ret not in (0, True) else 0

        saved = False
        diff_keys = []
        note = None

        need_download = bool(download_local_path) and (
            (not baseline_compare) or (local_std and os.path.exists(local_std)) or ret != 0
        )
        if need_download:
            if _download_remote_switchinfo(logger, host, username, password, remote_current, download_local_path):
                saved = True
                note = "saved"
            else:
                note = "download failed"

        if baseline_compare and local_std and os.path.exists(local_std):
            if not saved and download_local_path:
                if _download_remote_switchinfo(logger, host, username, password, remote_current, download_local_path):
                    saved = True
            if saved and download_local_path and os.path.exists(download_local_path):
                try:
                    from comm.switchinfo import compare_switchinfo_files
                    status, keys = compare_switchinfo_files(
                        local_std, download_local_path,
                        ignore_link_speed=bool(effective_ignore_link),
                        ignore_gpu_link_speed=bool(effective_ignore_gpu_link),
                    )
                except Exception as e:
                    logger.warning(f"[switchinfo] local compare failed: {e}")
                    status, keys = None, []
                if status == "IDENTICAL":
                    if ret == 0:
                        try:
                            os.unlink(download_local_path)
                            saved = False
                            note = "identical to baseline (local pruned), skip saving switchinfo json"
                            diff_keys = []
                            logger.info(f"[switchinfo] identical to baseline, removed {download_local_path}")
                        except Exception as e:
                            note = "identical to baseline (local pruned), remove artifact failed"
                            logger.warning(f"[switchinfo] remove identical file failed: {e}")
                    else:
                        note = "pruned identical but remote check failed; keep switchinfo json"
                        diff_keys = []
                elif status == "DIFF":
                    diff_keys = list(keys or [])
                    note = "differs from baseline (local compare)"
                    if ret == 0:
                        ret = 1
                else:
                    note = "local compare unavailable"
                    if ret == 0:
                        ret = 1
            else:
                note = "baseline compare skipped (no local snapshot)"
                if ret == 0:
                    ret = 1

        if ret == 0 and not diff_keys:
            break
        if attempt < attempts and _is_speed_only_issue(ret, diff_keys):
            logger.warning(
                f"[switchinfo] speed/width-only mismatch on attempt {attempt}/{attempts}; "
                f"wait {speed_delay:.0f}s for PCIe retrain then retry"
            )
            time.sleep(speed_delay)
            continue
        break

    extra = ""
    if note:
        extra = f"  --  {note}"
        if diff_keys:
            extra += f", diff_keys={','.join(diff_keys[:12])}"
            if len(diff_keys) > 12:
                extra += f",...(+{len(diff_keys) - 12})"
        if saved and download_local_path:
            extra += f", saved to {download_local_path}"
    if ret == 0:
        logger.info(f"{display_name}  -------------------------------------------------- [success]{extra}")
    else:
        logger.error(f"{display_name}  -------------------------------------------------- [failed]{extra}")
    return ret, bool(saved), list(diff_keys)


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


def collect_switch_inventory(
    logger, host, username, password, diag_tool_name, cmd_timeout=120,
    retries=3, retry_delay=10, require_rows=False,
):
    """Collect switch SN / FW version via diagnostics --list; save + log for later review.

    Call only AFTER switchinfo baseline collection: diagnostics may bind/load EP
    drivers (e.g. nvme) and would poison the switchinfo snapshot used for stress.

    Reboot path (default): informational only — failure after retries is warning,
    does not abort init; success keyed on rc==0 (unchanged).

    Flash path (require_rows=True): retry until switch rows appear; raise on failure.
    Also accepts absolute diagnostics binary path.

    retries: total attempts (default 3 = first try + 2 retries) for transient
    driver/tool startup races (e.g. FileNotFoundError: nvme).
    """
    from .remote_checks import resolve_diag_bin

    if not diag_tool_name:
        msg = "[switch] inventory skipped: diag_tool_name empty"
        if require_rows:
            raise RuntimeError(msg)
        logger.warning(msg)
        return None
    attempts = max(1, int(retries or 1))
    delay = max(0, float(retry_delay or 0))
    diag_bin = resolve_diag_bin(diag_tool_name)
    # Reboot keeps package-relative cmd; abs path used by flashfw / explicit tool=/.
    if str(diag_tool_name).strip().startswith("/"):
        cmd = "%s --list" % __import__("shlex").quote(diag_bin)
    else:
        cmd = "cd /home/%s && ./diagnostics --list" % diag_tool_name
    text = ""
    rc = 1
    err = ""
    for attempt in range(1, attempts + 1):
        rc, out, err = remote_capture_output(logger, host, username, password, cmd, timeout=cmd_timeout)
        text = (out or "") + (("\n" + err) if err else "")
        rows = parse_diagnostics_list(text)
        if require_rows:
            # flashfw: need actual switch rows (rc alone is not enough when not-in-link)
            if rows:
                break
            logger.warning(
                f"[switch] diagnostics --list attempt {attempt}/{attempts} "
                f"rc={rc}, rows=0, err={(err or text or '').strip().splitlines()[:1]}"
            )
        else:
            # reboot: original logic — success on rc==0
            if rc == 0:
                break
            logger.warning(
                f"[switch] diagnostics --list failed attempt {attempt}/{attempts} "
                f"rc={rc}, err={err}"
            )
        if attempt < attempts and delay > 0:
            logger.info(f"[switch] wait {delay:.0f}s then retry diagnostics --list "
                        f"(driver/tool may still be settling)")
            time.sleep(delay)

    rows = parse_diagnostics_list(text)
    if require_rows:
        if not rows:
            raise RuntimeError(
                "diagnostics --list failed after %s attempts (need switch inventory). last=%s"
                % (attempts, (text.strip()[:200] or "<empty>"))
            )
    elif rc != 0:
        logger.warning(f"[switch] diagnostics --list failed after {attempts} attempts, skip inventory")
        return None
    log_switch_inventory(logger, rows)
    log_dir = get_log_dir_path(logger)
    if log_dir and rows:
        try:
            import json
            path = os.path.join(log_dir, "switch_inventory.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"host": host, "diag_tools": diag_tool_name, "switches": rows}, f, indent=2)
            logger.info(f"[switch] inventory saved to {path}")
        except Exception as e:
            logger.warning(f"[switch] inventory save failed: {e}")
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


# Link / CE / card-loss anomalies that warrant in-band diagnostics capture.
_DIAG_CAPTURE_ERROR_KEYS = (
    "current_speed_not_match_cap_speed",
    "current_width_not_match_cap_width",
    "ce_error",
    "devsta_error",
    "switch_or_ep_lost",
    "driver_lost_or_mismatch",
)
_ANOMALY_MSG_RE = __import__("re").compile(
    r"sw-(\d+):([^:]+):([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])",
    __import__("re").I,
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
        import shutil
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
    tool = diag_tool_name or diag_tools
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
        f"bdfs={sorted(bdfs)} out={out_dir} tool=/home/{tool}"
    )

    try:
        import json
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
                import shutil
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
            port_targets = _usp_ports_for_switches(payload, switches)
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
    for t in port_targets:
        switches.add(int(t["switch_index"]))

    # 1) LTSSM per resolved switch port
    for t in port_targets:
        idx, port = int(t["switch_index"]), int(t["port"])
        bdf = t.get("bdf") or "unknown"
        remote_out = f"/tmp/ltssm_sw{idx}_p{port}_{_sanitize_bdf_name(bdf)}.txt"
        cmd = (
            f"cd /home/{tool} && ./diagnostics -i {idx} ltssm -p {port} -c 1 "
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
    for idx in sorted(switches):
        remote_bin = f"/tmp/fwlog_sw{idx}_cur.bin"
        cmd = (
            f"cd /home/{tool} && "
            f"rm -f fwlog_serial_current.bin {remote_bin}; "
            f"./diagnostics -i {idx} fwlog cur >/dev/null 2>&1; ec=$?; "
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
    cmd = (
        f"cd /home/{diag_tool_name} && "
        f"python3 /home/map_port_bdf.py --diagnostics ./diagnostics "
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
                import json
                with open(local_json, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                logger.info(f"[switch] port↔bdf map saved to {local_json}")
        except Exception as e:
            logger.warning(f"[switch] port↔bdf map download/parse failed: {e}")
    if payload is None:
        try:
            rc2, out2, err2 = remote_capture_output(
                logger, host, username, password,
                f"cd /home/{diag_tool_name} && python3 /home/map_port_bdf.py "
                f"--diagnostics ./diagnostics --json -j 1 --probe-max 8{idx_arg}",
                timeout=cmd_timeout,
            )
            if rc2 in (0, 2) and out2:
                import json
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
                import json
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


def ensure_port_bdf_map(logger, host, username, password, diag_tool_name, cmd_timeout=600, switch_indices=None):
    """Use the workflow snapshot when it exists. Collect and publish only the first copy."""
    from comm.port_bdf_snapshot import (
        install_port_bdf, load_port_bdf, workflow_port_bdf_from_env,
    )

    snap = workflow_port_bdf_from_env()
    if snap:
        log_dir = get_log_dir_path(logger)
        install_port_bdf(snap, log_dir, logger=logger)
        logger.info("[switch] reuse workflow port↔bdf %s", snap)
        try:
            return load_port_bdf(snap)
        except Exception as e:
            logger.warning("[switch] workflow port↔bdf unreadable (%s); collect again", e)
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
        import json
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


def collect_switchinfo_baseline(logger, host, username, password, swvendor=None, ignore_mep_driver=None):
    log_dir = get_log_dir_path(logger)
    local_std = f"{log_dir}/switchinfo_std.json"
    effective_vendor = _resolve_switchinfo_vendor(swvendor)
    ret, saved, _diff = run_switchinfo_check(
        logger, host, username, password, "switchinfo_std.json", 0,
        vendor=effective_vendor,
        download_local_path=local_std,
        display_name=f"collect switchinfo baseline (vendor={effective_vendor})",
        baseline_compare=False,
        ignore_mep_driver=ignore_mep_driver,
    )
    usable = bool(saved) and ret == 0 and switchinfo_snapshot_ok(local_std)
    if not usable:
        # Failed SFTP get creates a 0-byte local file. Do not push that back
        # onto the DUT, and do not leave it for a later exists() check.
        if os.path.isfile(local_std) and not switchinfo_snapshot_ok(local_std):
            try:
                os.remove(local_std)
            except OSError:
                pass
        error_info = None
        try:
            error_info = fetch_remote_error_info(logger, host, username, password)
        except Exception as e:
            logger.warning("[switchinfo] fetch error_info after baseline fail: %s", e)
        headline = ""
        try:
            from comm.switchinfo import summarize_min_cap_faults
            headline = summarize_min_cap_faults(error_info or {}, limit=3)
        except Exception:
            headline = ""
        speed_hits = bool(
            isinstance(error_info, dict)
            and error_info.get("current_speed_not_match_cap_speed")
        )
        width_hits = bool(
            isinstance(error_info, dict)
            and error_info.get("current_width_not_match_cap_width")
        )
        if headline:
            msg = (
                "switchinfo baseline rejected: %s "
                "(rc=%s, downloaded=%s)"
                % (headline, ret, bool(saved))
            )
            code = "switchinfo_baseline_min_cap"
        else:
            msg = (
                "switchinfo baseline not collected from host "
                "(rc=%s, downloaded=%s): %s" % (ret, bool(saved), local_std)
            )
            code = "switchinfo_baseline_missing"
        # 详细原因只在这里打一次；上层 initialize_host / cli 不再复述全文。
        logger.error("%s", msg)
        raise IterationFailure(
            code, "init", msg, rc=1,
            detail={
                "local_std": local_std,
                "rc": ret,
                "saved": bool(saved),
                "speed_fault": speed_hits,
                "width_fault": width_hits,
                "error_info": error_info,
            },
        )
    if not _push_local_switchinfo_baseline(logger, host, username, password, local_std):
        raise IterationFailure(
            "switchinfo_baseline_push_failed", "init",
            f"failed to push switchinfo baseline to {host}:/home/switchinfo_std.json",
            rc=1, detail={"local_std": local_std, "host": host},
        )
    logger.info(f"[switchinfo] baseline pushed to /home/switchinfo_std.json on {host}")


def prepare_host_support_files(logger, host, username, password, diag_tool_name, diag_zip=None):
    zip_path = diag_zip or diag_tools_zip
    if not zip_path:
        zip_path = os.path.join("comm", "tools", f"{diag_tool_name}.zip")
    zip_path = os.path.abspath(zip_path)
    remote_zip_name = os.path.basename(zip_path)
    pkg = remote_zip_name[:-4] if remote_zip_name.lower().endswith(".zip") else diag_tool_name
    cleanup_commands = [
        "rm -rf /home/switchinfo.json /home/switchinfo.std /home/switchinfo_std.json /home/error_info.json; echo 'switchinfo cleaned' >/dev/null 2>&1",
        "rm -rf /home/switchinfo.py;echo 'switchinfo.py cleaned' > /dev/null 2>&1",
    ]
    upload_pairs = [
        ("comm/serial_check.py", "/home/serial_check.py"),
        ("comm/resolve_uart_map.py", "/home/resolve_uart_map.py"),
        ("comm/switchinfo.py", "/home/switchinfo.py"),
        ("comm/map_port_bdf.py", "/home/map_port_bdf.py"),
        (zip_path, f"/home/{remote_zip_name}"),
    ]

    logger.info(f"[diag] upload {zip_path} -> /home/{remote_zip_name} (dir /home/{pkg})")
    for command in cleanup_commands:
        remotecmd(command, logger, host, username, password)
    for local_file, remote_file in upload_pairs:
        if not os.path.exists(local_file):
            raise IterationFailure("diag_tools_missing", "init", f"local file not found: {local_file}", rc=1, detail={"local_file": local_file})
        cp_ret = remotecp(local_file, remote_file, logger, action="put", ip=host, username=username, password=password)
        if cp_ret != 0:
            raise IterationFailure("remote_copy_failed", "init", f"upload failed: {local_file} -> {remote_file}, rc={cp_ret}", rc=cp_ret, detail={"local_file": local_file, "remote_file": remote_file})
    unzip_ret = remotecmd(f"cd /home/; unzip -oq {remote_zip_name}", logger, host, username, password)
    if unzip_ret != 0:
        raise IterationFailure("diag_tools_unzip_failed", "init", f"unzip failed for {remote_zip_name}, rc={unzip_ret}", rc=unzip_ret, detail={"diag_tool_name": pkg, "zip": zip_path})
    chmod_ret = remotecmd(
        f"cd /home/{pkg} && chmod +x ./diagnostics || true; test -f ./diagnostics",
        logger, host, username, password
    )
    if chmod_ret != 0:
        raise IterationFailure(
            "diag_tools_missing_binary", "init",
            f"diagnostics binary not found after unzip in /home/{pkg}, rc={chmod_ret}",
            rc=chmod_ret,
            detail={"diag_tool_name": pkg, "zip": zip_path}
        )
    return pkg


def initialize_host(logger, host, username, password, timeout, ssh_timeout, cmd_timeout, post_wait=10, diag_tools=None, swvendor=None, ignore_mep_driver=None, diag_zip=None, skip_reboot=False):
    """Collect baseline after optional warm reboot.

    skip_reboot: when True (flashfw already rebooted and checked version
    check), only refresh tools/switchinfo/inventory — do not reboot again.
    """
    try:
        if skip_reboot:
            logger.info(
                "========== initialize host: tools + switchinfo baseline "
                "(skip reboot; DUT already up) =========="
            )
        else:
            logger.info(
                "========== initialize host: reboot + tools + switchinfo baseline, "
                "then diag inventory =========="
            )
        effective_vendor = _resolve_switchinfo_vendor(swvendor)
        effective_ignore_mep = _resolve_ignore_mep_driver(ignore_mep_driver)
        if not skip_reboot:
            reboot_and_wait_os(
                logger, host, username, password,
                timeout=timeout, ssh_timeout=ssh_timeout,
                cmd_timeout=cmd_timeout, post_wait=post_wait,
            )
        try:
            collect_host_inventory(
                logger, host, username, password,
                ssh_timeout=ssh_timeout, cmd_timeout=max(180, int(cmd_timeout or 120)),
            )
        except Exception as e:
            logger.warning(f"[host-inv] collect during initialize_host skipped: {e}")
        pkg = prepare_host_support_files(logger, host, username, password, diag_tools, diag_zip=diag_zip)
        if pkg:
            diag_tools = pkg
            globals()["diag_tools"] = pkg
        # switchinfo first: diagnostics --list / port map may auto-bind drivers.
        collect_switchinfo_baseline(logger, host, username, password, effective_vendor, ignore_mep_driver=effective_ignore_mep)
        inv_rows = collect_switch_inventory(logger, host, username, password, diag_tools, cmd_timeout=cmd_timeout)
        inv_indices = None
        if inv_rows:
            try:
                inv_indices = [int(r.get("index")) for r in inv_rows if r.get("index") is not None]
            except (TypeError, ValueError):
                inv_indices = None
        ensure_port_bdf_map(
            logger, host, username, password, diag_tools,
            cmd_timeout=max(600, int(cmd_timeout or 120)),
            switch_indices=inv_indices,
        )
        logger.info("========== initialize host done ==========")
    except IterationFailure as e:
        # 全文已在抛出处打过；这里只记 code，避免 USP降Gen 等长文连打三遍。
        logger.error(
            "initialize_host failed on host %s: %s/%s",
            host, e.stage, e.code,
        )
        raise
    except Exception as e:
        logger.error("initialize_host failed on host %s with error: %s", host, e)
        raise


def collect_failure_artifacts(logger, tag, i, host, username, password, switchinfo_copied_already=False, timeout=60):
    """Best-effort artifact pull; must not hang when DUT died mid-iteration."""
    if switchinfo_copied_already:
        return
    log_dir = get_log_dir_path(logger)
    if not log_dir:
        return
    local_switchinfo = f"{log_dir}/switchinfo_{tag}_{i}.json"
    try:
        cp_ret = remotecp(
            local_switchinfo, "/home/switchinfo.json", logger, action="get",
            ip=host, username=username, password=password, timeout=timeout,
        )
        if cp_ret == 0 and os.path.exists(local_switchinfo):
            remotecmd(
                'rm -rf /home/switchinfo.json > /dev/null 2>&1',
                logger, host, username, password, timeout=timeout, quiet=True,
            )
        elif cp_ret != 0:
            logger.warning(f"[artifacts] skip switchinfo pull (host may be down), rc={cp_ret}")
    except Exception as e:
        logger.warning(f"[artifacts] switchinfo pull skipped: {e}")


def collect_iteration_post_checks(logger, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout, uart1, uart2, script=None, crosslink_arg=None, uart_cmd=None, tag=None, i=None, swvendor=None, ignore_mep_driver=None, ignore_link_speed=None, ignore_gpu_link_speed=None, uart3=None, uart4=None, lane_margin=False):
    failure_result = None

    if crosslink_arg:
        crosslink_command = f"cd /home/{diag_tools};./diagnostics -i 0 cs set {crosslink_arg}"
        failure_result = run_remote_check_step(
            logger, "crosslink", f"crosslink set {crosslink_arg}", crosslink_command, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout
        )

    if script and failure_result is None:
        failure_result = run_remote_check_step(
            logger, "script", f"run script {script}", script, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout, retries=0
        )

    has_uart_dev = bool(uart1 or uart2 or uart3 or uart4)
    has_uart_cmd = bool(str(uart_cmd or "").strip())
    serial_staging = None
    # 未指定串口但写了 --uart-cmd：自动扫 ttyUSB*/ttyACM* 并按 Switch ID 映射
    saved_aer_paths = []
    if has_uart_dev or has_uart_cmd:
        log_dir_pre = get_log_dir_path(logger)
        if log_dir_pre and tag is not None and i is not None:
            serial_staging = os.path.join(log_dir_pre, f"_serial_staging_{tag}_{i}")
        serial_commands = parse_serial_commands(uart_cmd)
        serial_ret, saved_aer_paths = serial_check(
            logger, host, username, password, uart1, uart2, serial_commands, ssh_timeout,
            diag_tool_name=diag_tools, auto_map=True, cmd_timeout=cmd_timeout,
            require_uart=has_uart_cmd and not has_uart_dev,
            artifact_dir=serial_staging,
            uart3=uart3, uart4=uart4,
        )
        if serial_ret != 0 and failure_result is None:
            failure_result = result_failure("serial_check_failed", "serial", f"serial check failed, rc={serial_ret}", rc=serial_ret)
    else:
        logger.info("serial check skipped: no --uart1..--uart4 and no --uart-cmd")

    log_dir = get_log_dir_path(logger)
    local_switchinfo = None
    switchinfo_copied = False
    if tag is not None and i is not None and log_dir is not None:
        local_switchinfo = f"{log_dir}/switchinfo_{tag}_{i}.json"
    effective_vendor = _resolve_switchinfo_vendor(swvendor)
    effective_ignore_mep = _resolve_ignore_mep_driver(ignore_mep_driver)
    effective_ignore_link = _resolve_ignore_link_speed(ignore_link_speed)
    effective_ignore_gpu_link = _resolve_ignore_gpu_link_speed(ignore_gpu_link_speed)
    ret, switchinfo_saved, diff_keys = run_switchinfo_check(
        logger, host, username, password, "switchinfo.json", 1,
        vendor=effective_vendor,
        download_local_path=local_switchinfo,
        ignore_mep_driver=effective_ignore_mep,
        ignore_link_speed=effective_ignore_link,
        ignore_gpu_link_speed=effective_ignore_gpu_link,
    )
    # exists() is not enough: a failed download can leave a 0-byte file.
    switchinfo_copied = bool(switchinfo_saved) and switchinfo_snapshot_ok(local_switchinfo)
    if switchinfo_copied:
        try:
            remotecmd('rm -rf /home/switchinfo.json > /dev/null 2>&1', logger, host, username, password)
        except Exception:
            pass
    error_info = fetch_remote_error_info(logger, host, username, password)
    cmpltto_found = False
    if isinstance(error_info, dict):
        cmpltto_list = error_info.get("aer_cmpltto")
        if isinstance(cmpltto_list, list) and cmpltto_list:
            cmpltto_found = True
    # DevSta is warn-only when this round actually collected a switch snapshot.
    # No snapshot (switch not found / check crashed) stays a failure, even if a
    # leftover error_info.json only lists DevSta.
    if devsta_only_may_pass(ret, error_info, diff_keys, switchinfo_copied):
        logger.warning(
            "DevSta issues recorded as warnings only (%s); not counted as failure",
            len(error_info.get("devsta_error") or []),
        )
        ret = 0
    elif ret != 0 and not switchinfo_copied and not _switchinfo_has_link_fault(error_info):
        logger.error(
            "[switchinfo] no switch snapshot this round (switch not found or check "
            "did not finish); not treating DevSta-only residue as a pass"
        )
    if ret != 0 or cmpltto_found or diff_keys:
        # 降gen / 掉lane / CE / 掉卡：带内抓 LTSSM + fwlog cur（不影响原失败判定）
        anomaly_dir = None
        if _error_info_needs_diag_capture(error_info):
            try:
                anomaly_dir = capture_diag_on_link_anomaly(
                    logger, host, username, password, ssh_timeout, cmd_timeout, error_info,
                    tag=tag, iteration=i, diag_tool_name=diag_tools,
                    serial_staging_dir=serial_staging,
                )
            except Exception as e:
                logger.warning(f"[diag-capture] unexpected error (ignored): {e}")
        if cmpltto_found:
            failure_result = result_failure(
                "aer_cmpltto", "switchinfo",
                f"PCIe AER CmpltTO detected in switchinfo check, rc={ret}",
                rc=1 if ret == 0 else ret, detail=error_info,
            )
        elif error_info and error_info.get("switch_or_ep_lost"):
            lost = error_info.get("switch_or_ep_lost") or []
            hint = str(lost[0]) if lost else ""
            message = f"switch or ep lost detected, rc={ret}"
            if hint:
                message = "%s: %s" % (message, hint)
            failure_result = result_failure(
                "switch_or_ep_lost", "switchinfo",
                message,
                rc=ret if ret != 0 else 1, detail=error_info,
            )
        elif ret != 0 and not switchinfo_copied and not _switchinfo_has_link_fault(error_info):
            failure_result = result_failure(
                "switch_or_ep_lost", "switchinfo",
                "no switch snapshot this round (no upstream port, or switchinfo "
                "check crashed before saving), rc=%s" % ret,
                rc=ret, detail=error_info,
            )
        elif failure_result is None:
            remote_detail_keys = (
                "current_speed_not_match_cap_speed",
                "current_width_not_match_cap_width",
                "driver_lost_or_mismatch",
                "switch_or_ep_lost",
                "ce_error",
                "devsta_error",
                "other_error",
            )
            has_remote_detail = isinstance(error_info, dict) and any(error_info.get(k) for k in remote_detail_keys)
            if diff_keys and not has_remote_detail:
                failure_result = result_failure(
                    "switchinfo_baseline_diff",
                    "switchinfo",
                    f"switchinfo differs from baseline, diff_keys={','.join(diff_keys[:12])}",
                    rc=ret if ret != 0 else 1,
                    detail={"diff_keys": list(diff_keys), "error_info": error_info},
                )
            else:
                fail_msg = f"switchinfo check failed, rc={ret}"
                try:
                    from comm.switchinfo import summarize_min_cap_faults
                    headline = summarize_min_cap_faults(
                        error_info if isinstance(error_info, dict) else {},
                        limit=3,
                    )
                    if headline:
                        fail_msg = "switchinfo check failed: %s (rc=%s)" % (
                            headline, ret,
                        )
                except Exception:
                    pass
                failure_result = result_failure(
                    "switchinfo_failed",
                    "switchinfo",
                    fail_msg,
                    rc=ret if ret != 0 else 1,
                    detail=error_info,
                )

    # Failure + aer all staging: archive into anomaly_<tag>_<i>/ (idempotent if already promoted)
    if failure_result is not None and serial_staging:
        log_dir_fail = get_log_dir_path(logger)
        if log_dir_fail and tag is not None and i is not None:
            _promote_serial_aer_artifacts(
                logger, serial_staging, _anomaly_dir_path(log_dir_fail, tag, i),
            )
            # Prefer anomaly copies for the rolling report when present.
            anomaly_aer = []
            try:
                adir = _anomaly_dir_path(log_dir_fail, tag, i)
                if os.path.isdir(adir):
                    for name in sorted(os.listdir(adir)):
                        if name.startswith("aer_all_") and name.endswith(".txt"):
                            anomaly_aer.append(os.path.join(adir, name))
            except Exception:
                anomaly_aer = []
            if anomaly_aer:
                saved_aer_paths = anomaly_aer

    # Per-iteration CE + issue Excel (every round, pass or fail)
    final_for_report = failure_result if failure_result is not None else result_success()
    try:
        log_dir_rep = get_log_dir_path(logger)
        if log_dir_rep and i is not None:
            # Staging paths may still exist on pass — use them before cleanup.
            if (not saved_aer_paths) and serial_staging and os.path.isdir(serial_staging):
                for name in sorted(os.listdir(serial_staging)):
                    if name.startswith("aer_all_") and name.endswith(".txt"):
                        saved_aer_paths.append(os.path.join(serial_staging, name))
            record_iteration(
                logger, log_dir_rep, int(i),
                host=host, tag=tag,
                result=normalize_iteration_result(final_for_report),
                error_info=error_info if isinstance(error_info, dict) else None,
                aer_paths=saved_aer_paths,
            )
    except Exception as e:
        logger.warning(f"[iter-report] post-check record failed: {e}")

    if failure_result is None and serial_staging and os.path.isdir(serial_staging):
        # Pass: drop staging after report archived under aer_captures/
        try:
            import shutil
            shutil.rmtree(serial_staging, ignore_errors=True)
        except Exception:
            pass

    # Optional lane-margin collect (default off). Never flips iteration to failed.
    # Always pass the same diagnostics as reboot --tool (do not let DUT auto-pick).
    if lane_margin:
        try:
            from .lane_margin import collect_lane_margin
            from .remote_checks import resolve_diag_bin
            log_dir_lm = get_log_dir_path(logger)
            if log_dir_lm and i is not None:
                out_dir = os.path.join(log_dir_lm, "lane_margin", "iter_%s" % int(i))
                diag_path = ""
                try:
                    diag_path = resolve_diag_bin(diag_tools) if diag_tools else ""
                except Exception as e:
                    logger.warning(
                        "[lane-margin] resolve diag from tool=%r failed: %s",
                        diag_tools, e,
                    )
                    diag_path = ""
                if not diag_path:
                    logger.warning(
                        "[lane-margin] no diagnostics from --tool (%r); "
                        "skip collect (will not auto-pick another package)",
                        diag_tools,
                    )
                else:
                    logger.info(
                        "[lane-margin] using reboot --tool diagnostics=%s",
                        diag_path,
                    )
                    # lm 串口超时与 reboot --cmd-timeout 无关（后者常为 120，
                    # 且旧 serial_check 会 force 等满窗口 → 每端口像卡住 2min）。
                    # 70s：覆盖 “Please wait ~30s” + lane 表；40s 曾出现已准入却 NO_DATA。
                    collect_lane_margin(
                        logger, host, username, password, out_dir,
                        diagnostics=diag_path,
                        timeout=70,
                    )
            else:
                logger.warning("[lane-margin] skipped: no log dir / iteration index")
        except Exception as e:
            logger.warning("[lane-margin] collect raised (ignored): %s", e)

    return (failure_result if failure_result is not None else result_success()), error_info, switchinfo_copied


def _run_in_parallel(tasks, join_timeout=None):
    import threading
    exceptions = {}
    results = {}
    threads = []

    def _run(key, fn, args, kwargs):
        try:
            results[key] = fn(*args, **kwargs)
        except Exception as e:
            exceptions[key] = e
    for key, (fn, args, kwargs) in tasks.items():
        t = threading.Thread(target=_run, args=(key, fn, args, kwargs), name=f"reboottest_parallel_{key}")
        t.daemon = True
        threads.append((key, t))
        t.start()
    for key, t in threads:
        t.join(timeout=join_timeout)
        if t.is_alive():
            exceptions[key] = TimeoutError(f"parallel task {key} exceeded join_timeout={join_timeout}s")
    return results, exceptions


def _recover_postcheck_boot_id(
    logger, host, username, password, boot_id_before,
    ssh_timeout, ssh_retry, retry_delay, recover_secs=90,
):
    """Re-probe boot_id after post-check SSH flakes (do not assume unexpected_reboot)."""
    budget = max(30.0, float(recover_secs or 90))
    deadline = time.time() + budget
    logger.warning(
        "boot_id_after unavailable; recovering SSH up to %.0fs then re-read (last known=%s)",
        budget, boot_id_before,
    )
    delay = max(3.0, float(retry_delay or 5))
    last_exc = None
    while time.time() < deadline:
        try:
            bid = get_remote_boot_id(
                logger, host, username, password, timeout=ssh_timeout,
                retries=max(1, int(ssh_retry or 1)),
                retry_delay=retry_delay,
            )
            if bid:
                logger.info("boot_id_after recovered: %s", bid)
                return bid
        except Exception as e:
            last_exc = e
            logger.warning("boot_id recover probe failed: %s", e)
        time.sleep(delay)
    if last_exc is not None:
        logger.error("boot_id_after still unavailable after recover: %s", last_exc)
    return None


def _is_ssh_flake_failure(result):
    """True when a post-check failure is likely a transient SSH drop (rc=255 / connect)."""
    if not isinstance(result, dict) or int(result.get("rc") or 0) == 0:
        return False
    code = str(result.get("error_code") or "")
    msg = str(result.get("error_message") or "")
    rc = int(result.get("rc") or 0)
    if code in ("serial_check_failed", "dmesg_collect_failed") and rc in (255, -1):
        return True
    connect_hints = (
        "Unable to connect",
        "NoValidConnectionsError",
        "Connection refused",
        "Timeout opening channel",
        "Error reading SSH",
    )
    return any(h in msg for h in connect_hints)


def do_iteration(logger, tag, host, username, password, i, ssh_timeout, ssh_retry, retry_delay, wait_timeout, post_wait,
                 bmc_ip=None, bmc_user=None, bmc_pass=None,
                 pdu_ip=None, pdu_ports=None, ipmi_retry=None, pdu_retry=None, uart1=None, uart2=None, cmd_timeout=None, script=None, crosslink_arg=None, uart_cmd=None, swvendor=None,
                 timings=None, ignore_mep_driver=None, ignore_link_speed=None, ignore_gpu_link_speed=None,
                 uart3=None, uart4=None, lane_margin=False):
    merged = dict(_runtime_timings) if _runtime_timings else {}
    if isinstance(timings, dict):
        merged.update({k: v for k, v in timings.items() if v is not None})
    timings_eff = {k: merged.get(k) for k in _TIMING_KEYS}
    effective_ignore_mep = _resolve_ignore_mep_driver(ignore_mep_driver)
    effective_ignore_link = _resolve_ignore_link_speed(ignore_link_speed)
    effective_ignore_gpu_link = _resolve_ignore_gpu_link_speed(ignore_gpu_link_speed)

    # Capture boot_id BEFORE power action so we can prove the reboot/power cycle
    # actually happened. Previously boot_id was only sampled after waitforos, which
    # only detects unexpected reboots during post-checks — warm/DC could false-pass
    # if a brief SSH blip was treated as "host down" without a real reboot.
    boot_id_pre = get_remote_boot_id(
        logger, host, username, password, timeout=ssh_timeout,
        retries=ssh_retry, retry_delay=retry_delay,
    )
    perform_power_action(
        tag, logger, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout,
        bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass, pdu_ip=pdu_ip, pdu_ports=pdu_ports, ipmi_retry=ipmi_retry, pdu_retry=pdu_retry,
        timings=timings_eff
    )
    waitforos(logger, host, username, password, timeout=wait_timeout, ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout, post_wait=post_wait)
    boot_id_post = get_remote_boot_id(
        logger, host, username, password, timeout=ssh_timeout,
        retries=ssh_retry, retry_delay=retry_delay,
    )
    if boot_id_pre == boot_id_post:
        raise IterationFailure(
            "reboot_not_occurred",
            "power",
            f"{tag} power action did not change boot_id ({boot_id_pre}); host likely never rebooted",
            rc=1,
            detail={"tag": tag, "boot_id": boot_id_pre},
        )

    # Settle window: catch late unexpected reboots right after OS is up (common on flaky BIOS).
    settle_secs = float(timings_eff.get("boot_id_settle") or 20)
    if settle_secs > 0:
        time.sleep(min(settle_secs, 60.0))
        boot_id_settle = get_remote_boot_id(
            logger, host, username, password, timeout=ssh_timeout,
            retries=ssh_retry, retry_delay=retry_delay,
        )
        if boot_id_settle != boot_id_post:
            raise IterationFailure(
                "unexpected_reboot",
                "unexpected_reboot",
                f"unexpected reboot during post-boot settle: {boot_id_post} -> {boot_id_settle}",
                rc=1,
                detail={"boot_id_post": boot_id_post, "boot_id_settle": boot_id_settle, "settle_secs": settle_secs},
            )
        boot_id_post = boot_id_settle

    # Track boot_id across post-checks to catch an unexpected second reboot.
    boot_id_before = boot_id_post
    post_check_tuple = collect_iteration_post_checks(
        logger, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout, uart1, uart2,
        script=script, crosslink_arg=crosslink_arg, uart_cmd=uart_cmd, tag=tag, i=i, swvendor=swvendor,
        ignore_mep_driver=effective_ignore_mep,
        ignore_link_speed=effective_ignore_link,
        ignore_gpu_link_speed=effective_ignore_gpu_link,
        uart3=uart3, uart4=uart4,
        lane_margin=lane_margin,
    )
    if isinstance(post_check_tuple, tuple) and len(post_check_tuple) >= 3:
        final_ret, post_error_info, switchinfo_copied = post_check_tuple
    elif isinstance(post_check_tuple, tuple) and len(post_check_tuple) == 2:
        final_ret, post_error_info = post_check_tuple
        switchinfo_copied = False
    else:
        final_ret = normalize_iteration_result(post_check_tuple)
        post_error_info = None
        switchinfo_copied = False
    tasks = {
        "dmesg": (check_remote_dmesg_aer, (logger, host, username, password, ssh_timeout, cmd_timeout), {}),
        "boot_id_after": (
            get_remote_boot_id,
            (logger, host, username, password),
            {"timeout": ssh_timeout, "retries": ssh_retry, "retry_delay": retry_delay},
        ),
    }
    # Bound wait so a wedged SSH on a crashing DUT cannot block the iteration forever.
    parallel_budget = max(float(ssh_timeout or 30), float(cmd_timeout or 120)) + 30.0
    results, exceptions = _run_in_parallel(tasks, join_timeout=parallel_budget)
    if "boot_id_after" in exceptions:
        # SSH flake during parallel collect — do NOT assume reboot until re-read differs.
        boot_id_after = None
        logger.error(f"boot_id_after failed (will recover/re-read): {exceptions['boot_id_after']}")
    else:
        boot_id_after = results.get("boot_id_after")
    if "dmesg" in exceptions:
        dmesg_result = result_failure("dmesg_collect_failed", "dmesg", f"collect dmesg failed: {exceptions['dmesg']}", rc=1)
        dmesg_summary = None
    else:
        dmesg_result, dmesg_summary = results.get("dmesg", (None, None))
    if dmesg_result is not None and final_ret["rc"] == 0:
        final_ret = dmesg_result

    if boot_id_after is None:
        recover_secs = max(
            90.0,
            float(timings_eff.get("boot_id_settle") or 20) * 3,
            float(ssh_timeout or 30) * 2,
        )
        boot_id_after = _recover_postcheck_boot_id(
            logger, host, username, password, boot_id_before,
            ssh_timeout, ssh_retry, retry_delay, recover_secs=recover_secs,
        )

    if boot_id_after is None:
        # Still cannot prove a reboot — keep prior failure, or report boot_id_failed.
        previous_result = normalize_iteration_result(final_ret)
        if int(previous_result.get("rc") or 0) != 0:
            logger.error(
                "boot_id_after still unavailable after recover; keeping prior failure %s "
                "(not classifying as unexpected_reboot)",
                previous_result.get("error_code"),
            )
            detail = previous_result.get("detail") if isinstance(previous_result.get("detail"), dict) else {}
            detail = dict(detail)
            detail.update({
                "boot_id_before": boot_id_before,
                "boot_id_after": None,
                "boot_id_pre_power": boot_id_pre,
                "boot_id_exception": str(exceptions.get("boot_id_after")),
            })
            previous_result["detail"] = detail
            final_ret = previous_result
        else:
            final_ret = result_failure(
                "boot_id_failed", "boot_id",
                f"get boot_id after post-checks failed; last known boot_id={boot_id_before}",
                rc=1,
                detail={
                    "boot_id_before": boot_id_before,
                    "boot_id_after": None,
                    "boot_id_pre_power": boot_id_pre,
                    "boot_id_exception": str(exceptions.get("boot_id_after")),
                },
            )
    elif boot_id_before != boot_id_after:
        previous_result = normalize_iteration_result(final_ret)
        detail = {
            "boot_id_before": boot_id_before,
            "boot_id_after": boot_id_after,
            "boot_id_pre_power": boot_id_pre,
            "previous_result": previous_result,
            "dmesg_summary": dmesg_summary,
        }
        final_ret = result_failure(
            "unexpected_reboot", "unexpected_reboot",
            f"unexpected reboot detected within iteration, boot_id changed: {boot_id_before} -> {boot_id_after}",
            rc=1, detail=detail
        )
    else:
        # Stable boot_id: SSH blip, not a reboot — do NOT auto-PASS.
        # Only clear dmesg_collect_failed after a successful re-read; keep serial/other flakes.
        logger.info(
            "boot_id_after unchanged (%s); not unexpected_reboot",
            boot_id_after,
        )
        prev = normalize_iteration_result(final_ret)
        prev_code = str(prev.get("error_code") or "")
        dmesg_flake = (
            dmesg_result is not None
            and _is_ssh_flake_failure(normalize_iteration_result(dmesg_result))
        )
        if prev_code == "dmesg_collect_failed" and (
            _is_ssh_flake_failure(prev) or dmesg_flake
        ):
            logger.warning(
                "dmesg_collect_failed looks like SSH flake; re-checking dmesg once "
                "(stable boot_id=%s)",
                boot_id_after,
            )
            try:
                retry_dmesg, retry_summary = check_remote_dmesg_aer(
                    logger, host, username, password, ssh_timeout, cmd_timeout,
                )
                if retry_summary is not None:
                    dmesg_summary = retry_summary
                if retry_dmesg is None or int(
                    normalize_iteration_result(retry_dmesg).get("rc") or 0
                ) == 0:
                    logger.info("dmesg re-check OK; clearing dmesg_collect_failed")
                    final_ret = result_success()
                else:
                    logger.error(
                        "dmesg re-check still failing: %s",
                        normalize_iteration_result(retry_dmesg).get("error_code"),
                    )
                    final_ret = normalize_iteration_result(retry_dmesg)
            except Exception as e:
                logger.error("dmesg re-check raised; keeping dmesg_collect_failed: %s", e)
        elif _is_ssh_flake_failure(prev):
            logger.warning(
                "keeping post-check failure %s (rc=%s) after stable boot_id "
                "(no successful re-check for this stage)",
                prev.get("error_code"), prev.get("rc"),
            )
    if final_ret["rc"] != 0 and dmesg_summary:
        normalized = normalize_iteration_result(final_ret)
        if isinstance(normalized.get("detail"), dict) and "dmesg_summary" not in normalized["detail"]:
            normalized["detail"]["dmesg_summary"] = dmesg_summary
            final_ret["detail"] = normalized["detail"]
    if final_ret["rc"] != 0:
        artifact_timeout = min(60.0, float(ssh_timeout or 30) + 15.0)
        collect_failure_artifacts(
            logger, tag, i, host, username, password,
            switchinfo_copied_already=switchinfo_copied, timeout=artifact_timeout,
        )
    return final_ret, dmesg_summary, post_error_info


def run_mode_iterations(logger, mode, host, username, password, count, fail_policy, ssh_timeout, ssh_retry, retry_delay, post_wait,
                        wait_timeout, cmd_timeout, uart1, uart2, script=None, report_file=None, crosslink_arg=None, uart_cmd=None,
                        bmc_ip=None, bmc_user=None, bmc_pass=None, pdu_ip=None, pdu_ports=None, ipmi_retry=None, pdu_retry=None, swvendor=None, timings=None, ignore_mep_driver=None,
                        ignore_link_speed=None, ignore_gpu_link_speed=None, uart3=None, uart4=None, lane_margin=False):
    tag = get_iteration_tag(mode)
    return run_iterations(
        logger, host, username, password, count, fail_policy, tag,
        lambda i: do_iteration(
            logger, tag, host, username, password, i, ssh_timeout, ssh_retry, retry_delay, wait_timeout, post_wait,
            bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass,
            pdu_ip=pdu_ip, pdu_ports=pdu_ports, ipmi_retry=ipmi_retry, pdu_retry=pdu_retry,
            uart1=uart1, uart2=uart2, cmd_timeout=cmd_timeout, script=script, crosslink_arg=crosslink_arg, uart_cmd=uart_cmd, swvendor=swvendor,
            timings=timings, ignore_mep_driver=ignore_mep_driver,
            ignore_link_speed=ignore_link_speed, ignore_gpu_link_speed=ignore_gpu_link_speed,
            uart3=uart3, uart4=uart4, lane_margin=lane_margin,
        ),
        report_file
    )
