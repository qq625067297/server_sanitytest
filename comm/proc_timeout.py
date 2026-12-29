# -*- coding: utf-8 -*-
"""Bound a local child process so a hung suite cannot wait forever."""
from __future__ import annotations

import subprocess
import threading
import time


def wait_streaming(proc, timeout_s, on_line=None):
    """Read ``proc.stdout`` and wait up to ``timeout_s``.

    Returns the process rc, or 124 after killing a process that is still
    running when the deadline passes.
    """
    timeout_s = max(1, int(timeout_s or 1))

    def _pump():
        if proc.stdout is None:
            return
        for line in proc.stdout:
            if on_line is not None:
                on_line(line)

    reader = None
    if proc.stdout is not None:
        reader = threading.Thread(target=_pump, daemon=True)
        reader.start()
    deadline = time.time() + timeout_s
    while proc.poll() is None and time.time() < deadline:
        time.sleep(0.2)
    if proc.poll() is None:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        if reader is not None:
            reader.join(timeout=2)
        return 124
    if reader is not None:
        reader.join(timeout=5)
    return int(proc.returncode or 0)


def run_bounded(cmd, timeout_s, **kwargs):
    """``subprocess.run`` with a hard timeout. Timeout returns rc 124."""
    timeout_s = max(1, int(timeout_s or 1))
    try:
        proc = subprocess.run(cmd, timeout=timeout_s, **kwargs)
    except subprocess.TimeoutExpired:
        return 124
    return int(proc.returncode or 0)
