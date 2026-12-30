#!/usr/bin/env python3
"""Project-wide serial workflow over sanitytest entries.

Job YAML may include a ``workflow`` section that chains flash / reboot /
gpu_perf / lt_stress / … with shared DUT credentials and per-step overrides.

Example::

    dut: {host: 192.168.10.175, username: root, password: "1"}
    # tool 省略时用 lab_config.yaml 的 diagnostics_tools（包在 comm/tools/）

    workflow:
      name: acceptance
      stop_on_fail: false
      steps:
        - id: flash
          entry: flashfw_main
        - id: reboot
          entry: reboot_main
          reboot: {mode: warm, count: 3}
        - id: gpu_perf
          entry: gpu_perf_main
        - id: stress
          entry: lt_stress_main
          suite: multi_stress
          extra: "--duration 3600 --item-duration 600"

Run::

    python3 sanitytest.py run --job comm/config/workflow.example.yaml
    python3 sanitytest.py run --job FILE --entry workflow
"""
from __future__ import annotations

import os
import sys
from copy import deepcopy
from typing import Any, Dict, List, Optional, Tuple

from comm.entry_registry import logger_for, logger_map
from comm.job_config import (
    KNOWN_ENTRIES,
    flatten_job,
    resolve_entry,
)
from comm.logger import WORKFLOW_RUN_DIR_ENV, WORKFLOW_STEP_ID_ENV

_STEP_META = {
    "id", "entry", "command", "cmd", "enabled", "extra",
    "on_fail", "timeout_s", "comment", "notes", "description",
    # Platform test-case binding (see docs/PLATFORM_CONTRACT.md)
    "case_id", "case_ids", "case_map",
}

# Flash does not set fabric. FUN_023 clears and sets by itself.
# Reboot drops fabric. reboot_main reuses the crosslink config, then sets it after boot.
_FABRIC_SKIP_ENTRIES = frozenset({
    "flashfw_main",
    "flashfw_inband_main",
    "crosslink_fun_main",
    "reboot_main",
})


def extract_workflow(job_data: Optional[dict]) -> Optional[Dict[str, Any]]:
    if not isinstance(job_data, dict):
        return None
    wf = job_data.get("workflow")
    if not isinstance(wf, dict):
        return None
    steps = wf.get("steps")
    if not isinstance(steps, list) or not steps:
        return None
    return wf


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


def _step_enabled(raw: dict) -> bool:
    return _as_bool(raw.get("enabled", True), True)


def _step_timeout_s(raw, workflow):
    """Positive timeout_s from the step, else the workflow. None means no limit."""
    value = None
    if isinstance(raw, dict) and raw.get("timeout_s") not in (None, ""):
        value = raw.get("timeout_s")
    elif isinstance(workflow, dict) and workflow.get("timeout_s") not in (None, ""):
        value = workflow.get("timeout_s")
    if value is None:
        return None
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        raise ValueError("workflow timeout_s must be a positive integer: %s" % value)
    if seconds <= 0:
        raise ValueError("workflow timeout_s must be a positive integer: %s" % value)
    return seconds


def normalize_workflow_steps(workflow: dict) -> List[Dict[str, Any]]:
    """Return enabled steps: id, entry, flat overrides, extra."""
    out: List[Dict[str, Any]] = []
    compact = []
    for i, raw in enumerate(workflow.get("steps") or []):
        short = isinstance(raw, str)
        if short:
            raw = {"entry": raw.strip(), "id": raw.strip().lower().replace("-", "_")}
        if not isinstance(raw, dict):
            raise ValueError("workflow step[%s] must be an entry name or a mapping" % i)
        if not _step_enabled(raw):
            continue
        entry_raw = raw.get("entry") or raw.get("command") or raw.get("cmd")
        if not entry_raw:
            raise ValueError("workflow step[%s]: missing entry" % i)
        # Temporary flat for resolve_entry suite hints
        tip: Dict[str, Any] = {}
        try:
            entry = resolve_entry(tip, entry_raw)
        except ValueError as e:
            raise ValueError("workflow step[%s]: %s" % (i, e)) from e

        # Per-step overrides: nested sections + scalar params (exclude meta)
        overlay: Dict[str, Any] = {}
        for k, v in raw.items():
            if k in _STEP_META or k in ("entry", "command", "cmd"):
                continue
            overlay[k] = v
        step_flat = flatten_job(overlay)
        if tip.get("suite") and "suite" not in step_flat:
            step_flat["suite"] = tip["suite"]
        if tip.get("companion") and "companion" not in step_flat:
            step_flat["companion"] = tip["companion"]

        extra = raw.get("extra")
        step_id = str(raw.get("id") or entry).strip() or entry
        from comm.result_contract import parse_case_ids, parse_case_map

        case_ids = parse_case_ids(raw.get("case_id"), raw.get("case_ids"))
        case_map = parse_case_map(raw.get("case_map"))

        compact.append(short)
        out.append(
            {
                "id": step_id,
                "entry": entry,
                "flat": step_flat,
                "extra": (str(extra).strip() if extra else "") or None,
                "on_fail": str(
                    raw.get("on_fail") or workflow.get("on_fail") or "abort"
                ).strip().lower(),
                "timeout_s": _step_timeout_s(raw, workflow),
                "case_ids": case_ids,
                "case_map": case_map,
            }
        )
    if not out:
        raise ValueError("workflow has no enabled steps")
    # 详细写法的 ID 是平台已有的日志契约；简写让位，即使详细步骤排在后面。
    used = {_safe_step_dirname(s["id"]) for s, short in zip(out, compact) if not short}
    for step, short in zip(out, compact):
        if not short:
            continue
        base = step["id"]
        n = 1
        while _safe_step_dirname(step["id"]) in used:
            n += 1
            step["id"] = "%s_%d" % (base, n)
        used.add(_safe_step_dirname(step["id"]))
    return out


