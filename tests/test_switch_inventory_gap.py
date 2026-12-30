# -*- coding: utf-8 -*-
"""A short diagnostics --list must not become the saved switch inventory."""
import logging
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from stress.reboottest import switch_inventory  # noqa: E402


FULL = """
Index/Name    SwitchID    SN    FwVersion    NvmeName    PCIAddr    Type
0) SD85104    0    0000000000000000000000000000    01.00.76.01    /dev/nvme2    0000:1d:00.0    Switch
1) SD85104    1    0000000000000000000000000000    01.00.76.01    /dev/nvme1    0000:8f:00.0    Switch
"""
SHORT = """
Index/Name    SwitchID    SN    FwVersion    NvmeName    PCIAddr    Type
0) SD85104    1    0000000000000000000000000000    01.00.76.01    /dev/nvme1    0000:8f:00.0    Switch
"""
LIVE = "0000:1d:00.0\n0000:8f:00.0\n"


class SwitchInventoryGapTest(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test_switch_inventory_gap")

    def _capture(self, list_text):
        def fake(_logger, _host, _user, _password, cmd, timeout=None):
            if "switch_list_guard.py --live-meps" in cmd:
                return 0, LIVE, ""
            return 0, list_text, ""
        return fake

    def test_short_list_raises_when_live_meps_stay_missing(self):
        with mock.patch.object(switch_inventory, "remote_capture_output", side_effect=self._capture(SHORT)), \
                mock.patch.object(switch_inventory, "resolve_diag_bin", return_value="/home/diag/diagnostics"), \
                mock.patch.object(switch_inventory.time, "sleep"):
            with self.assertRaises(RuntimeError) as ctx:
                switch_inventory.collect_switch_inventory(
                    self.logger, "dut", "root", "x", "/home/diag/diagnostics",
                    retries=2, retry_delay=0, require_rows=True, prefer_snapshot=False,
                )
        self.assertIn("0000:1d:00.0", str(ctx.exception))

    def test_complete_list_is_kept(self):
        with mock.patch.object(switch_inventory, "remote_capture_output", side_effect=self._capture(FULL)), \
                mock.patch.object(switch_inventory, "resolve_diag_bin", return_value="/home/diag/diagnostics"), \
                mock.patch.object(switch_inventory, "_persist_inventory", return_value=None):
            rows = switch_inventory.collect_switch_inventory(
                self.logger, "dut", "root", "x", "/home/diag/diagnostics",
                retries=1, retry_delay=0, require_rows=True, prefer_snapshot=False,
            )
        self.assertEqual([row["pci_addr"] for row in rows], ["0000:1d:00.0", "0000:8f:00.0"])

    def test_short_list_kept_when_live_scan_unavailable(self):
        def fake(_logger, _host, _user, _password, cmd, timeout=None):
            if "switch_list_guard.py --live-meps" in cmd:
                return 1, "", "missing"
            return 0, SHORT, ""

        with mock.patch.object(switch_inventory, "remote_capture_output", side_effect=fake), \
                mock.patch.object(switch_inventory, "resolve_diag_bin", return_value="/home/diag/diagnostics"), \
                mock.patch.object(switch_inventory, "_persist_inventory", return_value=None):
            rows = switch_inventory.collect_switch_inventory(
                self.logger, "dut", "root", "x", "/home/diag/diagnostics",
                retries=1, retry_delay=0, require_rows=True, prefer_snapshot=False,
            )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pci_addr"], "0000:8f:00.0")


class CrosslinkShortListTest(unittest.TestCase):
    def test_short_list_counts_live_meps(self):
        from comm.crosslink_fun import _lane_margin_switch_count

        def fake_capture(_logger, _host, _user, _password, _diag, args, _timeout=None):
            return 0, SHORT

        with mock.patch("comm.crosslink_fun._diag_capture", side_effect=fake_capture), \
                mock.patch(
                    "comm.crosslink_fun._live_switch_meps",
                    return_value=["0000:1d:00.0", "0000:8f:00.0"],
                ), mock.patch("time.sleep"):
            count = _lane_margin_switch_count(
                None, "diagnostics", host="dut", username="root", password="x",
            )
        self.assertEqual(count, 2)


if __name__ == "__main__":
    unittest.main()
