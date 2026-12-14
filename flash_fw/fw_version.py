# -*- coding: utf-8 -*-
"""固件镜像内嵌版本号的读取/解析（纯函数，无远端副作用）。

已从 flashfw_main 抽出；原文件再导出，调用点不变。
- all_image.bin = header + spl + fw_image，ASCII 版本号位于 0x1000。
- fw_image.bin 版本 banner 位于文件头（偏移 0）。
"""

from __future__ import annotations

import os
import re

__all__ = [
    "IMAGE_VERSION_OFFSET",
    "IMAGE_VERSION_MAX_LEN",
    "_image_version_offset",
    "_parse_version_bytes",
    "_read_version_from_image_local",
    "_extract_expected_version",
    "_image_basename",
]

# all_image.bin = header + spl + fw_image; ASCII FW version at 0x1000.
# fw_image.bin version banner is at file start (offset 0).
IMAGE_VERSION_OFFSET = 0x1000
IMAGE_VERSION_MAX_LEN = 64


def _image_version_offset(image_path):
    """Offset of ASCII version banner: fw_image@0, all_image@0x1000."""
    base = os.path.basename(str(image_path or "")).lower()
    if "all_image" in base:
        return IMAGE_VERSION_OFFSET
    if "fw_image" in base or base == "fw.bin":
        return 0
    return IMAGE_VERSION_OFFSET


def _parse_version_bytes(raw):
    """Decode null-terminated printable version from image header bytes.

    Prefer dotted FW like 01.00.53.71 even when header is
    'yunduv.01.00.53.71.c1a83.261014'. Return None for noise/whitespace.
    """
    if not raw:
        return None
    text = raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
    text = "".join(ch for ch in text if ch.isprintable()).strip()
    if not text:
        return None
    m = re.search(r"(\d+\.\d+\.\d+\.\d+)", text)
    if m:
        return m.group(1)
    return None


def _read_version_from_image_local(image_path):
    path = str(image_path or "")
    if not path or not os.path.isfile(path):
        return None
    offset = _image_version_offset(path)
    with open(path, "rb") as f:
        f.seek(offset)
        return _parse_version_bytes(f.read(IMAGE_VERSION_MAX_LEN))


def _extract_expected_version(filename_noext, release='debug'):
    """Fallback when image header cannot be read: parse from filename."""
    filename_noext = str(filename_noext or '').strip()
    if release == 'release':
        parts = filename_noext.split('-')
        if len(parts) > 1:
            return parts[1]
        return filename_noext
    # Prefer dotted version embedded in name, e.g. lenovo_sw0_01.00.54.31
    m = re.search(r"(\d+\.\d+\.\d+\.\d+)", filename_noext)
    if m:
        return m.group(1)
    tokens = filename_noext.split('.')
    return tokens[-1] if tokens else filename_noext


def _image_basename(image_path):
    base = os.path.basename(str(image_path))
    for ext in ('.tar.gz', '.bin', '.zip'):
        if base.endswith(ext):
            base = base[:-len(ext)]
            break
    return base
