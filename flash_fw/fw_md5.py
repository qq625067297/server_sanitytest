#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""固件归档识别与 MD5 校验（从 ``flash_fw/flashfw_main.py`` 抽出）。

  - ``_is_fw_archive``：按扩展名判断是否固件归档
  - ``parse_md5_manifest`` / ``_md5_file`` / ``_find_md5_manifests`` / ``verify_fw_md5``：
    校验包内 md5.txt 列出的每个文件

纯 stdlib（hashlib/os/re），无全局状态；controller 侧使用。
"""

from __future__ import annotations

import hashlib
import os
import re

__all__ = [
    "_is_fw_archive",
    "_MD5_LINE_RE",
    "_md5_file",
    "parse_md5_manifest",
    "_find_md5_manifests",
    "md5_required_for_release",
    "verify_fw_md5",
]


def _is_fw_archive(path):
    name = str(path or "").lower()
    return name.endswith((".tar.gz", ".tgz", ".tar", ".zip"))


_MD5_LINE_RE = re.compile(
    r"^(?P<hash>[0-9a-fA-F]{32})(?:\s+\*|\s+)(?P<path>.+?)\s*$"
)


def _md5_file(path):
    digest = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_md5_manifest(text):
    """Parse md5sum-style lines: ``<32 hex>  <relative path>``."""
    rows = []
    for lineno, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _MD5_LINE_RE.match(line)
        if not match:
            raise ValueError(
                "md5.txt line %s is not '<md5> <path>': %s" % (lineno, raw.rstrip())
            )
        rel = match.group("path").strip().replace("\\", "/")
        if rel.startswith("./"):
            rel = rel[2:]
        rows.append((match.group("hash").lower(), rel, lineno))
    return rows


def _find_md5_manifests(root):
    """Shallowest md5.txt files under the extracted package."""
    root = os.path.abspath(root)
    found = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if name.lower() == "md5.txt":
                found.append(os.path.join(dirpath, name))
    if not found:
        return []
    found.sort(key=lambda p: (p.count(os.sep), p))
    depth = found[0].count(os.sep)
    return [p for p in found if p.count(os.sep) == depth]


def md5_required_for_release(release):
    """Release packages must carry md5.txt. Debug packages may omit it."""
    return str(release or "").strip().lower() != "debug"


def verify_fw_md5(logger, extract_dir, required=True):
    """Check every file listed in the package md5.txt.

    Layout differs by platform; the manifest paths are relative to the
    directory that contains md5.txt. A missing manifest fails when
    ``required``. Debug packages pass ``required=False``: warn and skip.
    When md5.txt is present, every listed file is still checked.
    """
    manifests = _find_md5_manifests(extract_dir)
    if not manifests:
        if required:
            raise RuntimeError(
                "firmware package missing md5.txt under %s" % extract_dir
            )
        logger.warning("[fw-md5] no md5.txt under %s; skip check", extract_dir)
        return
    for manifest in manifests:
        base = os.path.abspath(os.path.dirname(manifest))
        logger.info("[fw-md5] verify %s", manifest)
        with open(manifest, "r", encoding="utf-8", errors="replace") as fh:
            rows = parse_md5_manifest(fh.read())
        if not rows:
            raise RuntimeError("md5.txt is empty: %s" % manifest)
        bad = []
        for digest, rel, lineno in rows:
            parts = [p for p in rel.split("/") if p not in ("", ".")]
            if not parts or any(p == ".." for p in parts) or rel.startswith("/"):
                bad.append("line %s path is not inside the package: %s" % (lineno, rel))
                continue
            path = os.path.abspath(os.path.normpath(os.path.join(base, *parts)))
            if os.path.commonpath([base, path]) != base:
                bad.append("line %s path escapes the package: %s" % (lineno, rel))
                continue
            if not os.path.isfile(path):
                bad.append("missing %s" % rel)
                continue
            got = _md5_file(path)
            if got != digest:
                bad.append("mismatch %s expect=%s got=%s" % (rel, digest, got))
            else:
                logger.info("[fw-md5] ok %s", rel)
        if bad:
            raise RuntimeError(
                "firmware md5 check failed (%s):\n%s" % (manifest, "\n".join(bad))
            )
        logger.info("[fw-md5] %s file(s) match %s", len(rows), manifest)
