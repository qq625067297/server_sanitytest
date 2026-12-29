#!/usr/bin/env python3
import time
import json
import os

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None


def _run_stamp() -> str:
    try:
        from comm.logger import run_stamp
        return run_stamp()
    except Exception:
        return time.strftime("%Y%m%d%H%M%S")

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_DEFAULT_FAILURE_CODES_PATH = os.path.join(
    _PROJECT_ROOT, "comm", "config", "reboottest_failure_codes.yaml"
)

# Built-in defaults (used when yaml missing / unloadable). Keep in sync with the yaml file.
_DEFAULT_ERROR_INFO_KEYS = [
    "switch_or_ep_lost",
    "current_speed_not_match_cap_speed",
    "current_width_not_match_cap_width",
    "driver_lost_or_mismatch",
    "ce_error",
    "other_error",
    "aer_cmpltto",
    "devsta_error",
    "dmesg_cmpltto",
    "dmesg_aer_unrecoverable",
    "dmesg_collect_failed",
]
_DEFAULT_CONTINUE_OK_CODES = {
    "aer_cmpltto",
    "dmesg_cmpltto",
    "dmesg_aer_unrecoverable",
    "dmesg_collect_failed",
}
_DEFAULT_STOP_FAILURE_CODES = {
    "switch_or_ep_lost", "unexpected_reboot", "host_not_up", "boot_id_failed",
    "reboot_not_occurred", "reboot_hung",
    "ipmi_power_status_timeout", "ipmi_power_action_failed",
    "ipmi_timeout", "ipmi_connect_failed", "ipmi_command_failed",
    "ipmi_poweroff_timeout", "warm_reboot_deadline_still_alive", "pdu_off_not_settled",
    "bmc_sel_clear_failed", "pdu_switch_failed",
}
_DEFAULT_STOP_FAILURE_STAGES = {
    "script", "crosslink", "unexpected_reboot", "power",
    "ipmi_power_status", "ipmi_power_action", "ipmi_poweroff", "warm_reboot", "bmc_sel", "pdu",
    "ipmi",
}
_DEFAULT_STAGE_RESULT_KEYS = {
    "script": "script_result",
    "crosslink": "crosslink_result",
    "boot_id": "boot_id_failed",
    "wait_os": "host_not_up",
    "waitforos": "host_not_up",
    "unexpected_reboot": "unexpected_reboot",
    "ipmi_power_status": "ipmi_power_status_timeout",
    "ipmi_power_action": "ipmi_power_action_failed",
    "bmc_sel": "bmc_sel_clear_failed",
    "pdu": "pdu_switch_failed",
    "ipmi": "ipmi_command_failed",
}


def _as_str_list(value, default):
    if value is None:
        return list(default)
    if isinstance(value, (list, tuple, set)):
        return [str(x) for x in value if x is not None and str(x).strip()]
    return list(default)


def _as_str_set(value, default):
    return set(_as_str_list(value, default))


def _as_str_dict(value, default):
    if not isinstance(value, dict):
        return dict(default)
    out = {}
    for k, v in value.items():
        if k is None or v is None:
            continue
        out[str(k)] = str(v)
    return out or dict(default)


def _resolve_failure_codes_path(explicit=None):
    if explicit:
        return explicit
    env_path = os.environ.get("REBOOTTEST_FAILURE_CODES")
    if env_path and str(env_path).strip():
        return str(env_path).strip()
    return _DEFAULT_FAILURE_CODES_PATH


def load_failure_code_policy(path=None):
    """Load error-code policy from YAML; fall back to built-in defaults."""
    cfg_path = _resolve_failure_codes_path(path)
    data = {}
    if yaml is not None and os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                loaded = yaml.safe_load(f) or {}
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}
    return {
        "path": cfg_path,
        "error_info_keys": _as_str_list(data.get("error_info_keys"), _DEFAULT_ERROR_INFO_KEYS),
        "continue_ok_codes": _as_str_set(data.get("continue_ok_codes"), _DEFAULT_CONTINUE_OK_CODES),
        "stop_failure_codes": _as_str_set(data.get("stop_failure_codes"), _DEFAULT_STOP_FAILURE_CODES),
        "stop_failure_stages": _as_str_set(data.get("stop_failure_stages"), _DEFAULT_STOP_FAILURE_STAGES),
        "stage_result_keys": _as_str_dict(data.get("stage_result_keys"), _DEFAULT_STAGE_RESULT_KEYS),
    }


def apply_failure_code_policy(policy=None):
    """Apply a policy dict (from load_failure_code_policy) onto module-level sets/lists."""
    global ERROR_INFO_KEYS, CONTINUE_OK_CODES, STOP_FAILURE_CODES, STOP_FAILURE_STAGES, STAGE_RESULT_KEYS
    global FAILURE_CODES_PATH
    if policy is None:
        policy = load_failure_code_policy()
    ERROR_INFO_KEYS = list(policy["error_info_keys"])
    CONTINUE_OK_CODES = set(policy["continue_ok_codes"])
    STOP_FAILURE_CODES = set(policy["stop_failure_codes"])
    STOP_FAILURE_STAGES = set(policy["stop_failure_stages"])
    STAGE_RESULT_KEYS = dict(policy["stage_result_keys"])
    FAILURE_CODES_PATH = policy.get("path")
    return policy


