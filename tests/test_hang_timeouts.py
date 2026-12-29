# -*- coding: utf-8 -*-
"""Hung local commands and workflow steps must return instead of waiting forever."""
import os
import subprocess
import sys
import tempfile
import time
import unittest

from comm.proc_timeout import run_bounded, wait_streaming
from comm.workflow import normalize_workflow_steps


class HangTimeoutTest(unittest.TestCase):
    def test_run_bounded_returns_124(self):
        started = time.time()
        rc = run_bounded([sys.executable, "-c", "import time; time.sleep(30)"], 1)
        self.assertEqual(rc, 124)
        self.assertLess(time.time() - started, 8)

    def test_streaming_wait_kills_silent_child(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
        )
        started = time.time()
        rc = wait_streaming(proc, 1)
        self.assertEqual(rc, 124)
        self.assertLess(time.time() - started, 8)
        self.assertIsNotNone(proc.poll())

    def test_workflow_keeps_timeout_s(self):
        steps = normalize_workflow_steps({
            "timeout_s": 30,
            "steps": [
                {"entry": "gpu_perf_main", "timeout_s": 12},
                "nvme_perf_main",
            ],
        })
        by_entry = {step["entry"]: step for step in steps}
        self.assertEqual(by_entry["gpu_perf_main"]["timeout_s"], 12)
        self.assertEqual(by_entry["nvme_perf_main"]["timeout_s"], 30)

    def test_workflow_rejects_bad_timeout(self):
        with self.assertRaises(ValueError):
            normalize_workflow_steps({"steps": [{"entry": "gpu_perf_main", "timeout_s": 0}]})

    def test_callcmd_timeout_kills_child(self):
        import logging
        from comm.ssh_ops import callcmd
        started = time.time()
        ok, msg = callcmd(logging.getLogger("hang"), "sleep 30", timeout=1, retry=1)
        self.assertFalse(ok)
        self.assertEqual(msg, "timeout")
        self.assertLess(time.time() - started, 5)

    def test_reboot_callcmd_timeout_returns(self):
        from stress.reboottest.utils import callcmd
        started = time.time()
        ok, msg = callcmd("sleep 30", timeout=1)
        self.assertFalse(ok)
        self.assertIn("timeout", str(msg))
        self.assertLess(time.time() - started, 5)

    def test_switchinfo_config_read_times_out(self):
        from comm.switchinfo import _read_config_bytes_timed
        tmp = tempfile.mkdtemp()
        fifo = os.path.join(tmp, "config")
        os.mkfifo(fifo)
        started = time.time()
        with self.assertRaises(TimeoutError):
            _read_config_bytes_timed(fifo, 16, timeout_s=1.0)
        self.assertLess(time.time() - started, 5.0)


if __name__ == "__main__":
    unittest.main()
