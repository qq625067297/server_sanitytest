#!/usr/bin/env python3
"""用户入口：帮助说明、失败原因和示例配置。"""
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from comm.entry_support import failure_reason


class UserEntryTest(unittest.TestCase):
    def _help(self, *args):
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "sanitytest.py"), *args, "--help"],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_root_help_points_to_direct_entry(self):
        text = self._help()
        self.assertIn("gpu_perf_main HOST USER PASS --quick", text)
        self.assertIn("switch_stress_main --list", text)

    def test_switch_crosslink_help_is_about_this_entry(self):
        text = self._help("switch_stress_main")
        self.assertIn("不写则本入口不配置 fabric", text)
        self.assertNotIn("FUN_023 / mixed_stress", text)

    def test_failure_reason_reads_this_run_log(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "run.log")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(
                    "正在识别 GPU\n"
                    "2026-12-26 12:50:13,432 - gpu_perf - INFO - 161 - 没有发现 NVIDIA 或燧原 GPU\n"
                )
            self.assertEqual(
                failure_reason(td, 1),
                "没有发现 NVIDIA 或燧原 GPU",
            )

    def test_example_job_has_no_lab_address(self):
        path = os.path.join(ROOT, "comm", "config", "job.example.yaml")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("example.invalid", text)
        self.assertNotIn("192.168.10.175", text)

    def test_example_workflow_collects_baseline_before_reboot(self):
        import yaml
        path = os.path.join(ROOT, "comm", "config", "workflow.example.yaml")
        with open(path, encoding="utf-8") as fh:
            job = yaml.safe_load(fh)
        entries = [step.get("entry") for step in job["workflow"]["steps"]]
        self.assertIn("switchinfo_baseline_main", entries)
        self.assertLess(
            entries.index("switchinfo_baseline_main"),
            entries.index("reboot_main"),
        )


if __name__ == "__main__":
    unittest.main()
