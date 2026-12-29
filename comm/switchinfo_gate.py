#!/usr/bin/env python3
"""Workflow switchinfo baseline + pre/post gates (reuse reboot check rules).

- Baseline: collect once into the current run log dir / WORKFLOW_RUN_DIR.
- Gate: compare live topology to that std. A dropped switch/EP aborts later
  workflow steps. Width, driver, CE and speed fail that step; the next gated
  step rechecks and stops if the link is still unhealthy.
- Post compare always runs for gated steps. Full pre-check runs when the
  verdict is missing, stale, or not healthy; otherwise only liveness.
  Flash and crosslink mark the verdict stale. A successful reboot_main that
  already compared switchinfo may write the verdict healthy; a failed reboot
  stays stale. Speed-only soft-retries stay inside ``run_switchinfo_check``.
"""
from __future__ import annotations

import os
import shutil
from typing import Any, Dict, Optional, Tuple

from comm.workflow import (
    WORKFLOW_RUN_DIR_ENV,
    WORKFLOW_STD_NAME,
    publish_switchinfo_std_to_workflow,
    workflow_std_path,
)

# Entries that already collect/compare (or produce the baseline).
DEFAULT_SKIP_GATE_ENTRIES = frozenset({
    "flashfw_main",
    "flashfw_inband_main",
    "reboot_main",
    "switchinfo_baseline_main",
    "crosslink_fun_main",  # 主动改 fabric，不做拓扑前后对比
    # net_perf / gpu_perf / lt_stress：走 workflow pre/post gate，不在此跳过
})


def gate_config(workflow: Optional[dict]) -> Dict[str, Any]:
    raw = (workflow or {}).get("switchinfo_gate")
    if raw is False:
        return {"enabled": False, "pre": False, "post": False, "skip_entries": set()}
    if not isinstance(raw, dict):
        raw = {}
    skip = set(DEFAULT_SKIP_GATE_ENTRIES)
    for item in raw.get("skip_entries") or []:
        skip.add(str(item).strip().replace("-", "_"))
    return {
        "enabled": _as_bool(raw.get("enabled", True), True),
        "pre": _as_bool(raw.get("pre", False), False),
        "post": _as_bool(raw.get("post", True), True),
        "skip_entries": skip,
    }


def _as_bool(val, default=True) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("0", "false", "no", "off", "n"):
        return False
    if s in ("1", "true", "yes", "on", "y"):
        return True
    return default


def should_gate_step(
    entry: str,
    *,
    workflow: Optional[dict] = None,
    step_flat: Optional[dict] = None,
) -> bool:
    cfg = gate_config(workflow)
    if not cfg["enabled"]:
        return False
    key = str(entry or "").strip().replace("-", "_")
    if key in cfg["skip_entries"]:
        return False
    flat = step_flat or {}
    if "switchinfo_gate" in flat and not _as_bool(flat.get("switchinfo_gate"), True):
        return False
    return True


def workflow_std_from_env() -> Tuple[Optional[str], Optional[str]]:
    wf_dir = (os.environ.get(WORKFLOW_RUN_DIR_ENV) or "").strip() or None
    if not wf_dir:
        return None, None
    path = workflow_std_path(wf_dir)
    if path and os.path.isfile(path):
        return wf_dir, path
    return wf_dir, None


