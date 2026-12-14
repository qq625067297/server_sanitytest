#!/usr/bin/env python3
"""Optional PCIe lane-margin collection after reboot iterations.

Uses in-tree ``comm/lane_margin_test.py``. Override with ``LANE_MARGIN_TEST``
if needed. Standalone ``/autotest/lane_margin_test`` is independent and only
used as a last-resort fallback. Default off — enable with ``--lane-margin``.
Collection failure is logged; it does not fail the reboot iteration.
"""
from __future__ import annotations

import os
import subprocess
import sys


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


def collect_lane_margin(
    logger,
    host,
    username,
    password,
    out_dir,
    diagnostics=None,
    timeout=70,
    extra_args=None,
):
    """Run lane_margin_test against DUT; pull results into ``out_dir``.

    Returns process rc (0=ok). Missing tool → -1 and warning.
    ``timeout`` 默认 70：lm 常先 Please wait ~30s 再打 lane 表，40s 易 NO_DATA。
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
    cmd = [
        sys.executable, script,
        "--host", str(host),
        "--user", str(username),
        "--password", str(password),
        "--output", os.path.abspath(out_dir),
        "--timeout", str(int(timeout or 40)),
    ]
    if diagnostics:
        cmd.extend(["--diagnostics", str(diagnostics)])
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

    try:
        # Long: many ports × ~30s; do not use short reboot cmd_timeout.
        proc = subprocess.run(
            cmd,
            cwd=os.path.dirname(script) or ".",
            check=False,
            timeout=max(1800, int(timeout or 40) * 60),
        )
        rc = int(proc.returncode)
    except subprocess.TimeoutExpired:
        if logger:
            logger.error("[lane-margin] timed out; dir=%s", out_dir)
        return 124
    except Exception as e:
        if logger:
            logger.error("[lane-margin] failed to launch: %s", e)
        return 255

    if logger:
        if rc == 0:
            logger.info("[lane-margin] done rc=0 dir=%s", out_dir)
        else:
            logger.warning(
                "[lane-margin] done rc=%s dir=%s (reboot iteration continues)",
                rc, out_dir,
            )
    return rc