def merge_step_flat(base_flat: dict, step_flat: dict) -> dict:
    merged = deepcopy(base_flat or {})
    for k, v in (step_flat or {}).items():
        if v is None:
            continue
        merged[k] = deepcopy(v)
    # Drop workflow-only noise if any leaked into base
    for k in ("workflow", "steps", "stop_on_fail", "on_fail"):
        merged.pop(k, None)
    return merged


def _crosslink_config_text(spec) -> Optional[str]:
    from comm.crosslink_fun import crosslink_spec_text

    text = crosslink_spec_text(spec)
    return text or None


def pin_step_crosslink_config(job_data, step_flat, merged, entry) -> None:
    """Reuse the crosslink config. Reboot does not inherit live fabric.

    Precedence: step ``crosslink``, then ``reboot.crosslink`` for ``reboot_main``,
    then the job top-level ``crosslink``. Flatten may copy ``reboot.crosslink``
    into the shared defaults; other steps keep the top-level value.
    """
    step_flat = step_flat or {}
    if "crosslink" in step_flat:
        text = _crosslink_config_text(step_flat.get("crosslink"))
        if text:
            merged["crosslink"] = text
        else:
            merged.pop("crosslink", None)
        return

    job = job_data if isinstance(job_data, dict) else {}
    if entry == "reboot_main":
        reboot = job.get("reboot")
        if isinstance(reboot, dict) and "crosslink" in reboot:
            text = _crosslink_config_text(reboot.get("crosslink"))
            if text:
                merged["crosslink"] = text
            else:
                merged.pop("crosslink", None)
            return

    if "crosslink" in job:
        text = _crosslink_config_text(job.get("crosslink"))
        if text:
            merged["crosslink"] = text
        else:
            merged.pop("crosslink", None)
        return

    reboot = job.get("reboot")
    if entry != "reboot_main" and isinstance(reboot, dict) and "crosslink" in reboot:
        merged.pop("crosslink", None)


def describe_workflow(workflow: dict, steps: List[dict]) -> str:
    lines = [
        "workflow=%s  stop_on_fail=%s"
        % (workflow.get("name") or "(unnamed)", _as_bool(workflow.get("stop_on_fail", False))),
    ]
    desc = (workflow.get("description") or "").strip()
    if desc:
        lines.append("  %s" % desc)
    for i, s in enumerate(steps, 1):
        extra = s.get("extra") or ""
        ov = ",".join(sorted((s.get("flat") or {}).keys())) or "-"
        lines.append(
            "  %s. [%s] entry=%s  overrides=%s  extra=%s"
            % (i, s["id"], s["entry"], ov, extra or "(none)")
        )
    return "\n".join(lines)


# entry → logging.getLogger name used by sanitytest setup_logger
_ENTRY_LOGGER_NAME = logger_map()


def _safe_step_dirname(step_id: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in str(step_id)) or "step"


def resolve_entry_log_dir(entry: str) -> Optional[str]:
    """Best-effort: current FileHandler dir for that entry's logger."""
    import logging

    from comm.logger import get_log_dir

    name = logger_for(entry) or _ENTRY_LOGGER_NAME.get(entry)
    if not name:
        return None
    d = get_log_dir(logging.getLogger(name))
    if d and os.path.isdir(d):
        return d
    return None


