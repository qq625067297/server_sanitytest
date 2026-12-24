# -*- coding: utf-8 -*-
"""A round that never saw a switch must fail, even if DevSta residue is left behind."""
import unittest

import json
import os
import tempfile
from unittest import mock

from comm.switchinfo import (
    audit_critical_upstream_links,
    summarize_min_cap_faults,
    switch_not_found_error_info,
)
from stress.reboottest.result_model import devsta_only_may_pass
from stress.reboottest.runner import _switchinfo_has_link_fault, switchinfo_snapshot_ok


class SwitchMissingTest(unittest.TestCase):
    def test_no_upstream_is_switch_lost(self):
        ei = switch_not_found_error_info(
            "no switch upstream port found for vendor 205e"
        )
        self.assertEqual(
            ei["switch_or_ep_lost"],
            ["no switch upstream port found for vendor 205e"],
        )
        self.assertFalse(ei["devsta_error"])

    def test_devsta_residue_does_not_pass_without_a_snapshot(self):
        stale = {"devsta_error": ["sw-0:USP:0000:00:00.0 DevSta warning"]}
        self.assertFalse(devsta_only_may_pass(1, stale, [], False))
        self.assertTrue(devsta_only_may_pass(128, stale, [], True))
        self.assertFalse(devsta_only_may_pass(128, stale, [], True, compare_ok=False))

    def test_devsta_does_not_pass_when_local_compare_did_not_finish(self):
        from stress.reboottest import runner

        class _Log(object):
            handlers = []

            def info(self, *args, **kwargs):
                pass

            def warning(self, *args, **kwargs):
                pass

            def error(self, *args, **kwargs):
                pass

        ei = {"devsta_error": ["sw-0:USP:0000:00:00.0 DevSta warning"]}
        with mock.patch(
            "stress.reboottest.runner.run_switchinfo_check",
            return_value=(1, True, [], False),
        ), mock.patch(
            "stress.reboottest.runner.switchinfo_snapshot_ok", return_value=True,
        ), mock.patch(
            "stress.reboottest.runner.fetch_remote_error_info", return_value=ei,
        ), mock.patch(
            "stress.reboottest.runner.remotecmd", return_value=0,
        ):
            got, _error_info, copied = runner.collect_iteration_post_checks(
                _Log(), "192.168.10.211", "root", "1", 30, 1, 1, 30,
                None, None,
            )
        self.assertTrue(copied)
        self.assertNotEqual(got.get("rc"), 0)
        self.assertEqual(got.get("error_code"), "switchinfo_compare_failed")

    def test_switch_lost_is_not_a_devsta_pass(self):
        ei = switch_not_found_error_info("no switch upstream port found")
        ei["devsta_error"] = ["leftover"]
        self.assertFalse(devsta_only_may_pass(1, ei, [], True))
        self.assertFalse(_switchinfo_has_link_fault(ei))

    def test_empty_or_missing_snapshot_is_not_a_baseline(self):
        self.assertFalse(switchinfo_snapshot_ok(""))
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "switchinfo_std.json")
            # Same shape paramiko leaves when the remote file is missing:
            # open(path, "wb") then the remote open fails.
            with open(path, "wb"):
                pass
            self.assertTrue(os.path.isfile(path))
            self.assertEqual(os.path.getsize(path), 0)
            self.assertFalse(switchinfo_snapshot_ok(path))
            with open(path, "w", encoding="utf-8") as fh:
                json.dump([], fh)
            self.assertFalse(switchinfo_snapshot_ok(path))
            with open(path, "w", encoding="utf-8") as fh:
                json.dump([{"device_bdf": "0000:01:00.0", "type": "USP"}], fh)
            self.assertTrue(switchinfo_snapshot_ok(path))

    def test_speed_fault_is_not_relabeled_as_missing_switch(self):
        ei = {"current_speed_not_match_cap_speed": ["gen1"], "devsta_error": []}
        self.assertTrue(_switchinfo_has_link_fault(ei))
        self.assertFalse(devsta_only_may_pass(2, ei, [], True))

    def test_usp_gen1_is_hard_fail(self):
        rows = [
            {
                "switchid": 4,
                "type": "Root Port",
                "device_bdf": "0000:80:01.1",
                "cap_speed": "32GT/s",
                "current_speed": "2.5GT/s",
                "cap_width": "x16",
                "current_width": "x16",
                "children": ["0000:81:00.0"],
            },
            {
                "switchid": 4,
                "type": "USP",
                "device_bdf": "0000:81:00.0",
                "parent": "0000:80:01.1",
                "cap_speed": "32GT/s",
                "current_speed": "2.5GT/s",
                "cap_width": "x16",
                "current_width": "x16",
            },
            {
                "switchid": 0,
                "type": "DSP",
                "device_bdf": "0000:02:00.0",
                "cap_speed": "32GT/s",
                "current_speed": "2.5GT/s",
                "cap_width": "x16",
                "current_width": "x16",
            },
        ]
        fail, speed_msgs, width_msgs = audit_critical_upstream_links(rows)
        self.assertEqual(fail & 2, 2)
        self.assertTrue(any("81:00.0" in m for m in speed_msgs))
        self.assertTrue(any("expect_min_cap" in m for m in speed_msgs))
        self.assertTrue(any("降Gen" in m for m in speed_msgs))
        self.assertTrue(any("Gen1" in m for m in speed_msgs))
        self.assertTrue(any("Gen5" in m for m in speed_msgs))
        # One message per link (USP preferred), not both ends
        self.assertEqual(len(speed_msgs), 1)
        # DSP idle Gen1 is not in the absolute USP/Root Port gate
        self.assertFalse(any("02:00.0" in m for m in speed_msgs))
        self.assertEqual(width_msgs, [])
        headline = summarize_min_cap_faults(
            {"current_speed_not_match_cap_speed": speed_msgs}
        )
        self.assertIn("USP降Gen", headline)
        self.assertIn("81:00.0", headline)

    def test_usp_rp_expect_min_cap(self):
        # RP only Gen4 (16GT/s), USP Gen5 — expect min=16GT/s; both at 16GT/s → pass
        rows = [
            {
                "switchid": 1,
                "type": "Root Port",
                "device_bdf": "0000:20:01.1",
                "cap_speed": "16GT/s",
                "current_speed": "16GT/s",
                "cap_width": "x8",
                "current_width": "x8",
                "children": ["0000:21:00.0"],
            },
            {
                "switchid": 1,
                "type": "USP",
                "device_bdf": "0000:21:00.0",
                "parent": "0000:20:01.1",
                "cap_speed": "32GT/s",
                "current_speed": "16GT/s",
                "cap_width": "x16",
                "current_width": "x8",
            },
        ]
        fail, speed_msgs, width_msgs = audit_critical_upstream_links(rows)
        self.assertEqual(fail, 0)
        self.assertEqual(speed_msgs, [])
        self.assertEqual(width_msgs, [])

    def test_dsp_ep_min_cap_speed_and_width(self):
        rows = [
            {
                "switchid": 0,
                "type": "DSP",
                "device_bdf": "0000:03:00.0",
                "cap_speed": "32GT/s",
                "current_speed": "32GT/s",
                "cap_width": "x8",
                "current_width": "x8",
                "children": ["0000:04:00.0"],
            },
            {
                "switchid": 0,
                "type": "EP",
                "device_bdf": "0000:04:00.0",
                "parent": "0000:03:00.0",
                "vendor_id": "15b3",
                "class_code": "0x020000",
                "cap_speed": "32GT/s",
                "current_speed": "32GT/s",
                "cap_width": "x16",
                "current_width": "x8",
            },
        ]
        fail, speed_msgs, width_msgs = audit_critical_upstream_links(rows)
        self.assertEqual(fail, 0)

        rows[1]["current_width"] = "x4"
        fail, _, width_msgs = audit_critical_upstream_links(rows)
        self.assertEqual(fail & 4, 4)
        self.assertTrue(any("掉Lane" in m and "expect_min_cap" in m for m in width_msgs))

        rows[1]["current_width"] = "x8"
        rows[1]["current_speed"] = "2.5GT/s"
        rows[0]["current_speed"] = "2.5GT/s"
        fail, speed_msgs, _ = audit_critical_upstream_links(rows)
        self.assertEqual(fail & 2, 2)
        self.assertTrue(any("降Gen" in m and "expect_min_cap" in m for m in speed_msgs))

    def test_dsp_ep_gpu_ignore_skips_speed_keeps_width(self):
        rows = [
            {
                "switchid": 0,
                "type": "DSP",
                "device_bdf": "0000:03:00.0",
                "cap_speed": "32GT/s",
                "current_speed": "2.5GT/s",
                "cap_width": "x16",
                "current_width": "x8",  # below min → still fail width
                "children": ["0000:04:00.0"],
            },
            {
                "switchid": 0,
                "type": "EP",
                "device_bdf": "0000:04:00.0",
                "parent": "0000:03:00.0",
                "vendor_id": "10de",
                "class_code": "0x030000",
                "cap_speed": "32GT/s",
                "current_speed": "2.5GT/s",
                "cap_width": "x16",
                "current_width": "x8",
            },
        ]
        fail, speed_msgs, width_msgs = audit_critical_upstream_links(
            rows, ignore_gpu_link_speed=True,
        )
        self.assertEqual(speed_msgs, [])
        self.assertEqual(fail & 2, 0)
        self.assertEqual(fail & 4, 4)
        self.assertTrue(any("掉Lane" in m and "expect_min_cap" in m for m in width_msgs))

    def test_dsp_without_ep_is_skipped(self):
        rows = [
            {
                "switchid": 0,
                "type": "DSP",
                "device_bdf": "0000:03:00.0",
                "cap_speed": "32GT/s",
                "current_speed": "2.5GT/s",
                "cap_width": "x16",
                "current_width": "x0",
                "children": [],
            },
        ]
        fail, speed_msgs, width_msgs = audit_critical_upstream_links(rows)
        self.assertEqual(fail, 0)
        self.assertEqual(speed_msgs, [])
        self.assertEqual(width_msgs, [])


if __name__ == "__main__":
    unittest.main()
