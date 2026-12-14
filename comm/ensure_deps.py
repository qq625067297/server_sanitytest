# -*- coding: utf-8 -*-
"""Controller-side dependency preflight (Python packages + OS binaries).

* Packages: check → try ``pip install`` → re-check.
* Binaries: ``shutil.which`` only (no auto-apt); required miss → raise.

Skip with env ``SANITY_SKIP_DEPS=1`` (emergency / offline).
"""
from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
from typing import List, Optional, Sequence, Tuple

# (import_name, pip_name)
CONTROLLER_REQUIRED: Tuple[Tuple[str, str], ...] = (
    ("paramiko", "paramiko"),
    ("serial", "pyserial"),
)

CONTROLLER_OPTIONAL: Tuple[Tuple[str, str], ...] = (
    ("openpyxl", "openpyxl"),
)

# Always useful on the controller (SSH/reboot/AC paths use ping).
CONTROLLER_BINS_ALWAYS: Tuple[str, ...] = ("ping",)
# Mode-specific lists live in reboottest.preflight (cold→ipmitool, ac→snmpset).


def _can_import(name: str) -> bool:
    try:
        importlib.import_module(name)
        return True
    except Exception:
        return False


def _pip_install(pip_name: str, timeout: int = 180) -> Tuple[bool, str]:
    cmd = [
        sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
        pip_name,
    ]
    try:
        p = subprocess.run(
            cmd, capture_output=True, text=True, timeout=max(30, int(timeout)),
            check=False,
        )
    except Exception as exc:
        return False, str(exc)
    if int(p.returncode or 0) != 0:
        err = (p.stderr or p.stdout or "").strip()
        return False, err[-500:] if err else "pip rc=%s" % p.returncode
    return True, ""


def ensure_packages(
    required: Sequence[Tuple[str, str]] = (),
    optional: Sequence[Tuple[str, str]] = (),
    *,
    try_install: bool = True,
    log=None,
) -> List[str]:
    """Ensure packages. Returns warning lines for optional misses.

    Raises ``RuntimeError`` if a required package is still missing after install.
    """
    def _say(msg: str) -> None:
        if log is not None:
            try:
                log(msg)
                return
            except Exception:
                pass
        print(msg, file=sys.stderr)

    warnings: List[str] = []

    def _one(import_name: str, pip_name: str, required: bool) -> None:
        if _can_import(import_name):
            return
        _say("[deps] missing %s (pip:%s)" % (import_name, pip_name))
        if try_install:
            _say("[deps] trying: %s -m pip install %s" % (sys.executable, pip_name))
            ok, err = _pip_install(pip_name)
            if ok and _can_import(import_name):
                _say("[deps] installed %s" % pip_name)
                return
            if not ok:
                _say("[deps] install failed: %s" % (err or "unknown"))
        msg = (
            "缺少 Python 包 %s。请安装: %s -m pip install %s"
            % (import_name, sys.executable, pip_name)
        )
        if required:
            raise RuntimeError(msg)
        warnings.append(msg)
        _say("[deps] optional miss: %s" % msg)

    for import_name, pip_name in required:
        _one(import_name, pip_name, True)
    for import_name, pip_name in optional:
        _one(import_name, pip_name, False)
    return warnings


def ensure_bins(
    required: Sequence[str] = (),
    optional: Sequence[str] = (),
    *,
    log=None,
) -> List[str]:
    """Ensure OS binaries are on PATH. Returns warning lines for optional misses.

    Raises ``RuntimeError`` if a required binary is missing.
    """
    def _say(msg: str) -> None:
        if log is not None:
            try:
                log(msg)
                return
            except Exception:
                pass
        print(msg, file=sys.stderr)

    warnings: List[str] = []
    for name in required:
        name = (name or "").strip()
        if not name:
            continue
        path = shutil.which(name)
        if path:
            _say("[deps] bin OK: %s (%s)" % (name, path))
            continue
        msg = "控制器缺少工具 %s（不在 PATH）。请安装后重试。" % name
        _say("[deps] %s" % msg)
        raise RuntimeError(msg)
    for name in optional:
        name = (name or "").strip()
        if not name:
            continue
        path = shutil.which(name)
        if path:
            _say("[deps] bin OK (optional): %s (%s)" % (name, path))
            continue
        msg = "控制器可选工具缺失: %s（不在 PATH）" % name
        warnings.append(msg)
        _say("[deps] %s" % msg)
    return warnings


def ensure_controller_deps(*, try_install: bool = True, log=None) -> List[str]:
    """Preflight for sanitytest controller. No-op when ``SANITY_SKIP_DEPS=1``."""
    if str(os.environ.get("SANITY_SKIP_DEPS") or "").strip() in ("1", "true", "yes"):
        if log:
            try:
                log("[deps] skipped (SANITY_SKIP_DEPS=1)")
            except Exception:
                pass
        return []
    warns = ensure_packages(
        CONTROLLER_REQUIRED,
        CONTROLLER_OPTIONAL,
        try_install=try_install,
        log=log,
    )
    # Base OS tools (mode-specific bins checked in reboottest preflight).
    warns.extend(
        ensure_bins(required=CONTROLLER_BINS_ALWAYS, optional=(), log=log)
    )
    return warns
