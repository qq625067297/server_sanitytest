# -*- coding: utf-8 -*-
"""Post-flash version check must use diagnostics Index, not Switch ID."""
import logging
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from flash_fw.flashfw_main import (  # noqa: E402
    _build_auto_uart_pairs,
    _pair_diag_index,
    _verify_flashed_versions,
)


def _dual_sid_detail():
    probes = [
        {
            "port": "/dev/ttyUSB0",
            "ok": True,
            "switch_id": 0,
            "sn": "SN-A",
            "fw": "01.00",
            "mep_bdf": "0000:0a:00.0",
        },
        {
            "port": "/dev/ttyUSB1",
            "ok": True,
            "switch_id": 0,
            "sn": "SN-B",
            "fw": "01.00",
            "mep_bdf": "0000:90:00.0",
        },
    ]
    return {
        "payload": {
            "probes": probes,
            "by_switch_id": {"0": "/dev/ttyUSB0"},
        }
    }


class FlashVerifyIndexTest(unittest.TestCase):
    def setUp(self):
        self.log = logging.getLogger("test_flash_verify_index")
        self.log.handlers.clear()
        self.log.addHandler(logging.NullHandler())
        self.log.propagate = False

    def test_pair_diag_index_prefers_inventory_index(self):
        self.assertEqual(_pair_diag_index(("/dev/ttyUSB1", "img", 0, 1), 9), 1)
        self.assertEqual(_pair_diag_index(("/dev/ttyUSB1", "img", 0), 9), 9)

    def test_same_switch_id_keeps_distinct_diag_index(self):
        rows = [
            {
                "index": 0,
                "switch_id": 0,
                "sn": "SN-A",
                "pci_addr": "0000:0a:00.0",
                "fw_version": "01.00",
            },
            {
                "index": 1,
                "switch_id": 0,
                "sn": "SN-B",
                "pci_addr": "0000:90:00.0",
                "fw_version": "01.00",
            },
        ]
        pairs = _build_auto_uart_pairs(
            self.log,
            ["/tmp/all_image.bin"],
            ("/dev/ttyUSB0", "/dev/ttyUSB1", None, None),
            _dual_sid_detail(),
            2,
            inventory_rows=rows,
            workflow=True,
        )
        self.assertEqual(sorted(_pair_diag_index(pair, -1) for pair in pairs), [0, 1])
        self.assertEqual({str(pair[2]) for pair in pairs}, {"0"})

    def test_no_inventory_fallback_uses_pair_order_not_switch_id(self):
        pairs = _build_auto_uart_pairs(
            self.log,
            ["/tmp/all_image_sw0.bin", "/tmp/all_image_sw0.bin"],
            ("/dev/ttyUSB0", "/dev/ttyUSB1", None, None),
            _dual_sid_detail(),
            2,
            inventory_rows=[],
            workflow=True,
        )
        self.assertEqual(sorted(_pair_diag_index(pair, -1) for pair in pairs), [0, 1])

    def test_inband_inventory_does_not_reuse_snapshot(self):
        seen = {}

        def _collect(*_a, **kwargs):
            seen.update(kwargs)
            return [{"index": 0}, {"index": 1}]

        from flash_fw.inband_flash import _switch_indices
        with mock.patch(
            "stress.reboottest.runner.collect_switch_inventory",
            side_effect=_collect,
        ):
            indexes = _switch_indices(
                self.log, "host", "user", "pass", "/tmp/diagnostics", 40,
            )
        self.assertEqual(indexes, [0, 1])
        self.assertIs(seen.get("prefer_snapshot"), False)

    def test_verify_queries_each_diag_index(self):
        seen = []

        def _check(_logger, _ip, _user, _password, _image, release=None, index=0, diag_bin=None):
            seen.append(index)
            return True

        pairs = [
            ("/dev/ttyUSB0", "/tmp/all_image.bin", 0, 0),
            ("/dev/ttyUSB1", "/tmp/all_image.bin", 0, 1),
        ]
        with mock.patch("flash_fw.flashfw_main.check_fw_version", side_effect=_check):
            ok = _verify_flashed_versions(
                self.log, "host", "user", "pass", pairs, "release",
                diag_bin="/tmp/diagnostics", workflow=True,
            )
        self.assertTrue(ok)
        self.assertEqual(seen, [0, 1])


if __name__ == "__main__":
    unittest.main()
