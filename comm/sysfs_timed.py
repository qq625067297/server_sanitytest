# -*- coding: utf-8 -*-
"""Bounded sysfs probes. A wedged PCI device must not block the caller."""
from __future__ import annotations

import subprocess
import sys


def _child(argv, timeout_s, path):
    proc = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        out, err = proc.communicate(timeout=float(timeout_s))
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.communicate(timeout=0.5)
        except Exception:
            pass
        raise TimeoutError("sysfs timeout (>%ss): %s" % (timeout_s, path))
    return proc.returncode, out or b"", err or b""


def sysfs_read_bytes(path, size=256, timeout_s=5.0):
    script = (
        "import sys\n"
        "with open(sys.argv[1], 'rb') as fh:\n"
        "    sys.stdout.buffer.write(fh.read(int(sys.argv[2])))\n"
    )
    rc, out, _err = _child(
        [sys.executable, "-c", script, str(path), str(int(size))],
        timeout_s,
        path,
    )
    if rc != 0:
        raise OSError("sysfs read failed: %s" % path)
    return out


def sysfs_read_text(path, timeout_s=5.0, max_bytes=4096):
    script = (
        "import sys\n"
        "with open(sys.argv[1], 'r', encoding='utf-8', errors='ignore') as fh:\n"
        "    sys.stdout.write(fh.read(int(sys.argv[2])))\n"
    )
    rc, out, _err = _child(
        [sys.executable, "-c", script, str(path), str(int(max_bytes))],
        timeout_s,
        path,
    )
    if rc != 0:
        raise OSError("sysfs read failed: %s" % path)
    return out.decode("utf-8", "replace")


def sysfs_listdir(path, timeout_s=5.0):
    script = (
        "import os, sys\n"
        "for name in os.listdir(sys.argv[1]):\n"
        "    sys.stdout.write(name + '\\n')\n"
    )
    rc, out, _err = _child(
        [sys.executable, "-c", script, str(path)],
        timeout_s,
        path,
    )
    if rc != 0:
        raise OSError("sysfs list failed: %s" % path)
    return [line for line in out.decode("utf-8", "replace").splitlines() if line]


def sysfs_realpath(path, timeout_s=5.0):
    script = (
        "import os, sys\n"
        "sys.stdout.write(os.path.realpath(sys.argv[1]))\n"
    )
    rc, out, _err = _child(
        [sys.executable, "-c", script, str(path)],
        timeout_s,
        path,
    )
    if rc != 0:
        raise OSError("sysfs realpath failed: %s" % path)
    return out.decode("utf-8", "replace").strip()


def sysfs_isdir(path, timeout_s=5.0):
    script = (
        "import os, sys\n"
        "sys.exit(0 if os.path.isdir(sys.argv[1]) else 1)\n"
    )
    rc, _out, _err = _child(
        [sys.executable, "-c", script, str(path)],
        timeout_s,
        path,
    )
    return rc == 0
