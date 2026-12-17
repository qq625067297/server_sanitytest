#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from comm.switchinfo_usp_map import (  # noqa: E402
    diag_indices_for_fwlog,
    remap_switchinfo_switchids,
    usp_bdf_to_switch_index,
)


class SwitchinfoUspMapTest(unittest.TestCase):
    def test_usp_map_dual_uplink(self):
        payload = {
            "maps": [
                {
                    "switch_index": 0,
                    "ports": [
                        {"type": "USP", "port": 8, "bdf": "0000:01:00.0"},
                        {"type": "USP", "port": 12, "bdf": "0000:21:00.0"},
                        {"type": "DSP", "port": 0, "bdf": "0000:02:00.0"},
                    ],
                },
                {
                    "switch_index": 1,
                    "ports": [
                        {"type": "USP", "port": 8, "bdf": "0000:26:00.0"},
                        {"type": "USP", "port": 12, "bdf": "0000:61:00.0"},
                    ],
                },
            ]
        }
        m = usp_bdf_to_switch_index(payload)
        self.assertEqual(m["0000:01:00.0"], 0)
        self.assertEqual(m["0000:21:00.0"], 0)
        self.assertEqual(m["0000:26:00.0"], 1)
        self.assertEqual(m["0000:61:00.0"], 1)
        self.assertNotIn("0000:02:00.0", m)

    def test_remap_records(self):
        usp_map = {
            "0000:01:00.0": 0,
            "0000:21:00.0": 0,
            "0000:26:00.0": 1,
        }
        rows = [
            {"type": "USP", "device_bdf": "0000:01:00.0", "switchid": 0},
            {"type": "DSP", "device_bdf": "0000:02:00.0", "switchid": 0},
            {"type": "USP", "device_bdf": "0000:21:00.0", "switchid": 1},
            {"type": "DSP", "device_bdf": "0000:22:00.0", "switchid": 1},
            {"type": "USP", "device_bdf": "0000:26:00.0", "switchid": 2},
        ]
        out = remap_switchinfo_switchids(rows, usp_map)
        self.assertEqual(out[0]["switchid"], 0)
        self.assertEqual(out[1]["switchid"], 0)
        self.assertEqual(out[2]["switchid"], 0)  # was USP ordinal 1 → chip 0
        self.assertEqual(out[3]["switchid"], 0)
        self.assertEqual(out[4]["switchid"], 1)

    def test_fwlog_indices_drop_ghost(self):
        payload = {"maps": [{"switch_index": i, "ports": []} for i in range(4)]}
        targets = [{"switch_index": 0}, {"switch_index": 3}]
        # message switches include dual-uplink USP ordinals 4..7
        got = diag_indices_for_fwlog(
            message_switches=[0, 1, 2, 3, 4, 5, 6, 7],
            port_targets=targets,
            payload=payload,
        )
        self.assertEqual(got, [0, 1, 2, 3])


if __name__ == "__main__":
    unittest.main()
