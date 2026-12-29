# -*- coding: utf-8 -*-
import json
import os
import tempfile
import unittest

from comm.uart_map_snapshot import (
    find_uart_map_for_reuse,
    invalidate_uart_map_snapshots,
    load_uart_map,
    publish_uart_map,
    save_uart_map,
    slots_from_uart_payload,
    uart_map_usable,
)


class UartMapSnapshotTest(unittest.TestCase):
    def test_usable_and_save_load(self):
        payload = {
            "by_switch_id": {"0": "/dev/ttyUSB0", "1": "/dev/ttyUSB2"},
            "probes": [
                {"port": "/dev/ttyUSB0", "ok": True, "switch_id": 0},
                {"port": "/dev/ttyUSB2", "ok": True, "switch_id": 1},
            ],
        }
        self.assertTrue(uart_map_usable(payload))
        self.assertFalse(uart_map_usable({}))
        with tempfile.TemporaryDirectory() as td:
            path = save_uart_map(payload, td)
            self.assertTrue(path and path.endswith("uart_map.json"))
            loaded = load_uart_map(path)
            self.assertEqual(loaded["by_switch_id"]["0"], "/dev/ttyUSB0")
            hit = find_uart_map_for_reuse(path)
            self.assertEqual(hit, os.path.abspath(path))
            self.assertIsNone(find_uart_map_for_reuse())

    def test_empty_probes_not_usable(self):
        self.assertFalse(uart_map_usable({"probes": [{"ok": False}]}))

    def test_slots_from_payload(self):
        payload = {
            "by_switch_id": {"0": "/dev/ttyUSB0", "1": "/dev/ttyUSB2"},
            "probes": [
                {"port": "/dev/ttyUSB0", "ok": True, "switch_id": 0},
                {"port": "/dev/ttyUSB2", "ok": True, "switch_id": 1},
            ],
        }
        u0, u1, u2, u3, detail = slots_from_uart_payload(payload)
        self.assertEqual(u0, "/dev/ttyUSB0")
        self.assertEqual(u1, "/dev/ttyUSB2")
        self.assertTrue(detail.get("reused"))
        self.assertFalse(detail.get("fallback"))

    def test_publish_refreshes(self):
        with tempfile.TemporaryDirectory() as wf:
            first = os.path.join(wf, "a.json")
            second = os.path.join(wf, "b.json")
            with open(first, "w", encoding="utf-8") as fh:
                fh.write('{"by_switch_id":{"0":"/dev/ttyUSB0"}}\n')
            with open(second, "w", encoding="utf-8") as fh:
                fh.write('{"by_switch_id":{"0":"/dev/ttyUSB9"}}\n')
            publish_uart_map(first, wf)
            publish_uart_map(second, wf)
            with open(os.path.join(wf, "uart_map.json"), encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertEqual(data["by_switch_id"]["0"], "/dev/ttyUSB9")

    def test_invalidate_drops_snapshot(self):
        payload = {
            "by_switch_id": {"0": "/dev/ttyUSB0"},
            "probes": [{"port": "/dev/ttyUSB0", "ok": True, "switch_id": 0}],
        }
        with tempfile.TemporaryDirectory() as td:
            path = save_uart_map(payload, td)
            self.assertTrue(os.path.isfile(path))
            removed = invalidate_uart_map_snapshots(None, path)
            self.assertIn(os.path.abspath(path), removed)
            self.assertFalse(os.path.isfile(path))
            self.assertIsNone(find_uart_map_for_reuse(path))


if __name__ == "__main__":
    unittest.main()
