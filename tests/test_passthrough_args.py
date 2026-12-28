# -*- coding: utf-8 -*-
"""Passthrough argument errors stop before switchinfo on other entries too."""

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from click.testing import CliRunner

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from net_perf.remote_runner import argv_error as net_argv_error
from net_perf.remote_runner import build_argv as net_build_argv
from switch_stress.remote_runner import argv_error as switch_argv_error
from switch_stress.remote_runner import build_argv as switch_build_argv


class PassthroughArgTest(unittest.TestCase):
    def test_switch_stress_extra_type_error(self):
        argv = switch_build_argv(priority="P0", extra="--stress abc")
        err = switch_argv_error(argv)
        self.assertIn("invalid int value: 'abc'", err)
        self.assertEqual(switch_argv_error(switch_build_argv(priority="P0", extra="--stress 30")), "")

    def test_net_perf_extra_unknown_and_bad_value(self):
        self.assertEqual(
            net_argv_error(net_build_argv(mode="net", duration=15, extra="--proto tcp")),
            "",
        )
        self.assertEqual(
            net_argv_error(net_build_argv(mode="ib", extra="--size 512K")),
            "",
        )
        self.assertIn(
            "未知参数: --jobs",
            net_argv_error(net_build_argv(mode="net", extra="--jobs 2")),
        )
        self.assertEqual(
            net_argv_error(net_build_argv(mode="net", extra="--duration abc")),
            "--duration 必须是正整数",
        )

    def _invoke_bad(self, args, log_patch, start_patch, remote_patch):
        from sanitytest import cli

        runner = CliRunner()
        with tempfile.TemporaryDirectory() as tmp:
            with patch(log_patch, return_value=(tmp, "run")), \
                 patch(start_patch) as start, \
                 patch(remote_patch) as remote:
                result = runner.invoke(cli, args, catch_exceptions=False)
        return result, start, remote

    def test_switch_stress_bad_extra_stops_before_switchinfo(self):
        result, start, remote = self._invoke_bad(
            ["switch_stress_main", "192.168.10.211", "root", "x", "--extra", "--stress abc"],
            "switch_stress.cli_entry.resolve_run_log_dirs",
            "comm.standalone_switchinfo.StandaloneSwitchinfo.start",
            "switch_stress.remote_runner.run_remote",
        )
        self.assertEqual(result.exit_code, 2, result.output)
        start.assert_not_called()
        remote.assert_not_called()
        self.assertIn("参数解析失败，测试未开始", result.output)
        self.assertIn("invalid int value: 'abc'", result.output)

    def test_net_perf_bad_extra_stops_before_switchinfo(self):
        result, start, remote = self._invoke_bad(
            ["net_perf_main", "192.168.10.211", "root", "x", "--extra", "--duration abc"],
            "net_perf.cli_entry.resolve_run_log_dirs",
            "comm.standalone_switchinfo.StandaloneSwitchinfo.start",
            "net_perf.remote_runner.run_remote",
        )
        self.assertEqual(result.exit_code, 2, result.output)
        start.assert_not_called()
        remote.assert_not_called()
        self.assertIn("参数解析失败，测试未开始", result.output)
        self.assertIn("--duration 必须是正整数", result.output)


if __name__ == "__main__":
    unittest.main()