# Module-level policy (imported by the rest of reboottest).
FAILURE_CODES_PATH = _DEFAULT_FAILURE_CODES_PATH
ERROR_INFO_KEYS = list(_DEFAULT_ERROR_INFO_KEYS)
CONTINUE_OK_CODES = set(_DEFAULT_CONTINUE_OK_CODES)
STOP_FAILURE_CODES = set(_DEFAULT_STOP_FAILURE_CODES)
STOP_FAILURE_STAGES = set(_DEFAULT_STOP_FAILURE_STAGES)
STAGE_RESULT_KEYS = dict(_DEFAULT_STAGE_RESULT_KEYS)
apply_failure_code_policy()

MODE_TO_TAG = {"warm": "reboot", "cold": "DC", "ac": "AC"}

# Operational defaults from reboottest_defaults.yaml (with safe fallbacks).
try:
    from comm.config_loader import (
        load_reboottest_defaults,
        get_serial_defaults,
        get_switchinfo_defaults,
        get_diagnostics_tools,
        get_profile,
    )
    _defaults_blob = load_reboottest_defaults()
    _serial_cfg = get_serial_defaults(_defaults_blob)
    _switch_cfg = get_switchinfo_defaults(_defaults_blob)
    _stress_profile = get_profile("stress", _defaults_blob)
except Exception:
    _serial_cfg, _switch_cfg, _stress_profile = {}, {}, {}
    _defaults_blob = {}

    def get_diagnostics_tools(*args, **kwargs):
        tools = os.path.join(_PROJECT_ROOT, "comm", "tools")
        names = []
        try:
            for fn in sorted(os.listdir(tools)):
                if fn.startswith("diagnostics_") and fn.endswith(".zip"):
                    names.append(fn[:-4])
        except OSError:
            pass
        return names[-1] if names else ""

DEFAULT_SERIAL_COMMAND = str(_serial_cfg.get("default_command") or "aer all")
DEFAULT_SERIAL_TIMEOUT = int(_serial_cfg.get("default_timeout") or 5)
SERIAL_REMOTE_TIMEOUT_BUFFER = int(_serial_cfg.get("remote_timeout_buffer") or 30)

SWITCHINFO_VENDOR = str(_switch_cfg.get("vendor") or "205e")
SWITCHINFO_RETRY_TIMES = int(_switch_cfg.get("retry_times") or 1)
SWITCHINFO_DEVSTA_INDEX = int(_switch_cfg.get("devsta_index") if _switch_cfg.get("devsta_index") is not None else 1)
SWITCHINFO_CE_INDEX = int(_switch_cfg.get("ce_index") if _switch_cfg.get("ce_index") is not None else 1)
SWITCHINFO_UE_INDEX = int(_switch_cfg.get("ue_index") or 0)
IGNORE_GPU_LINK_SPEED_DEFAULT = bool(_switch_cfg.get("ignore_gpu_link_speed_default", True))
IGNORE_MEP_DRIVER_DEFAULT = bool(_switch_cfg.get("ignore_mep_driver_default", False))
IGNORE_LINK_SPEED_DEFAULT = bool(_switch_cfg.get("ignore_link_speed_default", False))
DIAGNOSTICS_TOOLS_DEFAULT = get_diagnostics_tools(
    fallback=(_defaults_blob.get("data") or {}).get("diagnostics_tools")
    if isinstance(_defaults_blob, dict) else None
)

# Stress-profile runtime defaults for CLI argparse.
STRESS_DEFAULTS = dict(_stress_profile) if isinstance(_stress_profile, dict) else {}

START_BANNER = "===========================================reboot stress test start============================================="
ITERATION_BANNER = "======================================================================================"
RESULT_BANNER = "==================================== test result @ {i} ============================================"
SUMMARY_BANNER = "========================================= summary ================================================="
FINAL_SUMMARY_BANNER = "====================================== final run summary =========================================="
BANNER_END = "==================================================================================================="


class IterationFailure(RuntimeError):
    def __init__(self, code, stage, message, rc=1, detail=None):
        super().__init__(message)
        self.code = code
        self.stage = stage
        self.rc = rc
        self.detail = detail


def result_success():
    return {"rc": 0, "error_code": None, "error_stage": None, "error_message": None, "detail": None}


def result_failure(code, stage, message, rc=1, detail=None):
    return {"rc": rc, "error_code": code, "error_stage": stage, "error_message": message, "detail": detail}


def classify_remote_rc(stage, rc, command=None):
    if rc == 124:
        code = f"{stage}_timeout"
    elif rc == 126:
        code = f"{stage}_not_executable"
    elif rc == 255:
        code = f"{stage}_ssh_failed"
    else:
        code = f"{stage}_failed"
    message = f"{stage} failed, rc={rc}"
    if command:
        message = f"{message}, cmd={command}"
    return result_failure(code, stage, message, rc=rc)


