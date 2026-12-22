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
    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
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

    def test_six_ints_unchanged(self):
        with mock.patch("stress.reboottest.remote_checks.resolve_diag_bin", return_value="/home/diag/diagnostics"):
            with mock.patch("comm.ssh_ops.remotecp") as put:
                got = resolve_crosslink_arg(
                    _Log(), "192.168.10.220", "root", "1",
                    "diagnostics_release", "0 20 0 1 4 0",
                )
        self.assertEqual(got, "0 20 0 1 4 0")
        put.assert_not_called()


if __name__ == "__main__":
    unittest.main()
