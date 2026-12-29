# -*- coding: utf-8 -*-
"""Leftover identity snapshots under /home.

A new standalone run clears these before collecting. Workflow runs keep the
this-run copies and upload them again after the clear.
"""
from __future__ import annotations

import os
from typing import List, Optional

LEFTOVER_SNAPSHOTS = (
    "/home/port_bdf.json",
    "/home/uart_map.json",
    "/home/switch_inventory.json",
)


def clear_local_leftover_snapshots(logger=None) -> List[str]:
    removed: List[str] = []
    for path in LEFTOVER_SNAPSHOTS:
        if not os.path.isfile(path):
            continue
        try:
            os.remove(path)
            removed.append(path)
        except OSError as e:
            if logger:
                logger.warning("clear leftover snapshot %s failed: %s", path, e)
    if logger and removed:
        logger.info("cleared leftover snapshots: %s", ", ".join(removed))
    return removed


def clear_remote_leftover_snapshots(logger, host, username, password) -> None:
    from comm.ssh_ops import remotecmd

    cmd = "rm -f " + " ".join(LEFTOVER_SNAPSHOTS)
    rc = remotecmd(cmd, logger, host, username, password, timeout=30, quiet=True)
    if rc != 0:
        raise RuntimeError(
            "clear DUT leftover snapshots failed on %s rc=%s" % (host, rc)
        )
    left = " ; ".join(
        "test ! -e %s" % path for path in LEFTOVER_SNAPSHOTS
    )
    rc = remotecmd(left, logger, host, username, password, timeout=30, quiet=True)
    if rc != 0:
        raise RuntimeError(
            "DUT leftover snapshots still present on %s" % host
        )
    if logger:
        logger.info("cleared DUT leftover snapshots on %s", host)


def workflow_run_dir() -> Optional[str]:
    path = (os.environ.get("WORKFLOW_RUN_DIR") or "").strip()
    return path or None
