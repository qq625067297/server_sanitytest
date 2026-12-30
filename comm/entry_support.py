#!/usr/bin/env python3
"""Shared helpers for sanitytest CLI entries (verdict, tool, timings)."""
import os
import sys
import click

from comm.cli_options import _SANITY
from comm.config_loader import resolve_diagnostics_zip, timing_keys_from_profile
from comm.job_config import require_host_credentials
from comm.logger import get_log_dir
from comm.paths import get_logs_dir

LOGS_ROOT = get_logs_dir()


def failure_reason(log_dir, rc, fallback=""):
    """从当次日志里取出最后一条失败原因。找不到时退回 fallback 或退出码。"""
    markers = ("没有发现", "未找到", "失败", "ERROR", "Error", "error:")
    found = ""
    if log_dir and os.path.isdir(log_dir):
        names = []
        for root, _dirs, files in os.walk(log_dir):
            for name in files:
                if name.endswith((".log", ".txt")):
                    names.append(os.path.join(root, name))
        for path in sorted(names):
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    lines = fh.readlines()
            except OSError:
                continue
            for line in lines:
                text = line.strip()
                if " - " in text:
                    text = text.rsplit(" - ", 1)[-1].strip()
                if text and any(mark in text for mark in markers):
                    found = text
    if found:
        return found
    if fallback:
        return fallback
    return "退出码 %s，详见当次日志" % rc


def _ensure_host(host, username, password):
    try:
        require_host_credentials(host, username, password)
    except ValueError as e:
        raise click.UsageError(str(e))


def _result_json_written(logger) -> bool:
    log_dir = get_log_dir(logger) if logger is not None else None
    return bool(log_dir) and os.path.isfile(os.path.join(log_dir, "result.json"))


def _emit_failed_result_if_missing(logger, entry, exit_code=1, lines=None):
    """Write a failed result.json when an entry exits before FINAL RESULT."""
    if _result_json_written(logger):
        return
    code = 1 if exit_code in (None, 0) else int(exit_code)
    _emit_final_verdict(
        logger, entry, False,
        lines=lines or ["entry failed before FINAL RESULT"],
        exit_code=code,
    )


def _emit_final_verdict(logger, entry, passed, lines=None, extras=None,
                        exit_code=None, host=None, artifacts=None, metrics=None,
                        cases=None, case_map=None, case_ids=None, diagnostics=None,
                        skipped=False, status=None):
    """Loud end-of-run block + ``result.json``（平台 / 人可读，见 docs/PLATFORM_CONTRACT.md）。"""
    import logging
    from comm.result_contract import (
        build_entry_result, normalize_status, write_entry_result,
    )

    forced = str(status or "").strip().upper()
    if skipped:
        status = "SKIPPED"
        passed = True
    elif forced in ("ERROR", "ERR"):
        status = "ERROR"
        passed = False
    else:
        status = "PASSED" if passed else "FAILED"
    bar = "=" * 72
    block = [bar, "  FINAL RESULT  |  %s  |  %s" % (entry, status), bar]
    for line in lines or []:
        if line is not None and str(line).strip() != "":
            block.append("  %s" % line)
    for line in extras or []:
        if line is not None and str(line).strip() != "":
            block.append("  %s" % line)
    block.append(bar)
    text = "\n".join(block)

    # Archive to log file only — StreamHandler would duplicate click.secho on console.
    if logger is not None:
        try:
            record = logger.makeRecord(
                logger.name,
                logging.INFO if passed else logging.ERROR,
                "(final)", 0, "\n%s" % text, (), None,
            )
            for h in list(getattr(logger, "handlers", []) or []):
                if isinstance(h, logging.FileHandler):
                    h.emit(record)
        except Exception:
            # Fallback: one logger line (may also hit console once — better than silence).
            (logger.info if passed else logger.error)("FINAL RESULT | %s | %s", entry, status)

    # Machine-readable result beside the run log
    try:
        log_dir = get_log_dir(logger) if logger is not None else None
        rc = 0 if passed else (1 if exit_code is None else int(exit_code))
        msg = "; ".join(
            str(x).strip() for x in (lines or []) if x is not None and str(x).strip()
        )
        payload = build_entry_result(
            entry=entry,
            status=normalize_status(
                status="SKIP" if skipped else ("ERROR" if status == "ERROR" else None),
                passed=passed, exit_code=rc,
            ),
            exit_code=rc,
            host=host,
            message=msg,
            metrics=metrics,
            artifacts=artifacts,
            cases=cases,
            case_map=case_map,
            case_ids=case_ids,
            extra={"diagnostics": diagnostics} if diagnostics else None,
        )
        path = write_entry_result(log_dir, payload)
        if path and logger is not None:
            logger.info("result.json → %s", path)
        write_error = None
    except Exception as e:
        if logger is not None:
            logger.error("write result.json failed: %s", e)
        write_error = e
    else:
        write_error = None

    color = "yellow" if skipped else ("green" if passed else "red")
    try:
        click.secho(text, fg=color, bold=True, err=False)
    except Exception:
        click.echo(text)
    if write_error is not None:
        raise write_error


def _collect_fw_version_msgs(logfile):
    """Unique firmware-version messages from a log file (read-only, no re-log)."""
    if not logfile or not os.path.isfile(logfile):
        return []
    try:
        with open(logfile, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
    except Exception:
        return []
    seen = []
    for line in raw.splitlines():
        if "firmware version:" not in line.lower():
            continue
        msg = line.strip().split(" - ")[-1].strip() if " - " in line else line.strip()
        if msg and msg not in seen:
            seen.append(msg)
    return seen


def _build_timings(**kwargs):
    base = timing_keys_from_profile(_SANITY)
    base.update(kwargs)
    return base


class ToolPrepareError(RuntimeError):
    """``--tool`` could not be resolved to a diagnostics package or DUT binary."""


def _resolve_tool(logger, tool):
    try:
        name, zip_path = resolve_diagnostics_zip(name=tool)
    except (ValueError, FileNotFoundError) as e:
        logger.error(str(e))
        raise ToolPrepareError(str(e)) from e
    logger.info(f"diagnostics tool: {name} ({zip_path})")
    return name, zip_path


def _prepare_tool(logger, tool):
    """Normalize --tool → (diag_tools_name_or_bin, local_zip_or_None).

    - DUT absolute diagnostics binary: pass through, no local zip
    - Local .zip path or package name: resolve_diagnostics_zip → (pkg, zip_path)
    Do NOT treat a local *.zip absolute path as a DUT binary (that caused *.zip.zip).
    """
    text = str(tool or "").strip()
    if not text:
        return _resolve_tool(logger, tool)
    # Absolute path to diagnostics binary on DUT (not a zip archive).
    from stress.reboottest.remote_checks import is_dut_diag_bin
    if is_dut_diag_bin(text):
        return text.rstrip("/"), None
    return _resolve_tool(logger, tool)


def _header_if_explicit(ctx, **fields):
    """Include header fields only when the CLI option was explicitly passed."""
    out = {}
    for key, val in fields.items():
        src = ctx.get_parameter_source(key)
        if src is not None and src != click.core.ParameterSource.DEFAULT:
            out[key] = val
    return out


def _has_flash_input(fw_tar, fw_image_path1, fw_image_path2, fw_image_path3, fw_image_path4, git_or_svn):
    """True if user provided firmware source (tar/bin/git/svn)."""
    if fw_tar or fw_image_path1 or fw_image_path2 or fw_image_path3 or fw_image_path4:
        return True
    if git_or_svn:
        return True
    return False
