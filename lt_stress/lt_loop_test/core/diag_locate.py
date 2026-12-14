#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""diagnostics 二进制定位与解压（从 ``core/switch_diag.py`` 抽出）。

``find_diagnostics`` 定位顺序：显式路径 → DIAGNOSTICS_BIN/DIAG_HOME →
/home/<pkg> → 内置 .cache/zip → comm.tool_resolve → /home/diagnostics*。

本模块与原文件位于同一目录（``core/``），故 ``Path(__file__).resolve().parents[N]``
的层级不变（DUT / reboot 两套布局都成立）。
"""

from __future__ import annotations

import os
import sys
import zipfile
from pathlib import Path
from typing import List, Optional

__all__ = [
    "_package_dir",
    "_shared_diag_zips",
    "_default_diag_zip_candidates",
    "_extract_diagnostics_zip",
    "ensure_default_diagnostics",
    "_import_diag_resolve",
    "find_diagnostics",
]


def _package_dir() -> Path:
    """lt_loop_test/ directory (parent of core/)."""
    return Path(__file__).resolve().parent.parent


def _shared_diag_zips() -> List[Path]:
    """Zip from comm/tools, same lookup as mixed_stress / multi_stress."""
    try:
        from lt_stress.diag_resolve import diagnostics_zip_candidates
        return list(diagnostics_zip_candidates())
    except Exception:
        pass
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        from diag_resolve import diagnostics_zip_candidates  # type: ignore
        return list(diagnostics_zip_candidates())
    except Exception:
        pass
    reboot = Path(__file__).resolve().parents[3]
    if str(reboot) not in sys.path:
        sys.path.insert(0, str(reboot))
    from lt_stress.diag_resolve import diagnostics_zip_candidates
    return list(diagnostics_zip_candidates())


def _default_diag_zip_candidates() -> List[Path]:
    try:
        return _shared_diag_zips()
    except Exception:
        return []


def _extract_diagnostics_zip(zip_path: Path, extract_base: Path) -> Path:
    """Extract zip once; return path to diagnostics executable."""
    zip_path = zip_path.expanduser().resolve()
    if not zip_path.is_file():
        raise FileNotFoundError("diagnostics zip not found: %s" % zip_path)
    extract_base.mkdir(parents=True, exist_ok=True)

    root_dir: Optional[Path] = None
    with zipfile.ZipFile(zip_path, "r") as zf:
        top_levels: List[str] = []
        for name in zf.namelist():
            if not name or name.endswith("/"):
                continue
            top = name.split("/", 1)[0]
            if top and top not in top_levels:
                top_levels.append(top)
        if len(top_levels) == 1:
            root_dir = extract_base / top_levels[0]
        if root_dir is None or not (root_dir / "diagnostics").is_file():
            zf.extractall(extract_base)

    if root_dir is None:
        entries = [d for d in extract_base.iterdir() if d.is_dir()]
        if len(entries) == 1:
            root_dir = entries[0]
        else:
            # prefer dir matching zip stem
            stem = zip_path.stem
            for d in entries:
                if d.name == stem:
                    root_dir = d
                    break
    if root_dir is None:
        raise RuntimeError("无法定位 diagnostics 解压目录: %s" % extract_base)

    diagnostics = root_dir / "diagnostics"
    if not diagnostics.is_file():
        hits = sorted(root_dir.rglob("diagnostics"))
        if not hits:
            raise RuntimeError("解压后未找到 diagnostics: %s" % root_dir)
        diagnostics = hits[0]
    try:
        mode = diagnostics.stat().st_mode
        if (mode & 0o111) == 0:
            os.chmod(diagnostics, mode | 0o111)
    except Exception:
        pass
    return diagnostics.resolve()


def ensure_default_diagnostics() -> Path:
    """Extract the shared comm/tools zip when DIAG_HOME is not set."""
    zips = [z for z in _default_diag_zip_candidates() if z.is_file()]
    if not zips:
        raise FileNotFoundError(
            "未找到 diagnostics zip。请把包放到 comm/tools/，"
            "包名写在 comm/config/lab_config.yaml 的 diagnostics_tools"
        )
    z = zips[0]
    cache = _package_dir() / ".cache" / "diagnostics_tool" / z.stem
    if cache.is_dir():
        for p in sorted(cache.glob("*/diagnostics")):
            if p.is_file() and os.access(p, os.X_OK):
                return p.resolve()
        for p in sorted(cache.rglob("diagnostics")):
            if p.is_file() and os.access(p, os.X_OK):
                return p.resolve()
    try:
        return _extract_diagnostics_zip(z, cache)
    except Exception as e:
        raise FileNotFoundError(
            "默认 diagnostics zip 解压失败: %s (%s)" % (z.name, e)
        )


def _import_diag_resolve():
    """lt_stress.diag_resolve — works on reboot tree or DUT upload layout."""
    try:
        from lt_stress.diag_resolve import as_diag_bin, from_env_or_home  # type: ignore
        return as_diag_bin, from_env_or_home
    except Exception:
        pass
    # DUT: /home/lt_stress/lt_loop_test/core → parents[2]=/home/lt_stress
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        from diag_resolve import as_diag_bin, from_env_or_home  # type: ignore
        return as_diag_bin, from_env_or_home
    except Exception:
        pass
    # reboot: …/lt_stress/lt_loop_test/core → parents[3]=reboot
    reboot = Path(__file__).resolve().parents[3]
    if str(reboot) not in sys.path:
        sys.path.insert(0, str(reboot))
    from lt_stress.diag_resolve import as_diag_bin, from_env_or_home
    return as_diag_bin, from_env_or_home


def find_diagnostics(explicit: str = "") -> Path:
    """Locate diagnostics binary.

    Accepts absolute path to the binary, package dir, short name
    (``diagnostics`` / ``diagnostics_release_…``), or empty (auto search).
    Bare ``diagnostics`` is treated as auto (never cwd-relative).
    Order: explicit path → DIAGNOSTICS_BIN/DIAG_HOME → /home/<pkg> →
    bundled .cache/zip → tool_resolve → /home/diagnostics* glob.
    """
    as_diag_bin, from_env_or_home = _import_diag_resolve()
    text = (explicit or "").strip()
    if text in (".", "diagnostics"):
        text = ""

    if text and (os.sep in text or text.startswith("~") or text.startswith(".")):
        hit = as_diag_bin(Path(text))
        if hit:
            return hit
        raise FileNotFoundError("diagnostics not found: %s" % text)

    hit = from_env_or_home()
    if hit:
        return hit

    if text:
        for cand in (
            Path("/home") / text / "diagnostics",
            Path("/home") / text,
            Path("/opt") / text / "diagnostics",
            Path("/opt") / text,
        ):
            hit = as_diag_bin(cand)
            if hit:
                return hit

    try:
        return ensure_default_diagnostics()
    except FileNotFoundError:
        pass

    try:
        root = Path(__file__).resolve().parents[3]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from comm.tool_resolve import resolve_diagnostics
        rr = resolve_diagnostics(text or "diagnostics")
        hit = as_diag_bin(Path(rr.binary))
        if hit:
            return hit
    except Exception:
        pass

    # from_env_or_home already scanned installs; re-raise clearly
    raise FileNotFoundError(
        "未找到 diagnostics；请设 DIAG_HOME=/home/<pkg> 或 --diagnostics /path/to/diagnostics，"
        "或把 zip 放到 comm/tools/ 并在 lab_config.yaml 的 diagnostics_tools 写包名"
    )