def attach_step_log_dir(
    workflow_dir: str,
    step_id: str,
    entry: str,
    *,
    logger=None,
) -> Optional[str]:
    """Symlink (or pointer-file) the step's artifact dir under workflow_dir/steps/<id>."""
    if not workflow_dir:
        return None
    src = resolve_entry_log_dir(entry)
    steps_root = os.path.join(workflow_dir, "steps")
    os.makedirs(steps_root, exist_ok=True)
    dest = os.path.join(steps_root, _safe_step_dirname(step_id))
    index_path = os.path.join(workflow_dir, "steps_index.txt")

    def _append_index(line: str) -> None:
        try:
            with open(index_path, "a", encoding="utf-8") as f:
                f.write(line.rstrip() + "\n")
        except OSError:
            pass

    # timeout_s runs the entry in a child. The child writes steps/<id>/ while
    # this process still points at the workflow directory.
    if os.path.isdir(dest) and os.listdir(dest):
        dest_abs = os.path.abspath(dest)
        _append_index("%s\t%s\t%s" % (step_id, entry, dest_abs))
        if logger:
            logger.info("step [%s] logs → %s (in-tree)", step_id, dest_abs)
        return dest_abs

    if not src:
        _append_index("%s\t%s\t(missing)" % (step_id, entry))
        if logger:
            logger.warning("step [%s] log dir not found (entry=%s)", step_id, entry)
        return None

    src_abs = os.path.abspath(src)
    dest_abs = os.path.abspath(dest)
    # Already writing under workflow/steps/<id>/ — no symlink needed
    if src_abs == dest_abs or (
        os.path.isdir(src_abs)
        and os.path.commonpath([src_abs, os.path.abspath(steps_root)])
        == os.path.abspath(steps_root)
        and os.path.basename(src_abs) == _safe_step_dirname(step_id)
    ):
        _append_index("%s\t%s\t%s" % (step_id, entry, src_abs))
        if logger:
            logger.info("step [%s] logs → %s (in-tree)", step_id, src_abs)
        return src_abs

    if os.path.lexists(dest):
        try:
            if os.path.islink(dest) or os.path.isdir(dest):
                _append_index("%s\t%s\t%s" % (step_id, entry, src_abs))
                return src_abs
        except OSError:
            pass

    try:
        os.symlink(src_abs, dest)
        if logger:
            logger.info("step [%s] logs → %s (symlink %s)", step_id, dest, src_abs)
    except OSError as e:
        ptr = dest + ".path.txt"
        try:
            with open(ptr, "w", encoding="utf-8") as f:
                f.write(src_abs + "\n")
            if logger:
                logger.info(
                    "step [%s] logs at %s (symlink failed: %s; wrote %s)",
                    step_id, src_abs, e, ptr,
                )
        except OSError as e2:
            if logger:
                logger.warning("step [%s] cannot record log path: %s", step_id, e2)
    _append_index("%s\t%s\t%s" % (step_id, entry, src_abs))
    return src_abs


def _rewrite_step_result(step_dir, rc, status):
    """Keep the step result.json aligned when a later gate changes the verdict."""
    path = os.path.join(step_dir or "", "result.json")
    if not step_dir or not os.path.isfile(path):
        return
    try:
        import json as _json
        with open(path, "r", encoding="utf-8") as fh:
            data = _json.load(fh)
        if not isinstance(data, dict):
            return
        current = str(data.get("status") or "").strip().upper()
        if current not in ("PASS", "SKIP", ""):
            return
        from comm.result_contract import normalize_status
        data["status"] = normalize_status(status=status, exit_code=rc)
        if data["status"] in ("PASS", "SKIP"):
            data["status"] = "FAIL"
        data["exit_code"] = int(rc)
        with open(path, "w", encoding="utf-8") as fh:
            _json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    except (OSError, ValueError, TypeError):
        return


def _step_status(step_dir, rc):
    """Prefer the step result.json status so SKIP stays SKIP."""
    if step_dir:
        path = os.path.join(step_dir, "result.json")
        if os.path.isfile(path):
            try:
                import json as _json
                with open(path, "r", encoding="utf-8") as fh:
                    data = _json.load(fh)
                status = str((data or {}).get("status") or "").strip().upper()
                if status in ("PASS", "FAIL", "ERROR", "SKIP"):
                    # SKIP stays SKIP only when the step itself returned 0.
                    # A later nonzero exit must not keep a PASS/SKIP result.
                    try:
                        code = int(rc)
                    except (TypeError, ValueError):
                        code = 1
                    if code != 0 and status in ("PASS", "SKIP"):
                        from comm.result_contract import normalize_status
                        return normalize_status(exit_code=code)
                    return status
            except (OSError, ValueError, TypeError):
                pass
    from comm.result_contract import normalize_status as _normalize_status
    return _normalize_status(exit_code=rc)


def format_workflow_step_line(step_id, entry, rc, collect_dir=None):
    """User-facing step summary. SKIP with rc=0 must stay SKIP, not PASS."""
    step_dir = None
    if collect_dir:
        step_dir = os.path.join(
            collect_dir, "steps", _safe_step_dirname(step_id),
        )
    status = _step_status(step_dir, rc)
    return "  %s (%s): %s (rc=%s)" % (step_id, entry, status, rc)


def hard_stop_reason(
    entry: str, rc: int, gate_failed: bool = False, status: Optional[str] = None,
) -> Optional[str]:
    """Why this step must abort the rest of the workflow.

    ``stop_on_fail: false`` still continues after an ordinary step FAIL
    (reboot finished its count with non-fatal errors, gpu/net fail, …).
    These always stop later steps:
      - flash failure, including result.json FAIL/ERROR even if the exit code is 0
      - reboot forced-stop (exit 2: fatal stage/code, preflight, or baseline not collected)
      - switchinfo baseline step failed (no snapshot to compare)
      - switchinfo gate forced stop, or a required pre-check that is still unhealthy
    """
    if gate_failed:
        return "switchinfo gate"
    try:
        code = int(rc)
    except (TypeError, ValueError):
        code = 1
    verdict = str(status or "").strip().upper()
    failed = code != 0 or verdict in ("FAIL", "ERROR")
    if not failed:
        return None
    if entry in ("flashfw_main", "flashfw_inband_main"):
        return "flash failed"
    if entry == "reboot_main" and code == 2:
        return "reboot forced stop"
    if entry == "switchinfo_baseline_main":
        return "switchinfo baseline missing"
    return None


