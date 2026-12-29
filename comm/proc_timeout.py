# -*- coding: utf-8 -*-
"""Bound a local child process so a hung suite cannot wait forever."""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time


def kill_process_tree(pid):
    """SIGKILL ``pid`` and its descendants. Safe to call after the parent exits."""
    try:
        root = int(pid)
    except (TypeError, ValueError):
        return
    if root <= 1:
        return

    def children_of(parent):
        found = []
        try:
            names = os.listdir("/proc")
        except OSError:
            return found
        for name in names:
            if not name.isdigit():
                continue
            try:
                with open("/proc/%s/stat" % name, "rb") as fh:
                    stat = fh.read().decode("utf-8", "replace")
            except OSError:
                continue
            rparen = stat.rfind(")")
            if rparen < 0:
                continue
            parts = stat[rparen + 2:].split()
            if len(parts) < 2:
                continue
            try:
                ppid = int(parts[1])
            except ValueError:
                continue
            if ppid == parent:
                found.append(int(name))
        return found

    stack = [root]
    seen = set()
    ordered = []
    while stack:
        current = stack.pop()
        if current in seen or current <= 1:
            continue
        seen.add(current)
        ordered.append(current)
        stack.extend(children_of(current))
    for current in reversed(ordered):
        try:
            os.kill(current, signal.SIGKILL)
        except OSError:
            pass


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
        kill_process_tree(proc.pid)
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
    """Run ``cmd`` with a hard timeout. Timeout kills the child tree and returns 124."""
    timeout_s = max(1, int(timeout_s or 1))
    kwargs.pop("check", None)
    try:
        proc = subprocess.Popen(cmd, **kwargs)
    except TypeError:
        # Older callers may pass subprocess.run-only keywords.
        kwargs.pop("capture_output", None)
        proc = subprocess.Popen(cmd, **kwargs)
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        kill_process_tree(proc.pid)
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        return 124
    return int(proc.returncode or 0)
