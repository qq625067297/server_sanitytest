#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import logging
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from flash_fw.flashfw_main import (  # noqa: E402
    _build_auto_uart_pairs,
    _check_flash_switch_counts,
    _live_serial_ports,
    _no_serial_devices,
    _require_serial_covers_inband,
)


def _two_uart_detail(second_ok=True):
    probes = [
        {
            "port": "/dev/ttyUSB0",
            "ok": True,
            "switch_id": 0,
            "sn": "SN0",
            "fw": "01.00",
            "mep_bdf": "0000:01:00.0",
        },
        {
            "port": "/dev/ttyUSB1",
            "ok": bool(second_ok),
            "switch_id": 1 if second_ok else None,
            "sn": "SN1" if second_ok else None,
            "fw": "01.00" if second_ok else None,
            "mep_bdf": "0000:02:00.0" if second_ok else None,
            "error": None if second_ok else "devinfo_timeout",
        },
    ]
    by_id = {"0": "/dev/ttyUSB0"}
    if second_ok:
        by_id["1"] = "/dev/ttyUSB1"
    return {"payload": {"probes": probes, "by_switch_id": by_id}}


class FlashSerialCountTest(unittest.TestCase):
    def setUp(self):
        self.log = logging.getLogger("test_flash_serial_count")
        self.log.handlers.clear()
        self.log.addHandler(logging.NullHandler())
        self.log.propagate = False

    def test_completed_scan_with_no_devices_is_no_serial(self):
        self.assertTrue(_no_serial_devices({
            "rc": 3,
            "payload": {"candidates": [], "probes": []},
        }))
        self.assertFalse(_no_serial_devices({
            "rc": 3,
            "payload": {
                "candidates": ["/dev/ttyUSB0"],
                "probes": [{"port": "/dev/ttyUSB0", "ok": False}],
            },
        }))
        self.assertFalse(_no_serial_devices({"fallback": True, "rc": 1}))

    def test_live_ports_ignore_failed_and_mapped_leftovers(self):
        detail = {
            "payload": {
                "probes": [
                    {"port": "/dev/ttyUSB0", "ok": True, "switch_id": 0},
                    {"port": "/dev/ttyUSB1", "ok": False, "switch_id": None, "error": "devinfo_timeout"},
                ],
                "uart_sw0": "/dev/ttyUSB0",
                "uart_sw1": "/dev/ttyUSB1",
            }
        }
        self.assertEqual(_live_serial_ports(detail), ["/dev/ttyUSB0"])

    def test_serial_less_than_inband_stops(self):
        with self.assertRaises(RuntimeError) as ctx:
            _require_serial_covers_inband(self.log, 1, 2)
        self.assertIn("serial abnormal", str(ctx.exception))

    def test_equal_counts_continue(self):
        _require_serial_covers_inband(self.log, 2, 2)

    def test_standalone_allows_inband_not_above_uart(self):
        flash_count = _check_flash_switch_counts(self.log, 2, 1, workflow=False)
        self.assertEqual(flash_count, 2)

    def test_workflow_requires_equal_normal_switches(self):
        with self.assertRaises(RuntimeError) as ctx:
            _check_flash_switch_counts(self.log, 2, 1, workflow=True)
        self.assertIn("workflow flash requires in-band switches normal", str(ctx.exception))
        self.assertEqual(_check_flash_switch_counts(self.log, 2, 2, workflow=True), 2)

    def test_pair_refuses_when_one_serial_answers_for_two_switches(self):
        rows = [
            {"index": 0, "switch_id": 0, "sn": "SN0", "pci_addr": "0000:01:00.0", "fw_version": "01.00"},
            {"index": 1, "switch_id": 1, "sn": "SN1", "pci_addr": "0000:02:00.0", "fw_version": "01.00"},
        ]
        with self.assertRaises(RuntimeError) as ctx:
            _build_auto_uart_pairs(
                self.log,
                ["/tmp/all_image.bin"],
                ("/dev/ttyUSB0", "/dev/ttyUSB1", None, None),
                _two_uart_detail(second_ok=False),
                2,
                inventory_rows=rows,
            )
        self.assertIn("serial abnormal", str(ctx.exception))

    def test_standalone_pairs_uart_when_inband_sees_fewer(self):
        rows = [
            {"index": 0, "switch_id": 0, "sn": "SN0", "pci_addr": "0000:01:00.0", "fw_version": "01.00"},
        ]
        pairs = _build_auto_uart_pairs(
            self.log,
            ["/tmp/all_image.bin"],
            ("/dev/ttyUSB0", "/dev/ttyUSB1", None, None),
            _two_uart_detail(second_ok=True),
            1,
            inventory_rows=rows,
            workflow=False,
        )
        ports = [p[0] for p in pairs]
        self.assertEqual(sorted(ports), ["/dev/ttyUSB0", "/dev/ttyUSB1"])
        from flash_fw.flashfw_main import _pair_diag_index
        by_port = {pair[0]: pair for pair in pairs}
        self.assertEqual(_pair_diag_index(by_port["/dev/ttyUSB0"], -1), 0)
        # Inventory never listed the leftover UART switch. Do not invent Index 1.
        self.assertEqual(_pair_diag_index(by_port["/dev/ttyUSB1"], -1), -1)

    def test_workflow_refuses_when_inband_sees_fewer_than_uart(self):
        rows = [
            {"index": 0, "switch_id": 0, "sn": "SN0", "pci_addr": "0000:01:00.0", "fw_version": "01.00"},
        ]
        with self.assertRaises(RuntimeError) as ctx:
            _build_auto_uart_pairs(
                self.log,
                ["/tmp/all_image.bin"],
                ("/dev/ttyUSB0", "/dev/ttyUSB1", None, None),
                _two_uart_detail(second_ok=True),
                1,
                inventory_rows=rows,
                workflow=True,
            )
        self.assertIn("workflow flash requires in-band switches normal", str(ctx.exception))

    def test_equal_inventory_keeps_sid_pairing(self):
        rows = [
            {"index": 0, "switch_id": 0, "sn": "SN0", "pci_addr": "0000:01:00.0", "fw_version": "01.00"},
            {"index": 1, "switch_id": 1, "sn": "SN1", "pci_addr": "0000:02:00.0", "fw_version": "01.00"},
        ]
        pairs = _build_auto_uart_pairs(
            self.log,
            ["/tmp/all_image.bin"],
            ("/dev/ttyUSB0", "/dev/ttyUSB1", None, None),
            _two_uart_detail(second_ok=True),
            2,
            inventory_rows=rows,
            workflow=True,
        )
        self.assertEqual(
            [(p[0], p[2]) for p in pairs],
            [("/dev/ttyUSB0", "0"), ("/dev/ttyUSB1", "1")],
        )


if __name__ == "__main__":
    unittest.main()
