#!/usr/bin/env python3
"""Controller/DUT bin lists for reboottest preflight."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from stress.reboottest.preflight import controller_bins_for_modes, PreflightError, probe_controller_tool


class PreflightBinsTest(unittest.TestCase):
    def test_warm_requires_ping_only(self):
        req, opt = controller_bins_for_modes(["warm"])
        self.assertEqual(req, ["ping"])
        self.assertIn("ipmitool", opt)
        self.assertIn("snmpset", opt)

    def test_cold_requires_ipmitool(self):
        req, opt = controller_bins_for_modes(["cold"])
        self.assertIn("ping", req)
        self.assertIn("ipmitool", req)
        self.assertNotIn("snmpset", req)
        self.assertIn("snmpset", opt)

    def test_ac_requires_ipmitool_and_snmpset(self):
        req, opt = controller_bins_for_modes(["ac"])
        self.assertEqual(req, ["ping", "ipmitool", "snmpset"])
        self.assertIn("snmpget", opt)

    def test_mixed_modes_union(self):
        req, _opt = controller_bins_for_modes(["warm", "ac"])
        self.assertIn("ipmitool", req)
        self.assertIn("snmpset", req)

    def test_probe_controller_tool_missing(self):
        with self.assertRaises(PreflightError) as ctx:
            probe_controller_tool(None, "definitely_not_a_bin_xyz_999")
        self.assertEqual(ctx.exception.code, "controller_tool_missing")


if __name__ == "__main__":
    unittest.main()
