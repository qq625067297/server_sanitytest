#!/usr/bin/env python3
"""Optional PCIe lane-margin collection after reboot iterations.

Uses in-tree ``comm/lane_margin_test.py``. Override with ``LANE_MARGIN_TEST``
if needed. Standalone ``/autotest/lane_margin_test`` is independent and only
used as a last-resort fallback. Default off — enable with ``--lane-margin``.
Collection failure is logged; it does not fail the reboot iteration.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time


def resolve_lane_margin_script():
    env = (os.environ.get("LANE_MARGIN_TEST") or "").strip()
    here = os.path.abspath(os.path.dirname(__file__))
    # Prefer embedded reboot copy under comm/
    in_tree = os.path.abspath(os.path.join(here, "..", "..", "comm", "lane_margin_test.py"))
    candidates = [
        env,
        in_tree,
        # independent standalone tree (fallback only; not owned by reboot)
        "/autotest/lane_margin_test/lane_margin_test.py",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def _emit_child_line(logger, line: str) -> None:
    """Forward one child stdout/stderr line into reboottest log."""
    text = (line or "").rstrip("\n")
    if not text:
        return
    # Drop nested timestamp/level from lane_margin logger lines when present.
    try:
        from comm.ssh import unwrap_remote_log_line
    except ImportError:
        unwrap_remote_log_line = None  # type: ignore
    if unwrap_remote_log_line is not None:
        text = unwrap_remote_log_line(text) or text
    if text:
        logger.info("[lane-margin] %s", text)


def _log_console_result(logger, out_dir: str, *, streamed_table: bool) -> None:
    """After stream: only a one-line summary (avoid reprinting the full table).

    Full ``console_result.txt`` is already on disk; if streaming missed the
    table block, dump the file once as fallback.
    """
    summary = os.path.join(out_dir, "summary.json")
    if os.path.isfile(summary):
        try:
            import json
            with open(summary, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            overview = data.get("overview") or {}
            logger.info(
                "[lane-margin] summary result=%s ports=%s pass=%s fail=%s  file=%s",
                overview.get("result") or data.get("result"),
                overview.get("ports_total"),
                overview.get("ports_pass"),
                overview.get("ports_fail"),
                os.path.join(out_dir, "console_result.txt"),
            )
        except Exception as e:
            logger.warning("[lane-margin] read summary.json failed: %s", e)
    if streamed_table:
        return
    path = os.path.join(out_dir, "console_result.txt")
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as e:
        logger.warning("[lane-margin] read console_result failed: %s", e)
        return
    if not text.strip():
        return
    logger.info("[lane-margin] ----- console_result begin (stream missed) -----")
    for line in text.splitlines():
        logger.info("[lane-margin] %s", line)
    logger.info("[lane-margin] ----- console_result end -----")


def collect_lane_margin(
    logger,
    host,
    username,
    password,
    out_dir,
    diagnostics=None,
    timeout=70,
    extra_args=None,
    port_bdf_json=None,
    uart_map_json=None,
    crosslink=None,
):
    """Run lane_margin_test against DUT; pull results into ``out_dir``.

    Returns process rc (0=ok). Missing tool → -1 and warning.
    ``timeout`` 默认 70：lm 常先 Please wait ~30s 再打 lane 表，40s 易 NO_DATA。

    Child stdout/stderr is streamed into ``logger`` so reboottest_*.log shows
    progress and the final margin table (``console_result`` also written under
    ``out_dir``).

    Prefer ``uart_map_json`` from the same reboot run so DUT skips a second UART
    probe. Port targets always come from live ``port all`` (not port_bdf).
    """
    script = resolve_lane_margin_script()
    if not script:
        if logger:
            logger.warning(
                "[lane-margin] script not found "
                "(expected comm/lane_margin_test.py); skip"
            )
        return -1

    os.makedirs(out_dir, exist_ok=True)
    # -u：管道下也行缓冲，进度/[dut] 才能实时进 reboot 日志，避免空等 10 分钟才刷一坨
    cmd = [
        sys.executable, "-u", script,
        "--host", str(host),
        "--user", str(username),
        "--password", str(password),
        "--output", os.path.abspath(out_dir),
        "--timeout", str(int(timeout or 40)),
    ]
    if diagnostics:
        cmd.extend(["--diagnostics", str(diagnostics)])
    # port_bdf_json kept in signature for callers; lm no longer selects by it.
    if port_bdf_json and logger:
        logger.info("[lane-margin] skip port_bdf for targets (use live port all)")
    um = str(uart_map_json or "").strip()
    if um and os.path.isfile(um):
        cmd.extend(["--uart-map-json", os.path.abspath(um)])
        if logger:
            logger.info("[lane-margin] reuse uart_map %s", um)
    spec = str(crosslink or "").strip()
    if spec:
        cmd.extend(["--crosslink", spec])
    else:
        # Standalone lane margin defaults omitted --crosslink to auto.
        # Reboot collection follows the reboot run: no crosslink means leave fabric alone.
        cmd.append("--keep-fabric")
    if extra_args:
        cmd.extend(list(extra_args))

    if logger:
        logger.info("[lane-margin] collect -> %s", out_dir)
        # redact password
        redacted = list(cmd)
        try:
            pi = redacted.index("--password")
            if pi + 1 < len(redacted):
                redacted[pi + 1] = "***"
        except ValueError:
            pass
        logger.info("[lane-margin] cmd: %s", " ".join(redacted))

    # The child lane_margin_test.py owns the DUT wait. This outer budget must
    # cover that wait; the old 900s cap killed collection before summary.json.
    try:
        from comm.lane_margin_test import lane_margin_controller_budget
        hard_timeout = lane_margin_controller_budget(timeout=int(timeout or 70), count=1)
    except Exception:
        hard_timeout = 86400 * 2 + 900
    streamed_table = False
    try:
        from comm.remote_run import stream_command
    except ImportError:
        stream_command = None  # type: ignore

    try:
        if stream_command is not None:
            line_buf = {"text": ""}

            def _emit_chunk(chunk: str) -> None:
                nonlocal streamed_table
                text = line_buf["text"] + (chunk or "")
                parts = text.split("\n")
                line_buf["text"] = parts.pop() if parts else ""
                for part in parts:
                    line = part + "\n"
                    if "LANE_MARGIN_BEGIN" in line or "LANE_MARGIN_END" in line:
                        streamed_table = True
                    if logger:
                        _emit_child_line(logger, line)

            if logger:
                logger.info(
                    "[lane-margin] stream timeout=%ss (host drop ends via ServerAlive/~budget)",
                    hard_timeout,
                )
            try:
                rc = int(stream_command(cmd, hard_timeout, _emit_chunk) or 0)
            except subprocess.TimeoutExpired:
                if logger:
                    logger.error(
                        "[lane-margin] timed out after %ss; dir=%s",
                        hard_timeout, out_dir,
                    )
                return 124
            if line_buf["text"] and logger:
                _emit_child_line(logger, line_buf["text"])
        else:
            # Fallback without remote_run: still bound wait (no bare readline hang).
            proc = subprocess.Popen(
                cmd,
                cwd=os.path.dirname(script) or ".",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                start_new_session=True,
            )
            try:
                out, _ = proc.communicate(timeout=hard_timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    proc.kill()
                if logger:
                    logger.error("[lane-margin] timed out; dir=%s", out_dir)
                return 124
            for line in (out or "").splitlines():
                if "LANE_MARGIN_BEGIN" in line or "LANE_MARGIN_END" in line:
                    streamed_table = True
                if logger:
                    _emit_child_line(logger, line)
            rc = int(proc.returncode if proc.returncode is not None else 0)
    except Exception as e:
        if logger:
            logger.error("[lane-margin] failed to launch: %s", e)
        return 255

    if logger:
        # Stream already has the table; only reprint file if stream missed it.
        _log_console_result(logger, out_dir, streamed_table=streamed_table)
        if rc == 0:
            logger.info("[lane-margin] done rc=0 dir=%s", out_dir)
        else:
            logger.warning(
                "[lane-margin] done rc=%s dir=%s (reboot iteration continues)",
                rc, out_dir,
            )
    return rc
