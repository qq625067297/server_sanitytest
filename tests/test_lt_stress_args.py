# -*- coding: utf-8 -*-
"""Suite argument errors must stop before switchinfo and stay in the verdict."""

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from click.testing import CliRunner

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lt_stress.remote_runner import argparse_error_line, suite_argv_error, suite_help_text


class LtStressArgCheckTest(unittest.TestCase):
    def test_jobs_list_is_rejected(self):
        err = suite_argv_error("lt_loop", ["-j", "5,6"])
        self.assertIn("invalid int value: '5,6'", err)
        self.assertIn("pcie_lt_test.py: error:", err)

    def test_mode_list_and_integer_jobs_parse(self):
        self.assertEqual(suite_argv_error("lt_loop", ["5,6"]), "")
        self.assertEqual(suite_argv_error("lt_loop", ["-j", "2"]), "")
        self.assertEqual(suite_argv_error("lt_loop", []), "")

    def test_workflow_extras_parse(self):
        self.assertEqual(
            suite_argv_error("mixed_stress", ["--duration", "300", "--burn", "--crosslink", "auto"]),
            "",
        )
        self.assertEqual(
            suite_argv_error(
                "multi_stress",
                ["--duration", "3600", "--item-duration", "600", "--crosslink", "0 20 0 1 4 0"],
            ),
            "",
        )

    def test_help_still_loads_after_parse(self):
        self.assertIn("-j", suite_help_text("lt_loop"))
        mixed_help = suite_help_text("mixed_stress")
        self.assertIn("--duration", mixed_help)
        self.assertIn("未传则不配置", mixed_help)
        self.assertNotIn("不写则默认 auto", mixed_help)
        self.assertIn("--item-duration", suite_help_text("multi_stress"))

    def test_mixed_diagnostics_skips_when_crosslink_omitted(self):
        import subprocess

        script = r"""
import os, sys, tempfile
from pathlib import Path
from unittest.mock import Mock, patch
root = sys.argv[1]
sys.path.insert(0, os.path.join(root, "lt_stress", "mixed_stress"))
from core.ms_runners import _run_diagnostics_once

class Cfg:
    diag_profile = 1
    crosslink = ""
    diag_cs_config = ""

logger = Mock()
with patch("core.ms_runners._resolve_diagnostics_pkg") as resolve:
    _run_diagnostics_once(Cfg(), Path(tempfile.gettempdir()), logger)
assert not resolve.called, "omitted crosslink must not resolve diagnostics"
assert logger.info.called
"""
        result = subprocess.run(
            [sys.executable, "-c", script, ROOT],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_argparse_error_line(self):
        text = "usage: pcie_lt_test.py [-h]\npcie_lt_test.py: error: argument -j/--jobs: invalid int value: '5,6'\n"
        self.assertEqual(
            argparse_error_line(text),
            "pcie_lt_test.py: error: argument -j/--jobs: invalid int value: '5,6'",
        )

    def test_bad_jobs_stop_before_switchinfo(self):
        from sanitytest import cli

        runner = CliRunner()
        with tempfile.TemporaryDirectory() as tmp:
            with patch("lt_stress.cli_entry.resolve_run_log_dirs", return_value=(tmp, "run")), \
                 patch("comm.standalone_switchinfo.StandaloneSwitchinfo.start") as start, \
                 patch("lt_stress.remote_runner.run_remote_many") as remote:
                result = runner.invoke(
                    cli,
                    [
                        "lt_stress_main", "192.168.10.211", "root", "x",
                        "--suite", "lt_loop", "--extra", "-j 5,6",
                    ],
                    catch_exceptions=False,
                )
        self.assertEqual(result.exit_code, 2, result.output)
        start.assert_not_called()
        remote.assert_not_called()
        self.assertIn("参数解析失败，测试未开始", result.output)
        self.assertIn("invalid int value: '5,6'", result.output)
        self.assertNotIn("测试前收集 switchinfo", result.output)
        self.assertNotIn("测试后收集 switchinfo", result.output)


if __name__ == "__main__":
    unittest.main()
