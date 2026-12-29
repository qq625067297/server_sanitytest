#!/usr/bin/env python3
"""lt_loop UART bind uses full identity and does not first-win a shared SID."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lt_stress.lt_loop_test.core.switch_serial import (  # noqa: E402
    SwitchSerial,
    enrich_uart_payload,
)


def _dual_die_payload():
    return {
        "by_switch_id": {"0": "/dev/ttyUSB0"},
        "by_switch_id_all": {"0": ["/dev/ttyUSB0", "/dev/ttyUSB1"]},
        "by_sn": {},
        "probes": [
            {
                "port": "/dev/ttyUSB0", "ok": True, "switch_id": 0,
                "sn": "SN-AAA", "fw": "1.0.0",
            },
            {
                "port": "/dev/ttyUSB1", "ok": True, "switch_id": 0,
                "sn": "SN-BBB", "fw": "1.0.0",
            },
        ],
    }


class LtLoopUartBindTest(unittest.TestCase):
    def test_dual_die_same_sid_same_fw_unique_sn_selects_different_uarts(self):
        payload = enrich_uart_payload(_dual_die_payload(), [
            {"index": 0, "switch_id": "0", "sn": "SN-AAA", "fw": "1.0.0",
             "mep_bdf": "0000:0a:00.0"},
            {"index": 1, "switch_id": "0", "sn": "SN-BBB", "fw": "1.0.0",
             "mep_bdf": "0000:90:00.0"},
        ])
        ser = SwitchSerial(auto=False)
        ser.apply_uart_payload(payload)
        first = ser.device_for_switch_id(
            0, fw="1.0.0", sn="SN-AAA", mep_bdf="0000:0a:00.0", index=0,
        )
        second = ser.device_for_switch_id(
            0, fw="1.0.0", sn="SN-BBB", mep_bdf="0000:90:00.0", index=1,
        )
        self.assertEqual(first, "/dev/ttyUSB0")
        self.assertEqual(second, "/dev/ttyUSB1")
        self.assertNotEqual(first, second)

    def test_shared_sid_without_unique_identity_stays_unbound(self):
        ser = SwitchSerial(auto=False)
        ser.apply_uart_payload(enrich_uart_payload(_dual_die_payload()))
        self.assertEqual(ser.device_for_switch_id(0, fw="1.0.0"), "")

    def test_unique_sid_still_binds_same_way(self):
        payload = {
            "by_switch_id": {"0": "/dev/ttyUSB0", "1": "/dev/ttyUSB1"},
            "by_switch_id_all": {"0": ["/dev/ttyUSB0"], "1": ["/dev/ttyUSB1"]},
            "probes": [
                {"port": "/dev/ttyUSB0", "ok": True, "switch_id": 0, "sn": "SN0", "fw": "1.0"},
                {"port": "/dev/ttyUSB1", "ok": True, "switch_id": 1, "sn": "SN1", "fw": "1.0"},
            ],
        }
        ser = SwitchSerial(auto=False)
        ser.apply_uart_payload(payload)
        self.assertEqual(ser.device_for_switch_id(0, fw="1.0"), "/dev/ttyUSB0")
        self.assertEqual(ser.device_for_switch_id(1, fw="1.0"), "/dev/ttyUSB1")

    def test_unique_sn_maps_to_mep_and_all_zero_sn_does_not(self):
        payload = enrich_uart_payload({
            "probes": [
                {"port": "/dev/ttyUSB0", "ok": True, "switch_id": 0, "sn": "SN-AAA", "fw": "1.0"},
                {"port": "/dev/ttyUSB1", "ok": True, "switch_id": 0, "sn": "00000000", "fw": "1.0"},
            ],
        }, [
            {"index": 0, "switch_id": "0", "sn": "SN-AAA", "mep_bdf": "0000:0a:00.0"},
            {"index": 1, "switch_id": "0", "sn": "00000000", "mep_bdf": "0000:90:00.0"},
        ])
        by_port = {p["port"]: p for p in payload["probes"]}
        self.assertEqual(by_port["/dev/ttyUSB0"].get("mep_bdf"), "0000:0a:00.0")
        self.assertFalse(by_port["/dev/ttyUSB1"].get("mep_bdf"))
        self.assertNotIn("00000000", payload.get("by_sn") or {})
        self.assertEqual(payload["by_mep_bdf"].get("0000:0a:00.0"), "/dev/ttyUSB0")
        self.assertNotIn("0000:90:00.0", payload.get("by_mep_bdf") or {})
