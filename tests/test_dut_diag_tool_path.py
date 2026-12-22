#!/usr/bin/env python3
"""--tool DUT absolute diagnostics path: skip local zip upload."""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from comm.entry_support import _prepare_tool
from stress.reboottest.diag_capture import _diag_cwd_and_bin
from stress.reboottest.remote_checks import is_dut_diag_bin, resolve_diag_bin
from stress.reboottest.result_model import IterationFailure
from stress.reboottest.runner import prepare_host_support_files


DUT_BIN = "/opt/diagnostics_release_ubuntu_x86_64_20260528/diagnostics"


class _Log(object):
    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


class DutDiagToolPathTest(unittest.TestCase):
    def test_detect_dut_absolute_diagnostics(self):
        self.assertTrue(is_dut_diag_bin(DUT_BIN))
        self.assertFalse(is_dut_diag_bin("diagnostics_release_ubuntu_x86_64_20260528"))
        self.assertFalse(is_dut_diag_bin("/tmp/foo.zip"))
        self.assertEqual(resolve_diag_bin(DUT_BIN), DUT_BIN)
        self.assertEqual(_prepare_tool(_Log(), DUT_BIN), (DUT_BIN, None))

    def test_reboot_cli_does_not_resolve_dut_path_as_zip(self):
        import inspect
        from stress.reboottest import cli as reboot_cli

        src = inspect.getsource(reboot_cli.main)
        self.assertIn("_prepare_tool", src)
        self.assertNotIn("resolve_diagnostics_zip", src)

    def test_prepare_skips_local_zip_for_dut_path(self):
        uploaded = []

        def fake_exists(path):
            return not str(path).endswith(".zip")

        def fake_put(local_file, remote_file, *args, **kwargs):
            uploaded.append((local_file, remote_file))
            return 0

        with mock.patch("stress.reboottest.runner.os.path.exists", side_effect=fake_exists):
            with mock.patch("stress.reboottest.runner.remotecmd", return_value=0) as remote_cmd:
                with mock.patch("stress.reboottest.runner.remotecp", side_effect=fake_put):
                    got = prepare_host_support_files(
                        _Log(), "192.168.10.211", "root", "1", DUT_BIN, diag_zip=None,
                    )
        self.assertEqual(got, DUT_BIN)
        self.assertTrue(uploaded)
        self.assertFalse(any(str(src).endswith(".zip") for src, _dst in uploaded))
        cmds = [str(call[0][0]) for call in remote_cmd.call_args_list]
        self.assertTrue(any(DUT_BIN in cmd and "test -x" in cmd for cmd in cmds))
        self.assertFalse(any("diagnostics.zip" in cmd for cmd in cmds))
        self.assertFalse(any("/home/diagnostics.zip" in cmd for cmd in cmds))

    def test_prepare_dut_path_missing_binary_fails(self):
        def fake_cmd(cmd, *args, **kwargs):
            if "test -x" in str(cmd):
                return 1
            return 0

        with mock.patch("stress.reboottest.runner.os.path.exists", return_value=True):
            with mock.patch("stress.reboottest.runner.remotecmd", side_effect=fake_cmd):
                with mock.patch("stress.reboottest.runner.remotecp", return_value=0):
                    with self.assertRaises(IterationFailure) as ctx:
                        prepare_host_support_files(
                            _Log(), "192.168.10.211", "root", "1", DUT_BIN,
                        )
        self.assertEqual(ctx.exception.code, "diag_tools_missing_binary")
        self.assertIn(DUT_BIN, str(ctx.exception))

    def test_diag_commands_use_dut_dir(self):
        cwd, binary = _diag_cwd_and_bin(DUT_BIN)
        self.assertEqual(cwd, "/opt/diagnostics_release_ubuntu_x86_64_20260528")
        self.assertEqual(binary, DUT_BIN)
        pkg_cwd, pkg_bin = _diag_cwd_and_bin("diagnostics_release")
        self.assertEqual(pkg_cwd, "/home/diagnostics_release")
        self.assertEqual(pkg_bin, "./diagnostics")


if __name__ == "__main__":
    unittest.main()
