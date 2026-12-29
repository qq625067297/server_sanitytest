#!/usr/bin/env python3
"""Shared diagnostics locate for lt_loop / mixed_stress / multi_stress.

Order: explicit path → DIAGNOSTICS_BIN / DIAG_HOME → /home|/opt|/root/diagnostics*.
Zip extract stays in each suite (layout differs); call ``from_env_or_home`` first.

The zip itself is not copied next to each suite. It lives in ``comm/tools/``,
and the package name lives in ``comm/config/lab_config.yaml`` ``diagnostics_tools``.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Iterable, List, Optional, Tuple


def normalize_diag_home(path: str) -> str:
    """Package dir; accept …/diagnostics binary path too."""
    home = (path or "").strip().rstrip("/")
    if not home:
        return ""
    if home.endswith("/diagnostics") or os.path.basename(home) == "diagnostics":
        home = os.path.dirname(home)
    return home


def as_diag_bin(path: Path) -> Optional[Path]:
    """Return executable diagnostics binary if path is package dir or binary."""
    path = path.expanduser()
    try:
        if path.is_dir():
            cand = path / "diagnostics"
            if cand.is_file() and os.access(cand, os.X_OK):
                return cand.resolve()
            return None
        if path.is_file() and os.access(path, os.X_OK):
            # Prefer real binary named diagnostics; allow any executable path
            return path.resolve()
    except OSError:
        return None
    return None


def env_diag_candidates() -> List[Path]:
    out: List[Path] = []
    for key in ("DIAGNOSTICS_BIN", "DIAG_HOME"):
        env = (os.environ.get(key) or "").strip()
        if env:
            out.append(Path(env))
    return out


def _diag_pkg_score(path: Path) -> int:
    """Higher is better. Prefer diagnostics_release_* with a newer date."""
    hit = as_diag_bin(path)
    if not hit:
        return -1
    pkg = hit.parent
    name = pkg.name
    if "diagnostics" not in name:
        return -1
    date = 0
    for i in range(len(name) - 7):
        chunk = name[i:i + 8]
        if chunk.isdigit() and chunk.startswith("20"):
            date = int(chunk)
            break
    score = date
    if name.startswith("diagnostics_release"):
        score += 10_000_000
    if str(pkg).startswith("/home/"):
        score += 1_000_000
    return score


def installed_diag_candidates() -> Iterable[Path]:
    found: List[Path] = []
    for root in (Path("/home"), Path("/opt"), Path("/root")):
        if not root.is_dir():
            continue
        try:
            found.extend(root.glob("diagnostics*/diagnostics"))
        except OSError:
            continue
    found.sort(key=_diag_pkg_score, reverse=True)
    for path in found:
        yield path


def from_env_or_home(log=None) -> Optional[Path]:
    """Locate diagnostics via env or common install paths. None if not found."""
    for cand in env_diag_candidates():
        hit = as_diag_bin(cand)
        if hit:
            if log:
                log("diagnostics from env: %s", hit)
            return hit
    best = None
    best_score = -1
    for cand in installed_diag_candidates():
        hit = as_diag_bin(cand)
        if not hit:
            continue
        score = _diag_pkg_score(hit)
        if score > best_score:
            best = hit
            best_score = score
    if best and log:
        log("diagnostics from install: %s", best)
    return best


def package_and_bin(path: Path) -> Optional[Tuple[Path, Path]]:
    """Return (package_dir, binary) if usable."""
    hit = as_diag_bin(path)
    if not hit:
        return None
    return hit.parent, hit


def _comm_tools_dirs() -> List[Path]:
    """Directories that may hold the shared diagnostics zip."""
    here = Path(__file__).resolve()
    out: List[Path] = []
    seen = set()
    for base in list(here.parents)[:6]:
        cand = base / "comm" / "tools"
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        if cand.is_dir():
            out.append(cand)
    return out


def _configured_diagnostics_name() -> str:
    """Package name from lab_config, else newest zip stem in comm/tools."""
    try:
        root = Path(__file__).resolve().parent.parent
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from comm.config_loader import get_diagnostics_tools
        return str(get_diagnostics_tools() or "").strip()
    except Exception:
        return ""


def diagnostics_zip_candidates() -> List[Path]:
    """The one diagnostics zip the suites should use.

    lab_config ``diagnostics_tools`` selects ``comm/tools/<name>.zip``.
    When that name is set, an older zip in the same directory is not used.
    """
    dirs = _comm_tools_dirs()
    name = _configured_diagnostics_name()
    if name.lower().endswith(".zip"):
        name = name[:-4]
    if name:
        for d in dirs:
            hit = d / ("%s.zip" % name)
            if hit.is_file():
                return [hit.resolve()]
        return []
    found: List[Path] = []
    seen = set()
    for d in dirs:
        for z in sorted(d.glob("diagnostics_*.zip"), key=lambda p: p.name, reverse=True):
            key = str(z.resolve())
            if key in seen:
                continue
            seen.add(key)
            found.append(z.resolve())
            return found
    return found


def diag_env_exports(diag_home: str) -> Tuple[str, str]:
    """Return (DIAG_HOME, DIAGNOSTICS_BIN) strings for remote env."""
    home = normalize_diag_home(diag_home)
    if not home:
        return "", ""
    return home, "%s/diagnostics" % home
