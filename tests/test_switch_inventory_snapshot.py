# -*- coding: utf-8 -*-
import json
import os
import tempfile
import unittest

from comm.switch_inventory_snapshot import (
    build_inventory_payload,
    find_inventory_for_reuse,
    invalidate_inventory_snapshots,
    inventory_usable,
    load_inventory,
    publish_inventory,
    rows_as_lt_list,
    rows_from_inventory,
    save_inventory,
)


class SwitchInventorySnapshotTest(unittest.TestCase):
    def test_usable_save_load_reuse(self):
        rows = [
            {
                "index": 0,
                "name": "SW0",
                "switch_id": "0",
                "sn": "AAA",
                "fw_version": "1.0",
                "nvme_name": "nvme0",
                "pci_addr": "0000:0a:00.0",
                "type": "USP",
            },
            {
                "index": 1,
                "name": "SW1",
                "switch_id": "1",
                "sn": "BBB",
                "fw_version": "1.0",
                "nvme_name": "nvme1",
                "pci_addr": "0000:90:00.0",
                "type": "USP",
            },
        ]
        payload = build_inventory_payload(rows, host="1.2.3.4", diag_tools="diag")
        self.assertTrue(inventory_usable(payload))
        self.assertFalse(inventory_usable({}))
        with tempfile.TemporaryDirectory() as td:
            path = save_inventory(payload, td)
            self.assertTrue(path and path.endswith("switch_inventory.json"))
            loaded = load_inventory(path)
            self.assertEqual(len(rows_from_inventory(loaded)), 2)
            hit = find_inventory_for_reuse(path)
            self.assertEqual(hit, os.path.abspath(path))
            self.assertIsNone(find_inventory_for_reuse())
            lt = rows_as_lt_list(rows_from_inventory(loaded))
            self.assertEqual(lt[0]["fw"], "1.0")
            self.assertEqual(lt[0]["mep_bdf"], "0000:0a:00.0")

    def test_publish_and_invalidate(self):
        with tempfile.TemporaryDirectory() as wf:
            first = os.path.join(wf, "a.json")
            with open(first, "w", encoding="utf-8") as fh:
                json.dump({"switches": [{"index": 0}]}, fh)
            publish_inventory(first, wf)
            dst = os.path.join(wf, "switch_inventory.json")
            self.assertTrue(os.path.isfile(dst))
            removed = invalidate_inventory_snapshots(None, dst)
            self.assertIn(os.path.abspath(dst), removed)
            self.assertFalse(os.path.isfile(dst))


if __name__ == "__main__":
    unittest.main()
