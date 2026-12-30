#!/usr/bin/env python3
"""reboot --crosslink json path: upload local file, else use DUT path."""
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from comm.crosslink_fun import CROSSLINK_REMOTE_JSON
from stress.reboottest.cli import resolve_crosslink_arg


class _Log(object):
    handlers = []

    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


class RebootCrosslinkPathTest(unittest.TestCase):
    def test_local_json_uploads_to_dut(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "crosslink.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{}")
            with mock.patch("stress.reboottest.remote_checks.resolve_diag_bin", return_value="/home/diag/diagnostics"):
                with mock.patch("comm.ssh_ops.remotecmd", return_value=0) as remote_cmd:
                    with mock.patch("comm.ssh_ops.remotecp", return_value=0) as put:
                        got = resolve_crosslink_arg(
                            _Log(), "192.168.10.220", "root", "1",
                            "diagnostics_release", path,
                        )
            self.assertEqual(got, CROSSLINK_REMOTE_JSON)
            put.assert_called_once()
            self.assertEqual(put.call_args[0][0], os.path.abspath(path))
            self.assertEqual(put.call_args[0][1], CROSSLINK_REMOTE_JSON)
            remote_cmd.assert_not_called()

    def test_missing_local_uses_dut_path(self):
        remote = "/home/diagnostics_release/crosslink.json"
        with mock.patch("stress.reboottest.remote_checks.resolve_diag_bin", return_value="/home/diag/diagnostics"):
            with mock.patch("comm.ssh_ops.remotecp") as put:
                with mock.patch("comm.ssh_ops.remotecmd", return_value=0) as remote_cmd:
                    got = resolve_crosslink_arg(
                        _Log(), "192.168.10.220", "root", "1",
                        "diagnostics_release", remote,
                    )
        self.assertEqual(got, remote)
        put.assert_not_called()
        self.assertEqual(remote_cmd.call_count, 1)
        self.assertIn(remote, remote_cmd.call_args[0][0])
        self.assertNotIn("find ", remote_cmd.call_args[0][0])

    def test_relative_name_does_not_search_diag_home(self):
        spec = "crosslink.json"
        with mock.patch("stress.reboottest.remote_checks.resolve_diag_bin", return_value="/home/diag/diagnostics"):
            with mock.patch("comm.ssh_ops.remotecmd", return_value=1) as remote_cmd:
                with self.assertRaises(RuntimeError):
                    resolve_crosslink_arg(
                        _Log(), "192.168.10.220", "root", "1",
                        "diagnostics_release", spec,
                    )
        checked = [call[0][0] for call in remote_cmd.call_args_list]
        self.assertEqual(len(checked), 1)
        self.assertIn("crosslink.json", checked[0])
        self.assertNotIn("/home/diagnostics_release/crosslink.json", checked[0])

    def test_missing_local_and_dut_raises(self):
        remote = "/data/server_sanitytest/server_sanitytest/crosslink.json"
        with mock.patch("stress.reboottest.remote_checks.resolve_diag_bin", return_value="/home/diag/diagnostics"):
            with mock.patch("comm.ssh_ops.remotecmd", return_value=1):
                with self.assertRaises(RuntimeError) as ctx:
                    resolve_crosslink_arg(
                        _Log(), "192.168.10.220", "root", "1",
                        "diagnostics_release", remote,
                    )
        self.assertIn(remote, str(ctx.exception))

    def test_post_check_uploads_json_then_fails_skipped_set(self):
        from stress.reboottest import runner

        order = []

        def fake_ensure(*_args, **_kwargs):
            order.append("upload")
            return "/var/tmp/crosslink.json"

        def fake_capture(*_args, **_kwargs):
            order.append("set")
            return 0, (
                "[WARNING]:usp/dsp switch or port is None, skip this config.\n"
                "Parse json parameters end.\n"
                "Fabric configuration by pairs end.\n"
            )

        runner.diag_tools = "diagnostics_release"
        runner.crosslink = "/data/hw-runs/crosslink-0.json"
        with mock.patch(
            "comm.crosslink_fun.ensure_crosslink_json_before_set", side_effect=fake_ensure,
        ), mock.patch(
            "comm.crosslink_fun._diag_capture", side_effect=fake_capture,
        ), mock.patch(
            "comm.crosslink_fun._live_switch_meps", return_value=[],
        ), mock.patch(
            "stress.reboottest.remote_checks.is_dut_diag_bin", return_value=False,
        ), mock.patch(
            "stress.reboottest.runner.run_switchinfo_check", return_value=(0, True, [], True),
        ), mock.patch(
            "stress.reboottest.runner.switchinfo_snapshot_ok", return_value=False,
        ), mock.patch(
            "stress.reboottest.runner.fetch_remote_error_info", return_value={},
        ):
            got, _error_info, _copied = runner.collect_iteration_post_checks(
                _Log(), "192.168.10.211", "root", "1", 30, 1, 1, 30,
                None, None, crosslink_arg="/var/tmp/crosslink.json",
            )
        self.assertEqual(order, ["upload", "set"])
        self.assertEqual(got.get("error_code"), "crosslink_failed")

    def test_post_check_resolves_auto_after_reboot(self):
        from stress.reboottest import runner

        order = []

        def fake_resolve(logger, host, username, password, tool, spec):
            order.append("resolve:%s" % spec)
            return "0 20 0 1 4 0"

        def fake_capture(_logger, _host, _user, _password, _diag, args, _timeout=None):
            argv = [str(a) for a in (args or [])]
            if "cs" in argv and "set" in argv:
                order.append("set")
                return 0, (
                    "Fabric set switch-0 port-20 as usp success\n"
                    "Fabric set switch-1 port-4 as dsp success\n"
                )
            if "--list" in argv:
                return 0, "0) sw0\n1) sw1\n"
            return 0, (
                "5      20      F-USP    512     512    512     Gen5 / Gen5    x16 / x16    Common without ssc    0       UP\n"
                "1      4       F-DSP    512     512    512     Gen5 / Gen5    x16 / x16    Common without ssc    0       UP\n"
            )

        runner.diag_tools = "diagnostics_release"
        runner.crosslink = "auto"
        with mock.patch(
            "stress.reboottest.cli.resolve_crosslink_arg", side_effect=fake_resolve,
        ), mock.patch(
            "comm.crosslink_fun._diag_capture", side_effect=fake_capture,
        ), mock.patch(
            "comm.crosslink_fun._live_switch_meps", return_value=[],
        ), mock.patch(
            "stress.reboottest.remote_checks.is_dut_diag_bin", return_value=False,
        ), mock.patch(
            "stress.reboottest.runner.run_switchinfo_check", return_value=(0, True, [], True),
        ), mock.patch(
            "stress.reboottest.runner.switchinfo_snapshot_ok", return_value=False,
        ), mock.patch(
            "stress.reboottest.runner.fetch_remote_error_info", return_value={},
        ):
            runner.collect_iteration_post_checks(
                _Log(), "192.168.10.211", "root", "1", 30, 1, 1, 30,
                None, None, crosslink_arg="auto",
            )
        self.assertEqual(order, ["resolve:auto", "set"])

    def test_post_check_fails_when_port_all_has_no_fabric(self):
        from stress.reboottest import runner

        def fake_resolve(*_args, **_kwargs):
            return "0 20 0 1 4 0"

        def fake_capture(_logger, _host, _user, _password, _diag, args, _timeout=None):
            argv = [str(a) for a in (args or [])]
            if "cs" in argv and "set" in argv:
                return 0, (
                    "Fabric set switch-0 port-20 as usp success\n"
                    "Fabric set switch-1 port-4 as dsp success\n"
                )
            if "--list" in argv:
                return 0, "0) sw0\n"
            return 0, "0      0       DSP      4096    256    512     Gen1 / Gen5    x16 / x16    Common without ssc    17      UP\n"

        runner.diag_tools = "diagnostics_release"
        runner.crosslink = "auto"
        with mock.patch(
            "stress.reboottest.cli.resolve_crosslink_arg", side_effect=fake_resolve,
        ), mock.patch(
            "comm.crosslink_fun._diag_capture", side_effect=fake_capture,
        ), mock.patch(
            "comm.crosslink_fun._live_switch_meps", return_value=[],
        ), mock.patch(
            "stress.reboottest.remote_checks.is_dut_diag_bin", return_value=False,
        ), mock.patch(
            "stress.reboottest.runner.run_switchinfo_check", return_value=(0, True, [], True),
        ), mock.patch(
            "stress.reboottest.runner.switchinfo_snapshot_ok", return_value=False,
        ), mock.patch(
            "stress.reboottest.runner.fetch_remote_error_info", return_value={},
        ), mock.patch("time.sleep"):
            got, _error_info, _copied = runner.collect_iteration_post_checks(
                _Log(), "192.168.10.211", "root", "1", 30, 1, 1, 30,
                None, None, crosslink_arg="auto",
            )
        self.assertEqual(got.get("error_code"), "crosslink_failed")

    def test_six_ints_unchanged(self):
        with mock.patch("stress.reboottest.remote_checks.resolve_diag_bin", return_value="/home/diag/diagnostics"):
            with mock.patch("comm.ssh_ops.remotecp") as put:
                got = resolve_crosslink_arg(
                    _Log(), "192.168.10.220", "root", "1",
                    "diagnostics_release", "0 20 0 1 4 0",
                )
        self.assertEqual(got, "0 20 0 1 4 0")
        put.assert_not_called()

    def test_zero_count_is_not_a_pass(self):
        from stress.reboottest.runner import run_iterations

        called = []
        summary = run_iterations(
            _Log(), "192.168.10.220", "root", "1", 0, "continue", "warm",
            lambda i: called.append(i),
        )
        self.assertEqual(called, [])
        self.assertGreaterEqual(int(summary.get("failures") or 0), 1)


if __name__ == "__main__":
    unittest.main()
