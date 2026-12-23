# -*- coding: utf-8 -*-
"""Strict companion acceptance stays separate from the auto GPU path."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from comm.entry_registry import lookup
from comm.job_config import resolve_entry
from lt_stress.companion_stress import (
    companion_dir_for,
    overlap_requirement,
    run_gpu_with_companions,
)


ROWS = [
    {"device_bdf": "0000:81:00.0", "type": "USP", "switchid": 0, "parent": "0000:80:01.0",
     "class_code": "0x060400"},
    {"device_bdf": "0000:90:00.0", "type": "EP", "switchid": 0, "parent": "0000:82:00.0",
     "class_code": "0x030000", "driver": "nvidia"},
    {"device_bdf": "0000:83:00.0", "type": "EP", "switchid": 0, "parent": "0000:82:00.0",
     "class_code": "0x010802", "driver": "nvme"},
    {"device_bdf": "0000:85:00.0", "type": "EP", "switchid": 0, "parent": "0000:82:00.0",
     "class_code": "0x020000", "driver": "mlx5_core"},
    {"device_bdf": "0000:86:00.0", "type": "EP", "switchid": 0, "parent": "0000:82:00.0",
     "class_code": "0x020000", "driver": "mlx5_core"},
    {"device_bdf": "0000:a0:00.0", "type": "USP", "switchid": 1, "parent": "0000:80:02.0",
     "class_code": "0x060400"},
    {"device_bdf": "0000:a3:00.0", "type": "EP", "switchid": 1, "parent": "0000:a2:00.0",
     "class_code": "0x020000", "driver": "mlx5_core"},
]


class CompanionAcceptanceTest(unittest.TestCase):
    def test_alias_sets_require_and_multi_stress(self):
        name, suite = lookup("switch_system_burnin")
        self.assertEqual(name, "lt_stress_main")
        self.assertEqual(suite, "multi_stress")
        flat = {}
        self.assertEqual(resolve_entry(flat, "switch_system_burnin"), "lt_stress_main")
        self.assertEqual(flat["suite"], "multi_stress")
        self.assertEqual(flat["companion"], "require")

    def test_workflow_short_step_keeps_require(self):
        from comm.workflow import normalize_workflow_steps
        steps = normalize_workflow_steps({"steps": ["switch_system_burnin"]})
        self.assertEqual(steps[0]["entry"], "lt_stress_main")
        self.assertEqual(steps[0]["flat"]["companion"], "require")
        self.assertEqual(steps[0]["flat"]["suite"], "multi_stress")

    def test_require_overlap_uses_full_duration(self):
        self.assertEqual(overlap_requirement("auto", 28800, ["--duration", "8h"]), 28800 * 0.90)
        self.assertEqual(overlap_requirement("require", 28800, ["--duration", "8h"]), 0.0)

    def test_companion_dir_is_per_suite(self):
        self.assertEqual(
            companion_dir_for("/tmp/run", "mixed_stress"),
            "/tmp/run/companion/mixed_stress",
        )
        self.assertNotEqual(
            companion_dir_for("/tmp/run", "mixed_stress"),
            companion_dir_for("/tmp/run", "multi_stress"),
        )

    def test_require_without_inventory_is_error_and_does_not_start_gpu(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = {
                "mode": "require",
                "disks": [], "disk_error": "", "nics": [], "nics_up": [],
                "run_disk": False, "run_net": False,
                "precondition_error": "前置条件不满足: 缺少 DUT 192.0.2.10 的资源清单",
            }
            with mock.patch("lt_stress.companion_stress.plan_companions", return_value=plan), \
                    mock.patch("lt_stress.companion_stress.subprocess.run") as run:
                rc = run_gpu_with_companions(
                    ["bash", "-lc", "exit 0"],
                    suite="mixed_stress",
                    suite_argv=["--duration", "1"],
                    log_dir=tmp,
                    repo_root=".",
                    mode="require",
                    host="192.0.2.10",
                )
            self.assertEqual(rc, 2)
            run.assert_not_called()
            with open(os.path.join(tmp, "result.json"), encoding="utf-8") as fh:
                result = json.load(fh)
            self.assertEqual(result["status"], "ERROR")
            self.assertIn("资源清单", result["stop_reason"])

    def test_auto_without_devices_still_returns_gpu_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = {
                "mode": "auto",
                "disks": [], "disk_error": "", "nics": [], "nics_up": [],
                "run_disk": False, "run_net": False,
            }
            with mock.patch("lt_stress.companion_stress.plan_companions", return_value=plan):
                rc = run_gpu_with_companions(
                    ["bash", "-lc", "exit 0"],
                    suite="mixed_stress",
                    suite_argv=["--duration", "1"],
                    log_dir=tmp,
                    repo_root=".",
                )
            self.assertEqual(rc, 0)
            with open(os.path.join(tmp, "result.json"), encoding="utf-8") as fh:
                result = json.load(fh)
            self.assertEqual(result["status"], "PASS")

    def test_require_plan_rejects_devices_on_another_switch(self):
        from lt_stress.companion_stress import _require_plan

        base = {
            "disks": [{"bdf": "0000:83:00.0", "name": "nvme2n1", "serial": "DISK0", "path": "/dev/nvme2n1"}],
            "nics": ["0000:85:00.0", "0000:a3:00.0"],
            "nics_up": ["0000:85:00.0", "0000:a3:00.0"],
            "run_disk": True, "run_net": True, "disk_error": "",
        }
        inventory = {
            "hosts": {
                "192.0.2.10": {
                    "switch_id": "0",
                    "raw_disks": [{"serial": "DISK0", "namespace": "nvme2n1"}],
                    "traffic_nics": ["0000:85:00.0", "0000:a3:00.0"],
                }
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            inv = os.path.join(tmp, "dut_resources.json")
            info = os.path.join(tmp, "switchinfo_std.json")
            with open(inv, "w", encoding="utf-8") as fh:
                json.dump(inventory, fh)
            with open(info, "w", encoding="utf-8") as fh:
                json.dump(ROWS, fh)
            plan = _require_plan(base, info, "192.0.2.10", inv)
        self.assertIn("目标 Switch", plan["precondition_error"])

    def test_explicit_inventory_does_not_fall_back(self):
        from comm.dut_resources import load_inventory

        with tempfile.TemporaryDirectory() as tmp:
            other = os.path.join(tmp, "dut_resources.yaml")
            with open(other, "w", encoding="utf-8") as fh:
                fh.write("hosts:\n  '192.0.2.10':\n    switch_id: '0'\n")
            missing = os.path.join(tmp, "missing.yaml")
            old = os.environ.get("DUT_RESOURCE_INVENTORY")
            os.environ["DUT_RESOURCE_INVENTORY"] = other
            try:
                with self.assertRaises(FileNotFoundError):
                    load_inventory(missing)
            finally:
                if old is None:
                    os.environ.pop("DUT_RESOURCE_INVENTORY", None)
                else:
                    os.environ["DUT_RESOURCE_INVENTORY"] = old

    def test_require_ssh_budget_covers_default_multi_duration(self):
        from lt_stress.companion_stress import companion_ssh_budget

        budget = companion_ssh_budget("multi_stress", [])
        self.assertGreater(budget, 72 * 3600)
        self.assertGreater(budget, 86400)

    def test_gpu_stab_budget_reads_scenario_duration(self):
        from lt_stress.companion_stress import companion_ssh_budget, effective_duration

        argv = ["--scenario", "all_reduce"]
        self.assertEqual(effective_duration("gpu_stab", argv), 48 * 3600)
        self.assertGreater(companion_ssh_budget("gpu_stab", argv), 48 * 3600)

    def test_ready_sample_does_not_require_gpu_before_suite_starts(self):
        from lt_stress.companion_stress import _sample

        plan = {"mode": "require", "disks": [], "run_net": False,
                "path": {"gpus": [{"bdf": "0000:90:00.0"}]}}
        values = _sample(plan, None, include_gpu=False)
        self.assertEqual(values, [])

    def test_local_require_uses_the_only_inventory_host(self):
        from lt_stress.companion_stress import resolve_inventory_host

        with tempfile.TemporaryDirectory() as tmp:
            inv = os.path.join(tmp, "dut_resources.json")
            with open(inv, "w", encoding="utf-8") as fh:
                json.dump({"hosts": {"192.0.2.10": {"switch_id": "0"}}}, fh)
            self.assertEqual(resolve_inventory_host("", inv), "192.0.2.10")

    def test_require_missing_result_is_evidence_error(self):
        from lt_stress.cli_entry import _write_companion_index

        with tempfile.TemporaryDirectory() as tmp:
            rows = _write_companion_index(tmp, "require", [{
                "suite": "multi_stress", "rc": 0,
                "companion_dir": os.path.join(tmp, "companion", "multi_stress"),
            }])
            self.assertEqual(rows[0]["status"], "ERROR")
            self.assertEqual(rows[0]["rc"], 2)
            self.assertIn("验收证据不足", rows[0]["stop_reason"])

    def test_truncated_result_is_evidence_error(self):
        from lt_stress.cli_entry import _write_companion_index

        with tempfile.TemporaryDirectory() as tmp:
            companion = os.path.join(tmp, "companion", "multi_stress")
            os.makedirs(companion)
            with open(os.path.join(companion, "plan.json"), "w", encoding="utf-8") as fh:
                fh.write('{"mode":"require"}')
            with open(os.path.join(companion, "result.json"), "w", encoding="utf-8") as fh:
                fh.write('{"status":"PASS"')
            rows = _write_companion_index(tmp, "require", [{
                "suite": "multi_stress", "rc": 0, "companion_dir": companion,
            }])
            self.assertEqual(rows[0]["status"], "ERROR")
            self.assertEqual(rows[0]["rc"], 2)

    def test_live_path_rejects_missing_gpu(self):
        from lt_stress.companion_stress import live_path_error

        plan = {
            "target_switch": "0",
            "inventory_usp": "",
            "disks": [{"bdf": "0000:83:00.0"}],
            "nics_up": ["0000:85:00.0", "0000:86:00.0"],
            "path": {"gpus": [{"bdf": "0000:90:00.0"}]},
        }
        err = live_path_error(plan, "")
        self.assertIn("现场缺少设备", err)

    def test_require_plan_accepts_one_switch(self):
        from lt_stress.companion_stress import _require_plan

        rows = [row for row in ROWS if row.get("switchid") == 0 or row.get("type") == "USP" and row.get("switchid") == 0]
        rows = [row for row in ROWS if str(row.get("switchid")) == "0"]
        base = {
            "disks": [{"bdf": "0000:83:00.0", "name": "nvme2n1", "serial": "DISK0", "path": "/dev/nvme2n1"}],
            "nics": ["0000:85:00.0", "0000:86:00.0"],
            "nics_up": ["0000:85:00.0", "0000:86:00.0"],
            "run_disk": True, "run_net": True, "disk_error": "",
        }
        inventory = {
            "hosts": {
                "192.0.2.10": {
                    "switch_id": "0",
                    "raw_disks": [{"serial": "DISK0"}],
                    "traffic_nics": ["0000:85:00.0", "0000:86:00.0"],
                }
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            inv = os.path.join(tmp, "dut_resources.json")
            info = os.path.join(tmp, "switchinfo_std.json")
            with open(inv, "w", encoding="utf-8") as fh:
                json.dump(inventory, fh)
            with open(info, "w", encoding="utf-8") as fh:
                json.dump(rows, fh)
            plan = _require_plan(base, info, "192.0.2.10", inv)
        self.assertEqual(plan.get("precondition_error"), "")
        self.assertTrue(plan["run_disk"] and plan["run_net"])
        self.assertEqual(plan["target_switch"], "0")
        self.assertEqual(plan["disk_authorization"], "inventory")


if __name__ == "__main__":
    unittest.main()