def _new_crosslink_state(base_flat: Optional[dict]) -> Dict[str, Any]:
    from comm.crosslink_fun import crosslink_spec_text

    return {
        "resolved": {},
        "applied": None,
        "baseline_arg": None,
        "tool": None,
        "global_spec": crosslink_spec_text((base_flat or {}).get("crosslink")),
    }


def _fabric_tool(logger, merged: dict, state: dict) -> str:
    if state.get("tool"):
        return state["tool"]
    from comm.entry_support import _prepare_tool
    from stress.reboottest.remote_checks import is_dut_diag_bin, resolve_diag_bin
    from stress.reboottest.runner import prepare_host_support_files

    tool_name, diag_zip = _prepare_tool(logger, merged.get("tool"))
    host = merged.get("host")
    username = merged.get("username")
    password = merged.get("password")
    if is_dut_diag_bin(tool_name):
        diag = tool_name
    else:
        pkg = prepare_host_support_files(
            logger, host, username, password, tool_name, diag_zip=diag_zip,
        )
        diag = resolve_diag_bin(pkg) or tool_name
    state["tool"] = diag
    return diag


def _resolve_workflow_crosslink(
    logger, merged: dict, state: dict, host, username, password,
) -> str:
    """Resolve this step's crosslink once. ``auto`` keeps the first picked ports."""
    from comm.crosslink_fun import (
        CROSSLINK_AUTO,
        classify_crosslink,
        clear_environment_crosslink,
        crosslink_spec_text,
    )
    from stress.reboottest.cli import resolve_crosslink_arg

    spec = crosslink_spec_text(merged.get("crosslink"))
    if not spec:
        return ""
    cached = (state.get("resolved") or {}).get(spec)
    if cached:
        return cached
    tool = _fabric_tool(logger, merged, state)
    timeout = int(merged.get("cmd_timeout") or 180)
    if classify_crosslink(spec, empty_means="none") == CROSSLINK_AUTO:
        # Occupied crosslink ports disappear from cs get. A previous suite may
        # have left fabric set, so clear before the first auto pick as well as
        # before a later re-pick in this same workflow.
        clear_environment_crosslink(
            logger, host, username, password, tool, timeout=timeout,
        )
        state["applied"] = None
    arg = resolve_crosslink_arg(logger, host, username, password, tool, spec)
    if not arg:
        raise RuntimeError("crosslink %s resolved to empty cs set args" % spec)
    state.setdefault("resolved", {})[spec] = arg
    if logger:
        logger.info("[crosslink] step fabric %s -> %s", spec, arg)
    return arg


def _ensure_workflow_crosslink(
    logger, merged: dict, state: dict,
) -> None:
    """Apply the step's effective crosslink and pin the entry to that fabric."""
    from comm.crosslink_fun import apply_crosslink_arg, clear_environment_crosslink

    host = merged.get("host")
    username = merged.get("username")
    password = merged.get("password")
    if not (host and username and password is not None):
        return
    from comm.crosslink_fun import crosslink_spec_text, fabric_is_set

    if not crosslink_spec_text(merged.get("crosslink")):
        return
    tool = _fabric_tool(logger, merged, state)
    timeout = int(merged.get("cmd_timeout") or 180)
    if fabric_is_set(
        logger, tool, host=host, username=username, password=password, timeout=timeout,
    ):
        if logger:
            logger.info("[crosslink] fabric already set; skip cs set")
        return
    arg = _resolve_workflow_crosslink(logger, merged, state, host, username, password)
    if not arg:
        return
    if state.get("applied") and state.get("applied") != arg:
        clear_environment_crosslink(
            logger, host, username, password, tool, timeout=timeout,
        )
        state["applied"] = None
    apply_crosslink_arg(
        logger, host, username, password, tool, arg, timeout=timeout,
    )
    state["applied"] = arg
    merged["crosslink"] = arg


def _restore_baseline_crosslink(
    logger, merged: dict, state: dict, host, username, password,
) -> None:
    """After FUN_023 clears fabric, put back the baseline fabric."""
    from comm.crosslink_fun import apply_crosslink_arg, crosslink_spec_text

    if not (host and username and password is not None):
        return
    state["applied"] = None
    arg = state.get("baseline_arg")
    spec = state.get("global_spec") or crosslink_spec_text(merged.get("crosslink"))
    if not arg and not spec:
        return
    tool = _fabric_tool(logger, merged, state)
    timeout = int(merged.get("cmd_timeout") or 180)
    from comm.crosslink_fun import fabric_is_set

    if fabric_is_set(
        logger, tool, host=host, username=username, password=password, timeout=timeout,
    ):
        if logger:
            logger.info("[crosslink] fabric already set; skip baseline restore")
        if arg:
            state["applied"] = arg
        return
    if not arg:
        probe = dict(merged)
        probe["crosslink"] = spec
        arg = _resolve_workflow_crosslink(
            logger, probe, state, host, username, password,
        )
    if not arg:
        return
    apply_crosslink_arg(
        logger, host, username, password, tool, arg, timeout=timeout,
    )
    state["applied"] = arg
    if logger:
        logger.info("[crosslink] restored baseline fabric: %s", arg)