def collect_and_publish_baseline(
    logger,
    host: str,
    username: str,
    password: str,
    *,
    tool: Optional[str] = None,
    diag_zip: Optional[str] = None,
    switch_vendor: Optional[str] = None,
    ignore_mep_driver=None,
    ssh_timeout: int = 120,
    cmd_timeout: int = 180,
    crosslink=None,
) -> str:
    """Upload support files, collect std, align switchid with port_bdf, then publish.

    Same order as reboot ``initialize_host``: switchinfo first, then port_bdf,
    then rewrite dual-uplink USP ordinals to diagnostics Index. The shared
    ``switchinfo_std.json`` is the remapped file.
    """
    from stress.reboottest.host_inventory import collect_host_inventory
    from stress.reboottest.runner import (
        align_baseline_switchids_after_port_bdf,
        collect_switchinfo_baseline,
        prepare_host_support_files,
    )
    from comm.logger import get_log_dir
    from comm.run_snapshots import clear_remote_leftover_snapshots

    # switchinfo reads /home/port_bdf.json. A leftover from an earlier run
    # would assign USP switch ids before this run rebuilds the map.
    clear_remote_leftover_snapshots(logger, host, username, password)

    try:
        collect_host_inventory(
            logger, host, username, password,
            ssh_timeout=ssh_timeout, cmd_timeout=max(180, int(cmd_timeout or 120)),
        )
    except Exception as e:
        if logger:
            logger.warning("[host-inv] skipped: %s", e)

    pkg = None
    if tool:
        pkg = prepare_host_support_files(
            logger, host, username, password, tool, diag_zip=diag_zip,
        )
    if str(crosslink or "").strip():
        from comm.crosslink_fun import apply_environment_crosslink
        apply_environment_crosslink(
            logger, host, username, password, pkg or tool, crosslink,
            timeout=max(180, int(cmd_timeout or 120)),
        )
    collect_switchinfo_baseline(
        logger, host, username, password,
        swvendor=switch_vendor, ignore_mep_driver=ignore_mep_driver,
        diag_tool_name=pkg or tool, require_normal_view=True,
    )
    log_dir = get_log_dir(logger) or ""
    local_std = os.path.join(log_dir, WORKFLOW_STD_NAME) if log_dir else ""
    if not local_std or not os.path.isfile(local_std):
        raise RuntimeError("switchinfo baseline missing after collect: %s" % local_std)
    from comm.switchinfo_links import snapshot_file_health_reasons
    health_reasons = snapshot_file_health_reasons(local_std)
    if health_reasons:
        raise RuntimeError(
            "switchinfo baseline unusable after collect: %s" % health_reasons[0]
        )

    # switchinfo first; diagnostics --list / port map may auto-bind drivers.
    if pkg:
        try:
            from stress.reboottest.runner import (
                collect_switch_inventory, ensure_port_bdf_map,
            )
            inv_rows = collect_switch_inventory(
                logger, host, username, password, pkg,
                cmd_timeout=max(180, int(cmd_timeout or 120)),
            )
            inv_indices = None
            if inv_rows:
                try:
                    inv_indices = [
                        int(r.get("index")) for r in inv_rows if r.get("index") is not None
                    ]
                except (TypeError, ValueError):
                    inv_indices = None
            port_map = ensure_port_bdf_map(
                logger, host, username, password, pkg,
                cmd_timeout=max(600, int(cmd_timeout or 120)),
                switch_indices=inv_indices,
            )
            if not port_map and logger:
                logger.warning("[switchinfo-gate] port↔bdf snapshot missing; later steps may collect it")
            align_baseline_switchids_after_port_bdf(
                logger, host, username, password, port_map,
            )
        except Exception as e:
            if logger:
                logger.warning("[switchinfo-gate] port↔bdf snapshot skipped: %s", e)
    elif logger:
        logger.warning("[switchinfo-gate] no diagnostics package; skip port↔bdf snapshot")

    wf_dir = (os.environ.get(WORKFLOW_RUN_DIR_ENV) or "").strip() or None
    published = publish_switchinfo_std_to_workflow(log_dir, wf_dir, logger=logger)
    health_reasons = snapshot_file_health_reasons(local_std)
    if health_reasons:
        raise RuntimeError(
            "switchinfo baseline unusable after publish: %s" % health_reasons[0]
        )
    if published:
        health_reasons = snapshot_file_health_reasons(published)
        if health_reasons:
            raise RuntimeError(
                "switchinfo baseline unusable after publish: %s" % health_reasons[0]
            )
    ready = published or local_std
    if logger:
        logger.info(
            "[switchinfo-gate] baseline ready local=%s published=%s",
            local_std, published or "(no WORKFLOW_RUN_DIR)",
        )
    return ready


VERDICT_NAME = "switchinfo_verdict.json"
TOPOLOGY_CHANGE_ENTRIES = frozenset({
    "flashfw_main",
    "flashfw_inband_main",
    "crosslink_fun_main",
    "reboot_main",
})


def verdict_path(workflow_dir: Optional[str]) -> Optional[str]:
    if not workflow_dir:
        return None
    return os.path.join(workflow_dir, VERDICT_NAME)


def load_verdict(workflow_dir: Optional[str]) -> Optional[Dict[str, Any]]:
    path = verdict_path(workflow_dir)
    if not path or not os.path.isfile(path):
        return None
    try:
        import json
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save_verdict(
    workflow_dir: Optional[str],
    status: str,
    step: str,
    *,
    stale: bool = False,
    detail: str = "",
    logger=None,
) -> None:
    path = verdict_path(workflow_dir)
    if not path:
        return
    import json
    payload = {
        "status": status,
        "step": step,
        "stale": bool(stale),
        "detail": detail or "",
    }
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
    except OSError as e:
        if logger:
            logger.warning("[switchinfo-gate] write verdict failed: %s", e)
        return
    if logger:
        logger.info(
            "[switchinfo-gate] verdict status=%s stale=%s step=%s",
            status, int(bool(stale)), step,
        )


