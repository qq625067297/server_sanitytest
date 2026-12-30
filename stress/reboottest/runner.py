#!/usr/bin/env python3
import json
import os
import shlex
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
from .switch_inventory import (
    collect_switch_inventory,
    log_port_bdf_map,
    log_switch_inventory,
    parse_diagnostics_list,
)
from .diag_capture import (
    capture_diag_on_link_anomaly,
    collect_port_bdf_map,
    ensure_port_bdf_map,
    switchinfo_snapshot_ok,
    _anomaly_dir_path,
    _error_info_needs_diag_capture,
    _promote_serial_aer_artifacts,
    _switchinfo_has_link_fault,
)
from .logs import (
    log_iteration_start, log_iteration_end, log_failure_event_summary,
)
from .utils import remote_capture_output

_comm_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _comm_dir not in __import__('sys').path:
    __import__('sys').path.insert(0, _comm_dir)

from comm.ssh_ops import remotecmd, remotecp
from comm.switchinfo import remote_get_check_switchinfo, switchinfo_script_pairs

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
    try:
        count = int(count)
    except (TypeError, ValueError):
        count = 0
    # count<=0 时循环一次都不跑，不能据此写成全部通过。
    if count < 1:
        logger.error("reboot count must be >= 1, got %s", count)
        run_summary = build_run_summary(host, tag, count, 0, 1, [], {}, {})
        run_summary["forced_stop"] = False
        write_run_report(report_file, run_summary)
        return run_summary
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


