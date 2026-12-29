#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from comm.switchinfo_gate import collect_and_publish_baseline  # noqa: E402


class BaselineSwitchidAlignTest(unittest.TestCase):
    def test_publish_after_port_bdf_and_switchid_align(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            std = os.path.join(tmp, "switchinfo_std.json")
            healthy = [{
                "type": "USP",
                "device_bdf": "0000:81:00.0",
                "vendor_id": "205e",
                "device_id": "0100",
                "cfg_vendor_id": "205e",
                "cfg_device_id": "0100",
                "header_type": "01",
                "current_width": "x16",
                "switchid": 0,
            }]
            with open(std, "w", encoding="utf-8") as fh:
                json.dump(healthy, fh)
                fh.write("\n")

            def _collect(*_a, **_k):
                calls.append("collect")

            def _inventory(*_a, **_k):
                calls.append("inventory")
                return [{"index": 0}]

            def _port_bdf(*_a, **_k):
                calls.append("port_bdf")
                return {"maps": [{"switch_index": 0, "ports": []}]}

            def _align(*_a, **_k):
                calls.append("align")
                return True

            def _publish(*_a, **_k):
                calls.append("publish")
                self.assertTrue(os.path.isfile(std))
                published = os.path.join(tmp, "published_std.json")
                with open(published, "w", encoding="utf-8") as fh:
                    json.dump(healthy, fh)
                return published

            logger = mock.Mock()

            def _clear(*_a, **_k):
                calls.append("clear")

            with mock.patch(
                "comm.run_snapshots.clear_remote_leftover_snapshots",
                side_effect=_clear,
            ), mock.patch(
                "stress.reboottest.host_inventory.collect_host_inventory",
            ), mock.patch(
                "stress.reboottest.runner.prepare_host_support_files",
                return_value="diag_pkg",
            ), mock.patch(
                "stress.reboottest.runner.collect_switchinfo_baseline",
                side_effect=_collect,
            ), mock.patch(
                "comm.logger.get_log_dir", return_value=tmp,
            ), mock.patch(
                "stress.reboottest.runner.collect_switch_inventory",
                side_effect=_inventory,
            ), mock.patch(
                "stress.reboottest.runner.ensure_port_bdf_map",
                side_effect=_port_bdf,
            ), mock.patch(
                "stress.reboottest.runner.align_baseline_switchids_after_port_bdf",
                side_effect=_align,
            ), mock.patch(
                "comm.switchinfo_gate.publish_switchinfo_std_to_workflow",
                side_effect=_publish,
            ):
                path = collect_and_publish_baseline(
                    logger, "host", "user", "pass", tool="diag_pkg",
                )

        self.assertEqual(
            calls, ["clear", "collect", "inventory", "port_bdf", "align", "publish"],
        )
        self.assertTrue(path.endswith("published_std.json"))

    def test_align_rewrites_dual_uplink_ids(self):
        from stress.reboottest.runner import align_baseline_switchids_after_port_bdf

        payload = {
            "maps": [
                {
                    "switch_index": 0,
                    "ports": [
                        {"type": "USP", "bdf": "0000:01:00.0"},
                        {"type": "USP", "bdf": "0000:21:00.0"},
                    ],
                }
            ]
        }
        rows = [
            {"type": "USP", "device_bdf": "0000:01:00.0", "switchid": 0},
            {"type": "DSP", "device_bdf": "0000:02:00.0", "switchid": 0},
            {"type": "USP", "device_bdf": "0000:21:00.0", "switchid": 1},
            {"type": "DSP", "device_bdf": "0000:22:00.0", "switchid": 1},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            std = os.path.join(tmp, "switchinfo_std.json")
            with open(std, "w", encoding="utf-8") as fh:
                json.dump(rows, fh)
            logger = mock.Mock()
            with mock.patch(
                "stress.reboottest.runner.get_log_dir_path", return_value=tmp,
            ), mock.patch(
                "stress.reboottest.runner._push_local_switchinfo_baseline",
                return_value=True,
            ):
                ok = align_baseline_switchids_after_port_bdf(
                    logger, "host", "user", "pass", payload,
                )
            self.assertTrue(ok)
            with open(std, encoding="utf-8") as fh:
                remapped = json.load(fh)
        self.assertEqual([r["switchid"] for r in remapped], [0, 0, 0, 0])


if __name__ == "__main__":
    unittest.main()
