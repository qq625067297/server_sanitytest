"""Shared DUT deploy/run/pull plumbing for feature remote_runner modules.

``gpu_perf`` / ``net_perf`` / ``switch_stress`` / ``lt_stress`` each deploy a
script bundle to the DUT and pull only **this-run** logs back. The sshpass /
scp argv, run stamp, this-run summary lookup and tar-pull used to be copied per
feature; keep the one implementation here so the SSH plumbing is fixed once.

Only controller-side code imports this (the DUT runs the suite scripts), so the
existing ``comm.*`` layout is always available.
"""
from __future__ import annotations

import glob
import os
import shlex
import subprocess
import time


def ssh_base(host, user, password):
    """Argv prefix for one-shot ``sshpass … ssh user@host`` commands."""
    return [
        "sshpass", "-p", str(password),
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "%s@%s" % (user, host),
    ]


def scp(host, user, password, local, remote):
    """Copy a local file to ``remote`` on the DUT; raise on failure."""
    cmd = [
        "sshpass", "-p", str(password),
        "scp",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        local, "%s@%s:%s" % (user, host, remote),
    ]
    p = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if p.returncode != 0:
        raise RuntimeError(
            "scp %s -> %s failed: %s" % (local, remote, (p.stderr or "")[:300])
        )


def run_stamp() -> str:
    """``YYYYMMDDHHMMSS`` for this run; falls back if comm.logger is unavailable."""
    try:
        from comm.logger import run_stamp as _rs
        return _rs()
    except Exception:
        return time.strftime("%Y%m%d%H%M%S")


def find_this_run_summary(search_roots):
    """Resolve ``summary.json`` under **this-run** roots only (no global mtime pick).

    Order: exact file → ``root/summary.json`` → ``root/*/summary.json``
    (lexicographic last stamp name). Never ``ls -1dt`` across history.
    """
    for root in search_roots or []:
        if not root:
            continue
        if os.path.isfile(root) and root.endswith("summary.json"):
            return root
        if not os.path.isdir(root):
            continue
        direct = os.path.join(root, "summary.json")
        if os.path.isfile(direct):
            return direct
        nested = sorted(glob.glob(os.path.join(root, "*", "summary.json")))
        if nested:
            return nested[-1]
        deeper = sorted(glob.glob(os.path.join(root, "*", "*", "summary.json")))
        if deeper:
            return deeper[-1]
    return None


def pull_tar(ssh, remote_path, dest, timeout=300):
    """Stream ``tar -C remote_path -cf - .`` over ssh and extract into ``dest``.

    ``ssh`` is the prefix from :func:`ssh_base`. Returns ``True`` when ``dest``
    ends up non-empty. This is the only supported pull path (no ``ls -1dt``).
    """
    if not remote_path:
        return False
    os.makedirs(dest, exist_ok=True)
    tar = subprocess.Popen(
        ssh + ["tar -C %s -cf - ." % shlex.quote(remote_path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    local = subprocess.run(
        ["tar", "-C", dest, "-xf", "-"],
        stdin=tar.stdout, capture_output=True, check=False,
    )
    if tar.stdout:
        tar.stdout.close()
    tar.wait(timeout=timeout)
    return local.returncode == 0 and any(os.scandir(dest))
