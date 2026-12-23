#!/usr/bin/env python3
"""result.json contract: stamp, case_map direction, cases[] write-back."""
import json
import os
import re
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from comm.result_contract import (
    apply_case_map,
    build_entry_result,
    parse_case_map,
    run_stamp,
    write_workflow_result,
)


class ResultContractTest(unittest.TestCase):
    def test_stamp_has_no_underscore(self):
        stamp = run_stamp()
        self.assertRegex(stamp, r"^\d{14}$")
        self.assertIsNone(re.search(r"_", stamp))

    def test_case_map_is_case_id_to_item_id(self):
        preferred = parse_case_map({
            "TC-GPU-SW4-D2H": "gpu.sw4.d2h",
            "TC-GPU-SW4-P2P": "gpu.sw4.p2p_uni",
        })
        self.assertEqual(preferred["TC-GPU-SW4-D2H"], "gpu.sw4.d2h")

        legacy = parse_case_map({
            "gpu.sw4.d2h": "TC-GPU-SW4-D2H",
            "gpu.sw4.p2p_uni": "TC-GPU-SW4-P2P",
        })
        self.assertEqual(legacy["TC-GPU-SW4-D2H"], "gpu.sw4.d2h")
        self.assertEqual(legacy["TC-GPU-SW4-P2P"], "gpu.sw4.p2p_uni")

    def test_apply_writes_in_map_order_and_keeps_unmapped(self):
        items = [
            {"item_id": "gpu.sw4.h2d", "status": "FAIL", "name": "h2d"},
            {"item_id": "gpu.sw4.d2h", "status": "PASS", "metrics": {"gbps": 12}},
        ]
        rows = apply_case_map(items, case_map={
            "TC-D2H": "gpu.sw4.d2h",
            "TC-MISSING": "gpu.sw4.missing",
        })
        self.assertEqual(rows[0]["case_id"], "TC-D2H")
        self.assertEqual(rows[0]["status"], "PASS")
        self.assertEqual(rows[0]["metrics"]["gbps"], 12)
        self.assertEqual(rows[1]["case_id"], "TC-MISSING")
        self.assertEqual(rows[1]["status"], "ERROR")
        self.assertIn("not produced", rows[1]["message"])
        self.assertEqual(rows[2]["item_id"], "gpu.sw4.h2d")
        self.assertFalse(rows[2].get("case_id"))

    def test_build_entry_result_ids_follow_map(self):
        body = build_entry_result(
            entry="gpu_perf_main",
            status="FAIL",
            exit_code=1,
            cases=[{"item_id": "gpu.sw4.d2h", "status": "PASS"}],
            case_map={"TC-D2H": "gpu.sw4.d2h"},
        )
        self.assertEqual(body["kind"], "entry_result")
        self.assertEqual(body["status"], "FAIL")
        self.assertEqual(body["exit_code"], 1)
        self.assertEqual(body["case_ids"][0], "TC-D2H")
        self.assertEqual(body["cases"][0]["case_id"], "TC-D2H")
        self.assertEqual(body["case_id"], "TC-D2H")

    def test_workflow_error_stays_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_workflow_result(
                tmp,
                name="server_test",
                steps=[
                    {"step_id": "a", "status": "PASS"},
                    {"step_id": "b", "status": "ERROR"},
                ],
            )
            with open(os.path.join(tmp, "workflow_result.json"), encoding="utf-8") as fh:
                body = json.load(fh)
            self.assertEqual(body["status"], "ERROR")

    def test_shared_run_when_no_items(self):
        body = build_entry_result(
            entry="reboot_main",
            status="PASS",
            exit_code=0,
            case_ids=["TC-A", "TC-B"],
        )
        self.assertEqual([r["case_id"] for r in body["cases"]], ["TC-A", "TC-B"])
        self.assertTrue(all(r["item_id"] == "shared.run" for r in body["cases"]))
        self.assertTrue(all(r["status"] == "PASS" for r in body["cases"]))


if __name__ == "__main__":
    unittest.main()
