# -*- coding: utf-8 -*-
"""固件镜像发现与 cfg 配置选择（all_image*.bin 过滤）。

从 ``flash_fw/flashfw_main.py`` 抽出的一组纯函数（仅依赖标准库 ``os`` / ``re``）。
``flashfw_main`` 以 ``from ... import *`` 再导出这些名字，既有调用点保持不变。

本模块仅在 controller 端（编译/上传固件）使用，不随 ``flash_fw.py`` 上传到 DUT。
"""
from __future__ import annotations

import os
import re

__all__ = [
    "get_all_image",
    "_CFG_TOKEN_RE",
    "_normalize_cfg",
    "_cfg_ids_in_path",
    "_select_fw_images",
]


def get_all_image(dirpath='output'):
    all_image_list = []
    for dir, _, filename in os.walk(dirpath):
        if isinstance(filename, list):
            for file in filename:
                if 'all_image' in file and file.endswith('.bin') and 'encrypt' not in file:
                    all_image_list.append(os.path.join(dir, file))
        else:
            if 'all_image' in filename and filename.endswith('.bin') and 'encrypt' not in filename:
                all_image_list.append(os.path.join(dir, file))
    return all_image_list


# Match cfgN in path or filename (new: .../cfg1_xxx/...; old: all_image_sw0_cfg2.bin).
# N is unbounded so future products can have cfg3+.
_CFG_TOKEN_RE = re.compile(r"(?:^|[/_\-])cfg(\d+)(?:[/_\-]|$)", re.I)


def _normalize_cfg(cfg, default="cfg1"):
    """Accept cfgN or bare digits (e.g. 1 → cfg1); default cfg1."""
    text = str(cfg or default).strip().lower()
    if not text:
        return default
    m = re.match(r"^cfg(\d+)$", text)
    if m:
        return "cfg%s" % int(m.group(1))
    if text.isdigit():
        return "cfg%s" % int(text)
    return default


def _cfg_ids_in_path(path):
    """Return set of cfg indices found in full path or basename."""
    return {int(m.group(1)) for m in _CFG_TOKEN_RE.finditer(str(path or ""))}


def _select_fw_images(logger, images, cfg="cfg1"):
    """Pick all_image*.bin by --cfg; compatible with new/old layouts.

    - Exactly one ``all_image*.bin`` (unified multi-cfg / single-cfg) → keep it;
      ignore path tokens and ``--cfg`` (后续 multi-config 只发一个 all_image).
    - Only one cfg (or no cfg token) among paths → keep all images (no cfg filter).
    - Multiple cfgs (cfg0/cfg1/cfg2/…) → keep images matching --cfg (default cfg1).
    - encrypt skipped.
    """
    images = [
        f for f in (images or [])
        if f and "encrypt" not in os.path.basename(f)
    ]
    if not images:
        return []
    # Unified multi-cfg package: one all_image.bin at package root (see screenshot).
    if len(images) == 1:
        logger.info(
            "[flash] single all_image (unified multi-cfg or single); keep %s",
            images[0],
        )
        return images
    cfgs_seen = set()
    for f in images:
        cfgs_seen |= _cfg_ids_in_path(f)
    if len(cfgs_seen) <= 1:
        logger.info(
            "[flash] cfg layout: single/none (seen=%s); keep %s image(s)",
            sorted(cfgs_seen) if cfgs_seen else [], len(images),
        )
        return images
    want = _normalize_cfg(cfg)
    want_n = int(want[3:])  # strip "cfg"
    filtered = [f for f in images if want_n in _cfg_ids_in_path(f)]
    if not filtered:
        logger.warning(
            "[flash] multi-cfg %s but no image for %s; keep all %s",
            sorted(cfgs_seen), want, len(images),
        )
        return images
    logger.info(
        "[flash] multi-cfg %s → select %s → %s image(s)",
        sorted(cfgs_seen), want, len(filtered),
    )
    for f in filtered:
        logger.info("[flash]   keep: %s", f)
    return filtered