def run_switchinfo_check(logger, host, username, password, save_file, check_info, vendor=None, download_local_path=None, display_name=None, baseline_compare=True, ignore_mep_driver=None, ignore_link_speed=None, ignore_gpu_link_speed=None, drop_identical=True):
    """Collect/check switchinfo on DUT; optional pruned baseline compare.

    Pass/fail rules:
    - remote check_info rc != 0 => fail
    - local pruned baseline DIFF (authoritative) => fail, even if remote said pass
    - local IDENTICAL => success and drop the per-iter json artifact
    - downloaded snapshot with unusable devices fails even when pruned compare is IDENTICAL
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
            return 1, False, [], False
        if not _push_local_switchinfo_baseline(logger, host, username, password, local_std):
            logger.error("[switchinfo] baseline re-push failed; DUT check would lack std")
            logger.error(f"{display_name}  -------------------------------------------------- [failed]  --  baseline re-push failed")
            return 1, False, [], False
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
    compare_ok = not (baseline_compare and check_info)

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
            compare_ok = False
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
                from comm.switchinfo_links import snapshot_file_health_reasons
                health_reasons = snapshot_file_health_reasons(download_local_path)
                if health_reasons:
                    for msg in health_reasons:
                        logger.error("[switchinfo] %s", msg)
                    if ret == 0:
                        ret = 1
                    compare_ok = False
                    note = "downloaded snapshot unusable"
                elif status in ("IDENTICAL", "DIFF"):
                    compare_ok = True
                if health_reasons:
                    diff_keys = []
                elif status == "IDENTICAL":
                    if ret == 0:
                        if drop_identical:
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
                            note = "identical to baseline (local pruned), keep switchinfo json"
                            diff_keys = []
                            logger.info(f"[switchinfo] identical to baseline, kept {download_local_path}")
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
                    compare_ok = False
                    if ret == 0:
                        ret = 1
            else:
                note = "baseline compare skipped (no local snapshot)"
                compare_ok = False
                if ret == 0:
                    ret = 1

        if ret == 0 and not diff_keys:
            break
        if attempt < attempts and _is_speed_only_issue(ret, diff_keys):
            logger.warning(
                f"[switchinfo] speed-only mismatch on attempt {attempt}/{attempts}; "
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
    if baseline_compare and check_info and not compare_ok and ret == 0:
        ret = 1
    return ret, bool(saved), list(diff_keys), bool(compare_ok)


def _remap_switchinfo_baseline_ids(logger, host, username, password, port_bdf_payload=None):
    """Rewrite switchinfo_std.json switchid from USP-ordinal to diagnostics Index.

    Called after port↔bdf map exists. Keeps single-uplink ids unchanged when
    USP count already matches chip count. Pushes remapped std back to DUT so
    later checks (which also read /home/port_bdf.json) stay consistent.
    """
    from comm.switchinfo_usp_map import (
        remap_switchinfo_switchids,
        usp_bdf_to_switch_index,
    )

    log_dir = get_log_dir_path(logger)
    local_std = os.path.join(log_dir, "switchinfo_std.json") if log_dir else ""
    if not local_std or not os.path.isfile(local_std):
        logger.warning("[switchinfo] skip id remap: no local switchinfo_std.json")
        return False
    payload = port_bdf_payload
    if payload is None:
        local_pb = os.path.join(log_dir, "port_bdf.json") if log_dir else ""
        if local_pb and os.path.isfile(local_pb):
            try:
                with open(local_pb, "r", encoding="utf-8") as fh:
                    payload = json.load(fh)
            except (OSError, ValueError) as e:
                logger.warning("[switchinfo] read port_bdf for remap failed: %s", e)
                return False
    usp_map = usp_bdf_to_switch_index(payload)
    if not usp_map:
        logger.info("[switchinfo] skip id remap: no USP entries in port_bdf")
        return False
    try:
        with open(local_std, "r", encoding="utf-8") as fh:
            records = json.load(fh)
    except (OSError, ValueError) as e:
        logger.warning("[switchinfo] read std for remap failed: %s", e)
        return False
    if not isinstance(records, list):
        logger.warning("[switchinfo] skip id remap: std is not a list")
        return False
    before = sorted({r.get("switchid") for r in records if isinstance(r, dict)})
    remapped = remap_switchinfo_switchids(records, usp_map)
    after = sorted({r.get("switchid") for r in remapped if isinstance(r, dict)})
    chips = sorted(set(usp_map.values()))
    if before == after and len(before) == len(chips):
        logger.info(
            "[switchinfo] switchid already chip-aligned ids=%s (usps=%s chips=%s)",
            after, len(usp_map), chips,
        )
    else:
        logger.info(
            "[switchinfo] remapped switchid %s → %s (dual-uplink USP→chip; usps=%s)",
            before, after, len(usp_map),
        )
    try:
        with open(local_std, "w", encoding="utf-8") as fh:
            json.dump(remapped, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
    except OSError as e:
        logger.warning("[switchinfo] write remapped std failed: %s", e)
        return False
    if not _push_local_switchinfo_baseline(logger, host, username, password, local_std):
        logger.warning("[switchinfo] push remapped std to DUT failed")
        return False
    logger.info("[switchinfo] remapped baseline pushed to /home/switchinfo_std.json")
    return True


def align_baseline_switchids_after_port_bdf(
    logger, host, username, password, port_bdf_payload=None,
):
    """Rewrite baseline switchid after port_bdf. Used by reboot init and the baseline step.

    Dual-uplink USP ordinals become diagnostics Index. Single-uplink ids stay
    unchanged. Failure only warns: the caller still keeps the collected baseline.
    """
    try:
        return _remap_switchinfo_baseline_ids(
            logger, host, username, password, port_bdf_payload,
        )
    except Exception as e:
        logger.warning("[switchinfo] remapping switchid after port_bdf failed: %s", e)
        return False


def baseline_refuse_reason(inband_count, serial_ok_count=0, serial_present=False):
    """Why this view must not become a baseline. None means the baseline may be kept.

    No in-band switch is SW abnormal. Serial count is not the baseline criterion:
    environments may have no UART. When serial is present it can show that in-band
    missed a switch; a short serial count alone does not refuse the baseline.
    """
    try:
        inband_count = int(inband_count)
        serial_ok_count = int(serial_ok_count or 0)
    except (TypeError, ValueError):
        return "in-band switch count unavailable"
    if inband_count <= 0:
        return "no in-band switch"
    if serial_present and serial_ok_count > inband_count:
        return (
            "serial sees %s switches but in-band sees %s"
            % (serial_ok_count, inband_count)
        )
    return None


def baseline_view_is_normal(inband_count, serial_count=0, serial_present=False):
    """True when the in-band switch view can be saved as a baseline."""
    return baseline_refuse_reason(
        inband_count, serial_count, serial_present=serial_present,
    ) is None


def _live_uart_ok_count(map_detail):
    payload = (map_detail or {}).get("payload") or {}
    ports = []
    for probe in payload.get("probes") or []:
        port = probe.get("port")
        if probe.get("ok") and port and port not in ports:
            ports.append(port)
    return len(ports)


def _serial_present(map_detail):
    """True when the DUT scan found UART devices, even if devinfo failed."""
    payload = (map_detail or {}).get("payload") or {}
    if payload.get("candidates"):
        return True
    for probe in payload.get("probes") or []:
        if probe.get("port"):
            return True
    return False


def _discard_local_baseline(local_std):
    if local_std and os.path.isfile(local_std):
        try:
            os.remove(local_std)
        except OSError:
            pass


def require_normal_view_for_baseline(
    logger, host, username, password, diag_tool_name, local_std=None, cmd_timeout=90,
):
    """Refuse baseline only when the switch view is abnormal.

    No UART: keep the in-band baseline. UART present: compare counts; refuse
    only if serial sees switches that in-band did not.
    """
    from .remote_checks import resolve_uart_map

    tool = str(diag_tool_name or diag_tools or "").strip()
    if not tool:
        _discard_local_baseline(local_std)
        raise IterationFailure(
            "switchinfo_baseline_abnormal", "init",
            "refuse baseline: diagnostics tool missing, cannot confirm switches",
            rc=1,
        )
    try:
        rows = collect_switch_inventory(
            logger, host, username, password, tool,
            cmd_timeout=cmd_timeout, retries=5, retry_delay=8,
            require_rows=True, prefer_snapshot=False,
        )
    except Exception as e:
        _discard_local_baseline(local_std)
        raise IterationFailure(
            "switchinfo_baseline_abnormal", "init",
            "refuse baseline: in-band switch abnormal: %s" % e,
            rc=1,
        )
    inband = len(rows or [])
    serial = 0
    serial_present = False
    try:
        _u0, _u1, _u2, _u3, detail = resolve_uart_map(
            logger, host, username, password, connect_timeout=30,
            diag_tool_name=tool, cmd_timeout=40, prefer_snapshot=False,
        )
        serial_present = _serial_present(detail)
        if serial_present and not (detail or {}).get("skipped"):
            serial = _live_uart_ok_count(detail)
    except Exception as e:
        logger.warning(
            "[switchinfo] serial compare skipped: %s; baseline follows in-band switches",
            e,
        )
        serial_present = False
    if serial_present:
        logger.info(
            "[switchinfo] baseline compare: inband=%s serial=%s",
            inband, serial,
        )
    else:
        logger.info(
            "[switchinfo] no serial; baseline uses in-band switches=%s",
            inband,
        )
    reason = baseline_refuse_reason(inband, serial, serial_present=serial_present)
    if reason:
        _discard_local_baseline(local_std)
        raise IterationFailure(
            "switchinfo_baseline_abnormal", "init",
            "refuse baseline: %s" % reason,
            rc=1, detail={"inband": inband, "serial": serial, "serial_present": serial_present},
        )
    return inband, serial


def collect_switchinfo_baseline(
    logger, host, username, password, swvendor=None, ignore_mep_driver=None,
    diag_tool_name=None, require_normal_view=False,
):
    log_dir = get_log_dir_path(logger)
    local_std = f"{log_dir}/switchinfo_std.json"
    effective_vendor = _resolve_switchinfo_vendor(swvendor)
    try:
        remotecmd(
            "command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1; "
            "command -v rocm-smi >/dev/null 2>&1 && rocm-smi -i >/dev/null 2>&1; true",
            logger, host, username, password, timeout=30, quiet=True,
        )
    except Exception:
        pass
    ret, saved, _diff, _compare_ok = run_switchinfo_check(
        logger, host, username, password, "switchinfo_std.json", 0,
        vendor=effective_vendor,
        download_local_path=local_std,
        display_name=f"collect switchinfo baseline (vendor={effective_vendor})",
        baseline_compare=False,
        ignore_mep_driver=ignore_mep_driver,
    )
    health_reasons = []
    if os.path.isfile(local_std):
        from comm.switchinfo_links import snapshot_file_health_reasons
        health_reasons = snapshot_file_health_reasons(local_std)
    usable = (
        bool(saved) and ret == 0 and switchinfo_snapshot_ok(local_std)
        and not health_reasons
    )
    if not usable:
        # Failed SFTP get creates a 0-byte local file. Do not push that back
        # onto the DUT, and do not leave it for a later exists() check.
        if os.path.isfile(local_std) and (
            not switchinfo_snapshot_ok(local_std) or health_reasons
        ):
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
        if health_reasons:
            msg = (
                "switchinfo baseline rejected: device on tree but unusable — %s "
                "(rc=%s, downloaded=%s)"
                % (health_reasons[0], ret, bool(saved))
            )
            code = "switchinfo_baseline_unusable"
        elif headline:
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
    # 只约束 switchinfo_baseline 入口。reboot 初始化仍只看 switchinfo，避免改原路径。
    if require_normal_view:
        require_normal_view_for_baseline(
            logger, host, username, password,
            diag_tool_name or diag_tools, local_std=local_std,
        )
    if not _push_local_switchinfo_baseline(logger, host, username, password, local_std):
        raise IterationFailure(
            "switchinfo_baseline_push_failed", "init",
            f"failed to push switchinfo baseline to {host}:/home/switchinfo_std.json",
            rc=1, detail={"local_std": local_std, "host": host},
        )
    logger.info(f"[switchinfo] baseline pushed to /home/switchinfo_std.json on {host}")


def prepare_host_support_files(logger, host, username, password, diag_tool_name, diag_zip=None):
    from .remote_checks import is_dut_diag_bin

    switch_scripts = switchinfo_script_pairs("comm")
    cleanup_commands = [
        "rm -rf /home/switchinfo.json /home/switchinfo.std /home/switchinfo_std.json /home/error_info.json; echo 'switchinfo cleaned' >/dev/null 2>&1",
        "rm -rf %s;echo 'switchinfo.py cleaned' > /dev/null 2>&1"
        % " ".join(remote for _, remote in switch_scripts),
    ]
    helper_pairs = [
        ("comm/serial_check.py", "/home/serial_check.py"),
        ("comm/resolve_uart_map.py", "/home/resolve_uart_map.py"),
        ("comm/ensure_deps.py", "/home/ensure_deps.py"),
        ("comm/serial_open.py", "/home/serial_open.py"),
        *switch_scripts,
        ("comm/map_port_bdf.py", "/home/map_port_bdf.py"),
        ("comm/switch_list_guard.py", "/home/switch_list_guard.py"),
    ]

    def _upload_pairs(pairs):
        for local_file, remote_file in pairs:
            if not os.path.exists(local_file):
                raise IterationFailure("diag_tools_missing", "init", f"local file not found: {local_file}", rc=1, detail={"local_file": local_file})
            cp_ret = remotecp(local_file, remote_file, logger, action="put", ip=host, username=username, password=password)
            if cp_ret != 0:
                raise IterationFailure("remote_copy_failed", "init", f"upload failed: {local_file} -> {remote_file}, rc={cp_ret}", rc=cp_ret, detail={"local_file": local_file, "remote_file": remote_file})

    for command in cleanup_commands:
        remotecmd(command, logger, host, username, password)
    _upload_pairs(helper_pairs)

    if is_dut_diag_bin(diag_tool_name):
        diag_bin = str(diag_tool_name).strip().rstrip("/")
        logger.info("[diag] use DUT diagnostics %s (skip zip upload)", diag_bin)
        chk = remotecmd(
            "test -f %s && test -x %s" % (shlex.quote(diag_bin), shlex.quote(diag_bin)),
            logger, host, username, password,
        )
        if chk != 0:
            raise IterationFailure(
                "diag_tools_missing_binary", "init",
                "DUT diagnostics not found or not executable: %s" % diag_bin,
                rc=chk,
                detail={"diag_tool_name": diag_bin},
            )
        return diag_bin

    zip_path = diag_zip or diag_tools_zip
    if not zip_path:
        zip_path = os.path.join("comm", "tools", f"{diag_tool_name}.zip")
    zip_path = os.path.abspath(zip_path)
    remote_zip_name = os.path.basename(zip_path)
    pkg = remote_zip_name[:-4] if remote_zip_name.lower().endswith(".zip") else diag_tool_name
    logger.info(f"[diag] upload {zip_path} -> /home/{remote_zip_name} (dir /home/{pkg})")
    _upload_pairs([(zip_path, f"/home/{remote_zip_name}")])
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
        from comm.run_snapshots import clear_remote_leftover_snapshots, workflow_run_dir
        if not workflow_run_dir():
            clear_remote_leftover_snapshots(logger, host, username, password)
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
        collect_switchinfo_baseline(
            logger, host, username, password, effective_vendor,
            ignore_mep_driver=effective_ignore_mep, diag_tool_name=diag_tools,
        )
        inv_rows = collect_switch_inventory(logger, host, username, password, diag_tools, cmd_timeout=cmd_timeout)
        inv_indices = None
        if inv_rows:
            try:
                inv_indices = [int(r.get("index")) for r in inv_rows if r.get("index") is not None]
            except (TypeError, ValueError):
                inv_indices = None
        port_bdf_payload = ensure_port_bdf_map(
            logger, host, username, password, diag_tools,
            cmd_timeout=max(600, int(cmd_timeout or 120)),
            switch_indices=inv_indices,
        )
        # 基线若按 USP 序号编号，双上行会变成 2×SW；port_bdf 就绪后改写成 diagnostics Index。
        align_baseline_switchids_after_port_bdf(
            logger, host, username, password, port_bdf_payload,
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
        from comm.crosslink_fun import (
            CROSSLINK_AUTO, CROSSLINK_JSON, classify_crosslink, cs_set_failure_reason,
            ensure_crosslink_json_before_set, _diag_capture,
        )
        from .cli import resolve_crosslink_arg
        from .remote_checks import is_dut_diag_bin, resolve_diag_bin

        # 重启后 fabric 已清除。按本轮 reboot 参数重新配置，不沿用重启前的 fabric。
        set_arg = str(crosslink_arg)
        if is_dut_diag_bin(diag_tools):
            diag_bin = resolve_diag_bin(diag_tools)
        else:
            diag_bin = "/home/%s/diagnostics" % str(diag_tools or "diagtools").strip()
        try:
            if classify_crosslink(set_arg, empty_means="none") == CROSSLINK_AUTO:
                set_arg = resolve_crosslink_arg(
                    logger, host, username, password, diag_tools, set_arg,
                )
                if not set_arg:
                    raise RuntimeError("crosslink auto resolved to empty cs set args")
            elif (
                classify_crosslink(set_arg, empty_means="none") == CROSSLINK_JSON
                or classify_crosslink(crosslink, empty_means="none") == CROSSLINK_JSON
            ):
                set_arg = ensure_crosslink_json_before_set(
                    logger, host, username, password, crosslink, set_arg,
                )
        except Exception as exc:
            logger.error("crosslink is not ready before cs set: %s", exc)
            logger.error(
                "crosslink set %s  -------------------------------------------------- [failed]",
                crosslink_arg,
            )
            failure_result = result_failure(
                "crosslink_failed", "crosslink",
                "crosslink is not ready before cs set: %s" % exc, rc=1,
            )
        if failure_result is None:
            quoted_parts = [part for part in str(set_arg).split() if part]
            rc, set_out = _diag_capture(
                logger, host, username, password, diag_bin,
                ["-i", "0", "cs", "set"] + quoted_parts,
                cmd_timeout,
            )
            reason = cs_set_failure_reason(rc, set_out)
            if not reason:
                try:
                    from comm.crosslink_fun import confirm_fabric_applied
                    confirm_fabric_applied(
                        logger, diag_bin, host=host, username=username,
                        password=password, timeout=cmd_timeout, spec=str(set_arg),
                    )
                except Exception as exc:
                    reason = str(exc)
            if reason:
                logger.error("crosslink set failed: %s", reason)
                logger.error(
                    "crosslink set %s  -------------------------------------------------- [failed]",
                    set_arg,
                )
                failure_result = result_failure(
                    "crosslink_failed", "crosslink",
                    "crosslink set failed: %s" % reason, rc=rc or 1,
                )
            else:
                logger.info(
                    "crosslink set %s  -------------------------------------------------- [success]",
                    set_arg,
                )
                crosslink_arg = set_arg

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
    ret, switchinfo_saved, diff_keys, compare_ok = run_switchinfo_check(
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
    if not compare_ok:
        logger.error(
            "[switchinfo] local baseline compare did not finish; "
            "DevSta warnings cannot turn this round into a pass"
        )
        if ret == 0:
            ret = 1
    elif devsta_only_may_pass(ret, error_info, diff_keys, switchinfo_copied, compare_ok=compare_ok):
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
    if ret != 0 or cmpltto_found or diff_keys or not compare_ok:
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
        if error_info and error_info.get("switch_or_ep_lost"):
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
        elif cmpltto_found:
            failure_result = result_failure(
                "aer_cmpltto", "switchinfo",
                f"PCIe AER CmpltTO detected in switchinfo check, rc={ret}",
                rc=1 if ret == 0 else ret, detail=error_info,
            )
        elif ret != 0 and not switchinfo_copied and not _switchinfo_has_link_fault(error_info):
            failure_result = result_failure(
                "switch_or_ep_lost", "switchinfo",
                "no switch snapshot this round (no upstream port, or switchinfo "
                "check crashed before saving), rc=%s" % ret,
                rc=ret, detail=error_info,
            )
        elif not compare_ok and failure_result is None:
            failure_result = result_failure(
                "switchinfo_compare_failed", "switchinfo",
                "local switchinfo baseline compare did not finish, rc=%s" % (ret or 1),
                rc=ret if ret != 0 else 1,
                detail={"compare_ok": False, "error_info": error_info},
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
                    # uart_map 可复用；口表用当次 port all（不绑 port_bdf，免丢 fabric）。
                    um = os.path.join(log_dir_lm, "uart_map.json")
                    if not os.path.isfile(um):
                        try:
                            from comm.uart_map_snapshot import find_uart_map_for_reuse
                            um = find_uart_map_for_reuse(um) or ""
                        except Exception:
                            um = ""
                    # lm 串口超时与 reboot --cmd-timeout 无关（后者常为 120，
                    # 且旧 serial_check 会 force 等满窗口 → 每端口像卡住 2min）。
                    # 70s：覆盖 “Please wait ~30s” + lane 表；40s 曾出现已准入却 NO_DATA。
                    collect_lane_margin(
                        logger, host, username, password, out_dir,
                        diagnostics=diag_path,
                        timeout=70,
                        uart_map_json=um if um and os.path.isfile(um) else None,
                        crosslink=crosslink_arg,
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

    # 仅 uart_map：tty 可能变号；本轮 serial_check 强制 remap。port_bdf/inventory 保留。
    try:
        from stress.reboottest.remote_checks import invalidate_uart_map_after_reboot
        invalidate_uart_map_after_reboot(logger, host, username, password)
    except Exception as e:
        logger.warning("[uart-map] invalidate after iteration reboot skipped: %s", e)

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