def _entry_argv(ctx, entry, kwargs):
    """Rebuild a sanitytest argv so a timed step can run in a child process."""
    import click

    cli = ctx.find_root().command
    cmd = cli.get_command(ctx, entry)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    argv = [sys.executable, "-u", os.path.join(root, "sanitytest.py"), entry]
    for param in cmd.params:
        if not param.name or param.name not in kwargs:
            continue
        value = kwargs[param.name]
        if isinstance(param, click.Argument):
            if value is not None:
                argv.append(str(value))
            continue
        if value is None:
            continue
        option = param.opts[0]
        if param.is_flag:
            if value:
                argv.append(option)
            elif param.secondary_opts:
                argv.append(param.secondary_opts[0])
            continue
        if param.multiple:
            items = value if isinstance(value, (list, tuple)) else (value,)
            for item in items:
                argv.extend([option, str(item)])
            continue
        argv.extend([option, str(value)])
    return argv


def invoke_entry(ctx, entry: str, flat: dict, extra: Optional[str] = None,
                 timeout_s=None, logger=None) -> int:
    """Invoke a sanitytest Click command; return process-style rc (0=ok).

    ``timeout_s`` runs the entry in a child process so a hung step can be
    stopped. Without it, the entry stays in this process.
    """
    import click

    cli = ctx.find_root().command
    cmd = cli.get_command(ctx, entry)
    if cmd is None:
        raise click.UsageError("unknown entry: %s" % entry)
    if entry not in KNOWN_ENTRIES:
        raise click.UsageError("entry not allowed: %s" % entry)

    param_names = {p.name for p in cmd.params if p.name}
    kwargs = {k: v for k, v in (flat or {}).items() if k in param_names and v is not None}

    # lt_stress_main: passthrough via --extra when provided by workflow step
    if extra and "extra" in param_names:
        prev = str(kwargs.get("extra") or "").strip()
        kwargs["extra"] = (prev + " " + extra).strip() if prev else extra

    if timeout_s:
        import subprocess
        argv = _entry_argv(ctx, entry, kwargs)
        if logger:
            logger.info("workflow step timeout_s=%s entry=%s", timeout_s, entry)
        proc = subprocess.Popen(argv)
        try:
            return int(proc.wait(timeout=int(timeout_s)))
        except subprocess.TimeoutExpired:
            if logger:
                logger.error("workflow step timed out after %ss: %s", timeout_s, entry)
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
            return 124

    try:
        ctx.invoke(cmd, **kwargs)
        return 0
    except SystemExit as e:
        code = e.code
        if code is None:
            return 0
        if isinstance(code, int):
            return int(code)
        return 1


WORKFLOW_STD_NAME = "switchinfo_std.json"


def _start_link_watch(logger, merged, out_dir):
    """Sample Switch links while a traffic step runs. None if there is no baseline."""
    try:
        from comm.port_bdf_snapshot import load_port_bdf, workflow_port_bdf_path
        from comm.switch_link_watch import LinkWatch, gpu_speed_ignore_bdfs, load_baseline_links
    except Exception as exc:
        if logger:
            logger.warning("[switch-watch] unavailable: %s", exc)
        return None
    std_path = os.path.join(out_dir, WORKFLOW_STD_NAME)
    baseline = load_baseline_links(std_path)
    host = (merged or {}).get("host")
    username = (merged or {}).get("username")
    password = (merged or {}).get("password")
    if not baseline or not host or not username or password is None:
        return None
    port_bdf = None
    port_path = workflow_port_bdf_path(out_dir)
    if port_path and os.path.isfile(port_path):
        try:
            port_bdf = load_port_bdf(port_path)
        except (OSError, ValueError):
            port_bdf = None
    watch = LinkWatch(
        logger, host, username, password, baseline, port_bdf=port_bdf,
        speed_ignore_bdfs=gpu_speed_ignore_bdfs(std_path),
    )
    watch.start()
    if logger:
        logger.info("[switch-watch] watching %s links during traffic", len(baseline))
    return watch


def _report_link_faults(logger, watch, faults, step_dir, step_id):
    report = os.path.join(step_dir or ".", "switch_faults.json")
    try:
        from comm.switch_link_watch import write_fault_report
        lines = write_fault_report(report, faults, getattr(watch, "port_bdf", None))
    except Exception as exc:
        lines = [str(item.get("detail") or item) for item in faults]
        if logger:
            logger.warning("[switch-watch] write report failed: %s", exc)
    if logger:
        logger.error("[switch-watch] link fault during [%s]:", step_id)
        for line in lines:
            logger.error("  %s", line)


def workflow_std_path(run_dir: Optional[str]) -> Optional[str]:
    if not run_dir:
        return None
    return os.path.join(run_dir, WORKFLOW_STD_NAME)


def publish_switchinfo_std_to_workflow(
    step_log_dir: Optional[str],
    workflow_dir: Optional[str],
    *,
    logger=None,
) -> Optional[str]:
    """Copy step's switchinfo_std.json up to workflow 一级目录（仅当次 run）。"""
    import shutil

    if not step_log_dir or not workflow_dir:
        return None
    src = os.path.join(step_log_dir, WORKFLOW_STD_NAME)
    if not os.path.isfile(src):
        return None
    os.makedirs(workflow_dir, exist_ok=True)
    dst = os.path.join(workflow_dir, WORKFLOW_STD_NAME)
    try:
        if os.path.abspath(src) != os.path.abspath(dst):
            shutil.copy2(src, dst)
        if logger:
            logger.info("published %s → %s", src, dst)
        return dst
    except OSError as e:
        if logger:
            logger.warning("publish switchinfo_std failed: %s", e)
        return None