def verdict_requires_recheck(workflow_dir: Optional[str]) -> bool:
    """True when the last verdict is missing, stale, or not healthy."""
    verdict = load_verdict(workflow_dir)
    if not verdict:
        return True
    if verdict.get("stale"):
        return True
    return str(verdict.get("status") or "") != "healthy"


def mark_topology_changed(workflow_dir: Optional[str], step: str, logger=None) -> None:
    verdict = load_verdict(workflow_dir) or {}
    save_verdict(
        workflow_dir,
        str(verdict.get("status") or "healthy"),
        step,
        stale=True,
        detail="topology changed",
        logger=logger,
    )


# Remote check_switchinfo fail_status bits (comm/switchinfo.py).
_BIT_LOST = 1
_SOFT_DIFF_FIELDS = frozenset({
    "current_speed", "cap_speed", "current_width", "cap_width",
    "driver", "cesta", "uesta", "devsta",
})
# Present when one side of the compare is missing a whole endpoint.
_LOST_DIFF_MARKERS = frozenset({
    "device_id", "vendor_id", "type", "class_code", "device_bdf",
})
_SOFT_ERROR_KEYS = (
    "current_speed_not_match_cap_speed",
    "current_width_not_match_cap_width",
    "driver_lost_or_mismatch",
    "ce_error",
    "other_error",
    "aer_cmpltto",
    "devsta_error",
)


def gate_failure_is_forced_stop(ret, diff_keys=None, error_info=None) -> bool:
    """Whether a failed switchinfo gate must abort later workflow steps.

    Same class as reboot's forced stop for switchinfo: ``switch_or_ep_lost``.
    Width, speed, driver, CE, CmpltTO and other slots fail the step only
    (``continue_ok`` / non-stop codes). A bare failure with no topology
    detail is fail-closed: the check did not run, so later steps stop.
    """
    if isinstance(error_info, dict) and error_info.get("switch_or_ep_lost"):
        return True
    try:
        code = int(ret)
    except (TypeError, ValueError):
        return True
    if code == 0:
        return False
    # Bit 0 together with any other bit is the remote lost flag. A lone 1 is
    # also what local baseline DIFF uses when the remote check itself passed.
    if (code & _BIT_LOST) and (code & ~_BIT_LOST):
        return True
    if code != 1:
        return False
    fields = {
        str(k) for k in (diff_keys or [])
        if k is not None and not str(k).startswith("bdf:")
    }
    # Bare rc=1 with no field diff: baseline/compare did not produce a result,
    # or lost-only and error_info could not be read. Do not continue.
    if not fields:
        return True
    if fields <= _SOFT_DIFF_FIELDS:
        return False
    if isinstance(error_info, dict) and any(error_info.get(k) for k in _SOFT_ERROR_KEYS):
        return False
    if fields & _LOST_DIFF_MARKERS:
        return True
    return False


def run_liveness_probe(
    logger,
    host: str,
    username: str,
    password: str,
    *,
    workflow_dir: Optional[str] = None,
) -> int:
    """Cheap check that baseline live-link ports still answer.

    Return 0 when every probed BDF is still present with readable config and
    a non-zero width. Non-zero means the caller should run the full gate.
    """
    from stress.reboottest.runner import _push_local_switchinfo_baseline
    from comm.switchinfo import remote_liveness_probe

    wf_dir = (workflow_dir or "").strip() or None
    if not wf_dir:
        wf_dir = (os.environ.get(WORKFLOW_RUN_DIR_ENV) or "").strip() or None
    wf_std = workflow_std_path(wf_dir) if wf_dir else None
    if not wf_std or not os.path.isfile(wf_std):
        if logger:
            logger.error("[switchinfo-gate] liveness: 当次目录无 %s", WORKFLOW_STD_NAME)
        return 1
    if not _push_local_switchinfo_baseline(logger, host, username, password, wf_std):
        if logger:
            logger.error("[switchinfo-gate] liveness: push std to DUT failed")
        return 1
    try:
        rc = remote_liveness_probe(logger, host, username, password)
    except Exception as e:
        if logger:
            logger.error("[switchinfo-gate] liveness probe failed: %s", e)
        return 1
    if rc != 0 and logger:
        logger.error("[switchinfo-gate] liveness probe failed rc=%s", rc)
    elif logger:
        logger.info("[switchinfo-gate] liveness probe OK")
    return 0 if rc == 0 else 1


