# -*- coding: utf-8 -*-
"""Regression checks for identity, verdict, and fail-closed sampling."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from comm.lane_margin_report import _rows_from_raw_dir
from comm.resolve_uart_map import (
    active_uart_boards,
    board_label_for_switch,
    pick_uart_for_switch,
)
from comm.switch_link_watch import compare_links, parse_sample
from comm.switchinfo_links import live_config_unusable
from flash_fw.flashfw_main import _explicit_diag_index, _post_flash_expected_sid
from lt_stress.remote_runner import parse_suites


class ReviewFixTest(unittest.TestCase):
    def test_ambiguous_uart_is_not_guessed(self):
        payload = {
            "by_switch_id": {"0": "/dev/ttyUSB0"},
            "by_switch_id_all": {"0": ["/dev/ttyUSB0", "/dev/ttyUSB1"]},
            "probes": [
                {"port": "/dev/ttyUSB0", "ok": True, "switch_id": 0, "sn": "0", "fw": "1.0"},
                {"port": "/dev/ttyUSB1", "ok": True, "switch_id": 0, "sn": "0", "fw": "1.0"},
            ],
        }
        port, how = pick_uart_for_switch(
            {"switch_id": 0, "sn": "0", "fw": "1.0"}, payload, set(),
        )
        self.assertEqual(port, "")
        self.assertIn("ambiguous", how)

    def test_missing_sid_all_uses_both_probes(self):
        payload = {
            "by_switch_id": {"0": "/dev/ttyUSB0"},
            "probes": [
                {"port": "/dev/ttyUSB0", "ok": True, "switch_id": 0, "sn": "0", "fw": "1.0"},
                {"port": "/dev/ttyUSB1", "ok": True, "switch_id": 0, "sn": "0", "fw": "2.0"},
            ],
        }
        port, how = pick_uart_for_switch(
            {"switch_id": 0, "sn": "0", "fw": "2.0"}, payload, set(),
        )
        self.assertEqual(port, "/dev/ttyUSB1")
        self.assertTrue(how.startswith("fw="))

    def test_unique_sid_still_wins(self):
        payload = {
            "by_switch_id_all": {"1": ["/dev/ttyUSB2"]},
            "probes": [
                {"port": "/dev/ttyUSB2", "ok": True, "switch_id": 1, "fw": "9.9"},
            ],
        }
        port, how = pick_uart_for_switch({"switch_id": 1, "fw": "1.0"}, payload, set())
        self.assertEqual(port, "/dev/ttyUSB2")
        self.assertEqual(how, "sid=1")

    def test_mixed_sid_boards_do_not_reuse_sw0(self):
        payload = {
            "probes": [
                {"port": "/dev/ttyUSB0", "ok": True, "switch_id": 0},
                {"port": "/dev/ttyUSB1", "ok": True, "switch_id": 0},
                {"port": "/dev/ttyUSB2", "ok": True, "switch_id": 1},
            ],
            "by_switch_id": {"0": "/dev/ttyUSB0", "1": "/dev/ttyUSB2"},
            "by_switch_id_all": {
                "0": ["/dev/ttyUSB0", "/dev/ttyUSB1"],
                "1": ["/dev/ttyUSB2"],
            },
        }
        boards = [board for _port, board in active_uart_boards(payload)]
        self.assertEqual(len(boards), len(set(boards)))
        self.assertNotIn("sw-0", boards)

    def test_shared_sid_without_index_is_not_sw_sid(self):
        name = board_label_for_switch({"switch_id": 0}, {"0": 2})
        self.assertNotEqual(name, "sw-0")

    def test_shared_preflash_sid_expects_image_switch(self):
        self.assertEqual(
            _post_flash_expected_sid(0, "/fw/lenovo_sw1_01.00.00.00/all_image.bin", {"0": 2}),
            1,
        )
        self.assertEqual(
            _post_flash_expected_sid(1, "/fw/lenovo_sw1_01.00.00.00/all_image.bin", {"1": 1}),
            1,
        )

    def test_empty_inventory_does_not_invent_index(self):
        self.assertIsNone(_explicit_diag_index(0, []))

    def test_unread_width_is_a_fault(self):
        baseline = [{
            "bdf": "0000:82:00.0",
            "type": "DSP",
            "switchid": 2,
            "parent": "0000:81:00.0",
            "width": 16,
            "speed": 32.0,
        }]
        faults = compare_links(baseline, parse_sample("0000:82:00.0 - -\n"))
        self.assertTrue(any(item["issue"] == "unread" for item in faults))

    def test_unread_config_is_not_unusable(self):
        self.assertFalse(live_config_unusable("", "", ""))
        self.assertTrue(live_config_unusable("ffff", "ffff", "00"))

    def test_burnin_alias_maps_to_multi_stress(self):
        self.assertEqual(parse_suites("switch_system_burnin"), ["multi_stress"])

    def test_raw_unique_sid_keeps_sw_sid(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "lm_idx0_sid3_DSP_stn6_port52_pid5_rec1.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("lane margin\n")
            rows = _rows_from_raw_dir(tmp)
        self.assertEqual(rows[0]["board"], "sw-3")


if __name__ == "__main__":
    unittest.main()
