# -*- coding: utf-8 -*-
"""This-run evidence and standalone finish must fail closed."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from click.testing import CliRunner

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _healthy_summary(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"pass": True, "checks": []}, fh)


class EntryEvidenceTest(unittest.TestCase):
    def _invoke(self, args, log_root, patches):
        from sanitytest import cli

        runner = CliRunner()
        with patch("comm.standalone_switchinfo.StandaloneSwitchinfo.start"), \
             patch("comm.standalone_switchinfo.StandaloneSwitchinfo.finish", return_value=0):
            stacked = []
            try:
                for item in patches:
                    stacked.append(item)
                    item.start()
                return runner.invoke(cli, args, catch_exceptions=False)
            finally:
                for item in reversed(stacked):
                    item.stop()

    def test_gpu_pull_failure_fails_even_when_remote_rc_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._invoke(
                ["gpu_perf_main", "h", "u", "p", "--quick"],
                tmp,
                [
                    patch("gpu_perf.cli_entry.resolve_run_log_dirs", return_value=(tmp, "run")),
                    patch("gpu_perf.cli_entry._ensure_host"),
                    patch("gpu_perf.cli_entry._prepare_tool", return_value=("diag", None)),
                    patch("stress.reboottest.runner.prepare_host_support_files", return_value="diag"),
                    patch("stress.reboottest.remote_checks.resolve_diag_bin", return_value="/home/diag/diagnostics"),
                    patch("gpu_perf.remote_runner.run_remote", return_value=(0, None)),
                ],
            )
            self.assertNotEqual(result.exit_code, 0)

    def test_net_pull_failure_fails_even_when_remote_rc_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._invoke(
                ["net_perf_main", "h", "u", "p"],
                tmp,
                [
                    patch("net_perf.cli_entry.resolve_run_log_dirs", return_value=(tmp, "run")),
                    patch("net_perf.cli_entry._ensure_host"),
                    patch("net_perf.remote_runner.run_remote", return_value=(0, None)),
                ],
            )
            self.assertNotEqual(result.exit_code, 0)

    def test_switch_stress_pull_failure_fails_even_when_remote_rc_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._invoke(
                ["switch_stress_main", "h", "u", "p"],
                tmp,
                [
                    patch("switch_stress.cli_entry.resolve_run_log_dirs", return_value=(tmp, "run")),
                    patch("switch_stress.cli_entry._ensure_host"),
                    patch("switch_stress.cli_entry._prepare_tool", return_value=("diag", None)),
                    patch("stress.reboottest.runner.prepare_host_support_files", return_value="diag"),
                    patch("stress.reboottest.remote_checks.resolve_diag_bin", return_value="/home/diag/diagnostics"),
                    patch("switch_stress.remote_runner.run_remote", return_value=(0, None)),
                ],
            )
            self.assertNotEqual(result.exit_code, 0)

    def test_net_skip_plus_failed_finish_fails(self):
        from sanitytest import cli

        with tempfile.TemporaryDirectory() as tmp:
            runner = CliRunner()
            with patch("net_perf.cli_entry.resolve_run_log_dirs", return_value=(tmp, "run")), \
                 patch("comm.standalone_switchinfo.StandaloneSwitchinfo.start"), \
                 patch("comm.standalone_switchinfo.StandaloneSwitchinfo.finish", return_value=1), \
                 patch("net_perf.cli_entry._switch_nics_connected", return_value=False):
                result = runner.invoke(
                    cli,
                    ["net_perf_main", "--local", "--require-switch-link"],
                    catch_exceptions=False,
                )
            self.assertNotEqual(result.exit_code, 0)

    def test_nvme_missing_pass_is_not_success(self):
        from sanitytest import cli

        with tempfile.TemporaryDirectory() as tmp:
            def fake_local(argv, logger=None, **_kwargs):
                summary = os.path.join(tmp, "run", "summary.json")
                os.makedirs(os.path.dirname(summary), exist_ok=True)
                with open(summary, "w", encoding="utf-8") as fh:
                    json.dump({"cases": []}, fh)
                return 0

            runner = CliRunner()
            with patch("nvme_perf.cli_entry.resolve_run_log_dirs", return_value=(tmp, "run")), \
                 patch("comm.standalone_switchinfo.StandaloneSwitchinfo.start"), \
                 patch("comm.standalone_switchinfo.StandaloneSwitchinfo.finish", return_value=0), \
                 patch("nvme_perf.remote_runner.run_local", side_effect=fake_local):
                result = runner.invoke(
                    cli, ["nvme_perf_main", "--local"], catch_exceptions=False,
                )
            self.assertNotEqual(result.exit_code, 0)

    def test_nvme_skipped_without_pass_is_not_success(self):
        from sanitytest import cli

        with tempfile.TemporaryDirectory() as tmp:
            def fake_local(argv, logger=None, **_kwargs):
                summary = os.path.join(tmp, "run", "summary.json")
                os.makedirs(os.path.dirname(summary), exist_ok=True)
                with open(summary, "w", encoding="utf-8") as fh:
                    json.dump({"skipped": True, "cases": []}, fh)
                return 0

            runner = CliRunner()
            with patch("nvme_perf.cli_entry.resolve_run_log_dirs", return_value=(tmp, "run")), \
                 patch("comm.standalone_switchinfo.StandaloneSwitchinfo.start"), \
                 patch("comm.standalone_switchinfo.StandaloneSwitchinfo.finish", return_value=0), \
                 patch("nvme_perf.remote_runner.run_local", side_effect=fake_local):
                result = runner.invoke(
                    cli, ["nvme_perf_main", "--local"], catch_exceptions=False,
                )
            self.assertNotEqual(result.exit_code, 0)

    def test_nvme_pass_flag_does_not_hide_failed_case(self):
        from sanitytest import cli

        with tempfile.TemporaryDirectory() as tmp:
            def fake_local(argv, logger=None, **_kwargs):
                summary = os.path.join(tmp, "run", "summary.json")
                os.makedirs(os.path.dirname(summary), exist_ok=True)
                with open(summary, "w", encoding="utf-8") as fh:
                    json.dump({
                        "pass": True,
                        "cases": [{"item_id": "nvme.single.perf", "status": "FAIL"}],
                    }, fh)
                return 0

            runner = CliRunner()
            with patch("nvme_perf.cli_entry.resolve_run_log_dirs", return_value=(tmp, "run")), \
                 patch("comm.standalone_switchinfo.StandaloneSwitchinfo.start"), \
                 patch("comm.standalone_switchinfo.StandaloneSwitchinfo.finish", return_value=0), \
                 patch("nvme_perf.remote_runner.run_local", side_effect=fake_local):
                result = runner.invoke(
                    cli, ["nvme_perf_main", "--local"], catch_exceptions=False,
                )
            self.assertNotEqual(result.exit_code, 0)

    def test_nvme_skip_plus_failed_finish_fails(self):
        from sanitytest import cli

        with tempfile.TemporaryDirectory() as tmp:
            def fake_local(argv, logger=None, **_kwargs):
                summary = os.path.join(tmp, "run", "summary.json")
                os.makedirs(os.path.dirname(summary), exist_ok=True)
                with open(summary, "w", encoding="utf-8") as fh:
                    json.dump({"skipped": True, "pass": True, "cases": []}, fh)
                return 0

            runner = CliRunner()
            with patch("nvme_perf.cli_entry.resolve_run_log_dirs", return_value=(tmp, "run")), \
                 patch("comm.standalone_switchinfo.StandaloneSwitchinfo.start"), \
                 patch("comm.standalone_switchinfo.StandaloneSwitchinfo.finish", return_value=1), \
                 patch("nvme_perf.remote_runner.run_local", side_effect=fake_local):
                result = runner.invoke(
                    cli, ["nvme_perf_main", "--local"], catch_exceptions=False,
                )
            self.assertNotEqual(result.exit_code, 0)

    def test_net_local_success_requires_this_run_summary_in_pull_to(self):
        from sanitytest import cli

        with tempfile.TemporaryDirectory() as tmp:
            stale = os.path.join(tmp, "stale_pkg", "logs", "net_old", "summary.json")
            _healthy_summary(stale)

            def fake_local(argv, logger=None, pull_to=None, **_kwargs):
                dest = os.path.join(pull_to, "net_this", "summary.json")
                _healthy_summary(dest)
                return 0

            runner = CliRunner()
            with patch("net_perf.cli_entry.resolve_run_log_dirs", return_value=(tmp, "run")), \
                 patch("comm.standalone_switchinfo.StandaloneSwitchinfo.start"), \
                 patch("comm.standalone_switchinfo.StandaloneSwitchinfo.finish", return_value=0), \
                 patch("net_perf.remote_runner.run_local", side_effect=fake_local):
                result = runner.invoke(
                    cli, ["net_perf_main", "--local", "--duration", "1"],
                    catch_exceptions=False,
                )
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertTrue(os.path.isfile(os.path.join(tmp, "run", "net_this", "summary.json")))

    def test_net_local_ignores_stale_package_summary(self):
        from sanitytest import cli

        with tempfile.TemporaryDirectory() as tmp:
            stale = os.path.join(tmp, "package_logs", "net_old", "summary.json")
            _healthy_summary(stale)

            def fake_local(argv, logger=None, pull_to=None, **_kwargs):
                return 0

            runner = CliRunner()
            with patch("net_perf.cli_entry.resolve_run_log_dirs", return_value=(tmp, "run")), \
                 patch("comm.standalone_switchinfo.StandaloneSwitchinfo.start"), \
                 patch("comm.standalone_switchinfo.StandaloneSwitchinfo.finish", return_value=0), \
                 patch("net_perf.remote_runner.run_local", side_effect=fake_local):
                result = runner.invoke(
                    cli, ["net_perf_main", "--local"],
                    catch_exceptions=False,
                )
            self.assertNotEqual(result.exit_code, 0)

    def test_gpu_early_failure_writes_result_json(self):
        from sanitytest import cli

        with tempfile.TemporaryDirectory() as tmp:
            runner = CliRunner()
            with patch("gpu_perf.cli_entry.resolve_run_log_dirs", return_value=(tmp, "run")), \
                 patch(
                     "comm.standalone_switchinfo.StandaloneSwitchinfo.start",
                     side_effect=SystemExit(1),
                 ):
                result = runner.invoke(
                    cli, ["gpu_perf_main", "h", "u", "p", "--quick"],
                    catch_exceptions=False,
                )
            self.assertEqual(result.exit_code, 1)
            self.assertTrue(os.path.isfile(os.path.join(tmp, "run", "result.json")))
            with open(os.path.join(tmp, "run", "result.json"), encoding="utf-8") as fh:
                payload = json.load(fh)
            self.assertEqual(payload["status"], "FAIL")

    def test_gpu_perf_empty_checks_are_not_a_pass(self):
        path = os.path.join(ROOT, "gpu_perf", "run_gpu_perf.py")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("nvidia-smi 没有列出 GPU", text)
        self.assertIn("没有可判定的 GPU 测试项", text)

    def test_lane_margin_early_failure_writes_result_json(self):
        from sanitytest import cli

        with tempfile.TemporaryDirectory() as tmp:
            runner = CliRunner()
            with patch("comm.lane_margin_entry.resolve_run_log_dirs", return_value=(tmp, "run")), \
                 patch("comm.run_snapshots.clear_remote_leftover_snapshots"), \
                 patch(
                     "comm.standalone_switchinfo.StandaloneSwitchinfo.start",
                     side_effect=SystemExit(1),
                 ):
                result = runner.invoke(
                    cli, ["lane_margin_main", "h", "u", "p"],
                    catch_exceptions=False,
                )
            self.assertEqual(result.exit_code, 1)
            self.assertTrue(os.path.isfile(os.path.join(tmp, "run", "result.json")))
            with open(os.path.join(tmp, "run", "result.json"), encoding="utf-8") as fh:
                payload = json.load(fh)
            self.assertEqual(payload["status"], "FAIL")


if __name__ == "__main__":
    unittest.main()