def run_topology_gate(
    logger,
    host: str,
    username: str,
    password: str,
    *,
    phase: str,
    step_id: str,
    workflow_dir: Optional[str] = None,
    switch_vendor: Optional[str] = None,
    ignore_mep_driver=None,
    ignore_link_speed=None,
    ignore_gpu_link_speed=None,
) -> Tuple[int, bool]:
    """Compare live switchinfo to the current-run std.

    Return ``(rc, forced_stop)``. ``rc == 0`` is pass. Non-zero fails the
    step. ``forced_stop`` is true for a dropped switch/EP, or when the check
    itself could not run (no baseline / copy / push). Width, driver, CE and
    speed mismatches fail the step only.
    """
    import shutil
    from stress.reboottest.runner import (
        ensure_local_switchinfo_baseline,
        run_switchinfo_check,
        _push_local_switchinfo_baseline,
    )
    from comm.logger import get_log_dir

    wf_dir = (workflow_dir or "").strip() or None
    if not wf_dir:
        wf_dir = (os.environ.get(WORKFLOW_RUN_DIR_ENV) or "").strip() or None
    wf_std = workflow_std_path(wf_dir) if wf_dir else None
    if not wf_std or not os.path.isfile(wf_std):
        if logger:
            logger.error(
                "[switchinfo-gate] %s [%s]: 当次目录无 %s，拒绝继续（fail-closed）",
                phase, step_id, WORKFLOW_STD_NAME,
            )
        return 1, True

    log_dir = get_log_dir(logger) or ""
    if not log_dir:
        if logger:
            logger.error("[switchinfo-gate] no log dir for %s [%s]", phase, step_id)
        return 1, True
    local_std = os.path.join(log_dir, WORKFLOW_STD_NAME)
    try:
        if os.path.abspath(wf_std) != os.path.abspath(local_std):
            shutil.copy2(wf_std, local_std)
    except OSError as e:
        if logger:
            logger.error("[switchinfo-gate] copy std failed: %s", e)
        return 1, True

    # Ensure DUT has the same authoritative baseline before compare.
    if not _push_local_switchinfo_baseline(logger, host, username, password, local_std):
        if logger:
            logger.error("[switchinfo-gate] push std to DUT failed")
        return 1, True

    ensure_local_switchinfo_baseline(logger, log_dir)
    save_name = "switchinfo_gate_%s.json" % phase
    download = os.path.join(log_dir, save_name)
    display = "workflow switchinfo %s-check [%s]" % (phase, step_id)
    if logger:
        logger.info(
            "[switchinfo-gate] %s vs %s", display, wf_std,
        )
    ret, _saved, diff_keys, compare_ok = run_switchinfo_check(
        logger, host, username, password, save_name, 1,
        vendor=switch_vendor,
        download_local_path=download,
        display_name=display,
        baseline_compare=True,
        ignore_mep_driver=ignore_mep_driver,
        ignore_link_speed=ignore_link_speed,
        ignore_gpu_link_speed=ignore_gpu_link_speed,
    )
    if ret != 0 or not compare_ok:
        error_info = None
        try:
            from stress.reboottest.remote_checks import fetch_remote_error_info
            error_info = fetch_remote_error_info(logger, host, username, password)
        except Exception as e:
            if logger:
                logger.warning("[switchinfo-gate] error_info unavailable: %s", e)
        forced = gate_failure_is_forced_stop(ret, diff_keys, error_info)
        rc = int(ret) if isinstance(ret, int) and ret else 1
        if logger:
            if forced:
                logger.error(
                    "[switchinfo-gate] FORCED STOP %s [%s] rc=%s diff=%s "
                    "(掉 SW/EP 或检查未能完成 → 停止后续 step)",
                    phase, step_id, rc, diff_keys or [],
                )
            else:
                logger.error(
                    "[switchinfo-gate] FAIL %s [%s] rc=%s diff=%s "
                    "(width/driver/CE/速率等非强制项，不单独中断后续)",
                    phase, step_id, rc, diff_keys or [],
                )
        return rc, forced
    if logger:
        logger.info("[switchinfo-gate] %s [%s] OK", phase, step_id)
    return 0, False