def normalize_iteration_result(result):
    if isinstance(result, dict):
        merged = result_success()
        merged.update(result)
        return merged
    if result == 0:
        return result_success()
    return result_failure("iteration_failed", "iteration", f"iteration returned rc {result}", rc=result)


def result_from_exception(exc):
    if isinstance(exc, IterationFailure):
        return result_failure(exc.code, exc.stage, str(exc), rc=exc.rc, detail=exc.detail)
    return result_failure("iteration_exception", "iteration", str(exc), rc=1)


def build_iteration_event(i, host, tag, successes, failures, result, duration_secs=None):
    event = {
        "iter": i,
        "host": host,
        "tag": tag,
        "status": "success" if result["rc"] == 0 else "fail",
        "success": successes,
        "fail": failures,
        "ts": _run_stamp()
    }
    if duration_secs is not None:
        try:
            event["duration_secs"] = round(float(duration_secs), 3)
        except Exception:
            pass
    if result["rc"] != 0:
        event.update({
            "rc": result["rc"],
            "error_code": result.get("error_code"),
            "error_stage": result.get("error_stage"),
            "error_message": result.get("error_message"),
        })
        if result.get("detail") is not None:
            event["detail"] = result["detail"]
    return event


def build_run_summary(host, tag, count, successes, failures, events, error_code_summary, error_stage_summary):
    return {
        "host": host,
        "tag": tag,
        "count": count,
        "successes": successes,
        "failures": failures,
        "error_code_summary": error_code_summary,
        "error_stage_summary": error_stage_summary,
        "events": events,
    }


def build_report_payload(run_summary):
    return {
        "host": run_summary["host"],
        "tag": run_summary["tag"],
        "count": run_summary["count"],
        "success_total": run_summary["successes"],
        "fail_total": run_summary["failures"],
        "error_code_summary": run_summary["error_code_summary"],
        "error_stage_summary": run_summary["error_stage_summary"],
        "events": run_summary["events"],
    }


def write_run_report(report_file, run_summary):
    if not report_file:
        return
    try:
        os.makedirs(os.path.dirname(report_file), exist_ok=True)
        with open(report_file, 'w', encoding='utf-8') as f:
            json.dump(build_report_payload(run_summary), f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def get_iteration_tag(mode):
    if mode not in MODE_TO_TAG:
        raise RuntimeError(f"unsupported mode: {mode}")
    return MODE_TO_TAG[mode]


def build_failure_info(result):
    normalized = normalize_iteration_result(result)
    failure_info = {
        "status": "fail",
        "stage": normalized.get("error_stage"),
        "code": normalized.get("error_code"),
        "rc": normalized.get("rc"),
        "message": normalized.get("error_message"),
    }
    if normalized.get("detail") is not None:
        failure_info["detail"] = normalized.get("detail")
    return failure_info


def devsta_only_may_pass(ret, error_info, diff_keys, snapshot_saved, compare_ok=True):
    """DevSta alone does not fail an iteration, but only after this round collected a switch snapshot.

    A missing snapshot (no USP, lspci failed, or the check crashed before writing
    switchinfo.json) stays a failure. A leftover error_info.json that only lists
    DevSta must not turn that into a pass. A baseline compare that did not finish
    also stays a failure, even when the snapshot exists and only DevSta was recorded.
    """
    if not compare_ok:
        return False
    try:
        failed = int(ret or 0) != 0
    except (TypeError, ValueError):
        failed = True
    if not failed or not snapshot_saved:
        return False
    if not isinstance(error_info, dict) or not error_info.get("devsta_error"):
        return False
    hard = (
        "switch_or_ep_lost",
        "current_speed_not_match_cap_speed",
        "current_width_not_match_cap_width",
        "driver_lost_or_mismatch",
        "ce_error",
        "other_error",
        "aer_cmpltto",
    )
    if any(error_info.get(k) for k in hard) or diff_keys:
        return False
    return True


def should_stop_after_failure(result):
    normalized = normalize_iteration_result(result)
    if normalized["rc"] == 0:
        return False
    code = normalized.get("error_code")
    # CmpltTO / soft AER / dmesg-collect issues must not force-stop when fail_policy=continue.
    if code in CONTINUE_OK_CODES:
        return False
    if normalized.get("error_stage") in STOP_FAILURE_STAGES:
        return True
    return code in STOP_FAILURE_CODES


def summarize_failure_events(events):
    error_code_summary = {}
    error_stage_summary = {}
    for event in events:
        if event.get("status") != "fail":
            continue
        error_code = event.get("error_code") or "unknown"
        error_stage = event.get("error_stage") or "unknown"
        error_code_summary[error_code] = error_code_summary.get(error_code, 0) + 1
        error_stage_summary[error_stage] = error_stage_summary.get(error_stage, 0) + 1
    return error_code_summary, error_stage_summary
