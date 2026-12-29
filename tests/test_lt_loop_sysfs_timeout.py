# -*- coding: utf-8 -*-
"""lt_loop sysfs 写入必须超时返回，不能在内核阻塞时死等。"""

import os
import tempfile
import time
import unittest

from lt_stress.lt_loop_test.core.pcie_device import PCIeDevice
from lt_stress.lt_loop_test.core.pcie_types import sysfs_read_bytes_timed


class LtLoopSysfsTimeoutTest(unittest.TestCase):
    def test_blocked_sysfs_write_times_out(self):
        tmp = tempfile.mkdtemp()
        fifo = os.path.join(tmp, "blocked_sysfs")
        os.mkfifo(fifo)
        started = time.time()
        with self.assertRaises(TimeoutError):
            PCIeDevice._sysfs_write_timed(fifo, "1", timeout_s=1.0)
        self.assertLess(time.time() - started, 5.0)

    def test_sysfs_write_completes_when_target_accepts(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "driver_override")
        with open(path, "w", encoding="utf-8") as f:
            f.write("")
        PCIeDevice._sysfs_write_timed(path, "pcie_lt_nobind\n", timeout_s=5.0)
        with open(path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "pcie_lt_nobind\n")

    def test_blocked_sysfs_read_times_out(self):
        tmp = tempfile.mkdtemp()
        fifo = os.path.join(tmp, "blocked_config")
        os.mkfifo(fifo)
        started = time.time()
        with self.assertRaises(TimeoutError):
            sysfs_read_bytes_timed(fifo, 0, 16, timeout_s=1.0)
        self.assertLess(time.time() - started, 5.0)


if __name__ == "__main__":
    unittest.main()
