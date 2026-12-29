# -*- coding: utf-8 -*-
"""port↔bdf snapshot keeps the lt_loop 4-port vs 8-port station rule."""
import os
import tempfile
import unittest

from comm.lane_margin_test import modulus_for_ports
from comm.port_bdf_snapshot import (
    annotate_port_bdf,
    find_port_bdf_for_reuse,
    overlay_live_link,
    port_bdf_usable,
    publish_port_bdf_once,
)

def _ports(pairs, state="UP"):
    return [{"stn": stn, "port": port, "type": "DSP", "state": state} for stn, port in pairs]


class PortBdfSnapshotTest(unittest.TestCase):
    def test_annotate_keeps_4_and_8_on_different_switches(self):
        chip_a = [(0, 0), (1, 4), (2, 8), (3, 12), (4, 16), (6, 24)]
        chip_b = [(0, 0), (2, 16), (3, 24), (4, 32), (5, 40), (6, 48)]
        payload = {
            "maps": [
                {"switch_index": 0, "ports": _ports(chip_a)},
                {"switch_index": 1, "ports": _ports(chip_b)},
            ]
        }
        annotate_port_bdf(payload)
        self.assertEqual(payload["maps"][0]["lt_his_modulus"], 4)
        self.assertEqual(payload["maps"][1]["lt_his_modulus"], 8)
        self.assertEqual(payload["maps"][1]["ports"][1]["lt_his_id"], 1)
        self.assertEqual(payload["maps"][1]["ports"][1]["lt_his_station"], 2)

    def test_lane_margin_keeps_modulus_8_when_only_two_links_are_up(self):
        ports = _ports([(0, 0), (0, 8)])
        for row in ports:
            row["lt_his_modulus"] = 8
        self.assertEqual(modulus_for_ports(ports, [(0, 0), (0, 8)]), 8)

    def test_overlay_does_not_keep_a_stale_up(self):
        identity = _ports([(0, 0)], state="UP")
        overlaid = overlay_live_link(identity, [])
        self.assertEqual(overlaid[0]["state"], "")
        self.assertEqual(overlaid[0]["port"], "0")

    def test_overlay_appends_live_only_fabric_ports(self):
        """crosslink 后 port all 才有的 F-USP/F-DSP 必须并入，不能被旧 port_bdf 丢掉。"""
        identity = _ports([(0, 0), (2, 8)], state="UP")
        identity[1]["type"] = "USP"
        live = _ports([(0, 0), (2, 8), (5, 20)], state="UP")
        live[2]["type"] = "F-USP"
        live[2]["speed"] = "Gen5 / Gen5"
        overlaid = overlay_live_link(identity, live)
        by_port = {int(p["port"]): p for p in overlaid}
        self.assertIn(20, by_port)
        self.assertEqual(by_port[20]["type"], "F-USP")
        self.assertEqual(by_port[20]["state"], "UP")
        # live fabric type overrides snapshot on shared ports
        identity_p4 = _ports([(1, 4)], state="UP")
        live_p4 = [{"stn": 1, "port": 4, "type": "F-DSP", "speed": "Gen5 / Gen5", "state": "UP"}]
        merged = overlay_live_link(identity_p4, live_p4)
        self.assertEqual(merged[0]["type"], "F-DSP")

    def test_publish_once_keeps_the_first_file(self):
        with tempfile.TemporaryDirectory() as wf:
            first = os.path.join(wf, "first.json")
            second = os.path.join(wf, "second.json")
            with open(first, "w", encoding="utf-8") as fh:
                fh.write('{"maps":[{"switch_index":0}]}\n')
            with open(second, "w", encoding="utf-8") as fh:
                fh.write('{"maps":[{"switch_index":9}]}\n')
            publish_port_bdf_once(first, wf)
            publish_port_bdf_once(second, wf)
            with open(os.path.join(wf, "port_bdf.json"), encoding="utf-8") as fh:
                text = fh.read().replace(" ", "")
            self.assertIn('"switch_index":0', text)
            self.assertNotIn('"switch_index":9', text)

    def test_find_reuse_and_usable(self):
        self.assertFalse(port_bdf_usable({}))
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "port_bdf.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write('{"maps":[{"switch_index":0,"ports":[]}]}\n')
            self.assertTrue(port_bdf_usable({"maps": [{"switch_index": 0}]}))
            hit = find_port_bdf_for_reuse(path)
            self.assertEqual(hit, os.path.abspath(path))
            self.assertIsNone(find_port_bdf_for_reuse())


if __name__ == "__main__":
    unittest.main()
