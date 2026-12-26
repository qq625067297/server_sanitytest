#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from stress.reboottest.runner import (  # noqa: E402
    baseline_refuse_reason,
    baseline_view_is_normal,
    _discard_local_baseline,
    _live_uart_ok_count,
    _serial_present,
)


class BaselineSwitchViewTest(unittest.TestCase):
    def test_no_serial_allows_inband_baseline(self):
        self.assertTrue(baseline_view_is_normal(2, 0, serial_present=False))
        self.assertIsNone(baseline_refuse_reason(2, 0, serial_present=False))

    def test_no_inband_switch_refuses_baseline(self):
        self.assertFalse(baseline_view_is_normal(0, 0, serial_present=False))
        self.assertFalse(baseline_view_is_normal(0, 2, serial_present=True))

    def test_serial_present_compares_only_when_inband_misses_switch(self):
        self.assertTrue(baseline_view_is_normal(2, 2, serial_present=True))
        self.assertTrue(baseline_view_is_normal(2, 1, serial_present=True))
        self.assertFalse(baseline_view_is_normal(1, 2, serial_present=True))

    def test_serial_present_from_candidates_or_probes(self):
        self.assertFalse(_serial_present({"payload": {"candidates": [], "probes": []}}))
        self.assertTrue(_serial_present({
            "payload": {"candidates": ["/dev/ttyUSB0"], "probes": []},
        }))
        self.assertTrue(_serial_present({
            "payload": {"probes": [{"port": "/dev/ttyUSB0", "ok": False}]},
        }))

    def test_uart_count_ignores_failed_probes(self):
        detail = {
            "payload": {
                "probes": [
                    {"port": "/dev/ttyUSB0", "ok": True},
                    {"port": "/dev/ttyUSB1", "ok": False},
                ],
                "uart_sw1": "/dev/ttyUSB1",
            }
        }
        self.assertEqual(_live_uart_ok_count(detail), 1)

    def test_discard_removes_unpublishable_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "switchinfo_std.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("[]")
            _discard_local_baseline(path)
            self.assertFalse(os.path.isfile(path))


if __name__ == "__main__":
    unittest.main()
