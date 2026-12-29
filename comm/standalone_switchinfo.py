# -*- coding: utf-8 -*-
"""Standalone entry switchinfo: collect before the test, compare after.

Workflow sets ``WORKFLOW_RUN_DIR`` and already collects a baseline, then
compares after each step. Standalone runs do both sides themselves.
"""
from __future__ import annotations

import os
import shutil
from typing import Optional

from comm.logger import WORKFLOW_RUN_DIR_ENV, get_log_dir


def in_workflow() -> bool:
    return bool((os.environ.get(WORKFLOW_RUN_DIR_ENV) or "").strip())


def wake_pcie_links(logger, host=None, username=None, password=None, *, local=False) -> None:
    """Bring idle GPU links out of Gen1 before judging speed."""
    cmd = (
        "command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1; "
        "command -v rocm-smi >/dev/null 2>&1 && rocm-smi -i >/dev/null 2>&1; true"
    )
    try:
        if local:
            import subprocess
            subprocess.run(cmd, shell=True, timeout=30, check=False)
            return
        from comm.ssh_ops import remotecmd
        remotecmd(cmd, logger, host, username, password, timeout=30, quiet=True)
    except Exception as e:
        logger.warning("唤醒 PCIe 链路失败(继续采集): %s", e)


def _reject_unusable(logger, path: str) -> Optional[str]:
    from comm.switchinfo_links import snapshot_file_health_reasons

    reasons = snapshot_file_health_reasons(path)
    if not reasons:
        return None
    for msg in reasons:
        logger.error("switchinfo: %s", msg)
    return reasons[0]