def run_workflow(
    ctx,
    *,
    job_data: dict,
    base_flat: dict,
    logger=None,
    collect_dir: Optional[str] = None,
) -> List[Tuple[str, str, int]]:
    """Execute workflow steps. Returns list of (id, entry, rc).

    If ``collect_dir`` (or logger's log dir) is set:
      - each step's artifact dir is symlinked under ``collect_dir/steps/<id>/``
      - sets env ``WORKFLOW_RUN_DIR`` so reboot_main 可在当次一级目录发现
        ``switchinfo_std.json`` 后自动跳过完整 initialize_host
    """
    from comm.logger import get_log_dir, setup_logger
    from comm.result_contract import (
        TEST_CASE_ID_ENV, TEST_CASE_IDS_ENV,
        normalize_status, utc_now_iso, write_workflow_result,
    )
    import json as _json
    from comm.switchinfo_gate import (
        TOPOLOGY_CHANGE_ENTRIES,
        gate_config,
        mark_topology_changed,
        run_liveness_probe,
        run_topology_gate,
        save_verdict,
        should_gate_step,
        verdict_requires_recheck,
    )

    wf = extract_workflow(job_data)
    if not wf:
        raise ValueError("job has no workflow.steps")
    steps = normalize_workflow_steps(wf)
    stop_on_fail = _as_bool(wf.get("stop_on_fail", False), False)
    if logger:
        logger.info("%s", describe_workflow(wf, steps))
    else:
        import click
        click.echo(describe_workflow(wf, steps), err=True)

    out_dir = collect_dir or (get_log_dir(logger) if logger else None)
    prev_env = os.environ.get(WORKFLOW_RUN_DIR_ENV)
    if out_dir:
        os.environ[WORKFLOW_RUN_DIR_ENV] = os.path.abspath(out_dir)
        if logger:
            logger.info(
                "%s=%s （当次一级目录；有 %s 则后续 reboot 可跳过 init）",
                WORKFLOW_RUN_DIR_ENV,
                os.environ[WORKFLOW_RUN_DIR_ENV],
                WORKFLOW_STD_NAME,
            )

    gcfg = gate_config(wf)
    if logger:
        logger.info(
            "switchinfo_gate enabled=%s pre=%s post=%s skip=%s",
            gcfg["enabled"], gcfg["pre"], gcfg["post"],
            ",".join(sorted(gcfg["skip_entries"])),
        )

    results: List[Tuple[str, str, int]] = []
    step_records: List[Dict[str, Any]] = []
    wf_started = utc_now_iso()
    xl_flat = dict(base_flat or {})
    if isinstance(job_data, dict) and "crosslink" in job_data:
        text = _crosslink_config_text(job_data.get("crosslink"))
        if text:
            xl_flat["crosslink"] = text
        else:
            xl_flat.pop("crosslink", None)
    elif isinstance(job_data, dict):
        reboot = job_data.get("reboot")
        if isinstance(reboot, dict) and "crosslink" in reboot:
            xl_flat.pop("crosslink", None)
    xl_state = _new_crosslink_state(xl_flat)
    prev_step = os.environ.get(WORKFLOW_STEP_ID_ENV)
    prev_case = os.environ.get(TEST_CASE_ID_ENV)
    prev_cases = os.environ.get(TEST_CASE_IDS_ENV)
    prev_cmap = os.environ.get("CASE_MAP_JSON")
    try:
        for step in steps:
            label, entry = step["id"], step["entry"]
            os.environ[WORKFLOW_STEP_ID_ENV] = str(label)
            cids = list(step.get("case_ids") or [])
            cmap = dict(step.get("case_map") or {})
            for case_id in cmap:
                if case_id and case_id not in cids:
                    cids.append(case_id)
            if cids:
                os.environ[TEST_CASE_ID_ENV] = cids[0]
                os.environ[TEST_CASE_IDS_ENV] = ",".join(cids)
            else:
                os.environ.pop(TEST_CASE_ID_ENV, None)
                os.environ.pop(TEST_CASE_IDS_ENV, None)
            if cmap:
                os.environ["CASE_MAP_JSON"] = _json.dumps(cmap, ensure_ascii=False)
            else:
                os.environ.pop("CASE_MAP_JSON", None)
            merged = merge_step_flat(base_flat, step.get("flat") or {})
            pin_step_crosslink_config(job_data, step.get("flat") or {}, merged, entry)
            from comm.job_config import isolate_entry_job_params
            merged = isolate_entry_job_params(
                entry, merged, step_flat=step.get("flat") or {},
            )
            msg = "==== workflow step [%s] entry=%s ====" % (label, entry)
            if logger:
                logger.info("%s", msg)
            else:
                import click
                click.echo(msg, err=True)

            do_gate = bool(out_dir) and should_gate_step(
                entry, workflow=wf, step_flat=merged,
            )
            host = merged.get("host")
            username = merged.get("username")
            password = merged.get("password")
            rc = 0
            gate_failed = False
            if entry not in _FABRIC_SKIP_ENTRIES:
                try:
                    _ensure_workflow_crosslink(logger, merged, xl_state)
                except Exception as exc:
                    rc = 1
                    if logger:
                        logger.error(
                            "[crosslink] apply step fabric before [%s] failed: %s",
                            label, exc,
                        )
            gate_kwargs = dict(
                switch_vendor=merged.get("switch_vendor"),
                ignore_mep_driver=merged.get("ignore_mep_driver"),
                ignore_link_speed=merged.get("ignore_link_speed"),
                ignore_gpu_link_speed=merged.get("ignore_gpu_link_speed"),
                workflow_dir=out_dir,
            )
            # gates 也落在当次 workflow 树内
            gates_root = os.path.join(out_dir, "gates") if out_dir else None

            need_pre = bool(do_gate) and (
                bool(gcfg["pre"]) or verdict_requires_recheck(out_dir)
            )
            if rc == 0 and need_pre:
                if not (host and username and password is not None):
                    if logger:
                        logger.error("pre-gate [%s]: missing host credentials", label)
                    rc = 1
                    gate_failed = True
                else:
                    if logger:
                        logger.info(
                            "pre-gate [%s]: 上次结论不可直接沿用，开测前复查 switchinfo",
                            label,
                        )
                    gate_logger = setup_logger(
                        log_name="wf_gate",
                        sub_dir="%s_pre" % _safe_step_dirname(label),
                        log_dir=gates_root,
                    )
                    rc, forced = run_topology_gate(
                        gate_logger, host, username, password,
                        phase="pre", step_id=label, **gate_kwargs,
                    )
                    if rc != 0:
                        # 复查仍不健康：本项不开跑，并停止后续步骤。
                        gate_failed = True
                        save_verdict(
                            out_dir,
                            "broken" if forced else "degraded",
                            label,
                            stale=False,
                            detail="pre gate failed",
                            logger=logger,
                        )
                        if logger:
                            logger.error(
                                "pre-gate FAILED [%s]; skip entry and abort workflow "
                                "(forced=%s)",
                                label, int(bool(forced)),
                            )
                    else:
                        save_verdict(
                            out_dir, "healthy", label, stale=False, logger=logger,
                        )
            elif rc == 0 and do_gate:
                if not (host and username and password is not None):
                    if logger:
                        logger.error("liveness [%s]: missing host credentials", label)
                    rc = 1
                    gate_failed = True
                else:
                    live_rc = run_liveness_probe(
                        logger, host, username, password, workflow_dir=out_dir,
                    )
                    if live_rc != 0:
                        if logger:
                            logger.info(
                                "pre-gate [%s]: 存活检查未通过，改为完整复查 switchinfo",
                                label,
                            )
                        gate_logger = setup_logger(
                            log_name="wf_gate",
                            sub_dir="%s_pre" % _safe_step_dirname(label),
                            log_dir=gates_root,
                        )
                        rc, forced = run_topology_gate(
                            gate_logger, host, username, password,
                            phase="pre", step_id=label, **gate_kwargs,
                        )
                        if rc != 0:
                            gate_failed = True
                            save_verdict(
                                out_dir,
                                "broken" if forced else "degraded",
                                label,
                                stale=False,
                                detail="liveness then pre gate failed",
                                logger=logger,
                            )
                            if logger:
                                logger.error(
                                    "pre-gate FAILED [%s]; skip entry and abort workflow "
                                    "(forced=%s)",
                                    label, int(bool(forced)),
                                )
                        else:
                            save_verdict(
                                out_dir, "healthy", label, stale=False, logger=logger,
                            )
                    elif logger:
                        logger.info(
                            "pre-gate [%s]: 上次结论仍健康，存活检查通过，不做完整复查",
                            label,
                        )

            watch = None
            if rc == 0 and out_dir and entry in (
                "gpu_perf_main", "switch_stress_main", "lt_stress_main",
            ):
                watch = _start_link_watch(logger, merged, out_dir)
            entry_ran = False
            if rc == 0:
                entry_ran = True
                if step.get("timeout_s"):
                    rc = invoke_entry(
                        ctx, entry, merged, extra=step.get("extra"),
                        timeout_s=step.get("timeout_s"), logger=logger,
                    )
                else:
                    rc = invoke_entry(ctx, entry, merged, extra=step.get("extra"))
            if rc == 0 and entry == "switchinfo_baseline_main":
                xl_state["baseline_arg"] = xl_state.get("applied")
            # FUN_023 结束会 cs clear。后续门禁前恢复基线 fabric。
            if rc == 0 and entry == "crosslink_fun_main":
                try:
                    _restore_baseline_crosslink(
                        logger, merged, xl_state, host, username, password,
                    )
                except Exception as exc:
                    rc = 1
                    if logger:
                        logger.error(
                            "[crosslink] restore baseline fabric after [%s] failed: %s",
                            label, exc,
                        )
            watch_faults = []
            if watch is not None:
                watch_faults = watch.stop()
                if watch_faults and rc == 0:
                    rc = 1

            step_dir = None
            if out_dir:
                step_dir = attach_step_log_dir(out_dir, label, entry, logger=logger)
                # 基线只由 switchinfo_baseline 发布一次，后续步骤共用，不再覆盖。
                if rc == 0 and entry == "switchinfo_baseline_main":
                    publish_switchinfo_std_to_workflow(
                        step_dir or resolve_entry_log_dir(entry),
                        out_dir,
                        logger=logger,
                    )
                    std_path = workflow_std_path(out_dir)
                    from comm.switchinfo_links import snapshot_file_health_reasons
                    health_reasons = snapshot_file_health_reasons(std_path) if std_path else [
                        "switchinfo_std.json not published",
                    ]
                    if not health_reasons:
                        save_verdict(
                            out_dir, "healthy", label, stale=False, logger=logger,
                        )
                    else:
                        rc = 1
                        gate_failed = True
                        save_verdict(
                            out_dir, "collect_failed", label, stale=False,
                            detail=health_reasons[0],
                            logger=logger,
                        )
                        if logger:
                            logger.error(
                                "switchinfo baseline [%s]: %s，不记为健康",
                                label, health_reasons[0],
                            )
            if out_dir and entry in TOPOLOGY_CHANGE_ENTRIES:
                if entry == "reboot_main" and rc == 0:
                    save_verdict(
                        out_dir, "healthy", label, stale=False, logger=logger,
                    )
                else:
                    mark_topology_changed(out_dir, label, logger=logger)
            if watch_faults:
                _report_link_faults(logger, watch, watch_faults, step_dir or out_dir, label)

            if entry_ran and do_gate and gcfg["post"]:
                if not (host and username and password is not None):
                    if logger:
                        logger.error("post-gate [%s]: missing host credentials", label)
                    if rc == 0:
                        rc = 1
                    gate_failed = True
                else:
                    gate_logger = setup_logger(
                        log_name="wf_gate",
                        sub_dir="%s_post" % _safe_step_dirname(label),
                        log_dir=gates_root,
                    )
                    post_rc, forced = run_topology_gate(
                        gate_logger, host, username, password,
                        phase="post", step_id=label, **gate_kwargs,
                    )
                    if post_rc != 0:
                        if rc == 0:
                            rc = post_rc
                        if forced:
                            gate_failed = True
                            save_verdict(
                                out_dir, "broken", label, stale=False,
                                detail="post gate forced stop", logger=logger,
                            )
                        else:
                            save_verdict(
                                out_dir, "degraded", label, stale=False,
                                detail="post gate failed", logger=logger,
                            )
                        if logger:
                            if forced:
                                logger.error(
                                    "post-gate FAILED [%s] → abort workflow",
                                    label,
                                )
                            else:
                                logger.error(
                                    "post-gate FAILED [%s] "
                                    "(下一项开测前必须复查通过)",
                                    label,
                                )
                    else:
                        save_verdict(
                            out_dir, "healthy", label, stale=False, logger=logger,
                        )

            status = _step_status(step_dir, rc)
            if status not in ("PASS", "SKIP") and int(rc or 0) == 0:
                rc = 1
            if step_dir and int(rc or 0) != 0:
                _rewrite_step_result(step_dir, rc, status)
                status = _step_status(step_dir, rc)
            results.append((label, entry, rc))
            step_records.append({
                "step_id": label,
                "entry": entry,
                "status": status,
                "exit_code": int(rc),
                "case_id": (cids[0] if len(cids) == 1 else None),
                "case_ids": cids,
                "log_dir": step_dir or resolve_entry_log_dir(entry),
            })
            if logger:
                logger.info("step [%s] finished rc=%s", label, rc)
            on_fail = step.get("on_fail") or "abort"
            hard = hard_stop_reason(
                entry, rc, gate_failed=gate_failed,
                status=step_records[-1].get("status"),
            )
            if hard or (rc != 0 and stop_on_fail and on_fail in ("abort", "stop", "fail")):
                if logger:
                    if hard:
                        logger.error(
                            "hard stop: abort workflow after [%s] (%s, rc=%s)",
                            label, hard, rc,
                        )
                    else:
                        logger.error("stop_on_fail: abort workflow after [%s] rc=%s", label, rc)
                break
    finally:
        try:
            wr = write_workflow_result(
                out_dir,
                name=str(wf.get("name") or "workflow"),
                steps=step_records,
                stop_on_fail=stop_on_fail,
                started_at=wf_started,
            )
            if wr and logger:
                logger.info("workflow_result.json → %s", wr)
        except Exception as e:
            if logger:
                logger.warning("write workflow_result.json failed: %s", e)
        if prev_step is None:
            os.environ.pop(WORKFLOW_STEP_ID_ENV, None)
        else:
            os.environ[WORKFLOW_STEP_ID_ENV] = prev_step
        if prev_case is None:
            os.environ.pop(TEST_CASE_ID_ENV, None)
        else:
            os.environ[TEST_CASE_ID_ENV] = prev_case
        if prev_cases is None:
            os.environ.pop(TEST_CASE_IDS_ENV, None)
        else:
            os.environ[TEST_CASE_IDS_ENV] = prev_cases
        if prev_cmap is None:
            os.environ.pop("CASE_MAP_JSON", None)
        else:
            os.environ["CASE_MAP_JSON"] = prev_cmap
        if prev_env is None:
            os.environ.pop(WORKFLOW_RUN_DIR_ENV, None)
        else:
            os.environ[WORKFLOW_RUN_DIR_ENV] = prev_env
    return results
