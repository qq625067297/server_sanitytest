# -*- coding: utf-8 -*-
"""Controller-side dependency preflight (Python packages + OS binaries).

* Packages: check → ping outbound → ``pip install -i tuna`` → apt fallback → re-check.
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

# Lab hosts often cannot reach pypi.org. Tsinghua is the required index.
PIP_INDEX_URL = "https://pypi.tuna.tsinghua.edu.cn/simple"
OUTBOUND_PROBE_HOST = "www.baidu.com"

# (import_name, pip_name)
CONTROLLER_REQUIRED: Tuple[Tuple[str, str], ...] = (
    ("paramiko", "paramiko"),
    ("serial", "pyserial"),
)

CONTROLLER_OPTIONAL: Tuple[Tuple[str, str], ...] = (
    ("openpyxl", "openpyxl"),
)

# pip name → Debian/Ubuntu package. Used when pip is refused (PEP 668) or fails.
APT_PACKAGES = {
    "paramiko": "python3-paramiko",
    "pyserial": "python3-serial",
    "openpyxl": "python3-openpyxl",
}

# Always useful on the controller (SSH/reboot/AC paths use ping).
CONTROLLER_BINS_ALWAYS: Tuple[str, ...] = ("ping",)
# Mode-specific lists live in reboottest.preflight (cold→ipmitool, ac→snmpset).

_OUTBOUND_OK: Optional[bool] = None


def _can_import(name: str) -> bool:
    try:
        importlib.import_module(name)
        return True
    except Exception:
        return False


def reset_outbound_cache() -> None:
    global _OUTBOUND_OK
    _OUTBOUND_OK = None


def outbound_network_ok(timeout: int = 5) -> bool:
    """True when ``ping -c 1 -W 2 www.baidu.com`` succeeds.

    Lab servers are often firewalled. A failed probe means skip pip/apt.
    """
    global _OUTBOUND_OK
    if _OUTBOUND_OK is not None:
        return _OUTBOUND_OK
    ping = shutil.which("ping")
    if not ping:
        _OUTBOUND_OK = False
        return False
    try:
        proc = subprocess.run(
            [ping, "-c", "1", "-W", "2", OUTBOUND_PROBE_HOST],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=max(3, int(timeout)),
            check=False,
        )
        _OUTBOUND_OK = int(proc.returncode or 0) == 0
    except Exception:
        _OUTBOUND_OK = False
    return _OUTBOUND_OK


def pip_install_argv(pip_name: str) -> List[str]:
    return [
        sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
        "-i", PIP_INDEX_URL, pip_name,
    ]


def _run_install(cmd: Sequence[str], timeout: int, env=None) -> Tuple[bool, str]:
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=max(30, int(timeout)),
            check=False,
            env=env,
        )
    except Exception as exc:
        return False, str(exc)
    if int(proc.returncode or 0) != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        return False, err[-500:] if err else "rc=%s" % proc.returncode
    return True, ""


def _apt_install(pip_name: str, timeout: int = 180) -> Tuple[bool, str]:
    apt_name = APT_PACKAGES.get(pip_name)
    if not apt_name:
        return False, "no apt package mapped for %s" % pip_name
    apt_get = shutil.which("apt-get")
    if not apt_get:
        return False, "apt-get not found"
    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    ok, err = _run_install([apt_get, "install", "-y", apt_name], timeout, env=env)
    if ok:
        return True, ""
    # Package lists may be stale on a newly imaged host.
    upd_ok, upd_err = _run_install([apt_get, "update"], timeout, env=env)
    if not upd_ok:
        return False, err or upd_err
    return _run_install([apt_get, "install", "-y", apt_name], timeout, env=env)


def install_python_package(pip_name: str, timeout: int = 180) -> Tuple[bool, str]:
    """Install one Python package. Skip entirely when outbound ping fails.

    Order: tuna pip, then the matching apt package. Ubuntu 24.04 marks the
    system interpreter externally managed, so pip alone is not enough.
    """
    if not outbound_network_ok():
        return False, "ping %s 不通，跳过联网安装 %s" % (OUTBOUND_PROBE_HOST, pip_name)
    ok, err = _run_install(pip_install_argv(pip_name), timeout)
    if ok:
        importlib.invalidate_caches()
        return True, ""
    apt_ok, apt_err = _apt_install(pip_name, timeout=timeout)
    if apt_ok:
        importlib.invalidate_caches()
        return True, ""
    detail = err or "pip failed"
    if apt_err:
        detail = "%s; apt: %s" % (detail, apt_err)
    return False, detail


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
            _say(
                "[deps] trying: %s -m pip install -i %s %s"
                % (sys.executable, PIP_INDEX_URL, pip_name)
            )
            ok, err = install_python_package(pip_name)
            if ok and _can_import(import_name):
                _say("[deps] installed %s" % pip_name)
                return
            if not ok:
                _say("[deps] install failed: %s" % (err or "unknown"))
            elif not _can_import(import_name):
                _say("[deps] install finished but import %s still failed" % import_name)
        apt_name = APT_PACKAGES.get(pip_name, "")
        hint = "%s -m pip install -i %s %s" % (sys.executable, PIP_INDEX_URL, pip_name)
        if apt_name:
            hint += "  或 apt-get install -y %s" % apt_name
        msg = "缺少 Python 包 %s。请安装: %s" % (import_name, hint)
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