class StandaloneSwitchinfo:
    """Collect a healthy snapshot before a standalone test, then compare."""

    def __init__(self, logger, host, username, password, *, local=False, vendor=None):
        self.logger = logger
        self.host = host
        self.username = username
        self.password = password
        self.local = bool(local)
        self.vendor = vendor
        self.active = False
        self.std_path = ""

    def start(self) -> None:
        if in_workflow():
            self.logger.info("workflow 已接管 switchinfo 检查，本入口不再单独采集")
            return
        log_dir = get_log_dir(self.logger) or ""
        if not log_dir:
            self.logger.error("单跑 switchinfo: 没有当次日志目录，停止测试")
            raise SystemExit(1)
        self.std_path = os.path.join(log_dir, "switchinfo_std.json")
        self.logger.info("单跑：测试前收集 switchinfo")
        from comm.run_snapshots import (
            clear_local_leftover_snapshots, clear_remote_leftover_snapshots,
        )
        if self.local:
            clear_local_leftover_snapshots(self.logger)
        elif self.host and self.username and self.password is not None:
            clear_remote_leftover_snapshots(
                self.logger, self.host, self.username, self.password,
            )
        wake_pcie_links(
            self.logger, self.host, self.username, self.password, local=self.local,
        )
        if self.local:
            rc = self._collect_local(self.std_path)
        else:
            if not (self.host and self.username and self.password is not None):
                self.logger.error("单跑 switchinfo: 缺少 DUT 账号，停止测试")
                raise SystemExit(1)
            rc = self._collect_remote(self.std_path)
        if rc != 0 or not os.path.isfile(self.std_path):
            self.logger.error("开测前 switchinfo 收集失败，停止测试 (rc=%s)", rc)
            raise SystemExit(1)
        bad = _reject_unusable(self.logger, self.std_path)
        if bad:
            self.logger.error("开测前 switchinfo 发现设备在树上但不可用，停止测试: %s", bad)
            raise SystemExit(1)
        self.active = True
        self.logger.info("开测前 switchinfo 已保存: %s", self.std_path)

    def finish(self) -> int:
        if not self.active:
            return 0
        self.logger.info("单跑：测试后收集 switchinfo 并与测试前对比")
        wake_pcie_links(
            self.logger, self.host, self.username, self.password, local=self.local,
        )
        log_dir = get_log_dir(self.logger) or os.path.dirname(self.std_path)
        after = os.path.join(log_dir, "switchinfo_after.json")
        if self.local:
            rc = self._compare_local(after)
        else:
            rc = self._compare_remote(after)
        if rc == 0 and not os.path.isfile(after):
            self.logger.error("测试后 switchinfo 快照缺失，停止测试")
            return 1
        if os.path.isfile(after):
            bad = _reject_unusable(self.logger, after)
            if bad:
                self.logger.error("测试后 switchinfo 发现设备在树上但不可用: %s", bad)
                return 1
        if rc != 0:
            self.logger.error("测试后 switchinfo 与测试前不一致或检查失败 (rc=%s)", rc)
            return rc if isinstance(rc, int) and rc else 1
        self.logger.info("测试后 switchinfo 与测试前一致")
        return 0

    def _collect_remote(self, std_path: str) -> int:
        from stress.reboottest.runner import run_switchinfo_check

        ret, saved, _diff, _ok = run_switchinfo_check(
            self.logger, self.host, self.username, self.password,
            "switchinfo_std.json", 0,
            vendor=self.vendor,
            download_local_path=std_path,
            display_name="standalone switchinfo collect",
            baseline_compare=False,
        )
        if not saved:
            return 1
        return int(ret) if isinstance(ret, int) else 1

    def _compare_remote(self, after_path: str) -> int:
        from stress.reboottest.runner import (
            _push_local_switchinfo_baseline,
            run_switchinfo_check,
        )

        if not _push_local_switchinfo_baseline(
            self.logger, self.host, self.username, self.password, self.std_path,
        ):
            self.logger.error("测试后对比前推送 switchinfo_std.json 失败")
            return 1
        ret, _saved, _diff, compare_ok = run_switchinfo_check(
            self.logger, self.host, self.username, self.password,
            "switchinfo_after.json", 1,
            vendor=self.vendor,
            download_local_path=after_path,
            display_name="standalone switchinfo compare",
            baseline_compare=True,
            drop_identical=False,
        )
        if ret != 0 or not compare_ok:
            return int(ret) if isinstance(ret, int) and ret else 1
        return 0

    def _collect_local(self, std_path: str) -> int:
        from comm.switchinfo import local_get_check_switchinfo

        rc = local_get_check_switchinfo(
            self.logger, vendor=self.vendor or "205e",
            save_file="switchinfo_std.json", check_info=0,
            ignore_gpu_link_speed=1,
        )
        src = "/home/switchinfo_std.json"
        if rc == 0 and os.path.isfile(src):
            shutil.copy2(src, std_path)
        return int(rc) if isinstance(rc, int) else 1

    def _compare_local(self, after_path: str) -> int:
        from comm.switchinfo import compare_switchinfo_files, local_get_check_switchinfo

        shutil.copy2(self.std_path, "/home/switchinfo_std.json")
        rc = local_get_check_switchinfo(
            self.logger, vendor=self.vendor or "205e",
            save_file="switchinfo_after.json", check_info=1,
            ignore_gpu_link_speed=1,
        )
        src = "/home/switchinfo_after.json"
        if os.path.isfile(src):
            shutil.copy2(src, after_path)
        if rc != 0:
            return int(rc) if isinstance(rc, int) else 1
        if not os.path.isfile(after_path):
            return 1
        # Same default as remote switchinfo: GPU idle Gen1 is not a speed fault.
        status, _keys = compare_switchinfo_files(
            self.std_path, after_path, ignore_gpu_link_speed=True,
        )
        return 0 if status == "IDENTICAL" else 1


def run_with_switchinfo(gate, body):
    """Run ``body`` after switchinfo start, and always compare afterwards.

    ``body`` returns an exit code. ``sys.exit`` inside ``body`` still runs the
    after-test compare, and a failed compare replaces a zero exit code.
    """
    gate.start()
    code = 1
    try:
        code = body()
        if code is None:
            code = 0
        code = int(code)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    finally:
        post = gate.finish()
        if post and code == 0:
            code = post
    return code


class standalone_switchinfo_guard:
    """``with`` wrapper. ``sys.exit(0)`` still runs the after-test compare."""

    def __init__(self, logger, host=None, username=None, password=None, *, local=False, vendor=None):
        self._gate = StandaloneSwitchinfo(
            logger, host, username, password, local=local, vendor=vendor,
        )

    def __enter__(self):
        self._gate.start()
        return self._gate

    def __exit__(self, exc_type, exc, tb):
        post_rc = self._gate.finish()
        if not post_rc:
            return False
        if exc_type is None:
            raise SystemExit(post_rc)
        if exc_type is SystemExit and exc.code in (0, None):
            raise SystemExit(post_rc)
        return False
